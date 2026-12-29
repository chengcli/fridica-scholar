"""Run an explicitly requested repair against a private copy of a reviewed parse."""

import hashlib
import json
import os
import shutil
import tempfile
from copy import deepcopy
from pathlib import Path
from uuid import uuid4

from . import article, layers, prose, regions, uncertainty, zotero
from .article import _require

_TRACE = "review-exhaustion.json"
# Recorded in the manifest, so an accepted parse stays distinguishable from an audited one.
ACCEPTED = "fridica-scholar/human-accepted"
IGNORED = "fridica-scholar/human-ignored"
CORRECTED = "fridica-scholar/human-corrected"
MAX_TEXT = 8000
# Names the job a review copy was made from. Only a labelled copy may ever be removed.
_COPY = "copy_of"
# Automatic recovery attempts for one PDF. After these the paper goes to a person.
TRIES = 2


def attempt(folder, source, pdf_hash):
    # A new partial must never start an unbounded chain of provider requests.
    identity = json.dumps([source, pdf_hash], sort_keys=True).encode()
    return folder / f"review-attempt-{hashlib.sha256(identity).hexdigest()}.json"


def replaceable(job):
    """Whether a review session made this job as a copy of another and may remove it.

    An export can carry review-metadata.json too, so that file alone proves nothing.
    Only the label written with a copy counts, and never for a job that a batch names.
    """
    from . import semantic

    try:
        job = semantic._managed_job(job)
        marker = job / "review-metadata.json"
        if (
            not job.is_dir()
            or marker.is_symlink()
            or os.path.lexists(job / "indexed.json")
            or semantic._managed_job(job.parent / _label(marker)) == job
        ):
            return False
        for manifest in job.parent.glob("batch-*.json"):
            # An unreadable manifest could name this job. Then nothing is removed.
            if job in semantic._batch_jobs(manifest):
                return False
        return True
    except (OSError, ValueError, KeyError, TypeError, RecursionError):
        return False


def _label(marker):
    origin = json.loads(article._read(marker, 16 * 1024))[_COPY]
    _require(isinstance(origin, str), "Not a review copy")
    return origin


def retire(job):
    """Remove a review copy that a newer parse of the same PDF has replaced."""
    if not replaceable(job):
        return False
    try:
        # Take it out of the review list in one step, so no half-removed job is read.
        gone = job.with_name(f".retired-{uuid4()}")
        job.rename(gone)
    except OSError:
        return False
    shutil.rmtree(gone, ignore_errors=True)
    return True


def tries(path, *, new_passes=()):
    """Automatic attempts already used. A record from before the count stands for one."""
    if not os.path.lexists(path):
        return 0
    try:
        record = json.loads(article._read(path, 65536))
        used = record.get("tries", 1)
        # Give an old, spent PDF one opportunity to try the new pass. The
        # claim records the capability before work starts, even on a crash.
        if type(used) is int and used == TRIES and set(new_passes).difference(record):
            return TRIES - 1
        return used if type(used) is int and 0 < used < TRIES else TRIES
    except (OSError, ValueError, AttributeError, RecursionError):
        # An unreadable record must not reopen the chain.
        return TRIES


def recheck_key(doc):
    """Give older cases one attempt with the applicable targeted checks."""
    if regions.masthead(doc, regions.targets(doc)):
        return "masthead"
    if layers._recovery_targets(doc, prose.PROOFREAD):
        return "proofread"
    for page in doc["pages"]:
        for block in page["blocks"]:
            if "table" in block["issues"] or (block["issues"] and layers.contour_figure(block)):
                return "grid_or_contour"
    return "layout"


def can_recheck(doc):
    """Exclude missing evidence and scientific gaps outside the supported checks."""
    margins = set(regions.targets(doc))
    for page in doc["pages"]:
        if not page["raster"] or page["state"] == "failed":
            return False
        covered = set()
        for block in page["blocks"]:
            if block["id"] in margins:
                covered.update(block["issues"])
            elif prose.proofreadable(block):
                covered.add("unreadable")
            elif (
                "table" in block["issues"]
                and set(block["issues"]) <= layers._LAYOUT | {"table"}
                and layers.complete_table(block)
            ):
                covered.add("table")
            elif set(block["issues"]) - layers._LAYOUT or layers._unresolved(
                block, allow_reference_damage=True
            ):
                return False
        if set(page["issues"]) - covered - layers._LAYOUT:
            return False
    return any(page["issues"] for page in doc["pages"])


def _required(doc):
    required = layers.RecoveryTrace()
    for prompt in layers._RECOVERY:
        targets = layers._recovery_targets(doc, prompt)
        required.select(doc, prompt, targets)
    required.select(doc, layers._UNDERSTAND, uncertainty.targets(doc))
    return required.attempts


def _evidence(job, source, manifest_sha256, doc):
    """An issue with no applicable recovery pass must stay with the agent."""
    required = _required(doc)
    if not required or layers._PENDING in doc["producer"]["tools"]:
        return None
    supported = {ident for ident, _, _ in required}
    for page in doc["pages"]:
        covered = set()
        for block in page["blocks"]:
            if block["issues"] and block["id"] not in supported:
                return None
            covered.update(block["issues"])
        if page["state"] == "failed" or covered != set(page["issues"]):
            return None
    return layers._encode(
        {
            "format": "scholar.review-exhaustion/1",
            "job": job.name,
            "source": source,
            "source_sha256": doc["source_sha256"],
            "manifest_sha256": manifest_sha256,
            "passes": sorted(required),
            "audit": "audit-pdf.md",
        }
    )


def exhausted(job, source_sha256, manifest_sha256, doc):
    """Check this validated partial against the exact job and its completed passes."""
    from . import semantic

    try:
        job = semantic._managed_job(job)
        saved = article._read(job / _TRACE, article._MAX_FILE)
        source, indexed = semantic._review_job(job)
        bundle = job / "bundle"
        if indexed or bundle.is_symlink() or (bundle / "out").is_symlink():
            return False
        if source_sha256 != doc["source_sha256"] or saved != _evidence(
            job, source, manifest_sha256, doc
        ):
            return False
        receipt = article._document(article._read(bundle / "receipt.json", 65536), "receipt")
        raw = article._read(bundle / "out/document.json", article._MAX_FILE)
        return (
            receipt["status"] == "partial"
            and receipt["manifest_sha256"] == layers._digest(raw) == manifest_sha256
            and json.loads(raw) == doc
            and layers._digest(article._read(job / "input.pdf", article._MAX_BYTES))
            == source_sha256
        )
    except (OSError, ValueError, KeyError, TypeError, RecursionError):
        return False


def eligible(doc):
    """Allow uncertainty assessment only when it covers every unresolved region."""
    targets = set(uncertainty.targets(doc))
    if not targets or layers._PENDING in doc["producer"]["tools"]:
        return False
    for page in doc["pages"]:
        if not page["raster"] or page["state"] == "failed":
            return False
        covered = set()
        for block in page["blocks"]:
            if block["id"] in targets:
                covered.update(block["issues"])
            elif block["issues"] or layers._unresolved(block, allow_reference_damage=True):
                return False
        if covered != set(page["issues"]):
            return False
    return True


def _accepted(doc):
    """The manifest a reviewer's acceptance publishes. The content itself never changes."""
    _require(layers._PENDING not in doc["producer"]["tools"], "Audit the parse before acceptance")
    clean = deepcopy(doc)
    for page in clean["pages"]:
        # A reviewer can vouch for content that exists, never for content that is missing.
        _require(
            page["state"] != "failed" and not {"limit", "tool"}.intersection(page["issues"]),
            "Extraction did not finish",
        )
        _require(page["blocks"] or not page["issues"], "Flagged page has no content")
        page["issues"] = []
        for block in page["blocks"]:
            block["issues"] = []
        page["state"] = "ok" if page["blocks"] else "blank"
    tools = clean["producer"]["tools"]
    if ACCEPTED not in tools:
        tools.append(ACCEPTED)
    return clean


def missing_cells(block):
    """Address only unreadable cells, by their anchor in the original grid."""
    content = block["content"]
    if not block["issues"] or content["kind"] != "table":
        return
    for cell in content["cells"]:
        if cell["text"] is None or layers._has_placeholder(cell["text"]):
            yield f"{block['id']}:r{cell['row']}c{cell['column']}", cell


def _correct_block(block, left):
    kind = block["content"]["kind"]
    if kind == "table":
        updates = [(key, cell) for key, cell in missing_cells(block) if key in left]
        if not updates:
            return False
        for key, cell in updates:
            value = left.pop(key)
            _require(
                isinstance(value, str) and len(value) <= MAX_TEXT
                and (value == "" or value.strip()) and "\0" not in value
                and not layers._has_placeholder(value),
                "Invalid table cell correction",
            )
            cell["text"] = value
        return True
    text = left.pop(block["id"], None)
    if text is None:
        return False
    _require(kind in ("text", "equation", "figure"), "Invalid correction target")
    _require(
        isinstance(text, str) and text.strip() and len(text) <= MAX_TEXT,
        "Invalid corrected text",
    )
    if kind == "figure":
        # A figure has no text field of its own: the correction lands wherever
        # the parser left a placeholder. Unreadable labels become one label
        # per line of what the reviewer read; an unreadable caption is replaced.
        labels = block["content"].get("labels") or []
        if any("[unreadable]" in label.lower() for label in labels):
            block["content"]["labels"] = [
                line for line in text.splitlines() if line.strip()
            ]
        else:
            block["content"]["caption"] = text
    else:
        block["content"]["text"] = text
        if kind == "equation":
            # An equation keeps both representations consistent: whatever the
            # reviewer read is the plain text and the LaTeX of the region.
            block["content"]["latex"] = text
        else:
            block.pop("attributes", None)  # Supersede any inferred prose.
    return True


def _corrected(doc, edit):
    """Replace the text of regions a reviewer transcribed from the source."""
    if not edit:
        return doc
    clean = deepcopy(doc)
    left = dict(edit)
    for page in clean["pages"]:
        changed = False
        for block in page["blocks"]:
            if not _correct_block(block, left):
                continue
            block["method"] = "manual"
            resolved = not layers._has_placeholder(block["content"]) and not any(missing_cells(block))
            if resolved:
                # The reviewer read it. Recovery must not transcribe the region again.
                for issue in ("unreadable", "math"):
                    if issue in block["issues"]:
                        block["issues"].remove(issue)
                        changed = True
        if changed:
            remaining = {issue for block in page["blocks"] for issue in block["issues"]}
            page["issues"] = [
                i for i in page["issues"] if i not in ("unreadable", "math") or i in remaining
            ]
            if not page["issues"]:
                page["state"] = "ok"
    _require(not left, "Unknown region")
    tools = clean["producer"]["tools"]
    if CORRECTED not in tools:
        tools.append(CORRECTED)
    return clean


def _revised(doc, ignore, edit):
    # Corrections name the reviewed blocks, so apply them before any block is renumbered.
    return _ignored(_corrected(doc, edit), ignore)


def _ignored(doc, ignore):
    return regions.omit(doc, ignore, IGNORED)


def blocking(doc):
    """Regions that rule out acceptance unless the reviewer leaves them out."""
    found = []
    for page in doc["pages"]:
        if {"limit", "tool"}.intersection(page["issues"]) or (
            page["issues"] and not page["blocks"]
        ):
            found.append(f"p{page['number']}")
        for block in page["blocks"]:
            if not block["issues"]:
                continue
            probe = dict(block, id=f"p{page['number']}b1", issues=[])
            probe.pop("continues", None)
            try:
                article._blocks(dict(page, blocks=[probe], issues=[]), {})
                sound = not layers._unresolved(probe, allow_reference_damage=True)
            except (ValueError, KeyError, TypeError):
                sound = False
            if not sound:
                found.append(block["id"])
    return found


def acceptable(doc, ignore=(), edit=None):
    """Offer acceptance only if the content is complete once its flags are cleared."""
    try:
        clean = _accepted(_revised(doc, ignore, edit))
        _require(any(page["blocks"] for page in clean["pages"]), "No content left")
        encoded = layers._encode(clean)
        article._document(encoded, "document")
        article._attributes(clean, encoded)
        previous = {}
        for page in clean["pages"]:
            article._blocks(page, previous)
            for block in page["blocks"]:
                _require(
                    not layers._unresolved(block, allow_reference_damage=True),
                    "Unresolved content",
                )
        return True
    except (ValueError, KeyError, TypeError, RecursionError):
        return False


def revisable(doc, ignore=(), edit=None):
    """Whether these changes leave any content, or a failed page for the agent to read again."""
    try:
        kept = _revised(doc, ignore, edit)
    except (ValueError, KeyError, TypeError, RecursionError):
        return False
    return any(page["blocks"] or page["issues"] for page in kept["pages"])


def _stage(job, fresh, source, source_sha256, manifest_sha256, still_current):
    """Copy the reviewed parse into a private folder after checking it is the reviewed one."""
    from . import semantic

    def check(path):
        current, indexed = semantic._review_job(job)
        _require(current == source and not indexed and still_current(), "Review is out of date")
        manifest = article._read(path / "out/document.json", article._MAX_FILE)
        _require(hashlib.sha256(manifest).hexdigest() == manifest_sha256, "Reviewed parse changed")

    bundle = fresh / "bundle"
    bundle.mkdir()
    pdf = bundle / "input.pdf"
    zotero.write_private(pdf, article._read(job / "input.pdf", article._MAX_BYTES))
    doc = article.validate_bundle(
        job / "bundle", source=pdf, destination=bundle, allow_partial=True
    )
    _require(doc["source_sha256"] == source_sha256, "Reviewed PDF changed")
    _require(any(p["issues"] for p in doc["pages"]), "Expected a partial parse")
    check(bundle)
    return bundle, doc, check


def _finish(job, fresh, source, source_sha256, doc, check, *, allow_partial):
    """Validate the revision and recheck the original before choosing a new job name."""
    from . import review

    bundle = fresh / "bundle"
    (bundle / "input.pdf").rename(fresh / "input.pdf")
    result = article.validate_bundle(
        bundle, source=fresh / "input.pdf", allow_partial=allow_partial
    )
    title, doi = review._metadata(job, source, doc)
    zotero._write_json(fresh / "source.json", source)
    zotero._write_json(
        fresh / "review-metadata.json",
        {
            "source": source,
            "source_sha256": source_sha256,
            "title": title,
            "doi": doi,
            _COPY: job.name,
        },
    )
    article.validate_bundle(job / "bundle", source=job / "input.pdf", allow_partial=True)
    check(job / "bundle")
    target = job.parent / f"scholar-{uuid4()}"
    _require(not os.path.lexists(target), "Review output already exists")
    return target, result


def approve(
    job, source, source_sha256, manifest_sha256, *, still_current, ignore=(), edit=None
):
    """Publish a reviewer's acceptance as a complete job. No content leaves this computer."""
    from . import semantic

    job = semantic._managed_job(job)
    with tempfile.TemporaryDirectory(dir=job.parent, prefix=".review-") as tmp:
        fresh = Path(tmp)
        bundle, doc, check = _stage(
            job, fresh, source, source_sha256, manifest_sha256, still_current
        )
        _require(acceptable(doc, ignore, edit), "Resolve missing content before acceptance")
        accepted = _accepted(_revised(doc, ignore, edit))
        layers.Revision(manifest_sha256, layers._encode(accepted), False).apply(bundle)
        target, _ = _finish(job, fresh, source, source_sha256, doc, check, allow_partial=False)
        fresh.rename(target)
        return target


def run(
    job,
    source,
    source_sha256,
    manifest_sha256,
    *,
    accept,
    allow_provider,
    still_current,
    ignore=(),
    edit=None,
    recheck=False,
):
    """Publish a new managed job only after rechecking the original and the decision."""
    from . import semantic

    _require(
        allow_provider is True,
        f"Explicit permission is required to send PDF content to {article.provider_label()}",
    )
    job = semantic._managed_job(job)
    with tempfile.TemporaryDirectory(dir=job.parent, prefix=".review-") as tmp:
        fresh = Path(tmp)
        bundle, doc, check = _stage(
            job, fresh, source, source_sha256, manifest_sha256, still_current
        )
        if recheck:
            _require(
                not accept and not ignore and not edit and can_recheck(doc),
                "Expected an unedited automatic recheck",
            )
        kept = _revised(doc, ignore, edit)
        if kept is not doc:
            # The provider never receives what the reviewer left out.
            partial = any(page["issues"] for page in kept["pages"])
            layers.Revision(manifest_sha256, layers._encode(kept), partial).apply(bundle)
            if not partial:
                target, _ = _finish(
                    job, fresh, source, source_sha256, doc, check, allow_partial=False
                )
                fresh.rename(target)
                return target
        _require(not accept or eligible(kept), "Resolve structural issues before assessment")
        # Each pass receives only verified article evidence, never the review note.
        trace = None if accept or recheck else layers.RecoveryTrace()
        for _ in range(2):
            revision = layers.process(
                bundle, article._PARSE_TIMEOUT, None, resume=True, assess_only=accept,
                trace=trace, recheck=recheck,
            )
            if recheck and revision.partial:
                # A second opinion must never replace better evidence or create extra tasks.
                return None
            revision.apply(bundle)
            if trace is None or trace.failed or not revision.partial:
                break
            if _required(json.loads(revision.document)) <= trace.attempts:
                break
            _require(still_current(), "Review is out of date")
        target, result = _finish(job, fresh, source, source_sha256, doc, check, allow_partial=True)
        if (
            trace is not None
            and trace.audited
            and not trace.failed
            and revision.partial
            and _required(result) <= trace.attempts
        ):
            evidence = _evidence(target, source, layers._digest(revision.document), result)
            if evidence:
                zotero.write_private(fresh / _TRACE, evidence)
        fresh.rename(target)
        return target
