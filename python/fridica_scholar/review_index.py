"""Deliver complete review copies to a connected Scholar library."""

import hashlib
import json
import os
import sys
import time
from http.client import HTTPException
from pathlib import Path
from uuid import UUID

from . import article, layers, review_retry, semantic, zotero
from .library import Library, LibraryError


def _latest(folder, job, source):
    """Reject an indexed parent, competing recovery or ambiguous revision."""
    stamp = (job / "bundle/receipt.json").stat().st_mtime_ns
    for other in folder.glob("scholar-*"):
        if other == job or not other.is_dir() or other.is_symlink():
            continue
        try:
            binding = semantic._source(other / "source.json")
        except (OSError, ValueError, TypeError, KeyError, RecursionError):
            continue
        if (binding["library"], binding["key"]) != (source["library"], source["key"]):
            continue
        if os.path.lexists(other / "indexed.json"):
            return False
        receipt = other / "bundle/receipt.json"
        if receipt.exists() and receipt.stat().st_mtime_ns >= stamp:
            return False
    return True


# How long to wait before looking again for a saved repair that could not be sent.
_RETRY = 900
_TICKET = "review-index.json"


def _metadata(job):
    return json.loads(
        article._read(job / "review-metadata.json", 16384), object_pairs_hook=article._object
    )


def _repair(job, source, info):
    """Older review copies predate copy_of. Require a matching partial export for those."""
    if info["source"] != source:
        return False
    if "copy_of" in info:
        return review_retry.replaceable(job)
    candidates = []
    for manifest in job.parent.glob("batch-*.json"):
        entries = semantic._batch_jobs(manifest)
        if job in entries:
            return False
        candidates.extend(
            original
            for original, entry in entries.items()
            if entry["source"] == source and entry["sha256"] == info["source_sha256"]
        )
    for original in candidates:
        receipt = original / "bundle/receipt.json"
        if (
            receipt.is_file()
            and semantic._review_job(original) == (source, None)
            and json.loads(article._read(receipt, 65536))["status"] == "partial"
            and hashlib.sha256(
                article._read(original / "input.pdf", article._MAX_BYTES)
            ).hexdigest()
            == info["source_sha256"]
        ):
            return True
    return False


def _transient(exc):
    return (
        isinstance(exc, (OSError, HTTPException, semantic.ProcessingBusy))
        or isinstance(exc.__cause__, (OSError, HTTPException))
        or isinstance(exc, LibraryError)
        and (exc.status in (408, 429) or exc.status >= 500)
    )


class RepairIndex:
    """The review worker owns this queue. The browser cannot select a batch or upload a job."""

    @classmethod
    def configured(cls, folder, batches):
        if batches is False:
            return None
        trusted = os.getenv("SCHOLAR_CONTENT_TOKEN") and (
            os.getenv("SCHOLAR_TOKEN") or os.getenv("SCHOLAR_URL")
        )
        if batches is None and not (os.getenv("SCHOLAR_LIBRARY_TOKEN") or trusted):
            return None
        return cls(folder, batches)

    def __init__(self, folder, batches=None):
        self.folder = folder
        self.automatic = batches is None
        self.client = semantic.SemanticLibrary()
        self.metadata = (
            Library() if not self.client.private and os.getenv("SCHOLAR_TOKEN") else None
        )
        self.sources = {}
        if isinstance(batches, (str, os.PathLike)):
            batches = [batches]
        self.batches = [Path(batch).absolute() for batch in batches or ()]
        if not self.automatic and (not self.batches or len(set(self.batches)) != len(self.batches)):
            raise ValueError("Name each batch once")
        self.entries = {}
        for batch in self.batches:
            if batch.parent != folder:
                raise ValueError("Choose a batch in this review folder")
            for job, entry in semantic._batch_jobs(batch).items():
                source = entry["source"]
                if not self._eligible(source):
                    raise ValueError(
                        "Indexing repairs requires a batch with Scholar paper IDs and DOIs"
                    )
                paper = source["library"], source["key"]
                if paper in self.entries:
                    raise ValueError("A paper appears in more than one selected batch")
                self.entries[paper] = (job, entry, batch)
        self.pending = {}
        # Repairs saved before this session started are sent one per worker cycle.
        self.backlog, self.refused, self.due = [], set(), 0.0

    def _eligible(self, source):
        return (
            source["manager"] == "zotero"
            and not source["library"].startswith("local/")
            and (
                self.client.private
                or self.metadata is not None
                or {"paper_id", "doi"} <= source.keys()
            )
        )

    def matches(self, case):
        # A scan warning can have just a Zotero parent and no exported PDF.
        if not case.manifest:
            return False
        source = case.source
        if self.automatic:
            return self._eligible(source)
        target = self.entries.get((source["library"], source["key"]))
        return bool(
            target and source == target[1]["source"] and case.pdf_hash == target[1]["sha256"]
        )

    def submit(self, case, job, current):
        # A retry of a retry can have a different job name from the original export.
        if self.matches(case):
            self._forward(job, case.source, case.pdf_hash, case.job, current)

    def _trusted_paper(self, source):
        # The trusted endpoint has no plan API. Resolve the external key once
        # per scan. The upload transaction checks this exact binding again.
        library = source["library"]
        if library not in self.sources:
            keys = {}
            offset = 0
            while True:
                rows = self.metadata.papers(
                    manager="zotero", library=library, limit=500, offset=offset
                )
                for row in rows:
                    for item in row["external_items"]:
                        if item["manager"] == "zotero" and item["library"] == library:
                            key = item["key"]
                            if key in keys:
                                raise ValueError("Ambiguous Zotero source")
                            keys[key] = (row["id"], row["doi"])
                if len(rows) < 500:
                    break
                offset += len(rows)
            self.sources[library] = keys
        return self.sources[library][source["key"]]

    def _resolve(self, source, info):
        if self.client.private:
            plan = self.client.plan(source)
            if plan["status"] == "wait":
                raise semantic.ProcessingBusy("Waiting for an existing parse")
            paper, doi = plan["paper_id"], plan["doi"]
        elif self.metadata:
            paper, doi = self._trusted_paper(source)
        else:
            paper, doi = source["paper_id"], source["doi"]
        if (
            not doi
            or source.get("paper_id", paper) != paper
            or source.get("doi", doi) != doi
            or (info.get("doi") and info["doi"] != doi)
        ):
            raise ValueError("Scholar and the repaired paper disagree")
        linked = dict(source, paper_id=paper, doi=doi)
        if "doi" not in source:
            linked["doi_origin"] = "library"
        return semantic._source(linked)

    def _forward(self, job, source, digest, reviewed, current):
        """Upload one complete repair after every check an import makes, and a few more."""
        job = semantic._managed_job(job)
        if (
            job.parent != self.folder
            or job == reviewed
            or job in self.pending
            or not self._eligible(source)
            or semantic._review_job(job) != (source, None)
        ):
            return False
        info = _metadata(job)
        if info["source_sha256"] != digest or not _repair(job, source, info):
            return False
        if not self.automatic:
            original, entry, batch = self.entries[(source["library"], source["key"])]
            if (
                job == original
                or semantic._review_job(original) != (source, None)
                or semantic._batch_jobs(batch).get(original) != entry
                or digest != entry["sha256"]
                or source != entry["source"]
            ):
                return False
            if original != reviewed:
                raw = article._read(original / "input.pdf", article._MAX_BYTES)
                if hashlib.sha256(raw).hexdigest() != digest:
                    return False
        bundle = job / "bundle"
        receipt = json.loads(article._read(bundle / "receipt.json", 65536))
        if receipt["status"] != "complete":
            return False
        pdf = job / "input.pdf"
        doc = article.validate_bundle(bundle, source=pdf)
        if doc["source_sha256"] != digest or layers._PENDING in doc["producer"]["tools"]:
            return False
        if not _latest(self.folder, job, source) or not current():
            return False
        linked = self._resolve(source, info)
        proof = {
            "source": source,
            "linked": linked,
            "source_sha256": digest,
            "manifest_sha256": receipt["manifest_sha256"],
            "private": self.client.private,
            "profile_id": self.client.profile_id,
        }
        ticket = job / _TICKET
        if os.path.lexists(ticket):
            saved = json.loads(article._read(ticket, 65536), object_pairs_hook=article._object)
            if not isinstance(saved, dict):
                raise ValueError("Invalid pending repair")
            parse_id = str(UUID(str(saved.pop("parse_id"))))
            reused = saved.pop("reused")
            if saved != proof or type(reused) is not bool:
                raise ValueError("Pending repair changed")
        else:
            if not current():
                return False
            result = self.client.upload(
                bundle, linked, pdf=pdf, expected_sha256=digest, require_doi=True
            )
            parse_id = str(UUID(str(result["id"])))
            reused = result.get("reused") is True
            zotero._write_json(ticket, dict(proof, parse_id=parse_id, reused=reused))
        self.pending[job] = (parse_id, dict(proof, reused=reused))
        return True

    def again(self):
        """Look for saved repairs once more, after an upload in this session failed."""
        self.due = time.monotonic() + _RETRY

    def _saved(self):
        """Only verified review copies can enter the queue, never ordinary exports."""
        self.sources.clear()
        found = []
        for job in sorted(self.folder.glob("scholar-*")):
            if job in self.pending or job in self.refused or job.is_symlink():
                continue
            try:
                if (
                    os.path.lexists(job / "indexed.json")
                    or not (job / "review-metadata.json").is_file()
                ):
                    continue
                source = semantic._source(job / "source.json")
                target = self.entries.get((source["library"], source["key"]))
                if not self._eligible(source) or (
                    not self.automatic
                    and (not target or job == target[0] or source != target[1]["source"])
                ):
                    continue
                receipt = json.loads(article._read(job / "bundle/receipt.json", 65536))
                if receipt["status"] == "complete" and _repair(job, source, _metadata(job)):
                    found.append(job)
            except (OSError, ValueError, TypeError, KeyError, RecursionError):
                continue
        return found

    def _catch_up(self):
        """Send at most one saved repair, so the worker stays free for the reviewer."""
        if not self.backlog:
            if time.monotonic() < self.due:
                return
            self.again()
            self.backlog = self._saved()
            if self.backlog:
                print(
                    f"Found {len(self.backlog)} saved repairs to check for indexing.",
                    file=sys.stderr,
                    flush=True,
                )
            return
        job = self.backlog.pop()
        try:
            source = semantic._source(job / "source.json")
            digest = _metadata(job)["source_sha256"]
            self._forward(job, source, digest, None, lambda: True)
        except semantic._BATCH_ERRORS as exc:
            if isinstance(exc, semantic.ProcessingBusy):
                self.again()
                return
            if _transient(exc):
                # Scholar or the network is down. Look again later without resubmitting now.
                self.backlog.clear()
                self.again()
                return
            self.refused.add(job)
            print("Could not upload a saved repair. The local job is kept.", file=sys.stderr)

    def _confirm(self, job, parse_id, proof):
        source, linked = proof["source"], proof["linked"]
        if semantic._source(job / "source.json") != source:
            raise ValueError("Repair source changed")
        if proof["reused"]:
            plan = self.client.plan(linked)
            if plan.get("parse_id") != parse_id:
                raise ValueError("Shared parse changed")
            if plan["status"] != "ready":
                return False
            status = self.client._status(parse_id)
            if (
                status.get("parse_id") != parse_id
                or status.get("embedding_ready") is not True
                or status.get("profile_id") != plan["profile_id"]
                or any(status.get(k) != linked[k] for k in ("paper_id", "doi"))
            ):
                raise ValueError("Shared index could not be verified")
            # Only the uploading source gets a cleanup receipt. Another library's
            # index can satisfy this paper without authorizing local deletions.
            if any(status.get(k) != proof[k] for k in ("source_sha256", "manifest_sha256")) or any(
                status.get(k) != source[k]
                for k in ("manager", "library", "key", "attachment_key", "version")
            ):
                digest = proof["source_sha256"]
                zotero.check_source(
                    linked, job / "input.pdf", expected_sha256=digest, require_doi=True
                )
                zotero.notify_indexed(job, source, digest, parse_id=parse_id, reused=True)
                return True
        result = self.client.cleanup(job, parse_id, expected_source=linked)
        if result.get("status") == "skipped":
            raise ValueError("This paper no longer has a verified DOI")
        return result["local_parse_removed"]

    def poll(self):
        """Check once per worker cycle, leaving the worker free to process other retries."""
        changed = False
        self._catch_up()
        for job, (parse_id, proof) in list(self.pending.items()):
            try:
                if not self._confirm(job, parse_id, proof):
                    continue
                (job / _TICKET).unlink(missing_ok=True)
                changed = True
            except semantic._BATCH_ERRORS as exc:
                if _transient(exc):
                    # Retry the status check without resubmitting.
                    continue
                self.refused.add(job)
                print("Could not verify repair indexing. Check the saved job.", file=sys.stderr)
            del self.pending[job]
        return changed
