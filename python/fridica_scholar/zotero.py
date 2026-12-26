"""Local jobs and read-only desktop API checks on the exporting workstation."""

import hashlib
import json
import os
import re
import sys
import tempfile
from http.client import HTTPConnection, HTTPException
from pathlib import Path

from . import _native
from .article import _MAX_BYTES, _read

JOBS = "fridica-scholar-jobs"


class MissingDOI(ValueError):
    """The live Zotero parent is ineligible for indexing."""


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


def notify_indexed(job, source, sha256, *, parse_id):
    notice = {"source": source, "source_sha256": sha256}
    _write_json(job.parent / f"{job.name}.indexed.json", notice)
    _write_json(job / "indexed.json", {"parse_id": parse_id, "source_sha256": sha256})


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


def validate_identity(source, *, allow_local=False):
    """Check the library and keys without contacting the desktop API."""
    library = source["library"]
    if source["manager"] != "zotero" or not (
        re.fullmatch(r"(users|groups)/[1-9][0-9]*", library)
        or (allow_local and re.fullmatch(r"local/[A-Za-z0-9]+", library))
    ):
        raise ValueError("Invalid Zotero library for this operation")
    if not all(re.fullmatch(r"[A-Z0-9]{8}", source[k]) for k in ("key", "attachment_key")):
        raise ValueError("Invalid Zotero item key")


def check_source(source, pdf, *, expected_sha256=None, require_doi=False):
    """Verify identity and file contents without changing the exported sync version."""
    validate_identity(source)
    library = source["library"]
    if pdf is None:
        raise ValueError("Supply --pdf to verify the Zotero attachment.")
    content = _read(Path(pdf), _MAX_BYTES)
    if expected_sha256 is not None and hashlib.sha256(content).hexdigest() != expected_sha256:
        raise ValueError("Exported PDF changed during validation.")
    # Zotero exposes a file checksum under data.md5. Use it only for comparison
    # with the desktop copy. The bundle and the server still use SHA-256.
    checksum = hashlib.md5(content, usedforsecurity=False).hexdigest()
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
    return {
        "synced_version": source["version"],
        "local_api_version": local,
        "client_version_checked": "client_version" in source,
        "pdf_matches": True,
    }
