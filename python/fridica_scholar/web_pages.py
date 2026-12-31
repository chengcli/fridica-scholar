"""Library pages, curator decisions and service status for the local website."""

import threading
import time
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPException
from importlib.metadata import PackageNotFoundError, version
from uuid import UUID

from .library import LibraryError

_PAGE = 25


def _id(value):
    return str(UUID(str(value)))


def _text(data, key, limit=8192):
    value = data.get(key)
    if value is None:
        return None
    if not isinstance(value, str) or len(value) > limit:
        raise ValueError(key)
    return value.strip() or None


def _number(data, key, low=0, high=1_000_000):
    value = data.get(key)
    if value is None:
        return None
    if type(value) is not int or not low <= value <= high:
        raise ValueError(key)
    return value


def _optional(call, *args, **kwargs):
    """A part of a page that this account or this service version does not offer."""
    try:
        return call(*args, **kwargs)
    except LibraryError as error:
        if error.status in (403, 404, 409):
            return None
        raise


def _row(paper):
    people = [p["name"] for p in paper.get("contributors") or [] if p.get("name")]
    sources = paper.get("external_items") or []
    return {
        "id": paper["id"],
        "title": paper["title"],
        "year": paper.get("year"),
        "journal": paper.get("journal"),
        "journal_id": paper.get("journal_id"),
        "doi": paper.get("doi"),
        "names": people,
        # Only a confirmed link carries a person UUID. A printed name never does.
        "authors": [
            {"id": a["id"], "name": a["name"], "orcid": a.get("orcid")}
            for a in paper.get("authors") or []
            if a.get("status") == "confirmed" and a.get("id")
        ],
        "collections": sorted(
            {
                *(paper.get("collections") or []),
                *(c for s in sources for c in s.get("collections", [])),
            }
        ),
        "tags": sorted(
            {
                *(paper.get("tags") or []),
                *(t for s in sources for t in s.get("tags", [])),
            }
        ),
    }


def _listed(row, state):
    return {
        **{
            k: row[k]
            for k in ("id", "title", "year", "journal", "journal_id", "doi", "authors")
        },
        "names": row["names"][:3],
        "more": max(0, len(row["names"]) - 3),
        "state": state,
    }


class Shelf:
    """The account's own library as lists and records. Notes stay on the record page."""

    def __init__(self, client):
        self.client = client
        self.lock = threading.Lock()
        self.rows = None
        self.states = {}
        self.counts = {}
        self.until = 0

    def _load(self):
        with self.lock:
            if self.rows is not None and time.monotonic() < self.until:
                return self.rows
            inventory = self.client.inventory()
            rows, offset = [], 0
            while True:
                page = self.client.papers(offset=offset, limit=500)
                rows += [_row(paper) for paper in page]
                offset += len(page)
                if len(page) < 500:
                    break
            self.rows = rows
            self.states = inventory.get("processing") or {}
            self.counts = {k: v for k, v in inventory.items() if isinstance(v, int)}
            self.until = time.monotonic() + 60
            return rows

    def _changed(self):
        with self.lock:
            self.until = 0

    def _writable(self):
        if self.client.me().get("write") is not True:
            raise PermissionError

    def overview(self, _data):
        rows = self._load()
        return {
            "counts": self.counts,
            "authors": len({a["id"] for r in rows for a in r["authors"]}),
            "journals": len({r["journal"].casefold() for r in rows if r["journal"]}),
        }

    def works(self, data):
        rows = self._load()
        words = (_text(data, "text", 300) or "").casefold().split()
        author = data.get("author") and _id(data["author"])
        journal, collection, tag = (
            _text(data, k, 300) for k in ("journal", "collection", "tag")
        )
        low, high = _number(data, "year_from"), _number(data, "year_to")
        state = _text(data, "state", 20)
        offset = _number(data, "offset") or 0

        def keep(row):
            if author and all(a["id"] != author for a in row["authors"]):
                return False
            if journal and journal.casefold() != (row["journal"] or "").casefold():
                return False
            if collection and collection not in row["collections"]:
                return False
            if tag and tag not in row["tags"]:
                return False
            if (low or high) and row["year"] is None:
                return False
            if (low and row["year"] < low) or (high and row["year"] > high):
                return False
            if state and (self.states.get(row["id"]) or "none") != state:
                return False
            if words:
                text = " ".join(
                    [
                        row["title"],
                        row["doi"] or "",
                        row["journal"] or "",
                        *row["names"],
                    ]
                ).casefold()
                return all(word in text for word in words)
            return True

        found = [row for row in rows if keep(row)]
        return {
            "total": len(found),
            "library": len(rows),
            "offset": offset,
            "size": _PAGE,
            "rows": [
                _listed(r, self.states.get(r["id"]))
                for r in found[offset : offset + _PAGE]
            ],
            "collections": sorted({c for r in rows for c in r["collections"]}),
        }

    def authors(self, _data):
        people = {}
        for row in self._load():
            for author in row["authors"]:
                entry = people.setdefault(
                    author["id"], {**author, "papers": 0, "first": None, "last": None}
                )
                entry["papers"] += 1
                if row["year"] is not None:
                    entry["first"] = min(entry["first"] or row["year"], row["year"])
                    entry["last"] = max(entry["last"] or row["year"], row["year"])
        return sorted(people.values(), key=lambda p: (-p["papers"], p["name"]))

    def journals(self, _data):
        found = {}
        for row in self._load():
            if not row["journal"]:
                continue
            # The same journal arrives with and without a catalogue record. List it once.
            key = row["journal"].casefold()
            entry = found.setdefault(
                key, {"id": row["journal"], "name": row["journal"], "papers": 0}
            )
            entry["papers"] += 1
        return sorted(found.values(), key=lambda j: (-j["papers"], j["name"]))

    def work(self, data):
        key = _id(data["id"])
        record = self.client.paper(key)
        titles = {row["id"]: row for row in self._load()}

        def cited(other):
            row = titles.get(other)
            return {
                "id": other,
                "title": row["title"] if row else None,
                "year": row and row["year"],
            }

        links = _optional(self.client.citations, key) or []
        result = {
            k: record.get(k)
            for k in (
                "id", "revision", "article_id", "title", "year", "journal", "journal_id", "doi",
                "arxiv_id", "bibcode", "openalex_id", "issns", "topics", "collections", "tags", "notes",
            )
        }  # fmt: skip
        result.update(
            contributors=[
                {"name": p.get("name"), "orcid": p.get("orcid")}
                for p in record.get("contributors") or []
            ],
            authors=_row(record)["authors"],
            sources=[
                {
                    k: s.get(k)
                    for k in (
                        "source_id",
                        "manager",
                        "library",
                        "key",
                        "collections",
                        "tags",
                    )
                }
                for s in record.get("external_items") or []
            ],
            bylines=[
                {
                    "source": b.get("source"),
                    "position": b.get("position"),
                    "name": (b.get("contributor") or {}).get("name")
                    if isinstance(b.get("contributor"), dict)
                    else b.get("contributor"),
                }
                for b in _optional(self.client.bylines, key) or []
            ],
            cites=[cited(c["cited"]) for c in links if c["citing"] == key],
            cited_by=[cited(c["citing"]) for c in links if c["cited"] == key],
            events=[
                {"action": e.get("action"), "at": e.get("created_at")}
                for e in _optional(self.client.events, key) or []
            ],
            parse=_optional(self.client.current_parse, key),
            state=self.states.get(key),
            write=self.client.me().get("write") is True,
        )
        return result

    def contents(self, data):
        """The figures and tables of the current parse, to open one at a time."""
        key = _id(data["id"])
        parse = self.client.current_parse(key)
        document = self.client.parsed_document(parse)
        return {
            "parse": parse,
            "pages": len(document["pages"]),
            "visuals": [
                {
                    "kind": block["content"]["kind"],
                    "page": page["number"],
                    "unit": block["id"],
                    "label": (
                        block["content"].get("label")
                        or block["content"].get("caption")
                        or ""
                    )[:160],
                }
                for page in document["pages"]
                for block in page["blocks"]
                if block["content"]["kind"] in ("figure", "table")
            ],
        }

    def edit(self, data):
        self._writable()
        tags = data.get("tags")
        if tags is not None and not (
            isinstance(tags, list)
            and all(isinstance(t, str) and 0 < len(t) <= 200 for t in tags)
        ):
            raise ValueError("tags")
        notes = data.get("notes")
        if notes is not None and not isinstance(notes, str):
            raise ValueError("notes")
        if tags is None and notes is None:
            raise ValueError("Nothing to change")
        record = self.client.update_paper(
            _id(data["id"]),
            expected_revision=_number(data, "revision"),
            notes=notes,
            tags=tags,
        )
        self._changed()
        return {"revision": record["revision"]}

    def remove(self, data):
        self._writable()
        result = self.client.remove_paper(_id(data["id"]))
        self._changed()
        return result

    def detach(self, data):
        self._writable()
        result = self.client.detach_source(_id(data["source"]))
        self._changed()
        return result

    def save(self, data):
        self._writable()
        doi = _text(data, "doi", 300)
        if not doi:
            raise ValueError("doi")
        record = self.client.import_paper(
            {"doi": doi}, restore=data.get("restore") is True
        )
        self._changed()
        return {"id": record["id"]}

    def catalogue(self, data):
        doi = _text(data, "doi", 300)
        if doi:
            found = _optional(self.client.catalogue_article, doi)
            records = [found] if found else []
        else:
            records = self.client.catalogue(
                text=_text(data, "text", 300),
                issn=_text(data, "issn", 20),
                orcid=_text(data, "orcid", 40),
                limit=_PAGE + 1,
                offset=_number(data, "offset") or 0,
            )
        saved = {row["doi"]: row["id"] for row in self._load() if row["doi"]}
        return {
            "rows": [{**r, "saved": saved.get(r.get("doi"))} for r in records[:_PAGE]],
            "more": len(records) > _PAGE,
            "size": _PAGE,
        }


def _decision(data):
    return {
        "expected_revision": _number(data, "revision"),
        "evidence": data["evidence"],
    }


def _position(desk, data):
    extra = {
        k: data[k]
        for k in (
            "ror", "title", "department", "research_group", "start_year", "start_month",
            "end_year", "end_month", "current_as_of",
        )
        if data.get(k) not in (None, "")
    }  # fmt: skip
    return desk.curator.add_position(
        _id(data["author"]),
        data["institution"],
        data["kind"],
        evidence=data["evidence"],
        **extra,
    )


def _author(desk, data):
    fields = {
        "name": data["name"],
        "orcid": _text(data, "orcid", 40),
        "openalex_id": _text(data, "openalex_id", 40),
        "aliases": [
            a for a in data.get("aliases") or [] if isinstance(a, str) and a.strip()
        ],
    }
    if data.get("id"):
        return desk.curator.update_author(
            {"id": _id(data["id"]), "revision": _number(data, "revision"), **fields}
        )
    return desk.curator.create_author(fields.pop("name"), **fields)


def _preview(desk, data):
    request = data["request"]
    if not isinstance(request, dict) or request.get("action") not in (
        "merge",
        "split",
        "undo",
    ):
        raise ValueError("request")
    preview = desk.curator.preview_correction(request)
    with desk.lock:
        desk.previews[preview["token"]] = preview
        while len(desk.previews) > 20:
            desk.previews.popitem(last=False)
    return {k: preview[k] for k in ("token", "before", "after")}


def _apply(desk, data):
    with desk.lock:
        preview = desk.previews.pop(data["token"], None)
    if preview is None:
        raise LibraryError(409, "Preview the correction again")
    return desk.curator.apply_correction(preview, evidence=data["evidence"])


def _removal(desk, data):
    author = _id(data["author"])
    if data.get("removed") is not True:
        return desk.curator.restore_profile(author, evidence=data["evidence"])
    # Removal deletes the collected facts. The curator types the name to confirm the person.
    name = next((a["name"] for a in desk.curator.authors() if a["id"] == author), None)
    if name is None or data.get("name") != name:
        raise ValueError("name")
    return desk.curator.remove_profile(author, evidence=data["evidence"])


# The browser names an action and its fields. It never supplies a path or a method.
_ACTS = {
    "position": lambda desk, d: desk.curator.decide_position(
        _id(d["position"]), d["status"], **_decision(d)
    ),
    "identifier": lambda desk, d: desk.curator.decide_identifier(
        d["scheme"], d["value"], d["status"], **_decision(d)
    ),
    "mentorship": lambda desk, d: desk.curator.decide_mentorship(
        _id(d["mentorship"]), d["status"], **_decision(d)
    ),
    "accept": lambda desk, d: desk.curator.accept_profile_facts(
        _id(d["author"]),
        evidence=d["evidence"],
        positions=d.get("positions") or None,
        identifiers=d.get("identifiers") or None,
    ),
    "acknowledge": lambda desk, d: desk.curator.acknowledge_section(
        _id(d["author"]), d["section"], evidence=d["evidence"]
    ),
    "add_position": _position,
    "add_identifier": lambda desk, d: desk.curator.add_identifier(
        _id(d["author"]), d["scheme"], d["value"], evidence=d["evidence"]
    ),
    "add_source": lambda desk, d: desk.curator.add_profile_source(
        _id(d["author"]), d["kind"], d["locator"]
    ),
    "source": lambda desk, d: desk.curator.decide_profile_source(
        _id(d["source"]), d["decision"], origin=d.get("origin") or None, **_decision(d)
    ),
    "import_work": lambda desk, d: desk.curator.import_known_work(
        _id(d["author"]), d["work"]
    ),
    "unobtainable": lambda desk, d: desk.curator.mark_unobtainable(
        _id(d["author"]),
        _id(d["paper"]),
        evidence=d["evidence"],
        unobtainable=d["unobtainable"] is True,
    ),
    "add_mentor": lambda desk, d: desk.curator.add_mentorship(
        _id(d["author"]), _id(d["mentor"]), d["kind"], evidence=d["evidence"]
    ),
    "authorship": lambda desk, d: desk.curator.set_authorship(
        _id(d["paper"]),
        _id(d["author"]),
        d["status"],
        expected_revision=_number(d, "revision"),
        evidence=d.get("evidence") or None,
    ),
    "byline": lambda desk, d: desk.curator.link_byline(
        _id(d["entry"]), d.get("author") and _id(d["author"]), **_decision(d)
    ),
    "discover": lambda desk, d: desk.curator.discover(
        _id(d["author"]), provider=d.get("provider", "local")
    ),
    "start_run": lambda desk, d: desk.curator.start_profile_run(_id(d["author"])),
    "advance_run": lambda desk, d: desk.curator.advance_profile_run(
        _id(d["run"]), _number(d, "step")
    ),
    "cancel_run": lambda desk, d: desk.curator.cancel_profile_run(_id(d["run"])),
    "author": _author,
    "preview_correction": _preview,
    "apply_correction": _apply,
    "removal": _removal,
    "article": lambda desk, d: desk.curator.curate_article(d["record"]),
}


def _person(desk, data):
    author = _id(data["author"])
    lib = desk.curator
    parts = {
        "evidence": lambda: lib.profile_evidence(author),
        "sources": lambda: lib.profile_sources(author),
        "works": lambda: lib.known_works(author),
        "lineage": lambda: lib.lineage(author),
        "suggestions": lambda: lib.suggestions(author),
        "papers": lambda: lib.papers(author_ids=[author], limit=500),
    }
    profile = lib.profile(author)
    with ThreadPoolExecutor(max_workers=6) as pool:
        waiting = {name: pool.submit(_optional, call) for name, call in parts.items()}
        result = {name: task.result() for name, task in waiting.items()}
    result["profile"] = profile
    run = next(
        (r["run"] for r in lib.profile_queue() if r["author"]["id"] == author), None
    )
    result["run"] = run and _optional(lib.profile_run, run["id"])
    return result


_READS = {
    "queue": lambda desk, d: desk.curator.profile_queue(),
    "people": lambda desk, d: desk.curator.authors(),
    "person": _person,
    "run": lambda desk, d: desk.curator.profile_run(_id(d["run"])),
    "paper": lambda desk, d: {
        "paper": desk.curator.paper(_id(d["paper"])),
        "bylines": desk.curator.bylines(_id(d["paper"])),
    },
    "candidates": lambda desk, d: desk.curator.byline_candidates(_id(d["entry"])),
    "identity": lambda desk, d: desk.curator.author_identity(_id(d["author"])),
    "trajectory": lambda desk, d: desk.curator.trajectory(_id(d["author"])),
    "article": lambda desk, d: _optional(desk.curator.catalogue_article, d["doi"]),
}


class Desk:
    """Curator reads and decisions, made with the trusted credential of the web process."""

    def __init__(self, curator):
        self.curator = curator
        self.lock = threading.Lock()
        self.previews = OrderedDict()

    def read(self, data):
        return _READS[data.pop("what")](self, data)

    def act(self, data):
        return _ACTS[data.pop("action")](self, data)


def _release():
    try:
        return version("fridica-scholar")
    except PackageNotFoundError:
        return None


class Status:
    """What a manager can read from the service. Everything else needs a shell."""

    def __init__(self, client, desk=None, companion=None, encoder=None):
        self.client = client
        self.desk = desk
        self.companion = companion
        self.encoder = encoder

    def read(self, _data):
        def attempt(call):
            try:
                return call()
            except (OSError, HTTPException, LibraryError):
                return None

        account = attempt(self.client.me)
        inventory = attempt(self.client.inventory) or {}
        states = list((inventory.get("processing") or {}).values())
        result = {
            "version": _release(),
            "account": account,
            "health": attempt(self.client.health),
            "library": {k: v for k, v in inventory.items() if isinstance(v, int)},
            "indexing": states.count("indexing"),
            "encoder": self.encoder is not None,
            "companion": None,
            "shared": None,
        }
        if self.companion:
            result["companion"] = (
                attempt(lambda: self.companion.request("items")) is not None
            )
        if self.desk:
            lib = self.desk.curator
            shared = attempt(lib.inventory) or {}
            result["shared"] = {
                "health": attempt(lib.health),
                "inventory": {k: v for k, v in shared.items() if isinstance(v, int)},
                "next_steps": shared.get("next_steps") or [],
                "queue": attempt(lib.profile_queue),
            }
        return result


# Path, whether it is a POST, the server attribute that serves it and the method.
ROUTES = {
    "overview": (False, "shelf", Shelf.overview),
    "authors": (False, "shelf", Shelf.authors),
    "journals": (False, "shelf", Shelf.journals),
    "works": (True, "shelf", Shelf.works),
    "work": (True, "shelf", Shelf.work),
    "work/contents": (True, "shelf", Shelf.contents),
    "work/edit": (True, "shelf", Shelf.edit),
    "work/remove": (True, "shelf", Shelf.remove),
    "work/detach": (True, "shelf", Shelf.detach),
    "save": (True, "shelf", Shelf.save),
    "catalogue": (True, "shelf", Shelf.catalogue),
    "curate/read": (True, "desk", Desk.read),
    "curate/act": (True, "desk", Desk.act),
    "manage": (False, "status", Status.read),
}
