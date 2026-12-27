"""Represent scientific uncertainty without proposing new primary transcriptions."""

from copy import deepcopy

from .article import _require


def targets(doc):
    """Only intact regions with interpretive questions are eligible."""
    allowed = {
        "figure": {"visual", "unreadable"},
        "equation": {"math", "unreadable", "visual"},
    }
    return [
        b["id"]
        for p in doc["pages"]
        for b in p["blocks"]
        if b["issues"]
        and p["raster"]
        and set(b["issues"]) <= allowed.get(b["content"]["kind"], set())
    ]


def _isolate(block, attributes):
    """Move disputed fields out of the primary transcription, never insert a guess."""
    content = block["content"]
    uncertain = {a["name"] for a in attributes if a["status"] in ("unknown", "inferred")}
    _require(uncertain, "Uncertainty must identify an unresolved attribute")
    if content["kind"] == "equation":
        # A single disputed operator invalidates both representations.
        _require({"text", "latex"} <= uncertain, "Expected both equation representations")
        content.update(text=None, latex=None)
        if "label" in uncertain:
            content["label"] = None
    else:
        # One-based positions refer to the original extraction. An unrelated
        # uncertainty must never remove a visible label, caption or legend.
        labels = content["labels"]
        removed = {
            a["name"]
            for a in block.get("attributes", [])
            if a["name"].startswith("label.") and a["status"] in ("unknown", "inferred")
        }
        # On a retry, the filtered labels have already closed the gaps.
        # Preserve the original numbering so label.2 cannot remove a second label.
        slots = [f"label.{n}" for n in range(1, len(labels) + len(removed) + 1)]
        disputed = {name for name in uncertain if name.startswith("label.")}
        _require(removed <= disputed <= set(slots), "Unknown or omitted figure label")
        visible = (name for name in slots if name not in removed)
        content["labels"] = [
            text for name, text in zip(visible, labels, strict=True) if name not in disputed
        ]
        for name in ("caption", "description"):
            if name in uncertain:
                content[name] = None
    block.update(attributes=attributes, method="manual", issues=[])


def propose(doc, assessments, requested):
    """Limit a proposal to named fields on the selected evidence rectangles."""
    candidate = deepcopy(doc)
    edits = {r["block_id"]: r["attributes"] for r in assessments}
    _require(
        len(edits) == len(assessments) and edits.keys() <= set(requested) <= set(targets(doc)),
        "Invalid uncertainty targets",
    )
    changes = {}
    for page in candidate["pages"]:
        covered = set()
        for block in page["blocks"]:
            ident = block["id"]
            if ident not in edits:
                continue
            covered.update(block["issues"])
            changes[ident] = {
                "original": deepcopy(block["content"]),
                "original_issues": block["issues"],
                "page": page["number"],
                "original_bbox_pt": block["bbox_pt"],
                "attributes": edits[ident],
            }
            if "attributes" in block:
                changes[ident]["original_attributes"] = block["attributes"]
            _isolate(block, edits[ident])
        if covered:
            remaining = {issue for b in page["blocks"] for issue in b["issues"]}
            page["issues"] = [i for i in page["issues"] if i not in covered - remaining]
            if not page["issues"]:
                page["state"] = "ok"
    return candidate, changes
