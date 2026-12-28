"""Read UTF-8 RIS reference exports without following links or opening attachments."""

import hashlib
import json
import re
from pathlib import Path

from . import _native


def _paper(fields, stream, version):
    def first(*names):
        return next((v for name in names for v in fields.get(name, ()) if v), None)

    title = first("TI", "T1", "CT")
    if not title:
        raise ValueError("Missing RIS title")
    paper = {"title": title}
    if raw := first("DO"):
        doi = _native.publication_doi(raw)
        if not doi or any(_native.publication_doi(v) != doi for v in fields["DO"]):
            raise ValueError("Invalid or conflicting RIS DOI")
        paper["doi"] = doi
    if year := re.match(r"(\d{4})\b", first("PY", "Y1", "DA") or ""):
        paper["year"] = int(year[1])
    if journal := first("JF", "JO", "T2", "JA"):
        paper["journal"] = journal
    if authors := fields.get("AU") or fields.get("A1"):
        paper["contributors"] = [{"name": name} for name in authors if name]
    # SN may also identify a book. Send only ISSN-shaped claims.
    issns = [v for v in fields.get("SN", ()) if re.fullmatch(r"\d{4}-?\d{3}[\dXx]", v)]
    if issns:
        paper["issns"] = issns
    # Never use a path or row number as a key. Reordering the export has
    # no effect, and a changed anonymous reference becomes a new observation.
    identity = next(((k, first(k)) for k in ("ID", "AN") if first(k)), None)
    if identity is None and "doi" in paper:
        identity = ("doi", paper["doi"])
    key = hashlib.sha256(json.dumps(identity or paper, sort_keys=True).encode()).hexdigest()
    paper["external"] = {
        "manager": "ris",
        "library": stream,
        "key": key,
        "version": version,
    }
    if "KW" in fields:
        paper["external"]["tags"] = sorted({v for v in fields["KW"] if v})
    return paper


def records(path: Path, stream: str, version: int) -> list[dict]:
    """Validate a complete export before beginning any remote sync."""
    if not stream.strip() or len(stream) > 512 or type(version) is not int or version < 0:
        raise ValueError("Specify a stable stream and nonnegative version")
    fields, papers = {}, {}
    previous = None
    with path.open(encoding="utf-8-sig") as source:
        for number, line in enumerate(source, 1):
            if not line.strip():
                continue
            if not (match := re.fullmatch(r"([A-Z0-9]{2})\s+-\s*(.*)", line.rstrip())):
                if previous and line.startswith((" ", "\t")):
                    fields[previous][-1] += " " + line.strip()
                    continue
                raise ValueError(f"Invalid RIS field at line {number}")
            tag, value = match.groups()
            if (tag == "TY") != (not fields):
                raise ValueError(f"Expected one TY per RIS record at line {number}")
            if tag == "ER":
                paper = _paper(fields, stream.strip(), version)
                key = paper["external"]["key"]
                if papers.setdefault(key, paper) != paper:
                    raise ValueError(f"Conflicting RIS source identity at line {number}")
                fields, previous = {}, None
            else:
                fields.setdefault(tag, []).append(value.strip())
                previous = tag
    if fields or not papers:
        raise ValueError("Expected complete RIS records ending with ER")
    return list(papers.values())
