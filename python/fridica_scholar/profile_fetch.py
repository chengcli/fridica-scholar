"""Index the works a person is listed with but the library lacks.

For each missing work this looks for an open copy, checks that the PDF shows
the listed title or identifier, parses it on this computer and saves it to the
content library. Every work that is still not indexed is recorded in one file
per person, so a later run or a curator can take it from there.

Only open copies are fetched: arXiv, an address a registry lists as open
access, and what Unpaywall, Semantic Scholar and ADS mark as open. Nothing is read from a
publisher's site unless one of these says the copy is open.
"""

import hashlib
import html
import json
import os
import re
import shutil
import time
import unicodedata
from datetime import date
from http.client import HTTPException
from pathlib import Path
from urllib.parse import quote, urlencode, urljoin, urlsplit

from . import _native, article
from . import profile_sources as ps
from .library import LibraryError
from .zotero import write_private

FORMAT = "scholar.missing/1"
MAX_PDF = 64 * 1024 * 1024
RECHECK_DAYS = 30
# How a personal account names the fetched copies among its sources.
CATALOGUE_SOURCE = ("open-access", "profiles")
_ARXIV = re.compile(r"(?:[0-9]{4}\.[0-9]{4,5}|[a-z.-]+/[0-9]{7})(?:v[0-9]+)?")
_EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
_META = re.compile(r"<meta\b[^>]*>", re.IGNORECASE)
_ATTRIBUTE = re.compile(r"""([\w:-]+)\s*=\s*(?:"([^"]*)"|'([^']*)')""")
# Seconds between two requests to one host. arXiv asks for three.
_PAUSE = {"arxiv.org": 3.0}
# Meeting abstracts that Copernicus registers with a DOI, for EGU and EPSC.
_MEETING = re.compile(r"10\.5194/(?:egusphere-egu|epsc)", re.IGNORECASE)
_OPEN = ("GOLD", "GREEN", "HYBRID", "BRONZE")
_KEPT = ("status", "reason", "checked", "tried", "found", "bundle", "incomplete")
_last = {}


class Partial(ValueError):
    """A parse that needs repair before it can be saved. Its bundle is kept."""


class _Closed(Exception):
    """A lookup service that stopped answering. It is not asked again in this run."""


def _pace(url):
    host = urlsplit(url).hostname or ""
    wait = _last.get(host, float("-inf")) + _PAUSE.get(host, 1.0) - time.monotonic()
    if wait > 0:
        time.sleep(wait)
    _last[host] = time.monotonic()


def _api(url, headers=None):
    """One JSON record from a lookup service. None when it has no such record."""
    _pace(url)
    try:
        status, _, body = ps._get(
            url, 20, 2 * 1024 * 1024, {"Accept": "application/json", **(headers or {})}
        )
        if status == 404:
            return None
        if status != 200:
            raise _Closed
        return json.loads(body)
    except (OSError, HTTPException, ValueError, ps.SourceError):
        raise _Closed from None


def doi_of(work):
    """The DOI the library indexes this work by. An arXiv work has one too."""
    ids = work.get("ids") or {}
    try:
        if ids.get("doi"):
            return _native.publication_doi(ids["doi"])
        if ids.get("arxiv") and _ARXIV.fullmatch(ids["arxiv"]):
            return _native.publication_doi("10.48550/arXiv." + ids["arxiv"])
    except ValueError:
        pass
    return None


def is_abstract(work):
    """Whether a listed work is a conference abstract: about a page, with no article text."""
    doi = (work.get("ids") or {}).get("doi") or ""
    return work.get("type") == "conference-abstract" or bool(_MEETING.match(doi))


def key_of(work):
    """A name for the work that outlives a relisting by its sources."""
    ids = work.get("ids") or {}
    for scheme in ("doi", "arxiv", "bibcode", "openalex"):
        if ids.get(scheme):
            return f"{scheme}:{ids[scheme].lower()}"
    return "id:" + str(work.get("id"))


# ------------------------------------------------------------------ find


class Finder:
    """Addresses where an open copy of a work may be. The likeliest come first."""

    def __init__(self):
        self.closed = set()
        contact = _EMAIL.search(os.environ.get("SCHOLAR_CONTACT", ""))
        # Unpaywall asks every caller for an address. Without one it is skipped.
        self.email = contact[0] if contact else None
        self.ads_token = os.environ.get("ADS_TOKEN", "").strip() or None

    def services(self):
        """The lookup services this run can use, for the report."""
        used = ["arxiv", "listed"]
        if self.email:
            used.append("unpaywall")
        used.append("semanticscholar")
        if self.ads_token:
            used.append("ads")
        return [name for name in used if name not in self.closed]

    def candidates(self, work):
        seen = set()
        for lookup in (
            self._arxiv,
            self._listed,
            self._unpaywall,
            self._semanticscholar,
            self._ads,
        ):
            name = lookup.__name__[1:]
            if name in self.closed:
                continue
            try:
                for url in lookup(work):
                    if (
                        isinstance(url, str)
                        and url.startswith("https://")
                        and url not in seen
                    ):
                        seen.add(url)
                        yield name, url
            except _Closed:
                self.closed.add(name)

    @staticmethod
    def _arxiv(work):
        arxiv = (work.get("ids") or {}).get("arxiv")
        if arxiv and _ARXIV.fullmatch(arxiv):
            yield "https://arxiv.org/pdf/" + arxiv

    @staticmethod
    def _listed(work):
        yield work.get("open_access")

    def _unpaywall(self, work):
        doi = (work.get("ids") or {}).get("doi")
        if not doi or not self.email:
            return
        record = _api(
            f"https://api.unpaywall.org/v2/{quote(doi, safe='/')}?"
            + urlencode({"email": self.email})
        )
        if not isinstance(record, dict) or record.get("is_oa") is not True:
            return
        places = [record.get("best_oa_location"), *(record.get("oa_locations") or [])]
        places = [place for place in places if isinstance(place, dict)]
        for field in ("url_for_pdf", "url"):
            for place in places:
                yield place.get(field)

    @staticmethod
    def _semanticscholar(work):
        doi = (work.get("ids") or {}).get("doi")
        if not doi:
            return
        record = _api(
            f"https://api.semanticscholar.org/graph/v1/paper/DOI:{quote(doi, safe='/')}"
            "?fields=externalIds,isOpenAccess,openAccessPdf"
        )
        if not isinstance(record, dict):
            return
        arxiv = (record.get("externalIds") or {}).get("ArXiv")
        if isinstance(arxiv, str) and _ARXIV.fullmatch(arxiv):
            yield "https://arxiv.org/pdf/" + arxiv
        copy = record.get("openAccessPdf") or {}
        if record.get("isOpenAccess") is True and copy.get("status") in _OPEN:
            yield copy.get("url")

    def _ads(self, work):
        ids = work.get("ids") or {}
        if not self.ads_token:
            return
        for field, value in (("bibcode", ids.get("bibcode")), ("doi", ids.get("doi"))):
            if value and not re.search(r'["\\\s]', value):
                query = f'{field}:"{value}"'
                break
        else:
            return
        answer = _api(
            "https://api.adsabs.harvard.edu/v1/search/query?"
            + urlencode(
                {"q": query, "fl": "bibcode,identifier,esources,property", "rows": 1}
            ),
            {"Authorization": "Bearer " + self.ads_token},
        )
        try:
            (record,) = answer["response"]["docs"]
            bibcode = quote(record["bibcode"], safe="")
        except (TypeError, KeyError, ValueError):
            return
        for name in record.get("identifier") or []:
            arxiv = (
                name[6:]
                if isinstance(name, str) and name[:6].lower() == "arxiv:"
                else ""
            )
            if _ARXIV.fullmatch(arxiv):
                yield "https://arxiv.org/pdf/" + arxiv
        sources, rights = record.get("esources") or [], record.get("property") or []
        # ADS marks which copy is open. A publisher's PDF without the mark is not fetched.
        for source, mark in (
            ("ADS_PDF", "ADS_OPENACCESS"),
            ("PUB_PDF", "PUB_OPENACCESS"),
        ):
            if source in sources and mark in rights:
                yield f"https://ui.adsabs.harvard.edu/link_gateway/{bibcode}/{source}"


def _named_pdf(page, url):
    """The PDF a landing page names for citation indexes, if it names one."""
    for tag in _META.findall(page[: 512 * 1024].decode("utf-8", "replace")):
        fields = {k.lower(): a or b for k, a, b in _ATTRIBUTE.findall(tag)}
        if fields.get("name", "").lower() == "citation_pdf_url" and fields.get(
            "content"
        ):
            return urljoin(url, html.unescape(fields["content"]).strip())
    return None


def download(url):
    """Fetch a PDF from a public address. A landing page that names its PDF is followed once."""
    for landed in (False, True):
        _pace(url)
        body, media = ps.fetch(url, timeout=60, limit=MAX_PDF)
        if body[:5] == b"%PDF-":
            return body
        named = None if landed or media == "application/pdf" else _named_pdf(body, url)
        if not named:
            break
        url = named
    raise ps.SourceError("The address does not serve a PDF")


def _squeezed(text):
    text = unicodedata.normalize("NFKD", text)
    return "".join(ch for ch in text.casefold() if ch.isalnum())


def shows(work, text):
    """Whether a PDF's text prints the work's title, DOI or arXiv ID near its start."""
    ids = work.get("ids") or {}
    spaceless = re.sub(r"\s+", "", text[:200_000]).casefold()
    if ids.get("doi") and ids["doi"].casefold() in spaceless:
        return True
    if ids.get("arxiv") and "arxiv:" + ids["arxiv"].casefold() in spaceless:
        return True
    # Sources print markup in some titles. Line breaks and hyphens differ in a PDF.
    title = _squeezed(html.unescape(re.sub(r"<[^>]+>", "", work.get("title") or "")))
    return len(title) >= 12 and title in _squeezed(text[:40_000])


def locate(finder, work):
    """Find a PDF that shows it is this work. Returns (found, tried)."""
    tried = []
    for via, url in finder.candidates(work):
        try:
            data = download(url)
            if shows(work, ps.text_of(data, "application/pdf")):
                return {"via": via, "url": url, "data": data}, tried
            result = "The PDF does not show this title or identifier"
        except ps.SourceError as error:
            result = str(error)
        tried.append({"via": via, "url": url, "result": result})
    return None, tried


# ------------------------------------------------------------------ save


def save(db, content, author_id, work, data, *, library, folder):
    """Parse one PDF and save it as this person's listed work.

    A content token saves to its own library. A personal account saves to the
    shared catalogue, where every account that saves the DOI reads the same
    index. The parse is kept under the folder until the upload succeeds, so a
    failed upload costs no second parse.
    """
    manager, name = library
    doi, digest = doi_of(work), hashlib.sha256(data).hexdigest()
    key = "work-" + hashlib.sha256(key_of(work).encode()).hexdigest()[:24]
    job = Path(folder) / "work" / key
    job.mkdir(mode=0o700, parents=True, exist_ok=True)
    pdf, bundle = job / "input.pdf", job / "bundle"
    write_private(pdf, data)
    if os.path.lexists(bundle):
        try:
            article.validate_bundle(bundle, source=pdf)
        except (ValueError, OSError):
            shutil.rmtree(bundle)
    ids = work.get("ids") or {}
    paper = {"title": work["title"], "doi": doi}
    for field, value in (
        ("year", work.get("year")),
        ("journal", work.get("venue")),
        ("arxiv_id", ids.get("arxiv")),
        ("bibcode", ids.get("bibcode")),
        ("openalex_id", ids.get("openalex")),
    ):
        if value:
            paper[field] = value
    item = {"manager": manager, "library": name, "key": key, "version": 1}
    source = {**item, "attachment_key": "pdf-" + digest[:16], "doi": doi}
    shared = getattr(content, "private", False)
    try:
        if shared:
            # The account saves the reference first. The catalogue then tells
            # whether this DOI already has an index, and no PDF is parsed twice.
            entry = content.import_paper({**paper, "external": item})["id"]
            plan = content.import_pdf(
                pdf, bundle, {**source, "paper_id": entry}, allow_provider=True
            )
            if plan["status"] not in ("embedding", "ready"):
                raise ValueError(
                    "Another client is parsing this article. Try again later"
                )
        elif not os.path.lexists(bundle):
            article.parse_pdf(pdf, bundle, allow_provider=True, expected_sha256=digest)
    except article.ProviderUnavailable:
        raise
    except article.ArticleError:
        if os.path.lexists(bundle):
            raise Partial(str(bundle)) from None
        raise
    paper_id = db.import_paper(paper if shared else {**paper, "external": item})["id"]
    # The authorship is only suggested. A curator confirms it.
    if db.import_known_work(author_id, work["id"])["paper_id"] != paper_id:
        raise ValueError(
            "The work's identifiers belong to two papers. Merge them first"
        )
    if shared:
        saved = {"entry_id": entry, "parse_id": plan["parse_id"]}
        saved["ready"] = plan["status"] == "ready"
    else:
        parse = content.upload(
            bundle, {**source, "paper_id": paper_id}, pdf=pdf, expected_sha256=digest
        )
        saved = {"parse_id": parse["id"], "ready": parse["ready"]}
    shutil.rmtree(job, ignore_errors=True)
    return {"paper_id": paper_id, **saved}


# ------------------------------------------------------------------ record


def _previous(path):
    try:
        saved = json.loads(Path(path).read_text(encoding="utf-8"))
        if saved["format"] != FORMAT:
            return {}
        return {entry["key"]: entry for entry in saved["works"]}
    except (OSError, ValueError, KeyError, TypeError):
        return {}


def _fresh(entry, today):
    try:
        age = (today - date.fromisoformat(entry["checked"])).days
    except (KeyError, TypeError, ValueError):
        return False
    settled = entry.get("status") in ("not_found", "no_identifier", "partial")
    return settled and not entry.get("incomplete") and 0 <= age < RECHECK_DAYS


def fetch_missing(
    db,
    author_id,
    folder,
    *,
    content=None,
    library=None,
    limit=20,
    again=False,
    abstracts=False,
    finder=None,
    today=None,
):
    """Index a person's missing works from open copies and record the rest.

    Without a content client nothing is parsed or saved: the open copies found
    are only listed. A content token saves to the library it is granted. A
    personal account saves to the shared catalogue. A work that was looked for
    in the last 30 days is not looked for again unless asked. Conference
    abstracts are recorded and left alone unless asked for.
    """
    if content is not None and getattr(content, "private", False) and not library:
        library = CATALOGUE_SOURCE
    if content is not None and (
        not library or library[0] == "zotero" or not all(library)
    ):
        raise ValueError(
            "Name a content library that is not a Zotero library. "
            "A Zotero library receives its PDFs from Zotero"
        )
    today, finder = today or date.today(), finder or Finder()
    folder = Path(folder)
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = folder / f"{author_id}.json"
    previous = _previous(path)
    person = db.profile(author_id)["author"]
    # A work whose save failed has a record by now, so it is no longer listed
    # as missing. It stays in scope until it is indexed.
    failed = {key for key, entry in previous.items() if entry.get("status") == "failed"}
    missing = [
        w
        for w in db.known_works(author_id)["works"]
        if w["state"] == "missing" or key_of(w) in failed
    ]
    entries, indexed, examined, stopped = [], [], 0, None

    def write():
        record = {
            "format": FORMAT,
            "author": {k: person.get(k) for k in ("id", "name", "orcid")},
            "updated": today.isoformat(),
            "works": entries,
        }
        write_private(
            path, json.dumps(record, indent=1, ensure_ascii=False).encode() + b"\n"
        )

    try:
        for work in missing:
            key = key_of(work)
            entry = {
                "key": key,
                "ids": work.get("ids") or {},
                **{k: work.get(k) for k in ("title", "year", "venue")},
            }
            old = previous.get(key)
            if not abstracts and is_abstract(work):
                entry.update(
                    status="abstract", reason="A conference abstract. Not looked for"
                )
                entries.append(entry)
                continue
            if (
                stopped
                or examined >= limit
                or (old and not again and _fresh(old, today))
            ):
                # Carried over as it was. A work not reached yet is marked so.
                entry.update(
                    {k: old[k] for k in _KEPT if k in old}
                    if old
                    else {"status": "not_checked"}
                )
                entries.append(entry)
                continue
            examined += 1
            entry["checked"] = today.isoformat()
            if not doi_of(work) or not work.get("title"):
                entry.update(
                    status="no_identifier",
                    reason="No title, or neither a DOI nor an arXiv ID. The library "
                    "indexes an article by one of them",
                )
                entries.append(entry)
                continue
            found, tried = locate(finder, work)
            if tried:
                entry["tried"] = tried
            if not found:
                entry.update(status="not_found", reason="No open copy was found")
                if finder.closed:
                    # A lookup service stopped answering, so this is not the last word.
                    entry["incomplete"] = sorted(finder.closed)
                entries.append(entry)
                continue
            entry["found"] = {"via": found["via"], "url": found["url"]}
            if content is None:
                entry.update(
                    status="found", reason="An open copy exists. It was not parsed"
                )
                entries.append(entry)
                continue
            try:
                saved = save(
                    db,
                    content,
                    author_id,
                    work,
                    found["data"],
                    library=library,
                    folder=folder,
                )
            except article.ProviderUnavailable as error:
                # The parser's account is the problem, not this paper. Stop here.
                stopped = str(error)
                entry.update(
                    status="found", reason="An open copy exists. It was not parsed"
                )
            except Partial as error:
                entry.update(
                    status="partial",
                    reason="The parse is incomplete. Repair it with `fridica-scholar repair`",
                    bundle=str(error),
                )
            except (LibraryError, ValueError, OSError) as error:
                entry.update(status="failed", reason=str(error))
            else:
                indexed.append({**entry, **saved})
                continue
            entries.append(entry)
    finally:
        write()
    counts = {}
    for entry in entries:
        counts[entry["status"]] = counts.get(entry["status"], 0) + 1
    result = {
        "author_id": author_id,
        "file": str(path),
        "services": finder.services(),
        "missing": len(missing),
        "examined": examined,
        "indexed": indexed,
        "recorded": counts,
    }
    if stopped:
        result["stopped"] = stopped
    return result
