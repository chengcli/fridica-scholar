"""Bounded table operations for screenshot recovery, subject to independent audit."""

import re
import unicodedata
from copy import deepcopy

from .article import _require


def correct_cells(block, corrections):
    """Apply a sparse screenshot transcription to the original, fixed grid."""
    old = block["content"]
    _require(
        old["kind"] == "table"
        and "table" in block["issues"]
        and isinstance(corrections, list)
        and 0 < len(corrections) <= len(old["cells"]),
        "Expected table corrections",
    )
    table = deepcopy(old)
    cells = {(c["row"], c["column"]): c for c in table["cells"]}
    for edit in corrections:
        _require(
            isinstance(edit, dict)
            and set(edit) == {"row", "column", "before", "after"}
            and type(edit["row"]) is int
            and type(edit["column"]) is int
            and isinstance(edit["after"], str)
            and edit["before"] != edit["after"],
            "Invalid cell correction",
        )
        cell = cells.pop((edit["row"], edit["column"]), None)
        _require(cell and cell["text"] == edit["before"], "Stale or duplicate cell correction")
        cell["text"] = edit["after"]
    return table


def _joined(text):
    # Preserve signs, punctuation and digits. A wrapped word can break at a cell edge.
    words = re.sub(r"(?<=[a-z])-\s*\n\s*(?=[a-z])", "", unicodedata.normalize("NFKC", text))
    return "".join(words.split())


def _trim(page, ident, table, end):
    _require(type(end) is int and 2 <= end < table["rows"], "Invalid table boundary")
    excess = [c for c in table["cells"] if c["row"] > end]
    excess.sort(key=lambda c: (c["row"], c["column"]))
    _require(
        excess and all(c["role"] == "data" and c["text"] is not None for c in excess),
        "Unverified excess rows",
    )
    # Only a duplicate of consecutive, separately transcribed blocks can be removed.
    # A stacked fraction in the duplicated text can lack the slash in a linear rendering.
    surplus = _joined("\n".join(c["text"] for c in excess))
    _require(len(surplus) >= 100, "Insufficient duplicated prose")
    offset = next(i for i, b in enumerate(page["blocks"]) if b["id"] == ident)
    prose = False
    matched = 0
    for block in page["blocks"][offset + 1 :]:
        c = block["content"]
        if c["kind"] not in ("text", "equation") or not c["text"] or block["issues"]:
            break
        segment = _joined(c["text"] + (c.get("label") or ""))
        if c["kind"] == "text":
            prose |= c["role"] == "paragraph"
        elif not surplus.startswith(segment, matched):
            segment = segment.replace("/", "")
        if not segment or not surplus.startswith(segment, matched):
            break
        matched += len(segment)
        if matched == len(surplus):
            break
    _require(prose and matched == len(surplus), "Table suffix is not duplicated in the article")
    return dict(table, rows=end, cells=[c for c in table["cells"] if c["row"] <= end])


def _pairs(table, column):
    _require(type(column) is int and column == 1, "Expected a leading column of paired values")
    cells = []
    expanded = False
    for cell in table["cells"]:
        span = cell.get("row_span", 1)
        if cell["column"] != column or span == 1 or cell["role"] != "data":
            cells.append(cell)
            continue
        values = (cell["text"] or "").splitlines()
        _require(
            cell.get("column_span", 1) == 1
            and len(values) == span + 1
            and all(re.fullmatch(r"[+−-]?[0-9]+(?:[.][0-9]+)?", v) for v in values),
            "Expected one more printed value than bracketed rows",
        )
        for n in range(span):
            cells.append(
                dict(cell, row=cell["row"] + n, row_span=1, text=f"{values[n]}, {values[n + 1]}")
            )
        expanded = True
    _require(expanded, "No paired values")
    return dict(table, cells=sorted(cells, key=lambda c: (c["row"], c["column"])))


def rebuild(page, ident, table, operation):
    """Derive the only allowed grid from the original cells. No replacement data."""
    _require(table["kind"] == "table", "Expected a table")
    if "paired_column" in operation:
        return _pairs(table, operation["paired_column"])
    return _trim(page, ident, table, operation["trim_after_row"])
