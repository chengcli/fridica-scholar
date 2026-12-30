"""Bounded, independent agent passes over a verified local article bundle."""

import hashlib
import json
import tempfile
from collections import Counter
from copy import deepcopy
from dataclasses import dataclass, field
from pathlib import Path

from . import article, prose, regions, table_repair, uncertainty
from .article import (
    _MAX_BYTES,
    _MAX_FILE,
    _document,
    _read,
    _require,
    _resource,
)

_RECOVERABLE = {"unreadable", "math", "table", "visual"}
_SECTIONS = "recover-sections.md"
_UNDERSTAND = "understand.md"
_MAX_ASSESSMENTS = 64
_SCREENSHOT_PASSES = (_SECTIONS, prose.PROOFREAD)
_RECOVERY = (regions.PROMPT, "recover-text.md", "recover-visual.md", *_SCREENSHOT_PASSES, prose.PROMPT)
_DAMAGED = "[damaged reference]"
_FAILURES = (ValueError, OSError, OverflowError, RecursionError)
_PENDING = "fridica-scholar/audit-pending"
_LAYOUT = {"geometry", "order", "visual"}
_VERIFIED = "fridica-scholar/verified-layout"


def _digest(data):
    return hashlib.sha256(data).hexdigest()


def _encode(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode()


@dataclass(frozen=True)
class Revision:
    """Bind the result to the initial manifest, including every original page digest."""

    original: str
    document: bytes
    partial: bool

    def apply(self, clean):
        path = clean / "out/document.json"
        _require(
            _digest(_read(path, _MAX_FILE)) == self.original,
            "Parse changed during audit",
        )
        if _digest(self.document) == self.original:
            return False
        receipt = {
            "status": "partial" if self.partial else "complete",
            "page_count": len(json.loads(self.document)["pages"]),
            "manifest_sha256": _digest(self.document),
            "errors": ["page"] if self.partial else [],
        }
        path.write_bytes(self.document)
        (clean / "receipt.json").write_bytes(_encode(receipt))
        return True


def _focus(doc, data, targets):
    wanted = set(targets)
    blocks = [
        {"page": page["number"], "block": block}
        for page in doc["pages"]
        for block in page["blocks"]
        if block["id"] in wanted
    ]
    return _encode({"manifest_sha256": _digest(data), "targets": blocks})


def _needs_repair_instructions(doc, changes):
    return (
        bool(changes)
        or any(t.startswith("fridica-scholar/") for t in doc["producer"]["tools"])
        or any(
            p["state"] not in ("ok", "blank") or p["issues"]
            or any(
                b["issues"] or "attributes" in b or _has_placeholder(b["content"], _DAMAGED)
                for b in p["blocks"]
            )
            for p in doc["pages"]
        )
    )


def _pass(job, doc, data, prompt, context, timeout, cancel):
    """Each process sees fresh evidence, never a previous agent's scratch files."""
    audit = prompt == "audit-pdf.md"
    result = "audit" if audit else "repair"
    if prompt in _SCREENSHOT_PASSES:
        result = "section-repair"
    elif prompt == prose.PROMPT:
        result = "restoration"
    elif prompt == regions.PROMPT:
        result = "margin"
        data = _encode(
            [
                {"id": b["id"], "content": b["content"]}
                for page in doc["pages"]
                for b in page["blocks"]
                if b["id"] in context
            ]
        )
    elif prompt == _UNDERSTAND:
        result = "understanding"
    with tempfile.TemporaryDirectory(prefix="scholar-layer-") as tmp:
        root = Path(tmp)
        (root / "scratch").mkdir()
        evidence = {}

        def stage(name, value):
            path = root / name
            path.write_bytes(value)
            path.chmod(0o400)
            evidence[path] = (len(value), _digest(value))

        pdf = _read(job / "input.pdf", _MAX_BYTES)
        _require(_digest(pdf) == doc["source_sha256"], "Source PDF digest mismatch")
        stage("input.pdf", pdf)
        del pdf
        stage("document.json", data)
        stage("changes.json" if audit else "targets.json", _encode(context))
        instructions = _resource(prompt)
        if audit and _needs_repair_instructions(doc, context):
            instructions += b"\n" + _resource("audit-repairs.md")
        stage(prompt, instructions)
        for name in ("document.schema.json", result + ".schema.json"):
            stage(name, _resource(name))
        if audit:
            stage("scholar_pdf.py", _resource("scholar_pdf.py"))
        elif prompt != regions.PROMPT:
            # Keep the original manifest available for context and bind the reply
            # to its bytes. Start each repair from only the requested blocks.
            stage("focus.json", _focus(doc, data, context))
        needs_crops = prompt in (*_SCREENSHOT_PASSES, _UNDERSTAND, prose.PROMPT, regions.PROMPT)
        crops = context if needs_crops else []
        technical = set()
        if audit:
            # A displaced box can point at an entirely different line. Give
            # the auditor a fresh render at each proposed location.
            crops = [
                ident
                for ident, change in context.items()
                if "geometry" in change.get("original_issues", [])
                or "proofread" in change
                or "restoration" in change
                or "outside_article" in change
            ]
            # Include technical checks even if an earlier layer proposed the
            # edit or left the grid unchanged. Preserve the existing crop budget.
            for page in doc["pages"]:
                for block in page["blocks"]:
                    ident = block["id"]
                    change = context.get(ident, {})
                    flags = change.get("original_issues", block["issues"])
                    kind = block["content"]["kind"]
                    if page["raster"] and (
                        {"table", "math"} & set(flags) or (change and kind in ("table", "equation"))
                    ):
                        technical.add(ident)
                        if len(crops) < 16 and ident not in crops:
                            crops.append(ident)
        if crops:
            from . import sections

            sections.capture(root, doc, crops, stage, cancel=cancel, technical=technical)
            if prompt == regions.PROMPT:
                # Only the local renderer needs the PDF for this small classification.
                pdf_path = root / "input.pdf"
                pdf_path.unlink()
                del evidence[pdf_path]
            if prompt == _UNDERSTAND:
                from .evidence import capture

                capture(root, doc, crops, stage, cancel=cancel)
        if audit:
            (root / "pages").mkdir()
            for page in doc["pages"]:
                if raster := page["raster"]:
                    # Paths have already passed the ordered page and file checks.
                    image = _read(job / "out" / raster["path"], _MAX_FILE)
                    _require(_digest(image) == raster["sha256"], "Page changed during audit")
                    stage(raster["path"], image)
        article._execute(root, timeout, cancel=cancel, prompt_name=prompt, result=result)
        _require(not (root / "pages").is_symlink(), "Changed audit evidence directory")
        for path, (size, digest) in evidence.items():
            _require(_digest(_read(path, size)) == digest, "Layer changed the evidence")
        report = _document(_read(root / (result + ".json"), _MAX_FILE), result)
        _require(
            report["manifest_sha256"] == _digest(data),
            "Layer checked a different manifest",
        )
        return report


def _recovery_targets(doc, prompt):
    if prompt == regions.PROMPT:
        return regions.targets(doc)
    if prompt in (prose.PROMPT, prose.PROOFREAD):
        eligible = prose.proofreadable if prompt == prose.PROOFREAD else prose.eligible
        return [
            block["id"]
            for page in doc["pages"]
            for block in page["blocks"]
            if eligible(block)
        ]
    return _targets(doc, screenshots=prompt == _SECTIONS)


def _targets(doc, *, screenshots=False):
    allowed = _RECOVERABLE | {"geometry", "order"} if screenshots else _RECOVERABLE
    return [
        block["id"]
        for page in doc["pages"]
        for block in page["blocks"]
        if block["issues"] and "attributes" not in block and set(block["issues"]) <= allowed
    ]


@dataclass
class RecoveryTrace:
    """Track exact findings across the two bounded rounds of an interactive retry."""

    attempts: set = field(default_factory=set)
    failed: bool = False
    audited: bool = False

    def select(self, doc, prompt, targets):
        # A restored repair may need later layers. A new issue or a changed
        # transcription or box must start from the first applicable layer again.
        wanted = set(targets)
        selected = []
        for page in doc["pages"]:
            for block in page["blocks"]:
                ident = block["id"]
                if ident not in wanted:
                    continue
                key = (ident, _digest(_encode(block)), prompt)
                if key not in self.attempts:
                    self.attempts.add(key)
                    selected.append(ident)
        return selected


def _has_placeholder(content, marker="[unreadable]"):
    if isinstance(content, dict):
        return any(_has_placeholder(v, marker) for v in content.values())
    if isinstance(content, list):
        return any(_has_placeholder(v, marker) for v in content)
    return isinstance(content, str) and marker in content.lower()


def _unresolved(block, *, allow_reference_damage):
    content = block["content"]
    if _has_placeholder(content):
        return True
    if not _has_placeholder(content, _DAMAGED):
        return False
    return not (
        allow_reference_damage
        and block["method"] == "manual"
        and content["kind"] == "text"
        and content["role"] == "reference"
        and _DAMAGED in content["text"]
    )


def _flag(page, issue, block=None):
    if page["state"] != "failed":
        page["state"] = "partial"
    for item in (page, block):
        if item is not None and issue not in item["issues"]:
            item["issues"].append(issue)


def _preserves_content(old, new, *, realign=False):
    if old["kind"] != new["kind"]:
        return False
    if old["kind"] == "text":
        return old["role"] == new["role"]
    if old["kind"] == "equation":
        return not old["label"] or bool((new["label"] or "").strip())
    if old["caption"] and not (new["caption"] or "").strip():
        return False
    if old["kind"] == "figure":
        return len(new["labels"]) >= len(old["labels"])

    def grid(table):
        return {
            (
                c["row"],
                c["column"],
                c.get("row_span", 1),
                c.get("column_span", 1),
                c["role"],
            ): c["text"]
            for c in table["cells"]
        }

    before, after = grid(old), grid(new)
    if (
        old["rows"] != new["rows"]
        or old["columns"] != new["columns"]
        or before.keys() != after.keys()
    ):
        return False
    if all(not value or (after[key] or "").strip() for key, value in before.items()):
        return True
    # Moving data into printed blanks can leave formerly occupied slots empty.
    # Allow only a lossless permutation under unchanged headers, before audit.
    return (
        realign
        and old["caption"] == new["caption"]
        and None not in before.values()
        and all(after[k] == v for k, v in before.items() if k[-1] == "header")
        and Counter(before.values()) == Counter(after.values())
    )


def _section_box(block, edit, screenshots):
    box = edit.get("bbox_pt")
    if "geometry" not in block["issues"]:
        _require(box is None, "Unexpected change to a verified box")
        return
    _require(
        screenshots
        and isinstance(box, list)
        and len(box) == 4
        and all(type(x) in (int, float) for x in box),
        "Missing section coordinates",
    )
    # The document schema and _blocks check the bounds on this same page.
    block["bbox_pt"] = box


def _reference_exception(block, content):
    old = block["content"]
    return (
        old["kind"] == "text"
        and old["role"] == "reference"
        and block["issues"] == ["unreadable"]
        and "[unreadable]" in old["text"]
        and content == {**old, "text": old["text"].replace("[unreadable]", _DAMAGED)}
    )


def _propose(doc, repairs, targets, *, screenshots=False, restore=False, proofread=False):
    """Accept only complete content replacements for explicitly flagged blocks."""
    proposed = deepcopy(doc)
    changes = {}
    edits = {r["block_id"]: r for r in repairs}
    _require(
        len(edits) == len(repairs) and edits.keys() <= set(targets),
        "Invalid repair targets",
    )
    previous = {}
    for page in proposed["pages"]:
        covered = {issue for b in page["blocks"] for issue in b["issues"]}
        for block in page["blocks"]:
            ident = block["id"]
            if ident not in edits:
                continue
            edit = edits[ident]
            old = block["content"]
            if restore:
                content, attributes = prose.restore(block, edit["fills"])
                changes[ident] = {"original": old, "restoration": attributes}
                block.update(content=content, attributes=attributes, issues=[], method="mixed")
                continue
            # Verified unchanged content can be referenced without regenerating
            # the whole block. It goes through the same checks and final audit.
            if edit["content_json"] == "=":
                content = deepcopy(old)
                if old["kind"] == "table":
                    _require(complete_table(block), "Cannot verify an incomplete grid")
            else:
                content = json.loads(edit["content_json"], object_pairs_hook=article._object)
            operation = None
            if screenshots and isinstance(content, dict) and "table" in block["issues"]:
                if set(content) == {"corrections"}:
                    content = table_repair.correct_cells(block, content["corrections"])
                elif set(content) in ({"trim_after_row"}, {"paired_column"}):
                    operation = content
                    content = table_repair.rebuild(page, ident, old, operation)
            _require(
                isinstance(content, dict)
                and content.get("kind") == old["kind"]
                and not _has_placeholder(content)
                and (
                    not _has_placeholder(content, _DAMAGED)
                    or (screenshots and _reference_exception(block, content))
                )
                and edit["evidence"].strip(),
                "Unsupported repair",
            )
            if (
                screenshots
                and old["kind"] == "figure"
                and isinstance(content.get("labels"), list)
                and len(content["labels"]) < len(old["labels"])
            ):
                # A proposed deletion needs review. Still let the auditor
                # inspect independent repairs elsewhere in the article.
                continue
            changes[ident] = {"original": old, "evidence": edit["evidence"]}
            if operation:
                changes[ident]["table_operation"] = operation
            if "math" in block["issues"] and not screenshots:
                changes[ident]["original_issues"] = block["issues"]
            if proofread:
                prose.check_proofread(block, content)
                changes[ident]["proofread"] = True
            if screenshots:
                changes[ident].update(
                    page=page["number"],
                    original_bbox_pt=block["bbox_pt"],
                    original_issues=block["issues"],
                )
            if "order" in block["issues"]:
                _require(screenshots and content == old, "Order checks cannot rewrite blocks")
            _section_box(block, edit, screenshots)
            block.update(content=content, issues=[], method="manual" if screenshots else "mixed")
        if covered:
            remaining = {issue for b in page["blocks"] for issue in b["issues"]}
            page["issues"] = [i for i in page["issues"] if i not in covered - remaining]
            if not page["issues"]:
                page["state"] = "ok"
    data = _encode(proposed)
    _require(len(data) <= _MAX_FILE, "Repair exceeds manifest size limit")
    _document(data, "document")
    if restore:
        article._attributes(proposed, data)
    for page in proposed["pages"]:
        article._blocks(page, previous)
        for block in page["blocks"]:
            if change := changes.get(block["id"]):
                if operation := change.get("table_operation"):
                    # Recheck against the final page, including other proposed edits.
                    expected = table_repair.rebuild(page, block["id"], change["original"], operation)
                    _require(expected == block["content"], "Invalid table operation")
                    continue
                _require(
                    _preserves_content(
                        change["original"], block["content"],
                        realign=screenshots and "table" in change.get("original_issues", ()),
                    ),
                    "Repair removed evidence or changed structure",
                )
    return proposed, data, changes


def complete_table(block):
    content = block["content"]
    return (
        content["kind"] == "table"
        and all(c["text"] is not None for c in content["cells"])
        and not _unresolved(block, allow_reference_damage=False)
    )


def contour_figure(block):
    content = block["content"]
    return content["kind"] == "figure" and any(
        "contour" in (text or "").lower()
        for text in (content["caption"], content["description"], *content["labels"])
    )


def _clear_verified(doc, cleared, changes, disputed):
    """Clear only named flags independently checked against intact evidence."""
    if not cleared:
        return
    pages = doc["pages"]
    targets = {}
    seen = set()
    for entry in cleared:
        number, ident, issue = entry["page"], entry["block_id"], entry["issue"]
        _require(
            type(number) is int
            and 1 <= number <= len(pages)
            and number not in disputed
            and (issue in _LAYOUT or (issue == "table" and ident is not None))
            and 0 < len(entry["reason"].strip()) <= 1024,
            "Invalid layout clearance",
        )
        key = number, ident, issue
        _require(key not in seen, "Duplicate layout clearance")
        seen.add(key)
        page = pages[number - 1]
        _require(page["raster"] and page["state"] in ("ok", "partial"), "No page evidence")
        if ident is None:
            _require(
                page["blocks"] and not any(issue in b["issues"] for b in page["blocks"]),
                "A page clearance cannot dismiss a block issue",
            )
            region = page
        else:
            region = next((b for b in page["blocks"] if b["id"] == ident), None)
            _require(
                region
                and (issue != "table" or complete_table(region))
                and not _unresolved(region, allow_reference_damage=True),
                "Invalid layout region",
            )
            if ident in changes:
                # The auditor can mention a flag already resolved by a checked
                # screenshot repair. Acknowledging it must not remove any flags.
                change = changes[ident]
                _require(
                    change.get("page") == number
                    and issue in change.get("original_issues", ())
                    and "outside_article" not in change
                    and not region["issues"],
                    "Clearance does not match the checked repair",
                )
                continue
        _require(page["state"] == "partial" and issue in region["issues"], "Unexpected layout clearance")
        targets[key] = region
    if not targets:
        return
    for (_, _, issue), region in targets.items():
        region["issues"].remove(issue)
    for number, _, issue in targets:
        page = pages[number - 1]
        if issue in page["issues"] and not any(issue in b["issues"] for b in page["blocks"]):
            page["issues"].remove(issue)
        if not page["issues"]:
            page["state"] = "ok"
    tools = doc["producer"]["tools"]
    if _VERIFIED not in tools:
        tools.append(_VERIFIED)


def _audit(report, doc, changes, baseline):
    pages = doc["pages"]
    _require(
        report["source_sha256"] == doc["source_sha256"]
        and sorted(report["checked_pages"]) == list(range(1, len(pages) + 1))
        and sorted(report["checked_repairs"]) == sorted(changes),
        "Auditor did not verify all pages and repairs",
    )
    passed = report["verdict"] == "pass"
    _require(passed == (not report["findings"]), "Inconsistent auditor verdict")
    restored = set()
    for finding in report["findings"]:
        number, ident = finding["page"], finding["block_id"]
        _require(type(number) is int and 1 <= number <= len(pages), "Unknown audit page")
        if number not in restored:
            # Never retain an unverified transcription on a disputed page.
            pages[number - 1] = deepcopy(baseline["pages"][number - 1])
            restored.add(number)
        page = pages[number - 1]
        block = next((b for b in page["blocks"] if b["id"] == ident), None)
        _require(ident is None or block is not None, "Unknown audit block")
        _flag(page, finding["issue"], block)
    _clear_verified(doc, report.get("cleared", []), changes, restored)
    # Audit against stable IDs and original pixels first. A veto restores
    # the whole page. Recheck links made by later assessment passes too.
    omit = {
        block["id"]
        for page in pages
        if page["number"] not in restored
        for block in page["blocks"]
        if "outside_article" in changes.get(block["id"], {})
    }
    if omit:
        _require(not omit.intersection(regions.linked(doc)), "Publisher mark used as evidence")
        clean = regions.omit(doc, omit, regions.OMITTED)
        _require(any(p["blocks"] for p in clean["pages"]), "Cannot omit entire article")
        doc.update(clean)
        pages = doc["pages"]
    _require(not passed or not any(p["issues"] for p in pages), "Unresolved audit issues")
    if restored:
        # A finding may invalidate another page's caption or paragraph citation.
        # Never make the next pass depend on a discredited source.
        article._attributes(doc, _encode(doc))


def _retry_audit(doc):
    # Only remove the tool issue we added ourselves for an unavailable auditor.
    # An extraction failure or an auditor's explicit finding stays on the page.
    first = doc["pages"][0]
    tools = doc["producer"]["tools"]
    if (
        _PENDING in tools
        and first["state"] == "partial"
        and "tool" in first["issues"]
        and not any("tool" in b["issues"] for b in first["blocks"])
    ):
        tools.remove(_PENDING)
        first["issues"].remove("tool")
        if not first["issues"]:
            first["state"] = "ok" if first["blocks"] else "blank"


def _understand(job, doc, data, targets, timeout, cancel, *, trace=None):
    """Only an audited assessment may replace a blocking interpretation issue."""
    changes = {}
    # Keep high-resolution processing bounded even in figure-heavy papers.
    for start in range(0, len(targets), 8):
        selected = targets[start : start + 8]
        try:
            reply = _pass(job, doc, data, _UNDERSTAND, selected, timeout, cancel)
            if not reply["assessments"]:
                continue
            candidate, edits = uncertainty.propose(doc, reply["assessments"], selected)
            encoded = _encode(candidate)
            _require(len(encoded) <= _MAX_FILE, "Assessment exceeds manifest size limit")
            _document(encoded, "document")
            article._attributes(candidate, encoded)
            changes.update(edits)
            doc, data = candidate, encoded
        except article.ProviderUnavailable:
            raise
        except _FAILURES:
            # Missing or malformed assessments leave the original issues intact.
            if trace is not None:
                trace.failed = True
            if cancel is not None and cancel.is_set():
                raise article._stopped("cancelled") from None
    return doc, data, changes


def process(
    job, timeout, cancel, *, resume, sections_only=False, assess_only=False, trace=None,
    recheck=False,
):
    """Run recovery in order and require an independent audit even on first-pass success."""
    original, _ = article._validate(job, None)
    raw = data = _read(job / "out/document.json", _MAX_FILE)
    initial = _digest(data)
    _require(json.loads(data) == original, "Parse changed before audit")
    doc = deepcopy(original)
    if resume:
        _retry_audit(doc)
    for page in doc["pages"]:
        for block in page["blocks"]:
            _require(resume or "attributes" not in block, "Unexpected first-pass assessment")
            if _unresolved(block, allow_reference_damage=resume):
                _flag(page, "unreadable", block)
    if doc != original:
        data = _encode(doc)
    baseline = deepcopy(doc)
    changes = {}
    prompts = (regions.PROMPT, *_SCREENSHOT_PASSES, prose.PROMPT) if sections_only else _RECOVERY
    if recheck:
        prompts = (regions.PROMPT, *_SCREENSHOT_PASSES)
        tables = {
            b["id"] for p in doc["pages"] for b in p["blocks"]
            if "table" in b["issues"] and complete_table(b)
        }
        contours = {
            b["id"] for p in doc["pages"] for b in p["blocks"]
            if b["issues"] and contour_figure(b)
        }
    for prompt in () if assess_only else prompts:
        targets = [i for i in _recovery_targets(doc, prompt) if i not in changes]
        if recheck and prompt == _SECTIONS:
            targets = [i for i in targets if i in tables]
        if trace is not None:
            targets = trace.select(doc, prompt, targets)
        if not targets:
            continue
        try:
            if prompt == regions.PROMPT:
                # Send corroborated banner panels straight to the whole-page auditor.
                changes.update(regions.masthead(doc, targets))
                targets = [i for i in targets if i not in changes]
                for start in range(0, len(targets), 8):
                    batch = targets[start : start + 8]
                    reply = _pass(job, doc, data, prompt, batch, timeout, cancel)
                    changes.update(regions.proposed(reply, batch))
                continue
            reply = _pass(job, doc, data, prompt, targets, timeout, cancel)
            if reply["repairs"]:
                doc, data, new = _propose(
                    doc,
                    reply["repairs"],
                    targets,
                    screenshots=prompt in _SCREENSHOT_PASSES,
                    proofread=prompt == prose.PROOFREAD,
                    restore=prompt == prose.PROMPT,
                )
                changes.update(new)
                if trace is not None and len(new) != len(reply["repairs"]):
                    trace.failed = True
        except article.ProviderUnavailable:
            raise
        except _FAILURES:
            # No edit from a failed attempt is retained. Try the next independent method.
            if trace is not None:
                trace.failed = True
            if cancel is not None and cancel.is_set():
                raise article._stopped("cancelled") from None

    candidates = [
        i for i in uncertainty.targets(doc)
        if i not in changes and (not recheck or i in contours)
    ]
    if trace is not None:
        candidates = trace.select(doc, _UNDERSTAND, candidates)
        if len(candidates) > _MAX_ASSESSMENTS:
            trace.failed = True
    attempted = candidates[:_MAX_ASSESSMENTS]
    doc, data, assessments = _understand(job, doc, data, attempted, timeout, cancel, trace=trace)
    changes.update(assessments)
    try:
        report = _pass(job, doc, data, "audit-pdf.md", changes, timeout, cancel)
        _audit(report, doc, changes, baseline)
        # The auditor can discover an uncertain symbol on a previously clean
        # page. Give new findings one pass, then independently audit all changes.
        remaining = _MAX_ASSESSMENTS - len(attempted)
        fresh = [i for i in uncertainty.targets(doc) if i not in attempted][:remaining]
        if trace is not None:
            # Interactive retries run the full applicable sequence on new
            # findings in a second round, followed by another whole-paper audit.
            trace.audited = True
            if any(f["block_id"] is None for f in report["findings"]):
                # A page-wide issue can share its label with a targeted block.
                trace.failed = True
        elif fresh and not recheck:
            baseline = doc
            doc, data, edits = _understand(job, doc, _encode(doc), fresh, timeout, cancel)
            if edits:
                report = _pass(job, doc, data, "audit-pdf.md", edits, timeout, cancel)
                _audit(report, doc, edits, baseline)
    except article.ProviderUnavailable:
        raise
    except _FAILURES:
        # No unverifiable repair may survive a failed auditor. Keep the original
        # evidence for retry and mark the document-level failure on page one.
        if trace is not None:
            trace.failed = True
        doc = baseline
        tools = doc["producer"]["tools"]
        if "tool" not in doc["pages"][0]["issues"] and _PENDING not in tools:
            tools.append(_PENDING)
        _flag(doc["pages"][0], "tool")
    if cancel is not None and cancel.is_set():
        raise article._stopped("cancelled")
    partial = any(p["issues"] for p in doc["pages"])
    return Revision(initial, raw if doc == original else _encode(doc), partial)
