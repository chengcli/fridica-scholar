"""Forward fresh, audited repairs for one explicitly selected Zotero batch."""

import hashlib
import json
import os
import sys
from http.client import HTTPException
from uuid import UUID

from . import article, layers, semantic
from .library import LibraryError


def _latest(folder, job, source):
    """Reject an indexed parent, competing recovery or ambiguous revision."""
    stamp = (job / "bundle/receipt.json").stat().st_mtime_ns
    for other in folder.glob("scholar-*"):
        if other == job or not other.is_dir() or other.is_symlink():
            continue
        try:
            binding = semantic._source(other / "source.json")
        except (OSError, ValueError, TypeError, KeyError):
            continue
        if (binding["library"], binding["key"]) != (source["library"], source["key"]):
            continue
        if os.path.lexists(other / "indexed.json"):
            return False
        receipt = other / "bundle/receipt.json"
        if receipt.exists() and receipt.stat().st_mtime_ns >= stamp:
            return False
    return True


class RepairIndex:
    """The review worker owns this queue. The browser cannot select a batch or upload a job."""

    def __init__(self, folder, batch):
        self.folder = folder
        self.batch = batch.absolute()
        if self.batch.parent != folder:
            raise ValueError("Choose a batch in this review folder")
        self.entries = {}
        for job, entry in semantic._batch_jobs(self.batch).items():
            source = entry["source"]
            if source["library"].startswith("local/") or not {"paper_id", "doi"} <= source.keys():
                raise ValueError("Indexing repairs requires a batch with Scholar paper IDs and DOIs")
            self.entries[(source["library"], source["key"])] = (job, entry)
        self.client = semantic.SemanticLibrary()
        self.pending = {}

    def matches(self, case):
        source = case.source
        target = self.entries.get((source["library"], source["key"]))
        return bool(
            target and source == target[1]["source"] and case.pdf_hash == target[1]["sha256"]
        )

    def submit(self, case, job, current):
        # Only the output returned directly by this session's retry is eligible.
        # A retry of a retry can have a different job name from the original export.
        if not self.matches(case):
            return
        source = case.source
        original, entry = self.entries[(source["library"], source["key"])]
        job = semantic._managed_job(job)
        if (
            job.parent != self.folder
            or job in (case.job, original)
            or job in self.pending
            or semantic._review_job(job) != (source, None)
            or semantic._review_job(original) != (source, None)
            or semantic._batch_jobs(self.batch).get(original) != entry
        ):
            return
        bundle = job / "bundle"
        receipt = json.loads(article._read(bundle / "receipt.json", 65536))
        if receipt["status"] != "complete":
            return
        pdf = job / "input.pdf"
        doc = article.validate_bundle(bundle, source=pdf)
        if doc["source_sha256"] != case.pdf_hash or layers._PENDING in doc["producer"]["tools"]:
            return
        if original != case.job:
            raw = article._read(original / "input.pdf", article._MAX_BYTES)
            if hashlib.sha256(raw).hexdigest() != case.pdf_hash:
                return
        if not _latest(self.folder, job, source) or not current():
            return
        result = self.client.upload(
            bundle, source, pdf=pdf, expected_sha256=case.pdf_hash, require_doi=True
        )
        self.pending[job] = (str(UUID(str(result["id"]))), source)

    def poll(self):
        """Check once per worker cycle, leaving the worker free to process other retries."""
        changed = False
        for job, (parse_id, source) in list(self.pending.items()):
            try:
                if semantic._source(job / "source.json") != source:
                    raise ValueError("Repair source changed")
                result = self.client.cleanup(job, parse_id, wait=0)
                if result["local_parse_removed"]:
                    changed = True
                elif result.get("status") != "skipped":
                    continue
            except (ConnectionError, TimeoutError, HTTPException):
                # The upload already succeeded. Retry the status check without resubmitting.
                continue
            except semantic._BATCH_ERRORS as exc:
                if isinstance(exc, LibraryError) and (exc.status == 429 or exc.status >= 500):
                    continue
                print("Could not verify repair indexing. Check the saved job.", file=sys.stderr)
            del self.pending[job]
        return changed
