"""Constrain contextual restoration to short gaps in otherwise legible prose."""

import re
from difflib import SequenceMatcher
from itertools import pairwise

from .article import _require

PROMPT = "restore-prose.md"
PROOFREAD = "proofread-text.md"
_GAP = "[unreadable]"
_MATH = set("0123456789=+−±×÷<>≈≤≥∼^_{}\\$")


def proofreadable(block):
    """An intact but disputed transcription, distinct from an explicit gap."""
    content = block["content"]
    return (
        block["issues"] == ["unreadable"]
        and "attributes" not in block
        and content["kind"] == "text"
        and content["role"] in ("paragraph", "abstract")
        and 0 < len(content["text"]) <= 8000
        and _GAP not in content["text"].lower()
        and "[damaged reference]" not in content["text"].lower()
    )


def check_proofread(block, content):
    """Limit proofreading to small, local glyph corrections."""
    original = block["content"]
    text = content.get("text")
    _require(
        proofreadable(block) and isinstance(text, str) and content == {**original, "text": text}
        and abs(len(text) - len(original["text"])) <= 12,
        "Invalid transcription correction",
    )
    edits = 0
    for tag, a, b, c, d in SequenceMatcher(None, original["text"], text).get_opcodes():
        if tag != "equal":
            delta = original["text"][a:b] + text[c:d]
            edits += max(b - a, d - c)
            _require(delta.isalpha() and edits <= 12, "Expected small letter corrections")


def eligible(block):
    content = block["content"]
    if (
        block["issues"] != ["unreadable"]
        or "attributes" in block
        or content["kind"] != "text"
        or content["role"] not in ("paragraph", "abstract")
    ):
        return False
    parts = content["text"].split(_GAP)
    if not 2 <= len(parts) <= 5 or any(not s.strip() for s in parts[1:-1]):
        return False
    # A marker alone, or a hole in a number or inline formula, needs direct evidence.
    return sum(c.isalpha() for s in parts for c in s) >= 12 and all(
        not _MATH.intersection(left.rstrip()[-1:] + right.lstrip()[:1])
        for left, right in pairwise(parts)
    )


def restore(block, fills):
    """Splice only missing characters. Offsets count Unicode code points in the result."""
    _require(eligible(block), "Ineligible prose restoration")
    content = block["content"]
    first, *tails = content["text"].split(_GAP)
    _require(len(fills) == len(tails), "Incomplete prose restoration")
    text, attributes = first, []
    for fill, tail in zip(fills, tails, strict=True):
        value, reason = fill["text"], fill["reason"]
        _require(
            1 <= len(value) <= 24
            and re.fullmatch(r" ?[A-Za-z]+(?: [A-Za-z]+){0,2} ?", value)
            and reason.strip(),
            "Invalid prose insertion",
        )
        attributes.append(
            {
                "name": f"restoration.{len(text)}",
                "status": "inferred",
                "value": value,
                "sources": [block["id"]],
                "reason": reason,
            }
        )
        text += value + tail
    return {**content, "text": text}, attributes
