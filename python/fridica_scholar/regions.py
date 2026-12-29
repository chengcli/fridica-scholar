"""Bounded publisher checks and shared removal of verified non-article regions."""

from copy import deepcopy

from .article import _require

PROMPT = "classify-margin.md"
OMITTED = "fridica-scholar/audited-publisher-exclusion"
_SHORT_TEXT = 160


def linked(doc):
    protected = set()
    for page in doc["pages"]:
        for block in page["blocks"]:
            if "continues" in block:
                protected.update((block["id"], block["continues"]))
            for attr in block.get("attributes", []):
                protected.update(attr["sources"])
    return protected


def _margin_text(block, page):
    content = block["content"]
    if content["kind"] != "text" or content["role"] not in ("header", "footer", "other"):
        return False
    left, top, right, bottom = block["bbox_pt"]
    height = page["height_pt"]
    size = len(content["text"])
    if size <= _SHORT_TEXT:
        return bottom <= height * 0.22 or top >= height * 0.85

    # A miniature journal cover can contain an entire editorial board.
    # Send dense print only from a small box wholly above the article title.
    return (
        size <= 2048
        and content["role"] != "footer"
        and bottom <= height * 0.22
        and bottom - top <= height * 0.16
        and right - left <= page["width_pt"] * 0.25
        and bottom <= min(
            (b["bbox_pt"][1] for b in page["blocks"] if b["content"].get("role") == "title"),
            default=0,
        )
    )


def targets(doc):
    """Select isolated margin text for classification, never for automatic deletion."""
    protected = linked(doc)
    selected = []
    for page in doc["pages"]:
        if not page["raster"] or page["state"] == "failed":
            continue
        for block in page["blocks"]:
            if (
                block["issues"]
                and set(block["issues"]) <= {"visual", "unreadable", "geometry", "order"}
                and block["id"] not in protected
                and "attributes" not in block
                and _margin_text(block, page)
            ):
                selected.append(block["id"])
    return selected[:64]


def retry_key(doc):
    """Prior margin checks did not examine dense cover thumbnails."""
    candidates = set(targets(doc))
    if not candidates:
        return None
    for page in doc["pages"]:
        for block in page["blocks"]:
            if block["id"] in candidates and len(block["content"]["text"]) > _SHORT_TEXT:
                return "cover"
    return "margin"


def proposed(reply, candidates):
    edits = {}
    for row in reply["exclusions"]:
        ident, reason = row["block_id"], row["reason"].strip()
        _require(
            ident in candidates and ident not in edits and 0 < len(reason) <= 512,
            "Invalid publisher exclusion",
        )
        edits[ident] = {"outside_article": reason}
    return edits


def omit(doc, ignore, marker):
    """Leave out pages (p3) and regions (p3b2) verified as outside the article."""
    if not ignore:
        return doc
    clean = deepcopy(doc)
    left = set(ignore)
    renamed = {}
    for page in clean["pages"]:
        number = page["number"]
        whole = f"p{number}" in left
        left.discard(f"p{number}")
        kept, covered = [], set()
        for block in page["blocks"]:
            covered.update(block["issues"])
            drop = whole or block["id"] in left
            left.discard(block["id"])
            renamed[block["id"]] = None if drop else f"p{number}b{len(kept) + 1}"
            if not drop:
                kept.append(block)
        if whole:
            _require(page["raster"], "A failed page needs a new extraction")
            page.update(blocks=[], issues=[], state="blank")
        elif len(kept) < len(page["blocks"]):
            # An issue the page carries on its own stays until the reviewer ignores the page.
            remaining = {issue for block in kept for issue in block["issues"]}
            page["blocks"] = kept
            page["issues"] = [i for i in page["issues"] if i in remaining or i not in covered]
            if not page["issues"]:
                page["state"] = "ok" if kept else "blank"
    _require(not left, "Unknown region")
    for page in clean["pages"]:
        for block in page["blocks"]:
            block["id"] = renamed[block["id"]]
            if "continues" in block:
                block["continues"] = renamed.get(block["continues"])
                if block["continues"] is None:
                    del block["continues"]
            for attribute in block.get("attributes", []):
                attribute["sources"] = [renamed[s] for s in attribute["sources"] if renamed.get(s)]
                _require(
                    attribute["sources"] or attribute["status"] == "unknown",
                    "Ignored content is evidence for a retained region",
                )
    tools = clean["producer"]["tools"]
    if marker not in tools:
        tools.append(marker)
    return clean
