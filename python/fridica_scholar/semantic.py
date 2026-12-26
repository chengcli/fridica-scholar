"""Local article ingestion, embedding and search over Scholar's private content API."""

import argparse
import base64
import hashlib
import json
import math
import os
import sys
import tempfile
import time
from contextlib import closing, nullcontext
from pathlib import Path
from uuid import UUID

from . import zotero
from .article import (
    _MAX_BYTES,
    _read,
    _remaining_parse_files,
    _verified_parse_files,
    parse_pdf,
    validate_bundle,
)
from .embedding import (
    _with_context,
    crop_block,
    embed_article,
    load_encoder,
    load_reranker,
    page_image,
)
from .library import Library, LibraryError

COMMANDS = {
    "import": "Parse, upload and track one Zotero job",
    "check-zotero": "Check a local Zotero export without uploading",
    "parse": "Use Codex CLI on a local PDF",
    "validate": "Check a local article bundle",
    "upload": "Send a validated article to Scholar",
    "cleanup": "Remove an indexed Zotero job's local parse and exported PDF copy",
    "delete": "Delete an article by parse UUID",
    "worker": "Poll for embedding work with SCHOLAR_WORKER_TOKEN",
    "semantic-search": "Search indexed articles with SCHOLAR_CONTENT_TOKEN",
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
        value = json.loads(_read(Path(value), 16 * 1024))
    fields = {"manager", "library", "key", "attachment_key", "version"}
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
        or not fields <= value.keys() <= fields | {"paper_id"}
        or type(value["version"]) is not int
        or value["version"] < 0
        or not all(
            isinstance(v, str) and v.strip()
            for k, v in value.items()
            if k not in ("version", "client_version")
        )
    ):
        raise ValueError("Invalid source binding")
    return value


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


def _cleanup_indexed(job, source, status):
    """Remove only the verified job outputs and the private PDF copy."""
    _managed_job(job)
    if source != _source(job / "source.json"):
        raise ValueError("Zotero job changed during indexing")
    bundle, pdf, receipt = job / "bundle", job / "input.pdf", job / "indexed.json"
    parse_id, digest = status["parse_id"], status.get("source_sha256")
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
    if revision is not None:
        current = pdf.lstat()
        if (
            not os.path.samestat(revision, current)
            or current.st_nlink != 1
            or current.st_mtime_ns != revision.st_mtime_ns
        ):
            raise ValueError("Exported PDF changed during cleanup")
        pdf.unlink()


def _model(value, loader, **options):
    # Callers retain ownership of injected models. Close CLI models before loading the next.
    if isinstance(value, (str, Path)):
        return closing(loader(value, **options))
    return nullcontext(value)


class SemanticLibrary(Library):
    """Use a dedicated content or worker token. Never inherit SCHOLAR_TOKEN."""

    def __init__(self, url=None, token=None, *, worker=False, timeout=30):
        name = "SCHOLAR_WORKER_TOKEN" if worker else "SCHOLAR_CONTENT_TOKEN"
        if token is None:
            token = os.getenv(name)
        if not token or not all("!" <= ch <= "~" for ch in token):
            raise ValueError(f"Set {name} or supply an explicit token")
        super().__init__(url, token, timeout=timeout)

    def upload(self, bundle, source, *, pdf=None, check_zotero=None) -> dict:
        """Check desktop revisions when present. Only send the portable source binding."""
        binding = _source(source)
        if check_zotero is None:
            check_zotero = "client_version" in binding and not binding["library"].startswith(
                "local/"
            )
        with tempfile.TemporaryDirectory(prefix="scholar-upload-") as tmp:
            root = Path(tmp)
            doc = validate_bundle(bundle, source=pdf, destination=root)
            if check_zotero:
                zotero.check_source(binding, pdf, expected_sha256=doc["source_sha256"])
            portable = {k: v for k, v in binding.items() if k != "client_version"}
            upload = self._request(
                "POST",
                "content/uploads",
                {
                    "source": portable,
                    "source_sha256": doc["source_sha256"],
                    "receipt": json.loads((root / "receipt.json").read_bytes()),
                },
            )
            if upload["ready"]:
                return upload
            prefix = f"content/uploads/{UUID(upload['id'])}"
            chunk = 512 * 1024
            for page in range(doc["page_count"] + 1):
                path = root / "out" / (f"pages/{page:04d}.png" if page else "document.json")
                with path.open("rb") as stream:
                    for part, raw in enumerate(iter(lambda: stream.read(chunk), b"")):
                        self._request(
                            "PUT",
                            f"{prefix}/{page}/{part}",
                            {
                                "data": base64.b64encode(raw).decode("ascii"),
                            },
                        )
            return self._request("POST", prefix + "/finish", {})

    def cleanup(self, job, parse_id: str, *, wait=0) -> dict:
        """Delete the local parse and exported copy only after confirmed indexing."""
        job = _managed_job(job)
        source = _source(job / "source.json")
        if source["manager"] != "zotero":
            raise ValueError("Expected a Zotero job")
        parse_id = str(UUID(parse_id))
        deadline = time.monotonic() + wait
        while True:
            status = self._request("GET", f"content/articles/{parse_id}/status")
            if (
                not isinstance(status, dict)
                or status.get("parse_id") != parse_id
                or any(
                    status.get(key) != source[key]
                    for key in ("manager", "library", "key", "attachment_key")
                )
                or type(status.get("embedding_ready")) is not bool
            ):
                raise ValueError("Unexpected Scholar embedding status. Local bundle retained.")
            if status["embedding_ready"]:
                _cleanup_indexed(job, source, status)
                return {"parse_id": parse_id, "local_parse_removed": True}
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return {
                    "parse_id": parse_id,
                    "local_parse_removed": False,
                    "embedding_ready": False,
                }
            time.sleep(min(5, remaining))

    def delete(self, parse_id: str) -> dict:
        return self._request("DELETE", f"content/articles/{UUID(parse_id)}")

    def _artifact(self, prefix, page):
        data = self._request("GET", f"{prefix}/{int(page)}")
        return base64.b64decode(data["data"], validate=True)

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
                    png = self._artifact(f"content/articles/{key[0]}", key[1])
                    previous = key
                image = (
                    crop_block(png, region, region)
                    if region.get("bbox_pt")
                    else page_image(png, region)
                )
                text = region["excerpt"]
                if tail := region.get("excerpt_tail"):
                    text += f" […] {tail}"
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

    def search(
        self,
        query,
        *,
        encoder=None,
        reranker=None,
        filters=None,
        limit=10,
        style=False,
        device="cpu",
        dimensions=None,
        revision=None,
    ) -> dict:
        """Accept loaded models or paths to reviewed local checkpoints."""
        if not 1 <= limit <= 50:
            raise ValueError("Search limit must be between 1 and 50")
        if filters is not None and not isinstance(filters, dict):
            raise ValueError("Filters must be a JSON object")
        size = max(limit, 20) if reranker is not None else limit
        body = {"query": query, "filters": filters or {}, "style": style, "limit": size}
        if reranker is not None:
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
        response = self._request("POST", "search/semantic", body)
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
        response["results"] = [{**hit, "evidence": hit["evidence"][:2]} for hit in hits[:limit]]
        return response


def _import_job(client, args):
    job = _managed_job(args.job or zotero.pending_job())
    if (job / "indexed.json").exists():
        raise ValueError("Already indexed. Export a new job if the attachment has changed.")
    pdf, bundle = job / "input.pdf", job / "bundle"
    source = _source(job / "source.json")
    if source["manager"] != "zotero":
        raise ValueError("Expected a Zotero export")
    if not bundle.exists():
        if not source["library"].startswith("local/"):
            zotero.check_source(source, pdf)
        parse_pdf(pdf, bundle, allow_provider=args.allow_provider)
        if source != _source(job / "source.json"):
            raise ValueError("Zotero job changed during parsing")
    result = client.upload(bundle, source, pdf=pdf)
    print(
        f"Uploaded parse {result['id']}. Waiting for the embedding worker.",
        file=sys.stderr,
    )
    result.update(client.cleanup(job, result["id"], wait=args.wait))
    return result


def _run(args):
    if args.command == "check-zotero":
        return zotero.check_source(_source(args.source), args.pdf)
    if args.command in ("parse", "validate"):
        if args.command == "parse":
            doc = parse_pdf(args.pdf, args.bundle, allow_provider=args.allow_provider)
        else:
            doc = validate_bundle(args.bundle, source=args.pdf)
        return {key: doc[key] for key in ("format", "source_sha256", "page_count")}

    client = SemanticLibrary(worker=args.command == "worker")
    if args.command == "import":
        return _import_job(client, args)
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
        result = client.upload(
            args.bundle, args.source, pdf=args.pdf, check_zotero=args.check_zotero
        )
        if args.cleanup_after_embedding:
            print(
                f"Uploaded parse {result['id']}. Waiting for embedding completion.",
                file=sys.stderr,
            )
            result.update(client.cleanup(job, result["id"], wait=900))
        return result
    if args.command == "cleanup":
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
                print(json.dumps(result), flush=True)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="fridica-scholar", description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    sub = {
        name: commands.add_parser(name, help=help_text, description=help_text)
        for name, help_text in COMMANDS.items()
    }
    ingest = sub["import"]
    ingest.add_argument("job", type=Path, nargs="?", help="Defaults to the only pending Zotero job")
    ingest.add_argument(
        "--wait",
        type=int,
        default=900,
        help="Seconds to await embedding before leaving the bundle for retry",
    )
    parse = sub["parse"]
    parse.add_argument("pdf", type=Path)
    parse.add_argument("bundle", type=Path, help="New output directory")
    for command in (parse, ingest):
        command.add_argument(
            "--allow-provider",
            action="store_true",
            help="Permit the Codex provider to receive article content",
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
    if args.command == "import" and args.wait < 0:
        parser.error("--wait must be nonnegative")
    try:
        print(json.dumps(_run(args), allow_nan=False))
        return 0
    except KeyboardInterrupt:
        return 130
    except (OSError, RuntimeError, ValueError) as exc:
        parser.exit(1, f"{parser.prog}: {exc}\n")


if __name__ == "__main__":
    raise SystemExit(main())
