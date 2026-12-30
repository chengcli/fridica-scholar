"""Combine local run snapshots, repair receipts and the active review companion."""

import calendar
import json
import re
import threading
import time
from http.client import HTTPConnection, HTTPException
from uuid import UUID

from . import article, progress, review, review_cases, review_http, semantic
from .library import LibraryError


class Companion:
    """Attach to the owner's existing loopback review session without a second worker."""

    def __init__(self, folder):
        self.folder = review.jobs_folder(folder)

    def request(self, path, body=None):
        if body is None:
            if not re.fullmatch(r"items|pdf/[a-f0-9]{64}|page/[a-f0-9]{64}/[0-9]{1,4}", path):
                raise KeyError
        elif path not in ("decision", "refresh"):
            raise KeyError
        launcher = article._read(self.folder / "review-actions.html", 8192).decode()
        match = re.search(r"http://127\.0\.0\.1:([0-9]{1,5})(/[A-Za-z0-9_-]{43}/)", launcher)
        if not launcher.startswith(review_http._MARKER) or not match:
            raise ValueError("Invalid companion launcher")
        port, prefix = match.groups()
        conn = HTTPConnection("127.0.0.1", int(port), timeout=15)
        try:
            headers = {"Origin": "http://127.0.0.1:" + port, "Content-Type": "application/json"}
            conn.request("GET" if body is None else "POST", prefix + path, body, headers)
            response = conn.getresponse()
            if response.status != 200:
                raise LibraryError(response.status, "Review unavailable")
            media = (
                "application/pdf"
                if path.startswith("pdf/")
                else ("image/png" if path.startswith("page/") else "application/json")
            )
            if response.headers.get_content_type() != media:
                raise ValueError("Unexpected review response")
            return media, response.read()
        finally:
            conn.close()


def decisions(folder, tasks):
    """The companion keeps the latest decision per exact revision, even after cleanup."""
    titles = {t["id"]: t["title"] for t in tasks}
    saved = []
    for path in folder.glob("review-decision-*.json"):
        key = path.stem.removeprefix("review-decision-")
        if not re.fullmatch("[a-f0-9]{64}", key):
            continue
        try:
            value = review_cases.record(folder, key)
            stamp = path.stat().st_mtime
            saved.append(
                {
                    "id": key,
                    "version": value["version"],
                    "title": titles.get(key),
                    "decision": value["decision"],
                    "edits": len(value["edit"]),
                    "ignored": len(value["ignore"]),
                    "time": stamp,
                }
            )
        except (KeyError, ValueError, OSError, TypeError, RecursionError):
            continue
    return sorted(saved, key=lambda d: d["time"], reverse=True)


def snapshots(folder):
    """Take only valid manifest-bound snapshots. Never serve files from the profile."""
    batches = []
    for path in folder.glob("progress-*.json"):
        try:
            batch = str(UUID(path.stem[9:]))
            snapshot = json.loads(article._read(path, 16 * 1024 * 1024))
            if (
                path.name != f"progress-{batch}.json"
                or snapshot["batch_id"] != batch
                or snapshot["format"] != progress._FORMAT
                or snapshot["revision"] < 1
            ):
                continue
            updated = calendar.timegm(time.strptime(snapshot["updated_at"], "%Y-%m-%dT%H:%M:%SZ"))
            if snapshot["state"] not in ("running", "finished", "interrupted"):
                continue
            manifest = semantic._batch_jobs(folder / f"batch-{batch}.json")
            if len(manifest) != snapshot["total"]:
                continue
            items = []
            for n, ((job, entry), item) in enumerate(
                zip(manifest.items(), snapshot["items"], strict=True), 1
            ):
                if item["position"] != n or item["status"] not in progress._STATES:
                    raise ValueError
                receipt = semantic._indexed_receipt(job)
                status = item["status"]
                if (
                    receipt
                    and receipt["source_sha256"] == entry["sha256"]
                    and semantic._source(job / "source.json") == entry["source"]
                ):
                    status = "indexed"
                source = entry["source"]
                items.append(
                    {
                        "position": n,
                        "status": status,
                        "pages": item["pages"],
                        "flagged": item["flagged_pages"],
                        "doi": source.get("doi"),
                        "zotero": review._zotero_link(source),
                    }
                )
            batches.append(
                {
                    "id": batch,
                    "run": str(UUID(snapshot["run_id"])),
                    "revision": snapshot["revision"],
                    "updated": snapshot["updated_at"],
                    "stale": snapshot["state"] == "running" and time.time() - updated > 300,
                    "state": snapshot["state"],
                    "items": items,
                }
            )
        except (OSError, TypeError, KeyError, ValueError, RecursionError):
            continue
    return sorted(batches, key=lambda b: b["updated"], reverse=True)


def receipts(folder):
    """Match receipts to source identities. They describe prior success, never live readiness."""
    latest = {}
    for marker in folder.glob("scholar-*/indexed.json"):
        try:
            job = semantic._managed_job(marker.parent)
            source = semantic._source(job / "source.json")
            receipt = semantic._indexed_receipt(job)
            key = review._zotero_link(source)
            stamp = marker.stat().st_mtime_ns
            if receipt and stamp > latest.get(key, (0,))[0]:
                latest[key] = (stamp, receipt.get("reused") is True)
        except (ValueError, OSError, KeyError, TypeError, RecursionError):
            continue
    return latest


def current(batches, library, tasks, local, processing):
    """One latest local job per source. Active reviews take precedence over older batches."""
    work = {}
    for batch in batches:
        for item in batch["items"]:
            key = item.pop("zotero")
            record = library.get(key, {})
            item.update(record)
            if batch["state"] == "running" and item["status"] not in (
                "indexed",
                "review",
                "skipped",
            ):
                work.setdefault(
                    key,
                    {
                        **item,
                        "reason": "Batch job · "
                        + item["status"]
                        + (" · Last reported over 5 minutes ago" if batch.get("stale") else ""),
                    },
                )
    for key, (_, reused) in local.items():
        if key in library and processing is None:
            work.setdefault(
                key,
                {
                    **library[key],
                    "status": "indexed",
                    "reason": "Local receipt · "
                    + ("Reused index" if reused else "Index completed"),
                },
            )
    by_id = {r["id"]: r for r in library.values()}
    for item_id, status in (processing or {}).items():
        if item_id in by_id:
            record = by_id[item_id]
            work.setdefault(
                item_id,
                {
                    **record,
                    "status": status,
                    "reason": "Current index ready"
                    if status == "indexed"
                    else "Awaiting current index",
                },
            )
    # Multiple reference managers can point at one private edition.
    merged = {}
    for key, row in work.items():
        merged.setdefault(row.get("id") or key, row)
    for task in tasks:
        key = task["zotero"]
        record = library.get(key, {})
        row = {
            k: task.get(k)
            for k in (
                "id",
                "title",
                "doi",
                "reason",
                "group",
                "indexing",
                "waiting",
                "decision",
                "version",
            )
        }
        row["collections"] = record.get("collections", [])
        item = record.get("id") or key or task["id"]
        if merged.get(item, {}).get("group"):
            item = task["id"]
        merged[item] = row
    return list(merged.values())


_PARTS = ("identity", "sources", "employment", "education", "publications", "corpus", "lineage")


class Dashboard:
    def __init__(self, client, companion, curator=None):
        self.client, self.companion = client, companion
        # Research profile progress is catalogue-wide. Only a curator connection reads it.
        self.curator = curator
        self.profiles = None
        self.profiles_until = 0
        self.lock = threading.Lock()
        self.until = 0
        self.processing = None
        self.library = {}
        self.inventory = {}
        self.revisions = {}

    def _runs(self):
        batches = []
        for batch in snapshots(self.companion.folder):
            key = (batch["id"], batch["run"])
            if self.revisions.get(key, 0) > batch["revision"]:
                continue
            self.revisions[key] = batch["revision"]
            batches.append(batch)
        return batches

    def _library(self):
        inventory = self.client.inventory()
        records = {}
        offset = 0
        while True:
            page = self.client.papers(offset=offset, limit=500)
            for paper in page:
                record = {
                    "title": paper["title"],
                    "doi": paper.get("doi"),
                    "collections": sorted(
                        {c for src in paper["external_items"] for c in src.get("collections", [])}
                    ),
                    "id": paper["id"],
                }
                records[paper["id"]] = record
                for src in paper["external_items"]:
                    if src["manager"] == "zotero":
                        records[review._zotero_link(src)] = record
            offset += len(page)
            if len(page) < 500:
                break
        self.inventory = {
            k: inventory.get(k) for k in ("papers", "with_doi", "indexed", "embedding")
        }
        self.processing = inventory.get("processing")
        self.library = records
        self.until = time.monotonic() + 60

    def _profiles(self):
        if not self.curator:
            return None
        if time.monotonic() >= self.profiles_until:
            self.profiles_until = time.monotonic() + 15
            try:
                rows = self.curator.profile_queue()
            except (OSError, HTTPException, LibraryError):
                self.profiles = None
                return None
            # Send names, states and counts only. Row IDs, revisions and evidence stay here.
            self.profiles = [
                {
                    "name": row["author"]["name"],
                    "orcid": row["author"].get("orcid"),
                    "sections": [
                        [part, (row.get("sections") or {}).get(part, "empty")] for part in _PARTS
                    ],
                    "waiting": {
                        k: int(row["waiting"].get(k, 0))
                        for k in ("corroborated", "reported", "conflicting", "identifiers")
                    },
                    "run": row["run"]
                    and {k: row["run"].get(k) for k in ("state", "reason", "step", "requests")},
                }
                for row in rows
            ]
        return self.profiles

    def read(self):
        with self.lock:
            online = True
            try:
                account = self.client.me()
                if time.monotonic() >= self.until:
                    self._library()
                self.inventory["library_id"] = account["library_id"]
            except (OSError, HTTPException, LibraryError) as exc:
                if isinstance(exc, LibraryError) and exc.status in (401, 403):
                    raise PermissionError from exc
                self.processing = None
                online = False
                self.library = {}
                self.inventory = {}
                self.until = 0
            result = {
                "library": self.inventory,
                "online": online,
                "batches": [],
                "items": [],
                "decisions": [],
                "companion": False,
            }
            tasks = []
            local = {}
            if self.companion:
                try:
                    state = json.loads(self.companion.request("items")[1])
                    result.update(
                        companion=True,
                        refreshing=state["refreshing"],
                        error=state["error"],
                        can_retry=state["can_retry"],
                        paused=bool(state.get("outage")),
                    )
                    tasks = state["items"]
                except (OSError, HTTPException, LibraryError, ValueError):
                    pass
                result["decisions"] = decisions(self.companion.folder, tasks)
                result["batches"] = self._runs()
                if self.processing is None:
                    local = receipts(self.companion.folder)
            result["items"] = current(
                result["batches"], self.library, tasks, local, self.processing
            )
            result["profiles"] = self._profiles()
            return result
