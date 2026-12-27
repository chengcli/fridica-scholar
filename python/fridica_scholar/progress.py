"""Private, offline batch snapshots. Only the import coordinator writes these."""

import json
import os
import stat
import sys
import time
from collections import Counter
from contextlib import contextmanager
from html import escape
from uuid import uuid4

from . import article, review, zotero

_FORMAT = "scholar.batch-progress/1"
_MARKER = "<!doctype html>\n<!-- fridica-scholar progress -->\n"
_ACTIVE = ("parsing", "parsed", "uploading", "indexing")
_RESULTS = ("indexed", "pending", "review", "skipped", "failed")
_STATES = ("queued", *_ACTIVE, *_RESULTS, "interrupted")
_ATTRIBUTES = ("observed", "contextual", "inferred", "unknown")


def _now():
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _generated(path, marker):
    if not os.path.lexists(path):
        return False
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        return False
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    with os.fdopen(os.open(path, flags), "rb") as stream:
        return os.path.samestat(info, os.fstat(stream.fileno())) and (
            stream.read(len(marker)) == marker.encode()
        )


@contextmanager
def _lock(folder):
    # Coordinate separate CLI processes only while publishing the four files.
    # Closing the descriptor also releases the lock after an interruption.
    if folder.is_symlink() or folder.name != zotero.JOBS:
        raise ValueError("Expected a Scholar jobs folder")
    if os.name == "nt":
        import msvcrt

        path = folder / ".progress.lock"
        if path.is_symlink():
            raise ValueError("Unexpected progress lock")
        with path.open("a+b") as stream:
            stream.seek(0)
            msvcrt.locking(stream.fileno(), msvcrt.LK_LOCK, 1)
            yield
    else:
        import fcntl

        fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            os.close(fd)


def _publish(folder, name, snapshot, data, html, claim):
    # The first snapshot takes ownership. Once a newer process has taken over,
    # subsequent updates from this run can only touch its own batch archive.
    page = folder / f"{name}.html"
    path = folder / f"{name}.json"
    if os.path.lexists(page) and not _generated(page, _MARKER):
        raise ValueError("Unexpected progress page")
    if os.path.lexists(path):
        saved = json.loads(
            article._read(path, article._MAX_FILE), object_pairs_hook=article._object
        )
        if saved["format"] != _FORMAT:
            raise ValueError("Unexpected progress snapshot")
        if not claim and saved["run_id"] != snapshot["run_id"]:
            return
    zotero.write_private(path, data)
    zotero.write_private(page, html)


class _Dashboard:
    def __init__(self, batch, jobs, enabled):
        self.enabled = enabled
        self.folder = batch.absolute().parent
        self.batch_id = batch.stem[6:]
        self.jobs = jobs
        self.started_at = _now()
        self.run_id = str(uuid4())
        self.revision = 0
        self.warned = False
        self.halted = False
        self.titles = {job: entry["source"]["key"] for job, entry in jobs.items()}
        self.items = {
            job: {
                "position": i,
                "status": "queued",
                "pages": None,
                "flagged_pages": None,
                "attributes": None,
            }
            for i, job in enumerate(jobs, 1)
        }

    def _details(self, job, doc):
        # Capture the validated counts before indexing can delete the bundle.
        # A resumed or partial parse may already be on disk.
        entry = self.jobs[job]
        if job.is_symlink() or self.folder.is_symlink():
            return
        source = json.loads(
            article._read(job / "source.json", 16 * 1024), object_pairs_hook=article._object
        )
        if source != entry["source"]:
            return
        if doc is None:
            if not (job / "bundle").exists():
                return
            doc = article.validate_bundle(
                job / "bundle", source=job / "input.pdf", allow_partial=True
            )
        if doc["source_sha256"] != entry["sha256"]:
            return
        title, _ = review._metadata(job, entry["source"], doc)
        self.titles[job] = title[:300]
        counts = Counter(
            a["status"]
            for page in doc["pages"]
            for block in page["blocks"]
            for a in block.get("attributes", ())
        )
        self.items[job].update(
            pages=len(doc["pages"]),
            flagged_pages=sum(p["state"] in ("partial", "failed") for p in doc["pages"]),
            attributes={key: counts[key] for key in _ATTRIBUTES},
        )

    def update(self, job, status, doc=None):
        if not self.enabled:
            return
        item = self.items[job]
        if item["pages"] is None and (doc is not None or status in ("uploading", "failed")):
            try:
                self._details(job, doc)
            except (OSError, ValueError, KeyError, TypeError, RuntimeError, AttributeError):
                # Unverified or unavailable bundles have no display metadata.
                pass
        item["status"] = "review" if status == "failed" and item["flagged_pages"] else status
        self.write()

    def result(self, job, row):
        status = row.get("status")
        if status == "skipped" and "parse_id" in row and "reason" not in row:
            status = "indexed"  # Valid receipt from an earlier run.
        if status in _RESULTS:
            self.update(job, status)

    def write(self, state="running"):
        if not self.enabled:
            return
        self.revision += 1
        if state == "interrupted":
            for item in self.items.values():
                if item["status"] in _ACTIVE:
                    item["status"] = "interrupted"
        counts = Counter(i["status"] for i in self.items.values())
        # Explicit allowlist. No CLI rows, identifiers from Zotero, exceptions,
        # local paths, provider outputs or display strings enter the JSON.
        snapshot = {
            "format": _FORMAT,
            "batch_id": self.batch_id,
            "run_id": self.run_id,
            "revision": self.revision,
            "state": state,
            "started_at": self.started_at,
            "updated_at": _now(),
            "total": len(self.items),
            "counts": {key: counts[key] for key in _STATES},
            "items": list(self.items.values()),
        }
        try:
            with _lock(self.folder):
                try:
                    link = _generated(self.folder / "review.html", review._MARKER)
                except OSError:
                    link = False
                html = _html(snapshot, self.titles.values(), link).encode()
                data = json.dumps(snapshot, separators=(",", ":")).encode()
                for name in (f"progress-{self.batch_id}", "progress"):
                    try:
                        _publish(self.folder, name, snapshot, data, html, self.revision == 1)
                    except (OSError, ValueError, KeyError, TypeError, RuntimeError):
                        self._warn()
        except (OSError, ValueError, KeyError, TypeError, RuntimeError):
            self._warn()

    def _warn(self):
        if not self.warned:
            print("Could not refresh all progress files. Import will continue.", file=sys.stderr)
            self.warned = True


@contextmanager
def track(batch, jobs, *, enabled):
    """Keep the final snapshot even after a failed or interrupted import."""
    dashboard = _Dashboard(batch, jobs, enabled)
    dashboard.write()
    if enabled and not dashboard.warned:
        path = dashboard.folder / f"progress-{dashboard.batch_id}.html"
        print(f"Batch progress {path}", file=sys.stderr, flush=True)
    try:
        yield dashboard
    except BaseException:
        dashboard.write("interrupted")
        raise
    else:
        # An import that stopped early leaves its unfinished papers for the next run.
        dashboard.write("interrupted" if dashboard.halted else "finished")


_STYLE = """
body{margin:0;background:#f4f6fa;color:#182a3c;font:16px/1.5 system-ui,sans-serif}
main{max-width:68rem;margin:auto;padding:clamp(1rem,4vw,3rem)}
header,nav,section{display:flex;align-items:center;justify-content:space-between;flex-wrap:wrap;gap:1rem}
header{color:#33516d;font-size:.82rem;letter-spacing:.08em;text-transform:uppercase}
a{color:#115f7b;font-weight:600;text-underline-offset:.22em}
h1{font-size:clamp(1.7rem,5vw,2.25rem);line-height:1.1;margin:.8em 0 .35em}
p{color:#465c70;margin:.5rem 0 1rem}progress{display:block;width:100%;accent-color:#087769}
section{gap:.65rem;margin:1rem 0}article,div{border-radius:.75rem;background:white;border:1px solid #dce4ed}
article{flex:1 1 7rem;padding:.7rem 1rem;color:#445971;font-size:.9rem}
b{display:block;font-size:1.6rem;color:#182a3c;font-variant-numeric:tabular-nums}
div{overflow:auto}table{width:100%;border-collapse:collapse}th,td{text-align:left;padding:.75rem 1rem}
th{color:#445971;background:#eaf0f5;font-size:.85rem}td{border-top:1px solid #e7ecf1}
td:nth-child(2){min-width:10rem;overflow-wrap:anywhere}td:not(:nth-child(2)){white-space:nowrap;width:1%}
span{border-radius:.4rem;padding:.2rem .5rem;background:#eaf0f5;color:#43576b;font-size:.85rem}
small{display:block;color:#536778;margin-top:.15rem}
.parsing,.parsed,.uploading,.indexing{background:#e0ecff;color:#194e97}
.indexed{background:#daefe8;color:#056453}.review,.pending{background:#fff0ce;color:#794500}
.failed,.interrupted{background:#ffe5e2;color:#972b20}
"""


def _html(snapshot, titles, link):
    state = snapshot["state"]
    counts = snapshot["counts"]
    total = snapshot["total"]
    done = sum(counts[k] for k in _RESULTS)
    running = state == "running"
    refresh = '<meta http-equiv="refresh" content="5">' if running else ""
    review_link = '<a href="review.html">Open review list</a>' if link else ""
    batch_id = snapshot["batch_id"]
    labels = {"parsed": "Awaiting upload", "pending": "Index pending", "review": "Needs review"}
    cards = {
        "Queued": counts["queued"],
        "Parsing": counts["parsing"],
        "Upload queue": counts["parsed"] + counts["uploading"],
        "Indexing": counts["indexing"],
        "Indexed": counts["indexed"],
        "Review or failed": counts["review"] + counts["failed"],
    }
    summary = "".join(f"<article>{label}<b>{n}</b></article>" for label, n in cards.items())
    active, other = [], []
    pages = indexed_pages = flags = 0
    attributes = Counter()
    for item, title in zip(snapshot["items"], titles):
        status = item["status"]
        known = item["pages"] is not None
        pages += item["pages"] or 0
        if status == "indexed":
            indexed_pages += item["pages"] or 0
        flags += item["flagged_pages"] or 0
        counts_by_status = item["attributes"] or {}
        attributes.update(counts_by_status)
        uncertain = " · ".join(
            f"{counts_by_status[k]} {k}" for k in ("inferred", "unknown") if counts_by_status.get(k)
        )
        detail = f"<small>{uncertain}</small>" if uncertain else ""
        rows = active if status in _ACTIVE else other
        rows.append(
            f"<tr><td>{item['position']}</td><td>{escape(title)}{detail}</td>"
            f'<td><span class="{status}">{labels.get(status, status.capitalize())}</span></td>'
            f"<td>{item['pages'] if known else '—'}</td>"
            f"<td>{item['flagged_pages'] if known else '—'}</td></tr>"
        )
    details = (
        " · ".join(f"{attributes[k]} {k}" for k in _ATTRIBUTES) if sum(attributes.values()) else ""
    )
    note = " · Refreshes every 5 seconds" if running else ""
    return (
        _MARKER
        + f"""<html lang="en"><head><meta charset="utf-8">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'">
<meta name="viewport" content="width=device-width,initial-scale=1">{refresh}
<title>Scholar batch · {state.capitalize()}</title><style>{_STYLE}</style></head>
<body><main><header>Fridica Scholar · Batch {batch_id[:8]}<nav>
<a href="progress-{batch_id}.html">This batch</a>{review_link}</nav></header>
<h1>Import {state}</h1>
<p>{done} of {total} processed · {counts["pending"]} pending indexing · {counts["skipped"]} skipped</p>
<progress aria-label="Items processed" max="{total}" value="{done}"></progress>
<section>{summary}</section>
<p>{indexed_pages} of {pages} known pages indexed · {flags} flagged pages · Dashes indicate unavailable counts</p>
{f"<p>Attributes · {details}</p>" if details else ""}
<p>Last update <time>{snapshot["updated_at"]}</time>{note}</p>
<div><table><thead><tr><th>#</th><th>Article</th><th>Status</th><th>Pages</th><th>Flagged</th></tr></thead>
<tbody>{"".join(active + other)}</tbody></table></div></main></body></html>"""
    )
