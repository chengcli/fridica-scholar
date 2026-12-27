"""Run an explicitly requested repair against a private copy of a reviewed parse."""

import hashlib
import json
import os
import tempfile
from pathlib import Path
from uuid import uuid4

from . import article, layers, uncertainty, zotero
from .article import _require

_TRACE = "review-exhaustion.json"


def _required(doc):
    required = layers.RecoveryTrace()
    for prompt in layers._RECOVERY:
        targets = layers._targets(doc, screenshots=prompt == layers._SECTIONS)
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


def run(job, source, source_sha256, manifest_sha256, *, accept, allow_provider, still_current):
    """Publish a new managed job only after rechecking the original and the decision."""
    from . import review, semantic

    _require(
        allow_provider is True,
        f"Explicit permission is required to send PDF content to {article.provider_label()}",
    )
    job = semantic._managed_job(job)
    original = job / "bundle"

    def check(path):
        current, indexed = semantic._review_job(job)
        _require(current == source and not indexed and still_current(), "Review is out of date")
        manifest = article._read(path / "out/document.json", article._MAX_FILE)
        _require(hashlib.sha256(manifest).hexdigest() == manifest_sha256, "Reviewed parse changed")

    with tempfile.TemporaryDirectory(dir=job.parent, prefix=".review-") as tmp:
        fresh = Path(tmp)
        bundle = fresh / "bundle"
        bundle.mkdir()
        pdf = bundle / "input.pdf"
        zotero.write_private(pdf, article._read(job / "input.pdf", article._MAX_BYTES))
        doc = article.validate_bundle(original, source=pdf, destination=bundle, allow_partial=True)
        _require(doc["source_sha256"] == source_sha256, "Reviewed PDF changed")
        _require(any(p["issues"] for p in doc["pages"]), "Expected a partial parse")
        _require(not accept or eligible(doc), "Resolve structural issues before assessment")
        check(bundle)
        # Each pass receives only verified article evidence, never the review note.
        trace = None if accept else layers.RecoveryTrace()
        for _ in range(2):
            revision = layers.process(
                bundle, article._PARSE_TIMEOUT, None, resume=True, assess_only=accept, trace=trace
            )
            revision.apply(bundle)
            if trace is None or trace.failed or not revision.partial:
                break
            if _required(json.loads(revision.document)) <= trace.attempts:
                break
            _require(still_current(), "Review is out of date")
        pdf.rename(fresh / "input.pdf")
        result = article.validate_bundle(bundle, source=fresh / "input.pdf", allow_partial=True)
        title, doi = review._metadata(job, source, doc)
        zotero._write_json(fresh / "source.json", source)
        zotero._write_json(
            fresh / "review-metadata.json",
            {"source": source, "source_sha256": source_sha256, "title": title, "doi": doi},
        )
        article.validate_bundle(original, source=job / "input.pdf", allow_partial=True)
        check(original)
        target = job.parent / f"scholar-{uuid4()}"
        _require(not os.path.lexists(target), "Review output already exists")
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
