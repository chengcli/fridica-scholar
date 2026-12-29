"""Build a bounded, browser-safe view of validated review evidence."""

import hashlib
import json
import os
from dataclasses import dataclass, field
from itertools import groupby, islice
from operator import itemgetter
from pathlib import Path

from . import article, layers, prose, regions, review_retry

FORMAT = "scholar.review-decision/1"


def record(folder, key):
    path = folder / f"review-decision-{key}.json"
    if not os.path.lexists(path):
        return {
            "version": "0",
            "decision": "open",
            "note": "",
            "queued": False,
            "ignore": [],
            "edit": {},
        }
    # Escaping non-ASCII symbols when saving a decision can triple its UTF-8 size.
    data = json.loads(article._read(path, 32768), object_pairs_hook=article._object)
    if (
        data["format"] != FORMAT
        or data["id"] != key
        or data["decision"] not in ("open", "confirmed", "replace", "retry", "accept", "approve")
        or not isinstance(data["note"], str)
        or not isinstance(data["version"], str)
    ):
        raise ValueError("Invalid saved decision")
    saved = {k: data[k] for k in ("version", "decision", "note")}
    ignore, edit = data.get("ignore", []), data.get("edit", {})
    if (
        not isinstance(ignore, list)
        or not all(isinstance(region, str) for region in ignore)
        or not isinstance(edit, dict)
        or not all(isinstance(text, str) for text in edit.values())
    ):
        raise ValueError("Invalid saved decision")
    # Set only for a request the review session accepted for processing.
    return dict(saved, queued=data.get("queued") is True, ignore=ignore, edit=edit)


def state(folder, case):
    try:
        saved = record(folder, case.key)
    except (ValueError, KeyError, TypeError, OSError, RecursionError):
        return dict(
            case.item,
            group="agent",
            readonly=True,
            version="",
            note="",
            decision="open",
            reason="Unreadable local review decision. The original file has been preserved.",
        )
    item = dict(case.item, **saved)
    decision = saved["decision"]
    if decision == "replace":
        item["reason"] = "On hold for a replacement PDF in Zotero."
    elif decision == "confirmed":
        item.update(group="agent", reason="Source checked. Rescan the item in Zotero.")
    elif decision in ("retry", "accept"):
        item.update(
            group="agent", reason="Request saved. Submit in a provider-enabled review to run it."
        )
    elif decision == "approve":
        item.update(group="agent", reason="Accepted by the reviewer. Preparing it for indexing.")
    return item


_GUIDANCE = {
    "visual": "Check the axes, legend and labels. Unreadable details may be recorded as unknown.",
    "math": "Compare signs, indices, exponents and symbols with the original.",
    "unreadable": "Can you read this region in the original? Look for missing or damaged text.",
    "order": "Check the column order and the continuation of this paragraph.",
    "geometry": "Check whether the highlighted area cuts off text or includes neighboring content.",
    "table": "Compare each row with its headers and units. Check which columns are blank.",
    "tool": "An extraction or audit step did not finish. Retry before indexing.",
    "limit": "The parser did not finish this page. Check the PDF and retry extraction.",
}


def _guidance(issue, page, block=None):
    if issue == "geometry" and block is None:
        if page["raster"] and page["blocks"]:
            return (
                "Check the whole page. The outlines show all detected regions. "
                "Look for clipped text, missing content or boxes that cross columns. "
                "The audit did not identify a specific region."
            )
        return "Check the layout in the original PDF. No region boundaries are available."
    if (
        issue == "unreadable"
        and block
        and block["content"]["kind"] == "text"
        and not layers._has_placeholder(block["content"])
    ):
        return (
            "The parser supplied text but could not verify the entire transcription. "
            "Compare the highlighted text with the extraction, especially symbols and spelling."
        )
    return _GUIDANCE[issue]


def _excerpt(content):
    if content["kind"] == "figure":
        parts = [content["caption"], content["description"], ", ".join(content["labels"])]
    elif content["kind"] == "table":
        parts = [content["caption"]]
        cells = sorted(content["cells"], key=itemgetter("row", "column"))
        for row, entries in groupby(cells, key=itemgetter("row")):
            values = [f"Row {row}"]
            for cell in entries:
                value = cell["text"] if cell["text"] is not None else "[unreadable]"
                values.append(f"C{cell['column']} {value or '[blank]'}")
            parts.append(" · ".join(values))
    else:
        parts = [content.get("text"), content.get("latex")]
    return "\n".join(p for p in parts if p)[:1600]


def _digest(data):
    return hashlib.sha256(data).hexdigest()


@dataclass
class Case:
    key: str
    job: Path
    source: dict
    item: dict
    evidence: dict = field(default_factory=dict)
    manifest: str = ""
    pdf_hash: str = ""
    new_passes: tuple = ()

    @classmethod
    def create(cls, job, source, metadata, zotero_link, revision, *, pdf_hash=""):
        # Keep decisions local to this exact scan or export and its content revision.
        identity = [job.name, source, revision, pdf_hash]
        key = _digest(json.dumps(identity, sort_keys=True).encode())
        item = {
            "id": key,
            "title": metadata[0],
            "doi": metadata[1],
            "zotero": zotero_link,
            "pdf": f"pdf/{key}" if pdf_hash else None,
            "flags": [],
            "eligible": False,
            "acceptable": False,
            "ignorable": False,
            "blockers": [],
            "group": "agent",
            "reason": "Source check pending. No manual review requested.",
            "readonly": False,
        }
        return cls(key, job, source, item, pdf_hash=pdf_hash)

    def flag(self, guidance, issues, *, page=None, block=None, excerpt=""):
        number = page["number"] if page else None
        box = image = None
        outlines = []
        if page and page["raster"]:
            image = f"page/{self.key}/{number}"
            self.evidence[str(number)] = page["raster"]["sha256"]
            dims = [page["width_pt"], page["height_pt"]] * 2
            if block:
                box = [x / d for x, d in zip(block["bbox_pt"], dims)]
            elif "geometry" in issues:
                outlines = [
                    [round(x / d, 6) for x, d in zip(b["bbox_pt"], dims)]
                    for b in page["blocks"]
                ]
        self.item["flags"].append(
            {
                "page": number,
                "block": block["id"] if block else "",
                "kind": block["content"]["kind"] if block else ("page" if page else "source"),
                "issues": issues,
                "guidance": guidance,
                "excerpt": excerpt,
                "text": None,
                "image": image,
                "box": box,
                "outlines": outlines,
            }
        )

    def file(self, number=None):
        # The caller chooses an evidence ID, never a local path.
        if self.job.is_symlink() or self.job.parent.is_symlink():
            raise ValueError("Changed job")
        if number is None:
            if not self.pdf_hash:
                raise KeyError
            expected = self.pdf_hash
            mime = "application/pdf"
            data = article._read(self.job / "input.pdf", article._MAX_BYTES)
        else:
            expected = self.evidence[number]
            folder = self.job
            for part in ("bundle", "out", "pages"):
                folder = folder / part
                if folder.is_symlink():
                    raise ValueError("Changed page folder")
            mime = "image/png"
            data = article._read(folder / f"{int(number):04d}.png", article._MAX_FILE)
        if _digest(data) != expected:
            raise ValueError("Evidence changed. Refresh the list.")
        return mime, data

    def current(self):
        if self.job.is_symlink() or self.job.parent.is_symlink():
            return False
        if not self.pdf_hash:
            return self.item["revision"] == scan_revision(self.job)
        if os.path.lexists(self.job / "indexed.json"):
            return False
        if json.loads(article._read(self.job / "source.json", 65536)) != self.source:
            return False
        if _digest(article._read(self.job / "input.pdf", article._MAX_BYTES)) != self.pdf_hash:
            return False
        if self.manifest:
            bundle = self.job / "bundle"
            if bundle.is_symlink() or (bundle / "out").is_symlink():
                return False
            receipt = json.loads(article._read(bundle / "receipt.json", 65536))
            return (
                receipt["status"] == "partial"
                and receipt["manifest_sha256"] == self.manifest
                and _digest(article._read(bundle / "out/document.json", article._MAX_FILE))
                == self.manifest
            )
        return self.item["revision"] == scan_revision(self.job / "pdf-warning.json")


def scan_revision(path):
    return f"{path.lstat().st_mtime_ns}-{_digest(article._read(path, 65536))}"


def source_case(path, source, title, link, messages, *, pdf_hash=""):
    job = path.parent if pdf_hash else path
    revision = scan_revision(path)
    case = Case.create(
        job, source, (title, source.get("doi", "")), link, revision, pdf_hash=pdf_hash
    )
    case.item["revision"] = revision
    for message in messages:
        case.flag(message, ["source"])
    return case


def article_case(job, source, doc, metadata, link, manifest, *, repaired=False):
    case = Case.create(job, source, metadata, link, manifest, pdf_hash=doc["source_sha256"])
    case.manifest = manifest
    item = case.item
    item.update(group="agent", reason="The parser needs to recheck this extraction.")
    for page in doc["pages"]:
        covered = set()
        for block in page["blocks"]:
            issues = block["issues"]
            if repaired:
                unresolved = [
                    a for a in block.get("attributes", []) if a["status"] in ("unknown", "inferred")
                ]
                if unresolved:
                    detail = "\n".join(
                        f"{a['name']} · {a['status']} · {a['reason']}" for a in unresolved
                    )
                    case.flag(
                        "The audit preserved these uncertainties.",
                        ["uncertainty"],
                        page=page,
                        block=block,
                        excerpt=detail[:1600],
                    )
            elif issues:
                covered.update(issues)
                case.flag(
                    " ".join(_guidance(i, page, block) for i in issues),
                    issues,
                    page=page,
                    block=block,
                    excerpt=_excerpt(block["content"]),
                )
        if remaining := [i for i in page["issues"] if i not in covered]:
            case.flag(" ".join(_guidance(i, page) for i in remaining), remaining, page=page)
        if not page["raster"]:
            item["reimport"] = True
    if repaired:
        if item["flags"]:
            item["group"] = "accepted"
        else:
            case.flag("The repair passed validation and is ready for import.", ["repaired"])
        item.update(readonly=True, reason="Repaired and audited. Awaiting indexing.")
        if review_retry.ACCEPTED in doc["producer"]["tools"]:
            item["reason"] = "Accepted by the reviewer. Awaiting indexing."
    elif item.get("reimport"):
        item["reason"] = "A page image is missing. A fresh extraction is required."
    elif layers._PENDING in doc["producer"]["tools"]:
        item.update(group="agent", reason="The integrity audit needs to run again.")
    else:
        item["eligible"] = review_retry.eligible(doc)
        if review_retry.exhausted(job, case.pdf_hash, manifest, doc):
            _present(
                item,
                doc,
                manifest,
                "Recovery and audit could not resolve all regions. Check the source below.",
            )
    path = review_retry.attempt(job.parent, case.source, case.pdf_hash)
    if (
        item["group"] == "agent"
        and not repaired
        and not item.get("reimport")
        and review_retry.tries(path) >= review_retry.TRIES
    ):
        # Nothing automatic is left to run. A paper must not wait where nobody sees it.
        _present(item, doc, manifest, "Automatic recovery did not finish. Check the source below.")
        # Preserve the manual controls in a session without automatic recovery.
        available = ("prose",) if layers._recovery_targets(doc, prose.PROMPT) else ()
        if margin := regions.retry_key(doc):
            available += (margin,)
        if review_retry.tries(path, new_passes=available) < review_retry.TRIES:
            case.new_passes = available
    if (
        item["group"] == "human"
        and not case.new_passes
        and review_retry.tries(path) >= review_retry.TRIES
        and review_retry.can_recheck(doc)
    ):
        passes = (review_retry.recheck_key(doc),)
        if review_retry.tries(path, new_passes=passes) < review_retry.TRIES:
            case.new_passes = passes
    return case


# What blocks acceptance depends only on the manifest. Work it out once for each.
_blocked = {}


def _present(item, doc, manifest, reason):
    """Give a reviewer what they need to accept, leave out or correct each flagged region."""
    if manifest not in _blocked:
        if len(_blocked) >= 4096:
            _blocked.clear()
        blockers = review_retry.blocking(doc)
        acceptable = review_retry.acceptable(doc, blockers)
        if not acceptable:
            # A document consisting solely of a table cannot be accepted by
            # omitting the table. Probe its structure with the missing cells filled.
            probe = {
                key: "" for page in doc["pages"] for b in page["blocks"]
                for key, _ in islice(review_retry.missing_cells(b), 65)
            }
            acceptable = bool(probe) and review_retry.acceptable(doc, edit=probe)
        _blocked[manifest] = blockers, acceptable
    blockers, acceptable = _blocked[manifest]
    # Offer only missing cells for tables. Other corrections replace a whole field.
    # An equation the parser left unreadable can be corrected from its LaTeX; a figure
    # the parser could not read is offered as its labels, one line per label.
    texts = {}
    flags = {flag["block"]: flag for flag in item["flags"]}
    for page in doc["pages"]:
        for block in page["blocks"]:
            if block["id"] not in flags:
                continue
            content = block["content"]
            kind = content["kind"]
            if kind == "table":
                cells = [
                    {"key": key, "row": cell["row"], "column": cell["column"], "text": cell["text"]}
                    for key, cell in islice(review_retry.missing_cells(block), 65)
                ]
                if len(cells) > 64:
                    flags[block["id"]]["guidance"] = "More than 64 unreadable cells. Request a new extraction."
                elif cells:
                    flags[block["id"]]["cells"] = sorted(cells, key=itemgetter("row", "column"))
                continue
            if kind == "figure":
                labels = content.get("labels") or []
                if any("[unreadable]" in label.lower() for label in labels):
                    value = "\n".join(labels)
                elif "[unreadable]" in (content.get("caption") or "").lower():
                    value = content["caption"]
                else:
                    value = None
            elif kind in ("text", "equation"):
                value = content.get("text") or content.get("latex")
            else:
                value = None
            if value and len(value) <= review_retry.MAX_TEXT:
                texts[block["id"]] = value
    for flag in item["flags"]:
        flag["text"] = texts.get(flag["block"])
    item.update(
        group="human",
        # With blockers, acceptance needs the reviewer to leave those regions out.
        acceptable=acceptable,
        ignorable=True,
        blockers=list(blockers),
        # Lets the page tell a reviewer when leaving more out would leave nothing.
        content={f"p{page['number']}": len(page["blocks"]) for page in doc["pages"] if page["blocks"]},
        reason=reason,
    )
