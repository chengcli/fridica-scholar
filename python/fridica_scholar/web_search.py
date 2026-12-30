"""Reader-scoped search and source evidence for the local website."""

import io
import json
import re
import secrets
import threading
import time
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from uuid import UUID

from . import article, embedding
from .library import LibraryError


def _id(value):
    return str(UUID(str(value)))


def _short(text, query, limit=400):
    """Select one contiguous slice. Never splice neighboring regions into a quote."""
    if len(text) <= limit:
        return text
    terms = set(re.findall(r"\w{4,}", query.casefold()))
    words = list(re.finditer(r"\w+", text))
    hits = [m.start() for m in words if m.group().casefold() in terms]
    start = max(hits or [0], key=lambda i: sum(i <= p < i + limit - 80 for p in hits))
    start = max(0, min(start - 60, len(text) - limit))
    if start:
        start = text.rfind(" ", 0, start) + 1 or start
    end = start + limit
    if end < len(text):
        end = (
            text.rfind(" ", start + limit // 2, end)
            if " " in text[start + limit // 2 : end]
            else end
        )
    return ("…" if start else "") + text[start:end].strip() + ("…" if end < len(text) else "")


def _region(region, query):
    kind = region["kind"]
    # P4 text units carry transcriptions. Other kinds have composite search
    # projections (e.g. LaTeX, labels and cells) unsuitable as quotations.
    uncertain = any(a.get("status") != "observed" for a in region.get("attributes", []))
    text = region.get("excerpt", "") if kind == "text" else region.get("caption", "")
    if uncertain:
        text = ""
    excerpt = _short(text, query)
    if kind == "text" and len(text) >= 2048 and not excerpt.endswith("…"):
        excerpt += "…"
    return {
        "kind": kind,
        "uncertain": uncertain,
        "unit": region["unit_id"],
        "page": region["page"],
        "parse": _id(region["parse_id"]),
        "excerpt": excerpt,
    }


def _terms(text):
    return set(re.findall(r"[^\W_]{3,}", text.casefold())) - {
        "and", "are", "for", "from", "how", "the", "this", "that", "was", "were",
        "what", "when", "where", "which", "why", "with", "does", "can", "show",
        "figure", "table", "text", "paper", "about", "between", "into", "using",
    }


def _matches(evidence, query, title):
    """Keep one ranked block per kind. Extra candidates need topical support."""
    terms = _terms(query)
    chosen = {}
    for rank, raw in enumerate(evidence):
        kind = raw["kind"]
        if kind not in ("text", "figure", "table") or kind in chosen:
            continue
        text = raw.get("excerpt") or ""
        if kind == "text" and text.strip().casefold() == title.strip().casefold():
            continue
        # Vector search supplies a best unit even for weakly related kinds.
        # Do not fill a missing category from the rest of the document.
        if rank >= 2:
            words = _terms(text + " " + (raw.get("caption") or ""))
            if not terms or len(terms & words) < min(2, len(terms)):
                continue
        chosen[kind] = _region(raw, query)
    return [chosen[k] for k in ("text", "figure", "table") if k in chosen]


def _profiles(record):
    # Source contributors can be namesakes. Only catalogue confirmations
    # supply a person UUID. Never assign one by comparing display names.
    return [
        {"id": _id(p["id"]), "name": p["name"], "orcid": p.get("orcid")}
        for p in record.get("authors", [])
        if p.get("status") == "confirmed" and p.get("id")
    ]


def _locate(doc, page, unit):
    record = next((p for p in doc["pages"] if p["number"] == page), None)
    if not record:
        raise KeyError("page")
    if unit in (f"page:{page}", f"style:{page}"):
        # Page-level embeddings do not identify a particular passage. Label
        # the example separately from matches on an individual block.
        def priority(b):
            c = b["content"]
            if c["kind"] in ("figure", "table"):
                return 3, 0
            return (
                2 if c.get("role") in ("paragraph", "abstract") else 1,
                len(c.get("text") or ""),
            )

        return record, max(record["blocks"], key=priority, default=None)
    block = next((b for b in record["blocks"] if b["id"] == unit), None)
    if not block:
        raise KeyError("block")
    return record, block


def _excerpt(record, block, unit, allow_figures):
    if block is None:
        return {"kind": "page", "page": record["number"]}
    c = block["content"]
    result = {
        "page": record["number"],
        "kind": c["kind"],
        "unit": block["id"],
        "page_match": unit != block["id"],
    }
    for key in ("role", "text", "caption", "label", "latex", "rows", "columns", "cells"):
        if key in c:
            result[key] = c[key]
    if c["kind"] == "figure":
        result["show_figure"] = allow_figures and bool(record.get("raster"))
    result["uncertainty"] = [
        a["name"] + " · " + a["status"]
        for a in block.get("attributes", [])
        if a["status"] != "observed"
    ]
    return result


def _figure(client, parse, record, block):
    if not block or block["content"]["kind"] != "figure" or not record.get("raster"):
        raise KeyError("figure")
    png = client.rendered_page(parse, record["number"])
    crop = embedding.crop_block(png, record, block)
    if crop.size == (record["raster"]["width_px"], record["raster"]["height_px"]):
        raise KeyError("No separate figure area")
    out = io.BytesIO()
    crop.save(out, format="PNG")
    return out.getvalue()


_POSITION = (
    "kind", "title", "department", "research_group", "start_year", "start_month",
    "end_year", "end_month", "current_as_of", "status",
)


def _position(row):
    place = row["institution"]
    return {**{k: row.get(k) for k in _POSITION}, "institution": place["name"], "ror": place.get("ror")}


def _trained(link):
    # The other person's name, and their UUID only when this library lists them.
    person, stage = link.get("person") or {}, link.get("training") or {}
    return {
        "name": person.get("name"), "id": person.get("id"), "kind": link.get("kind"),
        "status": link.get("status"), "year": stage.get("end_year"),
        "institution": stage.get("institution"),
    }  # fmt: skip


def _card(profile):
    # Send career facts only. Row IDs, revisions and curator evidence stay on the server.
    current = profile.get("current")
    papers = profile.get("publications") or {}
    return {
        "identifiers": [
            {k: i.get(k) for k in ("scheme", "value", "status")} for i in profile.get("identifiers", [])
        ],
        "current": _position(current) if current else None,
        "positions": [_position(p) for p in profile.get("positions", [])],
        "reported_institutions": [
            {k: r.get(k) for k in ("name", "first_year", "last_year", "papers")}
            for r in profile.get("reported_institutions", [])
        ],
        "publications": {k: papers.get(k) for k in ("confirmed", "first_year", "last_year")},
        "lineage": {
            side: [_trained(link) for link in (profile.get("lineage") or {}).get(side, [])]
            for side in ("mentors", "trainees")
        },
        "sections": [
            {k: s.get(k) for k in ("section", "state", "checked_at")}
            for s in profile.get("sections", [])
        ],
    }


class Catalogue:
    """One account per search scope. No browser-specified library or content token."""

    def __init__(self, client, encoder, *, publication=None, lock=None):
        self.client = client
        self.encoder = encoder
        self.publication = publication
        self.lock = lock or threading.Lock()
        self.tickets = OrderedDict()
        self.ticket_lock = threading.Lock()

    def resolve(self, ticket):
        # Only a region returned by a recent approved search can be opened.
        with self.ticket_lock:
            entry = self.tickets.get(ticket)
        if not entry or entry[0] <= time.monotonic():
            raise PermissionError
        return entry[1]

    def _publish(self, hits):
        with self.ticket_lock:
            for row in hits:
                item = row.pop("id")
                for region in row["regions"]:
                    ticket = secrets.token_urlsafe(32)
                    target = (item, region.pop("parse"), region["page"], region["unit"])
                    self.tickets[ticket] = (time.monotonic() + 900, target)
                    region["ticket"] = ticket
            while len(self.tickets) > 5000:
                self.tickets.popitem(last=False)

    def _grant(self):
        # A public collection must be a separately provisioned, read-only
        # library. Fail closed on membership or revision drift, before ranking.
        if self.publication is None:
            return None
        grant = json.loads(
            article._read(self.publication, 4 * 1024 * 1024), object_pairs_hook=article._object
        )
        me = self.client.me()
        if me["write"] is not False or grant["library_id"] != me["library_id"]:
            raise PermissionError
        if not isinstance(grant.get("editions"), dict):
            raise PermissionError
        return grant["editions"]

    def _check(self, record, grants):
        if grants is None:
            return
        rule = grants.get(record["doi"])
        if (
            not isinstance(rule, dict)
            or not isinstance(rule.get("approval"), str)
            or not rule["approval"].strip()
            or not record.get("article_id")
        ):
            raise PermissionError
        if self.client.current_parse(record["id"]) != _id(rule["parse_id"]):
            raise PermissionError

    def _validate_collection(self, grants):
        if grants is None:
            return
        offset = 0
        while True:
            page = self.client.papers(limit=500, offset=offset)
            for record in page:
                self._check(record, grants)
            if len(page) < 500:
                return
            offset += len(page)

    def search(self, query):
        if not isinstance(query, str) or not 1 <= len(query.strip()) <= 2048:
            raise ValueError("Enter a question or identifier")
        query = query.strip()
        if not self.lock.acquire(timeout=1):
            raise BlockingIOError
        try:
            started = time.monotonic()
            grants = self._grant()
            self._validate_collection(grants)
            result = self.client.search(query, encoder=self.encoder, limit=50, diverse_evidence=True)

            def enrich(hit):
                key = _id(hit["paper_id"])
                record = self.client.paper(key)
                if record["id"] != key or record.get("doi") != hit.get("doi"):
                    raise LibraryError(409, "Edition changed")
                self._check(record, grants)
                people = record.get("contributors") or []
                row = {
                    "title": hit["title"],
                    "id": key,
                    "doi": hit.get("doi"),
                    "article_id": record.get("article_id"),
                    "authors": [p["name"] for p in people],
                    "profiles": _profiles(record),
                    "year": record.get("year"),
                    "journal": record.get("journal"),
                    "journal_id": record.get("journal_id"),
                    "score": hit["score"],
                    "match_type": hit["match_type"],
                    "regions": [],
                }
                if hit["evidence"]:
                    current = (
                        self.client.current_parse(key)
                        if grants is None
                        else grants[row["doi"]]["parse_id"]
                    )
                    valid = [e for e in hit["evidence"] if _id(e["parse_id"]) == current]
                    if len(valid) != len(hit["evidence"]):
                        if grants is not None:
                            raise PermissionError
                        row["stale"] = True
                    row["regions"] = _matches(valid, query, hit["title"])
                return row

            with ThreadPoolExecutor(max_workers=4) as executor:
                hits = list(executor.map(enrich, result["results"]))
            if grants != self._grant():
                raise PermissionError
            if grants is not None:
                self._publish(hits)
            return {
                "hits": hits,
                "seconds": round(time.monotonic() - started, 2),
                "fallback": bool(result.get("fallback")),
                "limit": 50,
            }
        finally:
            self.lock.release()

    def study(self, author, offset=0):
        """A private, library-scoped publication timeline for a verified profile."""
        if self.publication is not None:
            raise PermissionError
        if type(offset) is not int or not 0 <= offset <= 1_000_000:
            raise ValueError
        author = _id(author)
        page = self.client.papers(author_ids=[author], offset=offset, limit=21)
        papers = []
        for record in page[:20]:
            if not any(p["id"] == author for p in _profiles(record)):
                raise LibraryError(409, "Authorship changed")
            papers.append({
                "id": record["id"], "title": record["title"], "year": record.get("year"),
                "doi": record.get("doi"), "journal": record.get("journal"),
            })
        return {"papers": papers, "next": offset + 20 if len(page) > 20 else None}

    def profile(self, author):
        """Career facts for a verified author of this library, or None when there are none."""
        if self.publication is not None:
            raise PermissionError
        try:
            return _card(self.client.profile(_id(author)))
        except LibraryError as error:
            # An unknown author is 404. A service that predates profiles answers 403.
            if error.status in (403, 404):
                return None
            raise

    def evidence(self, item, parse, page, unit, *, figure=False, browse=False):
        item, parse = _id(item), _id(parse)
        if not isinstance(unit, str) or type(page) is not int or not 1 <= page <= 1000:
            raise ValueError
        grants = self._grant()
        record = self.client.paper(item)
        self._check(record, grants)
        allow_figures = grants is None or grants[record["doi"]].get("figures") is True
        if figure and not allow_figures:
            raise PermissionError
        if self.client.current_parse(item) != parse:
            raise LibraryError(409, "Parse replaced")
        doc = self.client.parsed_document(parse)
        source, block = _locate(doc, page, unit)
        if figure:
            data = _figure(self.client, parse, source, block)
        else:
            data = _excerpt(source, block, unit, allow_figures)
            if browse and grants is None:
                data["visuals"] = [
                    {"kind": b["content"]["kind"], "page": p["number"], "unit": b["id"]}
                    for p in doc["pages"]
                    for b in p["blocks"]
                    if b["content"]["kind"] in ("figure", "table")
                ]
        if self.client.current_parse(item) != parse or grants != self._grant():
            raise LibraryError(409, "Evidence changed")
        return data
