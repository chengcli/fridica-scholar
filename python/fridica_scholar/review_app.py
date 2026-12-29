"""Private review decisions and a single bounded local recovery worker."""

import hashlib
import json
import sys
import threading
import time
from importlib.resources import files
from uuid import uuid4

from . import (
    article,
    progress,
    review,
    review_cases,
    review_http,
    review_retry,
    semantic,
    zotero,
)


def _allowed(case, choice, ignore=(), edit=None):
    item = case.item
    if item["readonly"]:
        return False
    edit = edit or {}
    tables = {
        f["block"]: {cell["key"] for cell in f["cells"]} for f in item["flags"] if f.get("cells")
    }
    if ignore or edit:
        # A reviewer may leave out or correct only what this review showed them.
        shown = {f["block"] or f"p{f['page']}" for f in item["flags"] if f["page"]}
        shown.update(f"p{f['page']}" for f in item["flags"] if f["page"])
        editable = {f["block"] for f in item["flags"] if f["text"] is not None}
        cells = set().union(*tables.values())
        if (
            not item["ignorable"]
            or choice not in ("approve", "retry", "accept", "open")
            or len(set(ignore)) != len(ignore)
            or not shown.issuperset(ignore)
            or not (editable | cells).issuperset(edit)
            or any(key.split(":")[0] in ignore or key.split("b")[0] in ignore for key in edit)
            or not all(
                (text.strip() or (key in cells and text == ""))
                and len(text) <= review_retry.MAX_TEXT and "\0" not in text
                and (key not in cells or "[unreadable]" not in text.lower())
                for key, text in edit.items()
            )
        ):
            return False
    if choice in ("open", "replace"):
        return True
    if item.get("reimport") or not case.manifest:
        return choice == "confirmed"
    if choice == "approve":
        left = {*ignore}
        read = {region for region, text in edit.items() if "[unreadable]" not in text.lower()}
        read.update(block for block, keys in tables.items() if keys <= read)
        return item["acceptable"] and all(
            region in left or region.split("b")[0] in left or region in read
            for region in item["blockers"]
        )
    return choice == "retry" or (choice == "accept" and item["eligible"])


def _feasible(case, choice, ignore, edit):
    """Refuse a selection that would leave nothing to accept or nothing to check.

    What the review offered was worked out before the reviewer chose what to leave out.
    """
    if not (ignore or edit) or choice not in ("approve", "retry", "accept"):
        return True
    data = article._read(case.job / "bundle/out/document.json", article._MAX_FILE)
    if hashlib.sha256(data).hexdigest() != case.manifest:
        return False
    doc = json.loads(data)
    if choice == "approve":
        return review_retry.acceptable(doc, ignore, edit)
    return review_retry.revisable(doc, ignore, edit)


def _attempt(folder, case):
    return review_retry.attempt(folder, case.source, case.pdf_hash)


def _used(folder, case):
    return review_retry.tries(_attempt(folder, case), new_passes=case.new_passes)


def _spent(folder, case):
    return _used(folder, case) >= review_retry.TRIES


# After an outage, wait this long before asking the agent again. Doubles up to an hour.
_PAUSE = 300


class App:
    def __init__(
        self, folder, read_job, *, allow_provider=False, auto_retry=False, index_repairs=None
    ):
        if auto_retry and not allow_provider:
            raise ValueError("Automatic recovery requires provider permission")
        self.folder = review.jobs_folder(folder)
        from .review_index import RepairIndex

        self.indexer = RepairIndex.configured(self.folder, index_repairs)
        self.read_job = read_job
        self.provider = allow_provider
        # Name the selected agent CLI once. An unknown choice stops the review at startup.
        self.label = article.provider_label()
        self.auto = auto_retry
        self.lock = threading.Condition()
        self.cases = {}
        self.pending = {}
        self.active = None
        self.failed = set()
        self.resume = True
        self.deferred = {}
        self.outage = None
        self.until = 0
        self.backoff = _PAUSE
        self.refresh = True
        self.refreshing = False
        self.error = False
        self.stopped = False
        self.stamp = None

    def rebuild(self):
        cases = []
        review.write(self.folder, self.read_job, collect=cases)
        with self.lock:
            self.cases = {c.key: c for c in cases}
            self.stamp = (self.folder / "review.html").stat().st_mtime_ns
            self.error = False

    def _item(self, case):
        item = review_cases.state(self.folder, case)
        item["index_repair"] = bool(self.indexer and self.indexer.matches(case))
        if self.indexer and case.job in self.indexer.refused:
            item.update(
                indexing="held",
                reason="Indexing could not be verified. Check the Scholar connection and Zotero attachment.",
            )
        elif self.indexer and case.job in self.indexer.pending:
            item.update(indexing="embedding", reason="Waiting for Scholar to confirm indexing.")
        if case.key in self.failed:
            # The reviewer sees only their own queue. Return what they asked for and did not get.
            item.update(
                group=case.item["group"],
                reason="Recovery did not complete. The evidence is unchanged.",
            )
        elif case.key == self.active:
            item.update(
                group="agent", reason="The agent is checking this paper. Refresh to see the result."
            )
        elif case.key in self.pending:
            item.update(group="agent", reason="Waiting for the local recovery worker.")
        elif case.key in self.deferred and not _spent(self.folder, case):
            item.update(group="agent", reason="Waiting to verify the current PDF with Zotero.")
        elif (
            self.auto
            and case.new_passes
            and item["decision"] == "open"
            and not item["readonly"]
            and not (item["edit"] or item["ignore"])
            and not _spent(self.folder, case)
        ):
            item.update(group="agent", reason="Waiting for another automated check.")
        elif (
            item["group"] == "agent"
            and item["decision"] == "open"
            and _allowed(case, "retry")
            and (not self.auto or _spent(self.folder, case))
        ):
            # Nothing in this session will pick the paper up again.
            item["waiting"] = True
        return item

    def get(self, path):
        if path in ("/", "/app.js"):
            ext, mime = ("html", "text/html") if path == "/" else ("js", "text/javascript")
            return mime + "; charset=utf-8", files("fridica_scholar").joinpath(
                f"review_ui.{ext}"
            ).read_bytes()
        with self.lock:
            if path == "/items":
                items = [self._item(c) for c in self.cases.values()]
                items.sort(key=lambda i: i["title"].casefold())
                data = {
                    "items": items,
                    "refreshing": self.refreshing or (self.refresh and not self.active),
                    "can_retry": self.provider,
                    "provider": self.label,
                    "outage": self.outage if time.monotonic() < self.until else None,
                    "error": self.error,
                }
                return "application/json", json.dumps(data, allow_nan=False).encode()
            parts = path.split("/")
            if len(parts) == 3 and parts[1] == "pdf":
                case, page = self.cases[parts[2]], None
            elif len(parts) == 4 and parts[1] == "page":
                case, page = self.cases[parts[2]], parts[3]
            else:
                raise KeyError
        return case.file(page)

    def post(self, path, data):
        with self.lock:
            if path == "/refresh" and not data:
                self.refresh = True
                self.lock.notify()
                return {"refreshing": True}
            if path != "/decision":
                raise KeyError
            ignore, edit = data.get("ignore", []), data.get("edit", {})
            data = {k: v for k, v in data.items() if k not in ("ignore", "edit")}
            if (
                set(data) != {"id", "version", "decision", "note"}
                or not all(isinstance(v, str) for v in data.values())
                or not isinstance(ignore, list)
                or len(ignore) > 256
                or not all(isinstance(region, str) for region in ignore)
                or not isinstance(edit, dict)
                or len(edit) > 64
                or not all(isinstance(text, str) for text in edit.values())
            ):
                raise ValueError("Invalid decision")
            case = self.cases[data["id"]]
            choice, note = data["decision"], data["note"]
            note.encode("utf-8")
            for text in edit.values():
                text.encode("utf-8")
            if (
                not _allowed(case, choice, ignore, edit)
                or len(note) > 1000
                or not case.current()
                or not _feasible(case, choice, ignore, edit)
            ):
                raise ValueError("Invalid decision or stale evidence")
            run = choice == "approve" or (choice in ("retry", "accept") and self.provider)
            if run and (case.key == self.active or case.key in self.pending):
                raise ValueError("Already queued")
            with progress._lock(self.folder):
                if review_cases.record(self.folder, case.key)["version"] != data["version"]:
                    raise ValueError("Review changed. Refresh before saving.")
                version = uuid4().hex
                zotero._write_json(
                    self.folder / f"review-decision-{case.key}.json",
                    dict(
                        data,
                        format=review_cases.FORMAT,
                        version=version,
                        queued=bool(run),
                        ignore=ignore,
                        edit=edit,
                    ),
                )
            self.failed.discard(case.key)
            self.deferred.pop(case.key, None)
            self.pending.pop(case.key, None)
            if run:
                self.pending[case.key] = (version, choice)
            self.refresh = True
            self.lock.notify()
            return {"item": self._item(case)}

    def _requeue(self):
        # A restart must not drop a request this computer already accepted for processing.
        for case in self.cases.values():
            try:
                saved = review_cases.record(self.folder, case.key)
            except (ValueError, KeyError, TypeError, OSError, RecursionError):
                continue
            choice = saved["decision"]
            if (
                saved["queued"]
                and choice in ("retry", "accept", "approve")
                and (choice == "approve" or self.provider)
                and _allowed(case, choice, saved["ignore"], saved["edit"])
            ):
                self.pending.setdefault(case.key, (saved["version"], choice))

    def _next(self):
        if self.resume and self.stamp is not None:
            self.resume = False
            self._requeue()
        paused = time.monotonic() < self.until
        while self.pending:
            # An acceptance is local and immediate. Never hold it behind a provider request.
            key = next(
                (k for k, (_, choice) in self.pending.items() if choice == "approve"),
                None if paused else next(iter(self.pending)),
            )
            if key is None:
                break
            version, choice = self.pending.pop(key)
            if key in self.cases:
                return self.cases[key], version, choice
        if not self.auto or paused:
            return
        best = None
        for case in self.cases.values():
            if (case.item["group"] != "agent" and not case.new_passes) or not _allowed(
                case, "retry"
            ):
                continue
            if case.key in self.failed or self.deferred.get(case.key, 0) > time.monotonic():
                continue
            used = _used(self.folder, case)
            if used >= review_retry.TRIES or (best and best[0] <= used):
                continue
            decision = review_cases.state(self.folder, case)
            if (
                decision["decision"] != "open" or decision["readonly"]
                or decision["edit"] or decision["ignore"]
            ):
                continue
            # Papers nobody has tried yet go first.
            best = used, case, decision["version"]
            if not used:
                break
        if best:
            _, case, version = best
            # A closed Zotero instance must not consume the automatic attempt.
            self.deferred[case.key] = time.monotonic() + 300
            return case, version, "retry", True

    def _recover(self, case, version, choice, automatic=False):
        def current():
            with self.lock:
                return (
                    not self.stopped
                    and case.current()
                    and review_cases.record(self.folder, case.key)["version"] == version
                )

        if automatic:
            # Check the live attachment before claiming this PDF across local sessions.
            try:
                zotero.check_source(
                    case.source, case.job / "input.pdf", expected_sha256=case.pdf_hash
                )
            except (OSError, ValueError):
                return None
            if not current():
                return None
            path = _attempt(self.folder, case)
            with progress._lock(self.folder):
                used = _used(self.folder, case)
                if used >= review_retry.TRIES:
                    return None
                previous = article._read(path, 65536) if used else None
                claim = {
                    "id": case.key,
                    "manifest": case.manifest,
                    "tries": used + 1,
                    "prose": True,
                    "margin": True,
                    "cover": True,
                    "masthead": True,
                    "layout": True,
                    "grid_or_contour": True,
                    "proofread": True,
                }
                zotero._write_json(path, claim)
        binding = (case.job, case.source, case.pdf_hash, case.manifest)
        # The decision version checked by current() binds these regions to this request.
        saved = {} if automatic else review_cases.record(self.folder, case.key)
        changes = {"ignore": saved.get("ignore", []), "edit": saved.get("edit", {})}
        if choice == "approve":
            job = review_retry.approve(*binding, still_current=current, **changes)
        else:
            try:
                job = review_retry.run(
                    *binding,
                    accept=choice == "accept",
                    allow_provider=self.provider,
                    still_current=current,
                    recheck=automatic and case.new_passes in (
                        ("layout",), ("grid_or_contour",), ("proofread",), ("masthead",)
                    ),
                    **changes,
                )
            except article.ProviderUnavailable:
                if automatic:
                    # An outage says nothing about this paper. Give the attempt back.
                    with progress._lock(self.folder):
                        if json.loads(article._read(path, 65536)) == claim:
                            if previous is not None:
                                zotero.write_private(path, previous)
                            else:
                                path.unlink(missing_ok=True)
                raise
            with self.lock:
                self.outage, self.backoff = None, _PAUSE
        if self.indexer and job is not None:
            try:
                self.indexer.submit(case, job, current)
            except semantic._BATCH_ERRORS:
                # Keep the locally published repair visible even if the service is unavailable.
                print("Could not upload the repair. The local job is saved.", file=sys.stderr)
                # A later look for saved repairs picks it up.
                self.indexer.again()
        if job is not None:
            # The new copy holds everything later steps need from the copy it came from.
            review_retry.retire(case.job)
        return job

    def _pause(self, reason, task):
        # The agent CLI's own account message. It names no paper.
        print(f"{reason}. Recovery is paused.", file=sys.stderr, flush=True)
        with self.lock:
            self.outage = reason
            self.until = time.monotonic() + self.backoff
            self.backoff = min(2 * self.backoff, 3600)
            self.deferred.pop(task[0].key, None)
            if len(task) == 3:
                # What the reviewer asked for runs once the agent is back.
                self.pending.setdefault(task[0].key, task[1:])

    def work(self):
        # Only this worker uses PyMuPDF. Requests can still read the last verified evidence.
        while True:
            refreshed = self.indexer and self.indexer.poll()
            with self.lock:
                if self.stopped:
                    return
                if self.refresh or refreshed:
                    self.refreshing, self.refresh = True, False
                    task = None
                else:
                    task = self._next()
                    if task is None:
                        self.lock.wait(timeout=1 if self.indexer and self.indexer.backlog else 10)
                        try:
                            if (self.folder / "review.html").stat().st_mtime_ns != self.stamp:
                                self.refresh = True
                        except OSError:
                            self.refresh = True
                        continue
                    self.active = task[0].key
            try:
                if not task or self._recover(*task):
                    self.rebuild()
            except article.ProviderUnavailable as exc:
                self._pause(str(exc), task)
            except Exception as exc:  # noqa: BLE001
                # Keep other papers usable. Never log provider output or paper identifiers.
                print(
                    f"Review worker could not finish ({type(exc).__name__}).",
                    file=sys.stderr,
                    flush=True,
                )
                with self.lock:
                    if task:
                        self.failed.add(self.active)
                        # An automatic attempt that used the last try sends the paper to a person.
                        self.refresh = self.refresh or len(task) == 4
                    else:
                        self.error = True
            finally:
                with self.lock:
                    self.active = None
                    self.refreshing = False


def serve(folder, read_job, *, allow_provider, auto_retry, index_repairs=None):
    app = App(
        folder, read_job, allow_provider=allow_provider, auto_retry=auto_retry,
        index_repairs=index_repairs,
    )
    with review_http.server(folder, app) as http:
        print(f"Open {http.launcher} to review papers on this computer.", flush=True)
        worker = threading.Thread(target=app.work, name="scholar-review", daemon=True)
        worker.start()
        try:
            http.serve_forever()
        finally:
            with app.lock:
                app.stopped = True
                app.lock.notify()
