"""Local article ingestion, embedding and search over Scholar's private content API."""

import argparse
import base64
import hashlib
import json
import math
import os
import re
import signal
import sys
import tempfile
import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from contextlib import ExitStack, closing, contextmanager, nullcontext
from http.client import HTTPException
from pathlib import Path
from threading import Event, current_thread, main_thread
from urllib.parse import urlencode
from uuid import UUID

from . import _native, article, progress, review, zotero
from .article import (
    _MAX_BYTES,
    _object,
    _read,
    _remaining_parse_files,
    _verified_parse_files,
    parse_pdf,
    validate_bundle,
)
from .embedding import (
    _figure_attributes,
    _with_context,
    crop_block,
    embed_article,
    load_encoder,
    load_reranker,
    page_image,
)
from .library import Library, LibraryError

COMMANDS = {
    "import": "Parse, upload and track a Zotero job or an exported batch",
    "import-ris": "Save an RIS export to a private library with SCHOLAR_LIBRARY_TOKEN",
    "import-pdf": "Offer a matched PDF from another reference manager to a private library",
    "review": "Rebuild the private Zotero review report or start an interactive local review",
    "check-zotero": "Check a local Zotero export without uploading",
    "parse": "Extract, repair and independently audit a local PDF with Codex or Claude Code CLI",
    "repair": "Retry unresolved blocks and audit a partial bundle in a new directory",
    "validate": "Check a local article bundle",
    "upload": "Send a validated article to Scholar",
    "cleanup": "Remove an indexed Zotero job's local parse and exported PDF copy",
    "delete": "Delete an article by parse UUID",
    "worker": "Poll for embedding work with SCHOLAR_WORKER_TOKEN",
    "semantic-search": "Search indexed articles with SCHOLAR_LIBRARY_TOKEN or a content token",
}

# Keep provider errors out of logs and allow retrieval when local inference fails.
_MODEL_ERRORS = (
    RuntimeError,
    ValueError,
    TypeError,
    OSError,
    ImportError,
    KeyError,
    OverflowError,
    MemoryError,
)


def _source(value):
    if isinstance(value, (str, Path)):
        value = json.loads(_read(Path(value), 16 * 1024), object_pairs_hook=_object)
    fields = {"manager", "library", "key", "attachment_key", "version"}
    optional = {"paper_id", "doi", "doi_origin", "arxiv_doi", "pdf_range"}
    if isinstance(value, dict) and "client_version" in value:
        if (
            value.get("manager") != "zotero"
            or type(value["client_version"]) is not int
            or not 0 <= value["client_version"] < 2**53
        ):
            raise ValueError("Invalid Zotero client version")
        fields.add("client_version")
    if (
        not isinstance(value, dict)
        or not fields <= value.keys() <= fields | optional
        or type(value["version"]) is not int
        or value["version"] < 0
        or not all(
            isinstance(v, str) and v.strip()
            for k, v in value.items()
            if k not in ("version", "client_version", "pdf_range")
        )
    ):
        raise ValueError("Invalid source binding")
    if "doi" in value and _native.publication_doi(value["doi"]) != value["doi"]:
        raise ValueError("Expected a canonical DOI in the source binding")
    if "paper_id" in value and str(UUID(value["paper_id"])) != value["paper_id"]:
        raise ValueError("Expected a canonical paper UUID in the source binding")
    if "doi_origin" in value and (
        value["manager"] != "zotero"
        or value["doi_origin"] not in ("library", "crossref", "datacite")
        or not {"paper_id", "doi"} <= value.keys()
        or (
            value["doi_origin"] != "library"
            and (value["doi_origin"] == "datacite") != value["doi"].startswith("10.48550/arxiv.")
        )
    ):
        raise ValueError("Expected a Scholar paper UUID and DOI for a resolved Zotero job")
    if "arxiv_doi" in value and (
        value.get("doi_origin") != "library"
        or value["doi"].startswith("10.48550/arxiv.")
        or not value["arxiv_doi"].startswith("10.48550/arxiv.")
        or _native.publication_doi(value["arxiv_doi"]) != value["arxiv_doi"]
    ):
        raise ValueError("Expected an arXiv DOI linked to the published paper")
    if "pdf_range" in value:
        zotero.validate_pdf_range(value)
    return value


def _portable(binding):
    local = {"client_version", "doi_origin", "arxiv_doi", "pdf_range"}
    return {k: v for k, v in binding.items() if k not in local}


def _batches(vectors):
    # Library._request sends json.dumps with default separators and ASCII escaping.
    batch = []
    size = len('{"vectors": []}')
    sent = time.monotonic()
    for unit, vector in vectors:
        row = {"unit_id": unit, "vector": vector}
        length = len(json.dumps(row, allow_nan=False)) + 2
        if batch and (
            len(batch) == 128 or size + length > 1024 * 1024 or time.monotonic() - sent >= 60
        ):
            yield batch
            batch = []
            size = len('{"vectors": []}')
            sent = time.monotonic()
        if size + length > 1024 * 1024:
            raise ValueError("Embedding exceeds the request size limit")
        batch.append(row)
        size += length
    if batch:
        yield batch


def _managed_job(job):
    job = Path(job).absolute()
    if (
        job.parent.name != zotero.JOBS
        or job.is_symlink()
        or job.parent.is_symlink()
        or not job.name.startswith("scholar-")
        or str(UUID(job.name[8:])) != job.name[8:]
    ):
        raise ValueError("Expected a private Scholar job created by the Zotero plugin")
    return job


def _remove_export(pdf, revision):
    if revision is not None:
        current = pdf.lstat()
        if (
            not os.path.samestat(revision, current)
            or current.st_nlink != 1
            or current.st_mtime_ns != revision.st_mtime_ns
        ):
            raise ValueError("Exported PDF changed during cleanup")
        pdf.unlink()


def _check_job_excerpt(job, source, digest):
    # Review retries validate the PDF against the receipt themselves. Cleanup runs
    # concurrently with parsing, so never open PyMuPDF on its background thread.
    if "pdf_range" not in source:
        return
    bundle = job / "bundle"
    receipt = bundle / "receipt.json"
    count = None
    if not bundle.is_symlink() and os.path.lexists(receipt):
        data = json.loads(_read(receipt, 64 * 1024), object_pairs_hook=_object)
        if not isinstance(data, dict) or type(data.get("page_count")) is not int:
            raise ValueError("Invalid PDF excerpt receipt")
        count = data["page_count"]
    zotero.check_excerpt(source, digest, count)


def _cleanup_indexed(job, source, status):
    """Remove only the verified job outputs and the private PDF copy."""
    _managed_job(job)
    if source != _source(job / "source.json"):
        raise ValueError("Zotero job changed during indexing")
    bundle, pdf, receipt = job / "bundle", job / "input.pdf", job / "indexed.json"
    parse_id, digest = status["parse_id"], status.get("source_sha256")
    _check_job_excerpt(job, source, digest)
    revision = pdf.lstat() if os.path.lexists(pdf) else None
    if os.path.lexists(receipt):
        expected = {"parse_id": parse_id, "source_sha256": digest}
        if json.loads(_read(receipt, 16 * 1024)) != expected:
            raise ValueError("Zotero indexing receipt does not match the stored parse")
        files = _remaining_parse_files(bundle, status)
    else:
        if not os.path.lexists(bundle / "receipt.json"):
            raise ValueError("Expected a validated bundle or matching Zotero indexing receipt")
        files = _verified_parse_files(bundle, pdf, status)
        # Persist completion before unlinking anything. An interruption must
        # never cause discovery to send the same PDF to Codex again.
        zotero.notify_indexed(job, source, digest, parse_id=parse_id)
        _managed_job(job)

    if revision is not None and hashlib.sha256(_read(pdf, _MAX_BYTES)).hexdigest() != digest:
        raise ValueError("Exported PDF does not match the indexed article")
    for path in files:
        path.unlink()
    # Leave Finder metadata and any unexpected additions untouched.
    for directory in (bundle / "out/pages", bundle / "out", bundle):
        if directory.is_dir() and not any(directory.iterdir()):
            directory.rmdir()
    _remove_export(pdf, revision)


def _model(value, loader, **options):
    # Callers retain ownership of injected models. Close CLI models before loading the next.
    if isinstance(value, (str, Path)):
        return closing(loader(value, **options))
    return nullcontext(value)


class ProcessingBusy(ValueError):
    """Another companion currently holds the article's parse reservation."""


class SemanticLibrary(Library):
    """Use an account, dedicated content or worker token. Never inherit SCHOLAR_TOKEN."""

    def __init__(
        self, url=None, token=None, *, worker=False, private=None, profile_id=None, timeout=30
    ):
        if private is None:
            private = not worker and token is None and "SCHOLAR_LIBRARY_TOKEN" in os.environ
        if worker and private:
            raise ValueError("Workers require a separate credential")
        self.private = private
        self.profile_id = None
        self._content = "content"
        if private:
            name = "SCHOLAR_LIBRARY_TOKEN"
            self._content = "library/content"
            self.profile_id = (
                profile_id if profile_id is not None else os.getenv("SCHOLAR_EMBEDDING_PROFILE_ID")
            )
            if self.profile_id is not None and not re.fullmatch("[0-9a-f]{64}", self.profile_id):
                raise ValueError("Invalid embedding profile ID")
        else:
            name = "SCHOLAR_WORKER_TOKEN" if worker else "SCHOLAR_CONTENT_TOKEN"
        if token is None:
            token = os.getenv(name)
        if not token or not all("!" <= ch <= "~" for ch in token):
            raise ValueError(f"Set {name} or supply an explicit token")
        super().__init__(url, token, timeout=timeout)

    def plan(self, source, *, source_sha256=None, lease=None, refresh=False):
        """Preview without a digest, reserve with a digest, renew with the same lease."""
        if not self.private:
            raise ValueError("Use a private library account to request a parse reservation")
        source = _source(source)
        binding = _portable(source)
        body = {"source": binding}
        if source_sha256 is not None:
            zotero.check_excerpt(source, source_sha256)
            body["source_sha256"] = source_sha256
        if lease is not None:
            body["lease"] = str(UUID(lease))
        if refresh:
            body["refresh"] = True
        if self.profile_id:
            body["profile_id"] = self.profile_id
        plan = self._request("POST", f"{self._content}/plan", body)
        state = plan.get("status") if isinstance(plan, dict) else None
        if (
            state not in ("parse", "wait", "embedding", "ready")
            or any(k in binding and plan.get(k) != binding[k] for k in ("paper_id", "doi"))
            or (state == "ready" and not re.fullmatch("[0-9a-f]{64}", plan.get("profile_id") or ""))
            or (state == "ready" and self.profile_id and plan.get("profile_id") != self.profile_id)
            or (lease is not None and plan.get("lease") != lease)
        ):
            raise ValueError("Unexpected processing plan. Recheck the source and library.")
        if state == "parse" and source_sha256:
            UUID(str(plan.get("lease")))
        if state in ("embedding", "ready"):
            UUID(str(plan.get("parse_id")))
        return plan

    @contextmanager
    def _renew_lease(self, source, digest, lease):
        """Maintain the reservation while a local parser owns this PDF."""
        stop = Event()

        def renew():
            while not stop.wait(30):
                self.plan(source, source_sha256=digest, lease=lease)

        with ThreadPoolExecutor(max_workers=1, thread_name_prefix="lease") as executor:
            future = executor.submit(renew)
            try:
                yield
            finally:
                stop.set()
            future.result()

    def import_pdf(self, pdf, bundle, source, *, allow_provider=False, refresh=False):
        """Offer a manager-verified file. Return the processing state without waiting for a GPU.

        The adapter supplies a saved source key, file revision, private entry ID and
        canonical DOI. Explicit file paths stay local and remain under caller ownership.
        """
        source = _source(source)
        if source["manager"] == "zotero":
            raise ValueError("Use fridica-scholar import with the Zotero job")
        if not {"paper_id", "doi"} <= source.keys():
            raise ValueError("Supply the saved entry UUID and DOI with the matched file")
        preview = self.plan(source, refresh=refresh)
        if preview["status"] != "parse":
            return preview
        if not os.path.lexists(bundle) and not allow_provider:
            raise ValueError("Authorize PDF processing with --allow-provider")
        digest = hashlib.sha256(_read(Path(pdf), _MAX_BYTES)).hexdigest()
        plan = self.plan(source, source_sha256=digest, refresh=refresh)
        if plan["status"] != "parse":
            return plan
        if not os.path.lexists(bundle):
            with self._renew_lease(source, digest, plan["lease"]):
                parse_pdf(pdf, bundle, allow_provider=allow_provider, expected_sha256=digest)
        self.upload(bundle, source, pdf=pdf, expected_sha256=digest, lease=plan["lease"])
        return self.plan(source)

    def upload(
        self,
        bundle,
        source,
        *,
        pdf=None,
        check_zotero=None,
        expected_sha256=None,
        require_doi=False,
        lease=None,
        refresh=False,
    ) -> dict:
        """Check desktop revisions when present. Only send the portable source binding."""
        binding = _source(source)
        if "pdf_range" in binding and pdf is None:
            raise ValueError("Supply --pdf to verify the Zotero PDF excerpt")
        if check_zotero is None:
            check_zotero = (
                binding["manager"] == "zotero"
                and ("client_version" in binding or "pdf_range" in binding or require_doi)
                and not binding["library"].startswith("local/")
            )
        with tempfile.TemporaryDirectory(prefix="scholar-upload-") as tmp:
            root = Path(tmp)
            doc = validate_bundle(bundle, source=pdf, destination=root)
            zotero.check_excerpt(binding, doc["source_sha256"], doc["page_count"])
            if expected_sha256 is not None and doc["source_sha256"] != expected_sha256:
                raise ValueError("Validated PDF does not match the approved batch")
            if check_zotero:
                zotero.check_source(
                    binding, pdf, expected_sha256=doc["source_sha256"], require_doi=require_doi
                )
            proposal = {
                "source": _portable(binding),
                "source_sha256": doc["source_sha256"],
                "receipt": json.loads((root / "receipt.json").read_bytes()),
            }
            if self.private:
                plan = self.plan(
                    binding, source_sha256=doc["source_sha256"], lease=lease, refresh=refresh
                )
                if plan["status"] in ("embedding", "ready"):
                    return {
                        "id": plan["parse_id"],
                        "ready": True,
                        "reused": True,
                        "status": plan["status"],
                    }
                if plan["status"] != "parse":
                    raise ProcessingBusy("Another companion is processing this article. Retry later.")
                proposal["lease"] = lease = plan["lease"]
            renewed_at = time.monotonic()
            upload = self._request("POST", f"{self._content}/uploads", proposal)
            if upload["ready"]:
                return upload
            prefix = f"{self._content}/uploads/{UUID(upload['id'])}"
            chunk = 512 * 1024
            for page in range(doc["page_count"] + 1):
                path = root / "out" / (f"pages/{page:04d}.png" if page else "document.json")
                with path.open("rb") as stream:
                    for part, raw in enumerate(iter(lambda: stream.read(chunk), b"")):
                        if lease and time.monotonic() - renewed_at > 30:
                            self.plan(binding, source_sha256=doc["source_sha256"], lease=lease)
                            renewed_at = time.monotonic()
                        self._request(
                            "PUT",
                            f"{prefix}/{page}/{part}",
                            {
                                "data": base64.b64encode(raw).decode("ascii"),
                            },
                        )
            return self._request("POST", prefix + "/finish", {})

    def _status(self, parse_id):
        path = f"{self._content}/articles/{UUID(parse_id)}/status"
        if self.profile_id:
            path += "?profile_id=" + self.profile_id
        return self._request("GET", path)

    def cleanup(self, job, parse_id: str, *, wait=0, cancel=None, expected_source=None) -> dict:
        """Delete the local parse and exported copy only after confirmed indexing."""
        job = _managed_job(job)
        source = _source(job / "source.json")
        if source["manager"] != "zotero":
            raise ValueError("Expected a Zotero job")
        binding = source if expected_source is None else _source(expected_source)
        if any(binding.get(k) != v for k, v in source.items()):
            raise ValueError("Zotero job changed during indexing")
        parse_id = str(UUID(parse_id))
        deadline = time.monotonic() + wait
        while True:
            status = self._status(parse_id)
            if (
                not isinstance(status, dict)
                or status.get("parse_id") != parse_id
                or any(
                    status.get(key) != source[key]
                    for key in ("manager", "library", "key", "attachment_key")
                )
                or type(status.get("embedding_ready")) is not bool
                or (self.profile_id and status.get("profile_id") != self.profile_id)
                or type(status.get("embedding_eligible", True)) is not bool
                or ("paper_id" in binding and status.get("paper_id") != binding["paper_id"])
                or ("doi" in binding and status.get("doi") != binding["doi"])
                or (self.private and source["version"] != status.get("version"))
            ):
                raise ValueError("Unexpected Scholar embedding status. Local bundle retained.")
            identity = {k: status[k] for k in ("parse_id", "paper_id", "doi") if k in status}
            if status["embedding_ready"]:
                _cleanup_indexed(job, source, status)
                return {**identity, "local_parse_removed": True}
            if status.get("embedding_eligible") is False:
                return {
                    **identity,
                    "local_parse_removed": False,
                    "embedding_ready": False,
                    "status": "skipped",
                    "reason": "missing_publication_doi",
                }
            remaining = deadline - time.monotonic()
            if remaining <= 0 or (cancel is not None and cancel.wait(min(5, remaining))):
                return {
                    **identity,
                    "local_parse_removed": False,
                    "embedding_ready": False,
                }
            if cancel is None:
                time.sleep(min(5, remaining))

    def delete(self, parse_id: str) -> dict:
        if self.private:
            raise ValueError("Use remove_paper with your private entry UUID to remove an article")
        return self._request("DELETE", f"content/articles/{UUID(parse_id)}")

    def _artifact(self, prefix, page):
        data = self._request("GET", f"{prefix}/{int(page)}")
        return base64.b64decode(data["data"], validate=True)

    def current_parse(self, item_id: str) -> str:
        """Resolve a private library entry to its current parse, even without a PDF."""
        if not self.private:
            raise ValueError("Use a personal library to resolve a saved entry")
        result = self._request("GET", f"library/content/items/{UUID(item_id)}")
        return str(UUID(result["parse_id"]))

    def parsed_document(self, parse_id: str) -> dict:
        """Read the complete validated article, including page and block metadata."""
        return json.loads(self._artifact(f"{self._content}/articles/{UUID(parse_id)}", 0))

    def rendered_page(self, parse_id: str, page: int) -> bytes:
        """Read a rendered PNG by its one-based page number in this parse."""
        if type(page) is not int or not 1 <= page <= 1000:
            raise ValueError("Expected a one-based page number between 1 and 1000")
        return self._artifact(f"{self._content}/articles/{UUID(parse_id)}", page)

    def work_once(self, encoder) -> dict | None:
        """Claim one article for an explicit local encoder, or return None when idle."""
        claim = self._request("POST", "content/claim", {"profile": encoder.profile})
        if claim is None:
            return None
        prefix = f"content/jobs/{UUID(claim['lease'])}"
        manifest = self._artifact(prefix, 0)
        if hashlib.sha256(manifest).hexdigest() != claim["manifest_sha256"]:
            raise ValueError("Manifest digest mismatch")
        vectors = embed_article(
            json.loads(manifest), lambda page: self._artifact(prefix, page), encoder
        )
        for batch in _batches(vectors):
            self._request("PUT", prefix + "/vectors", {"vectors": batch})
        return self._request("POST", prefix + "/finish", {})

    def _rerank(self, query, results, slots, model):
        scored = []
        for index in slots:
            paper = results[index]
            pairs = []
            previous = None
            # The server adds the best region of each other kind so that, for
            # example, two matching paragraphs cannot crowd out a chart.
            for region in paper["evidence"][:7]:
                key = UUID(region["parse_id"]), region["page"]
                if key != previous:
                    png = self._artifact(f"{self._content}/articles/{key[0]}", key[1])
                    previous = key
                image = (
                    crop_block(png, region, region)
                    if region.get("bbox_pt")
                    else page_image(png, region)
                )
                text = region["excerpt"]
                if tail := region.get("excerpt_tail"):
                    text += f" […] {tail}"
                if region.get("attributes"):
                    text = text or region["kind"].capitalize()
                    if region["kind"] == "figure":
                        text = "\n".join([text, *_figure_attributes(region)])
                text = _with_context(text, region.get("context"))
                score = model.score(query, text, image)
                if not math.isfinite(score):
                    raise ValueError("Invalid reranker score")
                pairs.append((score, region))
            pairs.sort(key=lambda pair: pair[0], reverse=True)
            scored.append(
                {
                    **paper,
                    "rerank_score": pairs[0][0],
                    "evidence": [region for _, region in pairs[:2]],
                }
            )
        # Publish only after scoring every eligible pair. Stable ties preserve fusion rank.
        scored.sort(key=lambda hit: hit["rerank_score"], reverse=True)
        ranked = results.copy()
        for index, paper in zip(slots, scored):
            ranked[index] = paper
        return ranked

    def corpus(self, author_id: str) -> dict:
        """Read the manifest of a person's writing corpus in this library.

        It lists the parsed papers with the person's attribution tier and word
        counts, and the papers that have no indexed copy. Call it again while
        ``pending`` is not zero.
        """
        if self.private:
            raise ValueError("The corpus is available for the shared library only")
        return self._request("GET", f"content/authors/{UUID(author_id)}/corpus")

    def corpus_passages(
        self, author_id: str, *, tiers=("A", "B"), kind="prose", cursor=None, limit=50
    ) -> dict:
        """Read passages the person wrote, oldest paper first.

        ``kind`` is prose, equations or captions. Pass the returned ``next`` as
        ``cursor`` to continue.
        """
        if self.private:
            raise ValueError("The corpus is available for the shared library only")
        if kind not in ("prose", "equations", "captions") or not 1 <= limit <= 100:
            raise ValueError("Expected prose, equations or captions and a limit of 1 to 100")
        query = {"tiers": ",".join(tiers), "set": kind, "limit": limit}
        if cursor is not None:
            query["cursor"] = cursor
        path = f"content/authors/{UUID(author_id)}/corpus/passages?{urlencode(query)}"
        return self._request("GET", path)

    def search(
        self,
        query,
        *,
        encoder=None,
        reranker=None,
        filters=None,
        limit=10,
        style=False,
        diverse_evidence=False,
        device="cpu",
        dimensions=None,
        revision=None,
        tiers=None,
    ) -> dict:
        """Accept loaded models or paths to reviewed local checkpoints.

        With one author in the filters, ``tiers`` keeps the papers where that
        person is the sole (A), lead (B), senior (C) or a contributing (D) author.
        """
        if not 1 <= limit <= 50:
            raise ValueError("Search limit must be between 1 and 50")
        if filters is not None and not isinstance(filters, dict):
            raise ValueError("Filters must be a JSON object")
        size = max(limit, 20) if reranker is not None else limit
        body = {"query": query, "filters": filters or {}, "style": style, "limit": size}
        if tiers is not None:
            if self.private:
                raise ValueError("Tiers are available for the shared library only")
            body["tiers"] = list(tiers)
        if reranker is not None or diverse_evidence:
            # The server's rerank flag includes its best candidate per unit kind
            # alongside the top two. Only a supplied model changes paper order.
            body["rerank"] = True
        if encoder is not None:
            try:
                with _model(
                    encoder,
                    load_encoder,
                    device=device,
                    dimensions=dimensions,
                    revision=revision,
                ) as model:
                    vector = model.query(query)
                    profile = model.profile
                    if len(vector) != profile["dimensions"] or not math.isclose(
                        math.hypot(*vector), 1, abs_tol=1e-4
                    ):
                        raise ValueError("Invalid query vector")
            except _MODEL_ERRORS:
                vector = None
            else:
                body.update(profile=profile, vector=vector)
        path = f"{self._content}/search" if self.private else "search/semantic"
        response = self._request("POST", path, body)
        if "vector" not in body:
            response["fallback"] = "encoder_unavailable"
        response["reranked"] = False
        hits = response["results"]
        slots = [i for i, paper in enumerate(hits) if not paper["pinned"] and paper["evidence"]][
            :20
        ]
        if reranker is not None and slots:
            try:
                with _model(reranker, load_reranker, device=device) as model:
                    ranked = self._rerank(query, hits, slots, model)
            except LibraryError as exc:
                if exc.status in (401, 403, 404):
                    raise
                response["rerank_fallback"] = "evidence_unavailable"
            except _MODEL_ERRORS:
                response["rerank_fallback"] = "reranker_unavailable"
            else:
                hits = ranked
                response["reranked"] = True
        response["results"] = [
            {**hit, "evidence": hit["evidence"][:7 if diverse_evidence else 2]}
            for hit in hits[:limit]
        ]
        return response


def _batch_jobs(path):
    """Validate the entire export list before any job can reach a provider."""
    path = path.absolute()
    if (
        path.parent.name != zotero.JOBS
        or path.parent.is_symlink()
        or not path.name.startswith("batch-")
        or path.suffix != ".json"
        or str(UUID(path.stem[6:])) != path.stem[6:]
    ):
        raise ValueError("Expected a batch manifest created by the Zotero plugin")
    manifest = json.loads(_read(path, 16 * 1024 * 1024), object_pairs_hook=_object)
    if (
        not isinstance(manifest, dict)
        or set(manifest) != {"format", "jobs"}
        or manifest["format"] != "scholar.zotero-batch/1"
        or not isinstance(manifest["jobs"], list)
        or not manifest["jobs"]
    ):
        raise ValueError("Invalid Zotero batch manifest")
    jobs = {}
    parents = set()
    for entry in manifest["jobs"]:
        if (
            not isinstance(entry, dict)
            or set(entry) != {"job", "source", "sha256"}
            or not isinstance(entry["job"], str)
            or Path(entry["job"]).name != entry["job"]
            or not isinstance(entry["source"], dict)
            or not isinstance(entry["sha256"], str)
            or not re.fullmatch("[a-f0-9]{64}", entry["sha256"])
        ):
            raise ValueError("Invalid Zotero batch entry")
        job = _managed_job(path.parent / entry["job"])
        source = _source(entry["source"])
        zotero.validate_identity(source, allow_local=True)
        zotero.check_excerpt(source, entry["sha256"])
        parent = (source["library"], source["key"])
        if job in jobs or parent in parents:
            raise ValueError("Duplicate job or parent in Zotero batch")
        jobs[job] = entry
        parents.add(parent)
    return jobs


def _check_parse_source(args, job, source, digest):
    if not args.allow_provider:
        raise ValueError(
            f"Use --allow-provider to permit {article.provider_label()} to process the PDF"
        )
    _check_pdf(job, source, digest)


def _check_pdf(job, source, digest):
    if not source["library"].startswith("local/"):
        with zotero.record_pdf_warning(_managed_job(job)):
            zotero.check_source(source, job / "input.pdf", expected_sha256=digest, require_doi=True)
    elif "pdf_range" in source:
        zotero.read_export(source, job / "input.pdf", digest)


def _preflight(client, args, job, source, digest):
    # Avoid occupying a server slot when the user has not authorized extraction.
    _check_pdf(job, source, digest)
    can_supply = args.allow_provider or os.path.lexists(job / "bundle")
    plan = client.plan(source, source_sha256=digest if can_supply else None)
    if plan["status"] == "parse" and not can_supply:
        raise ValueError(
            f"Use --allow-provider to permit {article.provider_label()} to process the PDF"
        )
    return plan


def _follow(client, job, source, digest, plan, deadline, cancel):
    """Wait for another companion or for the GPU without acquiring a new lease."""
    while plan["status"] != "ready":
        remaining = deadline - time.monotonic()
        if plan["status"] == "parse" or remaining <= 0 or cancel.wait(min(5, remaining)):
            return {"status": "pending", "local_parse_removed": False}
        plan = client.plan(source)

    parse_id = plan["parse_id"]
    result = {
        "status": "indexed",
        "parse_id": parse_id,
        "paper_id": plan["paper_id"],
        "doi": plan["doi"],
        "local_parse_removed": False,
        "reused": True,
    }
    if source != _source(_managed_job(job) / "source.json"):
        raise ValueError("Zotero job changed while waiting for the article")
    zotero.check_excerpt(source, digest)
    pdf, bundle = job / "input.pdf", job / "bundle"
    revision = pdf.lstat()
    if hashlib.sha256(_read(pdf, _MAX_BYTES)).hexdigest() != digest:
        raise ValueError("Exported PDF changed while waiting for the article")
    if os.path.lexists(bundle):
        # A previous upload might have finished just before the client stopped.
        # Only its own receipt may authorize removing the bundle.
        status = client._status(parse_id)
        if all(
            status.get(k) == source[k] for k in ("manager", "library", "key", "attachment_key")
        ) and (status.get("source_sha256") == digest):
            return client.cleanup(job, parse_id)
    zotero.notify_indexed(job, source, digest, parse_id=parse_id, reused=True)
    if not os.path.lexists(bundle):
        _remove_export(pdf, revision)
    return result


def _upload_bundle(client, job, source, digest, lease=None):
    # A concurrent parse or an indexing wait can take minutes. Check the binding
    # again immediately before uploading, including when reusing a local bundle.
    _managed_job(job)
    if (job / "indexed.json").exists() or source != _source(job / "source.json"):
        raise ValueError("Zotero job changed during parsing")
    with zotero.record_pdf_warning(job):
        result = client.upload(
            job / "bundle",
            source,
            pdf=job / "input.pdf",
            expected_sha256=digest,
            require_doi=True,
            lease=lease,
        )
    print(f"Uploaded parse {result['id']}. Checking indexing status.", file=sys.stderr, flush=True)
    return result


def _upload_job(client, args, job):
    job = _managed_job(job)
    if (job / "indexed.json").exists():
        raise ValueError("Already indexed. Export a new job if the attachment has changed.")
    source = _source(job / "source.json")
    if source["manager"] != "zotero":
        raise ValueError("Expected a Zotero export")
    digest, lease = source.get("pdf_range", {}).get("excerpt_sha256"), None
    if client.private:
        digest = hashlib.sha256(_read(job / "input.pdf", _MAX_BYTES)).hexdigest()
        plan = _preflight(client, args, job, source, digest)
        if plan["status"] != "parse":
            return _follow(client, job, source, digest, plan, time.monotonic() + args.wait, Event())
        lease = plan["lease"]
    if not os.path.lexists(job / "bundle"):
        if not client.private:
            _check_parse_source(args, job, source, digest)
        with client._renew_lease(source, digest, lease) if lease else nullcontext():
            parse_pdf(
                job / "input.pdf",
                job / "bundle",
                allow_provider=args.allow_provider,
                expected_sha256=digest,
            )
    return _upload_bundle(client, job, source, digest, lease)


def _indexed_receipt(job):
    receipt = job / "indexed.json"
    if not os.path.lexists(receipt):
        return None
    saved = json.loads(_read(receipt, 16 * 1024))
    if (
        not isinstance(saved, dict)
        or not isinstance(saved.get("parse_id"), str)
        or str(UUID(saved["parse_id"])) != saved["parse_id"]
        or not isinstance(saved.get("source_sha256"), str)
        or not re.fullmatch("[a-f0-9]{64}", saved["source_sha256"])
    ):
        raise ValueError("Invalid indexing receipt")
    return saved


def _batch_item(args, job, entry):
    # Earlier jobs may take hours. Recheck the snapshot immediately before use.
    _managed_job(job)
    if _source(job / "source.json") != entry["source"]:
        raise ValueError("Zotero source changed since batch export")
    pdf, bundle = job / "input.pdf", job / "bundle"
    saved = _indexed_receipt(job)
    if saved:
        if saved["source_sha256"] != entry["sha256"]:
            raise ValueError("Invalid indexing receipt for this batch")
        if (
            args.dry_run
            or saved.get("reused")
            or not (os.path.lexists(pdf) or os.path.lexists(bundle))
        ):
            return {"status": "skipped", "parse_id": saved["parse_id"]}
        # Completion is recorded before any unlink. Resume only the verified cleanup.
        return {"status": "queued", "parse_id": saved["parse_id"]}
    if args.dry_run and "pdf_range" in entry["source"]:
        zotero.read_export(entry["source"], pdf, entry["sha256"])
    elif hashlib.sha256(_read(pdf, _MAX_BYTES)).hexdigest() != entry["sha256"]:
        raise ValueError("Zotero PDF changed since batch export")
    if args.dry_run:
        if os.path.lexists(bundle):
            validate_bundle(bundle, source=pdf)
        return {"status": "ready"}
    return {"status": "upload" if os.path.lexists(bundle) else "parse"}


_BATCH_ERRORS = (OSError, HTTPException, RuntimeError, ValueError, KeyError, TypeError)
_PARSER_SLOTS = 4
# This many requests abandoned in a row means the agent CLI is down, whatever it printed.
_OUTAGE_STREAK = 2 * _PARSER_SLOTS
_UNAVAILABLE = "provider_unavailable"
_INDEXING_SLOTS = 2


def _review_job(job):
    source = _source(_managed_job(job) / "source.json")
    zotero.validate_identity(source, allow_local=True)
    indexed = _indexed_receipt(job)
    if indexed:
        zotero.check_excerpt(source, indexed["source_sha256"])
    elif "pdf_range" in source and (
        (job / "bundle").exists() or (job / "pdf-warning.json").exists()
    ):
        _check_job_excerpt(job, source, review._pdf_digest(job))
    return source, indexed


@contextmanager
def _refresh_review(folder):
    # Partial bundles are published before extraction raises. Refresh even on
    # that exit path, once all parser and indexing threads have stopped.
    try:
        yield
    finally:
        try:
            report = review.write(folder, _review_job, automatic=True)
            if report:
                print(
                    f"Review list ({report['papers']} pending, "
                    f"{report.get('awaiting_index', 0)} awaiting indexing, "
                    f"{report.get('scan_warnings', 0)} with PDF warnings) {report['path']}",
                    file=sys.stderr,
                )
        except _BATCH_ERRORS:
            # A reporting failure must preserve the import result or exception.
            print("Could not refresh review.html. Run fridica-scholar review.", file=sys.stderr)


@contextmanager
def _batch_errors(row):
    try:
        yield
    except zotero.MissingDOI:
        row.update(status="skipped", reason="missing_publication_doi")
    except article.ProviderUnavailable:
        # Nothing is wrong with this paper. The next run parses it.
        row.update(status="skipped", reason=_UNAVAILABLE)
    except _BATCH_ERRORS as exc:
        row.update(status="failed", error=str(exc))


@contextmanager
def _batch_signals():
    # Agent CLI processes run in separate POSIX sessions. Give the batch
    # the same chance to stop them on termination as on a keyboard interrupt.
    def terminate(signum, _frame):
        raise SystemExit(128 + signum)

    with ExitStack() as restore:
        if os.name == "posix" and current_thread() is main_thread():
            for signum in (signal.SIGTERM, signal.SIGHUP):
                if signal.getsignal(signum) == signal.SIG_DFL:
                    restore.callback(signal.signal, signum, signal.SIG_DFL)
                    signal.signal(signum, terminate)
        yield


def _import_batch(args):
    slots = args.parsers
    jobs = _batch_jobs(args.batch)
    client = None if args.dry_run else SemanticLibrary()
    rows = []
    parsing = {}
    pending = {}
    followers = {}
    cancel = Event()
    halted = []
    streak = 0

    def collect_indexed(queue=pending):
        done, _ = wait(queue, return_when=FIRST_COMPLETED)
        for future in done:
            job, row = queue.pop(future)
            with _batch_errors(row):
                result = future.result()
                row.update(
                    {
                        k: result[k]
                        for k in ("paper_id", "parse_id", "doi", "reason", "reused")
                        if k in result
                    }
                )
                row["status"] = result.get(
                    "status", "indexed" if result["local_parse_removed"] else "pending"
                )
            dashboard.result(job, row)

    def follow(job, entry, deadline):
        if cancel.is_set():
            return {"status": "pending", "local_parse_removed": False}
        source = entry["source"]
        return _follow(client, job, source, entry["sha256"], client.plan(source), deadline, cancel)

    def submit_indexing(job, entry, row, doc=None, lease=None):
        if len(pending) == _INDEXING_SLOTS:
            if doc is not None:
                dashboard.update(job, "parsed", doc)
            collect_indexed()
        if row["status"] != "queued":
            dashboard.update(job, "uploading", doc)
            upload = _upload_bundle(client, job, entry["source"], entry["sha256"], lease)
            row.update(status="queued", parse_id=upload["id"])
        dashboard.update(job, "indexing")
        future = indexing.submit(
            client.cleanup, job, row["parse_id"], wait=args.wait, cancel=cancel
        )
        pending[future] = job, row

    def collect_parsed():
        # Retire completed indexing checks even while a long parse is running.
        while True:
            done, _ = wait((*parsing, *pending, *followers), return_when=FIRST_COMPLETED)
            if done & followers.keys():
                collect_indexed(followers)
            if done & pending.keys():
                collect_indexed()
            if done & parsing.keys():
                break
        nonlocal streak
        for future in done & parsing.keys():
            job, entry, row, stage, workspace, lease = parsing.pop(future)
            problem = future.exception()
            streak = streak + 1 if isinstance(problem, article.ProviderFailure) else 0
            with _batch_errors(row):
                try:
                    doc = stage.publish(future.result())
                    if lease and len(pending) == _INDEXING_SLOTS:
                        dashboard.update(job, "parsed", doc)
                        collect_indexed()
                finally:
                    workspace.close()
                submit_indexing(job, entry, row, doc, lease)
            if isinstance(problem, article.ProviderUnavailable):
                halt(str(problem))
            elif streak == _OUTAGE_STREAK:
                halt(f"{article.provider_label()} gave up on {streak} papers in a row")
            if row.get("reason") != _UNAVAILABLE:
                dashboard.result(job, row)

    def halt(reason):
        # Papers already with the agent may still finish. No new paper is sent.
        if not halted:
            halted.append(reason)
            dashboard.halted = True
            print(f"{reason}. The import stops here.", file=sys.stderr, flush=True)

    # Parser threads run the agent CLI and check its JSON and PNG evidence. All PyMuPDF
    # inspection, publication and upload validation stay on the calling thread.
    # A waiting subscriber can depend on another job in this batch. Keep
    # the upload and parser pools free to finish that job.
    with (
        progress.track(args.batch, jobs, enabled=not args.dry_run) as dashboard,
        nullcontext() if args.dry_run else _refresh_review(args.batch.parent),
        _batch_signals(),
        ExitStack() as workspaces,
        ThreadPoolExecutor(max_workers=slots, thread_name_prefix="parse") as parsers,
        ThreadPoolExecutor(max_workers=_INDEXING_SLOTS, thread_name_prefix="index") as indexing,
        ThreadPoolExecutor(max_workers=_INDEXING_SLOTS, thread_name_prefix="follow") as tracking,
    ):
        try:
            for index, (job, entry) in enumerate(jobs.items(), 1):
                if any(f.done() for f in followers):
                    collect_indexed(followers)
                if len(parsing) == slots and not halted:
                    collect_parsed()
                row = {"job": job.name, "key": entry["source"]["key"]}
                rows.append(row)
                print(f"[{index}/{len(jobs)}] {row['key']}", file=sys.stderr, flush=True)
                with _batch_errors(row):
                    row.update(_batch_item(args, job, entry))
                    if row["status"] == "parse" and halted:
                        # Saved parses still upload. Only new extractions wait for the next run.
                        raise article.ProviderUnavailable(halted[0])
                    lease = None
                    if client and client.private and row["status"] in ("parse", "upload"):
                        if row["status"] == "upload" and len(pending) == _INDEXING_SLOTS:
                            collect_indexed()
                        plan = _preflight(client, args, job, entry["source"], entry["sha256"])
                        if plan["status"] != "parse":
                            dashboard.update(job, "indexing")
                            row["status"] = "queued"
                            future = tracking.submit(
                                follow, job, entry, time.monotonic() + args.wait
                            )
                            followers[future] = job, row
                            continue
                        lease = plan["lease"]
                    if client and client.private and row["status"] == "skipped":
                        # An Indexed receipt alone cannot prove a current content grant.
                        plan = client.plan(entry["source"])
                        if plan["status"] != "ready":
                            row.update(status="pending", reason="check_source_or_grant")
                    if row["status"] == "parse":
                        dashboard.update(job, "parsing")
                        if not lease:
                            _check_parse_source(args, job, entry["source"], entry["sha256"])
                        workspace = workspaces.enter_context(ExitStack())
                        stage = workspace.enter_context(
                            article._stage_pdf(
                                job / "input.pdf",
                                job / "bundle",
                                allow_provider=args.allow_provider,
                                expected_sha256=entry["sha256"],
                            )
                        )
                        if lease:
                            workspace.enter_context(
                                client._renew_lease(entry["source"], entry["sha256"], lease)
                            )
                        future = parsers.submit(
                            article._run_provider, stage.job, article._PARSE_TIMEOUT, cancel=cancel
                        )
                        parsing[future] = job, entry, row, stage, workspace, lease
                    elif row["status"] in ("upload", "queued"):
                        submit_indexing(job, entry, row, lease=lease)
                if row.get("reason") != _UNAVAILABLE:
                    dashboard.result(job, row)
            while parsing:
                collect_parsed()
            while followers:
                collect_indexed(followers)
            while pending:
                collect_indexed()
        finally:
            cancel.set()

    summary = {
        "total": len(rows),
        "ready": 0,
        "skipped": 0,
        "indexed": 0,
        "pending": 0,
        "failed": 0,
        "jobs": rows,
    }
    for row in rows:
        summary[row["status"]] += 1
    if halted:
        # Running the same batch again continues with the papers left out here.
        summary["stopped"] = halted[0]
    return summary


def _run(args):
    if args.command == "import-pdf":
        return SemanticLibrary(private=True).import_pdf(
            args.pdf,
            args.bundle,
            args.source,
            allow_provider=args.allow_provider,
            refresh=args.refresh,
        )
    if args.command == "import-ris":
        saved = Library().import_ris(
            args.file, stream=args.stream, version=args.version, lookup_doi=not args.no_doi_lookup
        )
        return {"saved": len(saved), "entries": [row["id"] for row in saved]}
    if args.command == "review":
        if args.serve:
            from .review_app import serve

            return serve(
                review.jobs_folder(args.folder),
                _review_job,
                allow_provider=args.allow_provider,
                auto_retry=args.auto_retry,
                index_repairs=args.index_repairs,
            )
        if args.prune:
            return review.prune(args.folder, _review_job, dry_run=args.dry_run)
        return review.write(args.folder, _review_job)
    if args.command == "check-zotero":
        return zotero.check_source(_source(args.source), args.pdf)
    if args.command in ("parse", "repair", "validate"):
        if args.command == "parse":
            doc = parse_pdf(args.pdf, args.bundle, allow_provider=args.allow_provider)
        elif args.command == "repair":
            doc = article.repair_pdf(
                args.pdf,
                args.bundle,
                args.output,
                allow_provider=args.allow_provider,
                sections_only=args.sections_only,
            )
        else:
            doc = validate_bundle(args.bundle, source=args.pdf)
        return {key: doc[key] for key in ("format", "source_sha256", "page_count")}

    if args.command == "import" and args.batch:
        return _import_batch(args)
    client = SemanticLibrary(worker=args.command == "worker")
    if args.command == "import":
        job = _managed_job(args.job or zotero.pending_job())
        with _refresh_review(job.parent):
            result = _upload_job(client, args, job)
            if "id" in result:
                result.update(client.cleanup(job, result["id"], wait=args.wait))
            return result
    if args.command == "upload":
        if args.cleanup_after_embedding:
            job = _managed_job(args.bundle.parent)
            if (
                args.bundle.name != "bundle"
                or args.source.absolute() != job / "source.json"
                or args.pdf is None
                or args.pdf.absolute() != job / "input.pdf"
            ):
                raise ValueError("Use the same job's bundle, source.json and input.pdf for cleanup")
        with _refresh_review(job.parent) if args.cleanup_after_embedding else nullcontext():
            result = client.upload(
                args.bundle, args.source, pdf=args.pdf, check_zotero=args.check_zotero
            )
            if args.cleanup_after_embedding:
                if result.get("reused"):
                    source = _source(args.source)
                    digest = hashlib.sha256(_read(args.pdf, _MAX_BYTES)).hexdigest()
                    completion = _follow(
                        client,
                        job,
                        source,
                        digest,
                        client.plan(source),
                        time.monotonic() + 900,
                        Event(),
                    )
                    return {**result, **completion}
                print(
                    f"Uploaded parse {result['id']}. Waiting for embedding completion.",
                    file=sys.stderr,
                )
                result.update(client.cleanup(job, result["id"], wait=900))
            return result
    if args.command == "cleanup":
        with _refresh_review(_managed_job(args.job).parent):
            return client.cleanup(args.job, args.parse_id)
    if args.command == "delete":
        return client.delete(args.parse_id)
    options = {
        "device": args.device,
        "dimensions": args.dimensions,
        "revision": args.revision,
    }
    if args.command == "semantic-search":
        return client.search(
            args.query,
            encoder=args.model,
            reranker=args.reranker,
            filters=args.filters,
            style=args.style,
            limit=args.limit,
            **options,
        )
    with closing(load_encoder(args.model, **options)) as encoder:
        while True:
            result = client.work_once(encoder)
            if args.once:
                return result
            if result is None:
                time.sleep(10)
            else:
                # Keep publication identifiers out of the persistent service journal.
                summary = {k: result[k] for k in ("parse_id", "profile_id", "units") if k in result}
                print(json.dumps(summary), flush=True)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="fridica-scholar", description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    sub = {
        name: commands.add_parser(name, help=help_text, description=help_text)
        for name, help_text in COMMANDS.items()
    }
    sub["review"].add_argument(
        "folder", type=Path, nargs="?", help="Zotero profile's fridica-scholar-jobs directory"
    )
    sub["review"].add_argument(
        "--serve", action="store_true", help="Start a private interactive review on this computer"
    )
    sub["review"].add_argument(
        "--auto-retry",
        action="store_true",
        help="Run automatic recovery for pending PDFs with --serve --allow-provider",
    )
    indexing = sub["review"].add_mutually_exclusive_group()
    indexing.add_argument(
        "--index-repairs",
        type=Path,
        metavar="BATCH",
        action="append",
        help="Limit automatic indexing to this Zotero batch. Repeat to select several batches",
    )
    indexing.add_argument(
        "--no-index-repairs", dest="index_repairs", action="store_const", const=False,
        help="Keep repairs local even when --serve has Scholar credentials",
    )
    sub["review"].add_argument(
        "--prune",
        action="store_true",
        help="Remove review copies that a newer parse of the same PDF has replaced",
    )
    sub["review"].add_argument(
        "--dry-run", action="store_true", help="With --prune, report what would be removed"
    )
    ingest = sub["import"]
    ris = sub["import-ris"]
    ris.add_argument("file", type=Path)
    ris.add_argument("--stream", required=True, help="Stable name for this series of exports")
    ris.add_argument("--version", type=int, default=1, help="Increase when the export changes")
    ris.add_argument(
        "--no-doi-lookup",
        action="store_true",
        help="Skip external citation lookups for missing DOIs",
    )
    matched = sub["import-pdf"]
    matched.add_argument("pdf", type=Path)
    matched.add_argument("bundle", type=Path, help="Local directory for the extraction")
    matched.add_argument("--source", type=Path, required=True, help="Matched source JSON")
    matched.add_argument("--refresh", action="store_true", help="Request a replacement parse")
    target = ingest.add_mutually_exclusive_group()
    target.add_argument("job", type=Path, nargs="?", help="Defaults to the only pending Zotero job")
    target.add_argument(
        "--batch",
        type=Path,
        help=f"Import a Zotero batch with up to {_PARSER_SLOTS} concurrent PDF extractions",
    )
    ingest.add_argument(
        "--parsers", type=int, choices=range(1, _PARSER_SLOTS + 1),
        help=f"Limit concurrent parser jobs for this batch (default {_PARSER_SLOTS})",
    )
    ingest.add_argument(
        "--dry-run", action="store_true", help="Check a batch locally without parsing or uploading"
    )
    ingest.add_argument(
        "--wait",
        type=int,
        default=900,
        help="Seconds to await embedding before leaving the bundle for retry",
    )
    for command in (sub["parse"], sub["repair"]):
        command.add_argument("pdf", type=Path)
        command.add_argument("bundle", type=Path)
    sub["repair"].add_argument("output", type=Path, help="New output directory")
    sub["repair"].add_argument(
        "--sections-only",
        action="store_true",
        help="Retry directly from section screenshots, then audit the whole article",
    )
    for command in (sub["parse"], sub["repair"], ingest, matched, sub["review"]):
        command.add_argument(
            "--allow-provider",
            action="store_true",
            help="Permit the selected provider to receive article content",
        )
        command.add_argument(
            "--provider",
            choices=sorted(article._PROVIDERS),
            help="Agent CLI that parses PDFs. Defaults to SCHOLAR_PDF_PROVIDER, then codex",
        )
    check = sub["check-zotero"]
    check.add_argument("--source", type=Path, required=True, help="Exported source.json")
    check.add_argument("--pdf", type=Path, required=True, help="Exported input.pdf")
    validate = sub["validate"]
    upload = sub["upload"]
    upload.add_argument("--source", type=Path, required=True, help="Source binding JSON file")
    upload.add_argument(
        "--cleanup-after-embedding",
        action="store_true",
        help="Wait up to 15 minutes and remove the verified parse and exported Zotero PDF copy",
    )
    checks = upload.add_mutually_exclusive_group()
    checks.add_argument(
        "--check-zotero",
        action="store_true",
        default=None,
        help="Require a local Zotero check, including for exports without a client version",
    )
    checks.add_argument(
        "--offline-source",
        dest="check_zotero",
        action="store_false",
        help="Upload a reviewed snapshot without contacting Zotero Desktop",
    )
    for command in (validate, upload):
        command.add_argument("bundle", type=Path)
        command.add_argument(
            "--pdf", type=Path, help="Match the original local PDF before proceeding"
        )
    cleanup = sub["cleanup"]
    cleanup.add_argument("job", type=Path)
    cleanup.add_argument("--parse-id", required=True, help="Parse UUID returned by upload")
    delete = sub["delete"]
    delete.add_argument("parse_id")
    worker = sub["worker"]
    worker.add_argument("--once", action="store_true", help="Claim at most one job and exit")
    search = sub["semantic-search"]
    search.add_argument("query")
    search.add_argument("--reranker", help="Local reranker checkpoint directory")
    search.add_argument(
        "--filters", type=json.loads, default={}, help="JSON object of paper filters"
    )
    search.add_argument("--style", action="store_true", help="Include page layout matches")
    search.add_argument("--limit", type=int, default=10)
    for command in (worker, search):
        command.add_argument(
            "--model",
            required=command is worker,
            help="Local encoder directory or 'baseline' for smoke tests",
        )
        command.add_argument("--device", default="cpu", help="Torch device, e.g. cuda")
        command.add_argument("--dimensions", type=int)
        command.add_argument("--revision", help="Identifier of the reviewed encoder weights")
    args = parser.parse_args(argv)
    if args.command == "review" and args.auto_retry and not (args.serve and args.allow_provider):
        parser.error("review --auto-retry requires --serve --allow-provider")
    if args.command == "review" and args.index_repairs is not None and not args.serve:
        parser.error("Review indexing options require --serve")
    if args.command == "review" and args.allow_provider and not args.serve:
        parser.error("review --allow-provider requires --serve")
    if args.command == "review" and args.prune and args.serve:
        parser.error("review --prune cannot be combined with --serve")
    if args.command == "review" and args.dry_run and not args.prune:
        parser.error("review --dry-run requires --prune")
    if args.command == "import":
        if args.parsers is not None and not args.batch:
            parser.error("import --parsers requires --batch")
        args.parsers = args.parsers or _PARSER_SLOTS
    if args.command == "import" and args.wait < 0:
        parser.error("--wait must be nonnegative")
    if args.command == "import" and args.dry_run and not args.batch:
        parser.error("--dry-run requires --batch")
    try:
        if getattr(args, "provider", None):
            article.select_provider(args.provider)
        result = _run(args)
        print(json.dumps(result, allow_nan=False))
        if args.command == "import" and args.batch and (result["failed"] or "stopped" in result):
            return 1
        return 0
    except KeyboardInterrupt:
        return 130
    except (OSError, RuntimeError, ValueError) as exc:
        parser.exit(1, f"{parser.prog}: {exc}\n")


if __name__ == "__main__":
    raise SystemExit(main())
