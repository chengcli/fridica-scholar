"""Forward complete repairs for the Zotero batches a person explicitly selected."""

import hashlib
import json
import os
import sys
import time
from http.client import HTTPException
from pathlib import Path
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


# How long to wait before looking again for a saved repair that could not be sent.
_RETRY = 900


def _transient(exc):
    return isinstance(exc, (ConnectionError, TimeoutError, HTTPException)) or (
        isinstance(exc, LibraryError) and (exc.status == 429 or exc.status >= 500)
    )


class RepairIndex:
    """The review worker owns this queue. The browser cannot select a batch or upload a job."""

    def __init__(self, folder, batches):
        self.folder = folder
        if isinstance(batches, (str, os.PathLike)):
            batches = [batches]
        self.batches = [Path(batch).absolute() for batch in batches]
        if not self.batches or len(set(self.batches)) != len(self.batches):
            raise ValueError("Name each batch once")
        self.entries = {}
        for batch in self.batches:
            if batch.parent != folder:
                raise ValueError("Choose a batch in this review folder")
            for job, entry in semantic._batch_jobs(batch).items():
                source = entry["source"]
                if source["library"].startswith("local/") or not {"paper_id", "doi"} <= source.keys():
                    raise ValueError(
                        "Indexing repairs requires a batch with Scholar paper IDs and DOIs"
                    )
                paper = source["library"], source["key"]
                if paper in self.entries:
                    raise ValueError("A paper appears in more than one selected batch")
                self.entries[paper] = (job, entry, batch)
        self.client = semantic.SemanticLibrary()
        self.pending = {}
        # Repairs saved before this session started are sent one per worker cycle.
        self.backlog, self.refused, self.due = [], set(), 0.0

    def matches(self, case):
        source = case.source
        target = self.entries.get((source["library"], source["key"]))
        return bool(
            target and source == target[1]["source"] and case.pdf_hash == target[1]["sha256"]
        )

    def submit(self, case, job, current):
        # A retry of a retry can have a different job name from the original export.
        if self.matches(case):
            self._forward(job, case.source, case.pdf_hash, case.job, current)

    def _forward(self, job, source, digest, reviewed, current):
        """Upload one complete repair after every check an import makes, and a few more."""
        original, entry, batch = self.entries[(source["library"], source["key"])]
        job = semantic._managed_job(job)
        if (
            job.parent != self.folder
            or job in (reviewed, original)
            or job in self.pending
            or semantic._review_job(job) != (source, None)
            or semantic._review_job(original) != (source, None)
            or semantic._batch_jobs(batch).get(original) != entry
        ):
            return False
        bundle = job / "bundle"
        receipt = json.loads(article._read(bundle / "receipt.json", 65536))
        if receipt["status"] != "complete":
            return False
        pdf = job / "input.pdf"
        doc = article.validate_bundle(bundle, source=pdf)
        if doc["source_sha256"] != digest or layers._PENDING in doc["producer"]["tools"]:
            return False
        if original != reviewed:
            raw = article._read(original / "input.pdf", article._MAX_BYTES)
            if hashlib.sha256(raw).hexdigest() != digest:
                return False
        if not _latest(self.folder, job, source) or not current():
            return False
        result = self.client.upload(
            bundle, source, pdf=pdf, expected_sha256=digest, require_doi=True, refresh=True
        )
        self.pending[job] = (str(UUID(str(result["id"]))), source)
        return True

    def again(self):
        """Look for saved repairs once more, after an upload in this session failed."""
        if self.due is None:
            self.due = time.monotonic() + _RETRY

    def _saved(self):
        """Complete repairs of the selected batches that no session has sent yet."""
        found = []
        for job in sorted(self.folder.glob("scholar-*")):
            if job in self.pending or job in self.refused or job.is_symlink():
                continue
            try:
                if os.path.lexists(job / "indexed.json"):
                    continue
                source = semantic._source(job / "source.json")
                target = self.entries.get((source["library"], source["key"]))
                if not target or job == target[0] or source != target[1]["source"]:
                    continue
                receipt = json.loads(article._read(job / "bundle/receipt.json", 65536))
                if receipt["status"] == "complete":
                    found.append(job)
            except (OSError, ValueError, TypeError, KeyError):
                continue
        return found

    def _catch_up(self):
        """Send at most one saved repair, so the worker stays free for the reviewer."""
        if not self.backlog:
            if self.due is None or time.monotonic() < self.due:
                return
            self.due = None
            self.backlog = self._saved()
            if self.backlog:
                print(
                    f"Found {len(self.backlog)} saved repairs to upload for indexing.",
                    file=sys.stderr,
                    flush=True,
                )
            return
        job = self.backlog.pop()
        try:
            source = semantic._source(job / "source.json")
            digest = self.entries[(source["library"], source["key"])][1]["sha256"]
            self._forward(job, source, digest, None, lambda: True)
        except semantic._BATCH_ERRORS as exc:
            if _transient(exc):
                # Scholar or the network is down. Look again later without resubmitting now.
                self.backlog.clear()
                self.due = time.monotonic() + _RETRY
                return
            self.refused.add(job)
            print("Could not upload a saved repair. The local job is kept.", file=sys.stderr)

    def poll(self):
        """Check once per worker cycle, leaving the worker free to process other retries."""
        changed = False
        self._catch_up()
        for job, (parse_id, source) in list(self.pending.items()):
            try:
                if semantic._source(job / "source.json") != source:
                    raise ValueError("Repair source changed")
                result = self.client.cleanup(job, parse_id, wait=0)
                if result["local_parse_removed"]:
                    changed = True
                elif result.get("status") != "skipped":
                    continue
            except semantic._BATCH_ERRORS as exc:
                if _transient(exc):
                    # The upload already succeeded. Retry the status check without resubmitting.
                    continue
                print("Could not verify repair indexing. Check the saved job.", file=sys.stderr)
            del self.pending[job]
        return changed
