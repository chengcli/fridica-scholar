"""Local jobs and read-only desktop API checks on the exporting workstation."""

import hashlib
import json
import os
import re
import sys
import tempfile
from contextlib import contextmanager
from http.client import HTTPConnection, HTTPException
from pathlib import Path

from . import _native, article
from .article import _MAX_BYTES, _read

JOBS = "fridica-scholar-jobs"


class MissingDOI(ValueError):
    """The live Zotero parent is ineligible for indexing."""


class IncompletePDF(ValueError):
    """A verified attachment is much shorter than its publication page range."""

    def __init__(self, warning):
        self.warning = warning
        super().__init__(
            f"Likely incomplete PDF ({warning['actual']} of {warning['expected']} pages). "
            "Replace the PDF or correct the page range in Zotero, then export again."
        )


def _page_count(content):
    try:
        return len(article._pdf(content))
    except ImportError:
        raise article.MissingPDFSupport("Install fridica-scholar[pdf] to inspect PDFs") from None


def page_shortfall(pages, content, *, actual=None):
    """Mirror the plugin's conservative test using the exported PDF's actual length."""
    if not isinstance(pages, str):
        return None
    match = re.fullmatch(
        r"([a-z]?)([0-9]{1,6})\s*[-–—]\s*\1([0-9]{1,6})", pages.strip(), re.IGNORECASE
    )
    if not match or not int(match[2]):
        return None
    expected = int(match[3]) - int(match[2]) + 1
    if expected < 4:
        return None
    if actual is None:
        actual = _page_count(content)
    if actual * 2 <= expected and expected - actual >= 3:
        return actual, expected
    return None


def job_folders():
    """Find the Scholar jobs directory in each standard Zotero profile."""
    if sys.platform == "darwin":
        profiles = Path.home() / "Library/Application Support/Zotero/Profiles"
    elif os.name == "nt":
        profiles = Path(os.environ["APPDATA"]) / "Zotero/Zotero/Profiles"
    else:
        profiles = Path.home() / ".zotero/zotero"
    return [
        p
        for p in profiles.glob(f"*/{JOBS}")
        if p.is_dir() and not p.is_symlink() and not p.parent.is_symlink()
    ]


def pending_job():
    """Never pick an arbitrary PDF when more than one job is pending."""
    pending = [
        p
        for folder in job_folders()
        for p in folder.glob("scholar-*")
        if p.is_dir() and (p / "source.json").is_file() and not (p / "indexed.json").exists()
    ]
    if len(pending) != 1:
        raise ValueError(f"Found {len(pending)} pending jobs. Supply one job path from Zotero.")
    return pending[0]


def write_private(path, data):
    """Atomically publish owner-only files while the plugin or a reader is polling."""
    tmp = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
            tmp = Path(f.name)
            f.write(data)
        os.replace(tmp, path)
    finally:
        if tmp is not None:
            tmp.unlink(missing_ok=True)


def _write_json(path, data):
    write_private(path, json.dumps(data).encode())


@contextmanager
def record_pdf_warning(job):
    """Persist a failed source check only inside a validated managed job."""
    try:
        yield
    except IncompletePDF as exc:
        if not job.is_symlink() and not job.parent.is_symlink():
            path = job / "pdf-warning.json"
            if os.path.lexists(path):
                try:
                    old = json.loads(_read(path, 64 * 1024))
                    if not isinstance(old, dict) or old.keys() != exc.warning.keys():
                        raise ValueError
                except (ValueError, OSError, RecursionError):
                    raise exc from None
            _write_json(path, exc.warning)
        raise


def notify_indexed(job, source, sha256, *, parse_id, reused=False):
    notice = {"source": source, "source_sha256": sha256}
    _write_json(job.parent / f"{job.name}.indexed.json", notice)
    receipt = {"parse_id": parse_id, "source_sha256": sha256}
    if reused:
        receipt["reused"] = True
    _write_json(job / "indexed.json", receipt)


def _item(library, key):
    # Never follow a URL supplied by the export or by a Zotero response.
    # Scholar credentials must not be sent to the desktop API.
    http = HTTPConnection("127.0.0.1", 23119, timeout=15)
    try:
        http.request("GET", f"/api/{library}/items/{key}", headers={"Zotero-API-Version": "3"})
        response = http.getresponse()
        if response.status != 200:
            raise ValueError(f"Zotero returned HTTP {response.status}. Check the library and item.")
        raw = response.read(1024 * 1024 + 1)
        if len(raw) > 1024 * 1024:
            raise ValueError("Oversized Zotero item response")
        return json.loads(raw)
    except (OSError, HTTPException, json.JSONDecodeError, UnicodeError) as exc:
        raise ValueError("Cannot read Zotero. Open Zotero and enable its local API.") from exc
    finally:
        http.close()


def _record(library, key):
    item = _item(library, key)
    data = item["data"]
    version = item["version"]
    if (
        item["key"] != key
        or data["key"] != key
        or item["library"]["type"] + "s/" + str(item["library"]["id"]) != library
        or type(version) is not int
        or version < 0
        or type(data["version"]) is not int
        or version != data["version"]
        or data.get("deleted")
        or data.get("inTrash")
    ):
        raise ValueError("Zotero item identity or revision changed. Export the PDF again.")
    return data


def validate_parent(library, key, *, allow_local=False):
    if not (
        re.fullmatch(r"(users|groups)/[1-9][0-9]*", library)
        or (allow_local and re.fullmatch(r"local/[A-Za-z0-9]+", library))
    ):
        raise ValueError("Invalid Zotero library for this operation")
    if not re.fullmatch(r"[A-Z0-9]{8}", key):
        raise ValueError("Invalid Zotero item key")


def validate_identity(source, *, allow_local=False):
    """Check the library and keys without contacting the desktop API."""
    if source["manager"] != "zotero":
        raise ValueError("Invalid Zotero library for this operation")
    validate_parent(source["library"], source["key"], allow_local=allow_local)
    if not re.fullmatch(r"[A-Z0-9]{8}", source["attachment_key"]):
        raise ValueError("Invalid Zotero item key")


def validate_pdf_range(source):
    """Check the local link between a Zotero attachment and one paper inside it."""
    validate_identity(source, allow_local=True)
    span = source["pdf_range"]
    pages = {"first", "last", "total"}
    digests = {"original_sha256": 64, "original_md5": 32, "excerpt_sha256": 64}
    if (
        not isinstance(span, dict)
        or span.keys() != pages | digests.keys()
        or not all(type(span[k]) is int for k in pages)
        or not 1 <= span["first"] <= span["last"] <= span["total"] <= article._MAX_PAGES
        or (span["first"] == 1 and span["last"] == span["total"])
        or not all(
            isinstance(span[k], str)
            and len(span[k]) == length
            and re.fullmatch("[0-9a-f]+", span[k])
            for k, length in digests.items()
        )
        or span["original_sha256"] == span["excerpt_sha256"]
        or not isinstance(source.get("doi"), str)
        or _native.publication_doi(source["doi"]) != source["doi"]
        or not all(
            type(v) is int and 0 <= v < 2**53
            for v in (source.get("version"), source.get("client_version", 0))
        )
        or source["key"] == source["attachment_key"]
    ):
        raise ValueError("Invalid Zotero PDF range or source binding")


def check_excerpt(source, sha256, page_count=None):
    """Bind even offline and resumed jobs to the exported pages."""
    if "pdf_range" in source:
        span = source["pdf_range"]
        if sha256 != span["excerpt_sha256"]:
            raise ValueError("PDF excerpt digest does not match the Zotero export")
        if page_count is not None and page_count != span["last"] - span["first"] + 1:
            raise ValueError("PDF excerpt page count does not match the Zotero range")


def read_export(source, pdf, expected_sha256):
    """Inspect excerpt geometry on the caller thread before parsing."""
    if pdf is None:
        raise ValueError("Supply --pdf to verify the Zotero attachment.")
    content = _read(Path(pdf), _MAX_BYTES)
    if expected_sha256 is None and "pdf_range" not in source:
        return content, None
    digest = hashlib.sha256(content).hexdigest()
    if expected_sha256 is not None and digest != expected_sha256:
        raise ValueError("Exported PDF changed during validation.")
    if "pdf_range" in source:
        count = _page_count(content)
        check_excerpt(source, digest, count)
        return content, count
    return content, None


def check_source(source, pdf, *, expected_sha256=None, require_doi=False):
    """Verify identity and file contents without changing the exported sync version."""
    validate_identity(source)
    library = source["library"]
    if "pdf_range" in source:
        validate_pdf_range(source)
    content, page_count = read_export(source, pdf, expected_sha256)
    # Zotero exposes a file checksum under data.md5. Use it only for comparison
    # with the desktop copy. The bundle and the server still use SHA-256.
    checksum = (
        source["pdf_range"]["original_md5"]
        if "pdf_range" in source
        else hashlib.md5(content, usedforsecurity=False).hexdigest()
    )
    try:
        parent = _record(library, source["key"])
        attachment = _record(library, source["attachment_key"])
        if (
            parent["itemType"] in ("attachment", "note", "annotation")
            or attachment["itemType"] != "attachment"
            or attachment.get("parentItem") != source["key"]
            or attachment.get("linkMode") not in ("imported_file", "imported_url")
            or attachment.get("contentType") != "application/pdf"
        ):
            raise ValueError("Zotero PDF or parent changed. Export the PDF again.")
        if attachment.get("md5") != checksum:
            raise ValueError("Zotero PDF differs or is unavailable. Export the PDF again.")
        local = attachment["version"]
    except (TypeError, KeyError, AttributeError) as exc:
        raise ValueError("Invalid Zotero item response") from exc
    # An older export has no client counter. Its synced version is never a
    # substitute, even if it happens to equal the local response's version.
    if "client_version" in source and source["client_version"] != local:
        raise ValueError("Zotero client version changed. Review and export the PDF again.")
    if require_doi or "doi" in source:
        doi = _native.publication_doi(parent.get("DOI") or "")
        if not doi and ("doi_origin" not in source or "arxiv_doi" in source):
            raise MissingDOI("Connect to Scholar and rescan the paper to resolve its DOI.")
        if doi and "doi" in source and doi != source.get("arxiv_doi", source["doi"]):
            raise ValueError("Zotero DOI changed. Review and export the PDF again.")
    if require_doi and (counts := page_shortfall(parent.get("pages"), content, actual=page_count)):
        actual, expected = counts
        title = parent.get("title")
        raise IncompletePDF(
            {
                "source": source,
                "source_sha256": expected_sha256 or hashlib.sha256(content).hexdigest(),
                "title": title.strip()[:1000] if isinstance(title, str) else "",
                "pages": "".join(parent["pages"].split()),
                "actual": actual,
                "expected": expected,
            }
        )
    return {
        "synced_version": source["version"],
        "local_api_version": local,
        "client_version_checked": "client_version" in source,
        "pdf_matches": True,
    }
