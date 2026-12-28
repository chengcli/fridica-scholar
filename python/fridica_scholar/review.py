"""Build a local, script-free review list from saved Zotero jobs."""

import hashlib
import json
import os
from html import escape
from pathlib import Path

from . import _native, article, layers, review_cases, zotero


def _metadata(job, source, doc):
    title = next(
        (
            block["content"]["text"].strip()
            for page in doc["pages"]
            for block in page["blocks"]
            if block["content"].get("role") == "title" and block["content"]["text"].strip()
        ),
        source["key"],
    )
    doi = source.get("doi", "")
    # Older exports can have separately verified display metadata. Never use
    # it as an upload binding or carry it over to a different attachment.
    path = job / "review-metadata.json"
    if path.exists():
        try:
            info = json.loads(article._read(path, 16 * 1024))
            if info["source"] == source and info["source_sha256"] == doc["source_sha256"]:
                if isinstance(info.get("title"), str):
                    info["title"].encode("utf-8")  # Reject unpaired JSON surrogates.
                    title = info["title"].strip() or title
                if not doi and isinstance(info.get("doi"), str):
                    doi = _native.publication_doi(info["doi"]) or ""
        except (KeyError, TypeError, ValueError, OSError, RecursionError):
            pass
    return title, doi


def _zotero_link(source):
    library = source["library"] if source["library"].startswith("groups/") else "library"
    return f"zotero://select/{library}/items/{source['key']}"


def _scan_message(warning):
    kind = warning["kind"]
    if kind == "range":
        first, total = warning["first"], warning["total"]
        if type(total) is not int or not 1 <= total <= 1_000_000 or (
            first is not None and (type(first) is not int or not 1 <= first <= total)
        ):
            raise ValueError("Invalid article range warning")
        where = f" near PDF page {first} of {total}" if first else f" in a {total}-page PDF"
        return (
            f"Uncertain article boundaries{where}. No pages were exported. "
            "Check the printed page range in Zotero or attach a single-paper PDF, then rescan."
        )
    if kind in ("multiple", "short", "incomplete"):
        actual = warning["actual"]
        if type(actual) is not int or not 1 <= actual <= 1_000_000:
            raise ValueError("Invalid PDF count")
        if kind == "multiple":
            if actual < 2:
                raise ValueError("Expected multiple local attachments")
            return f"{actual} local PDF attachments. Check for redundant copies or supplements."
        expected = warning["expected"]
        if type(expected) is not int or not actual < expected <= 1_000_000:
            raise ValueError("Invalid expected page count")
        # Older plugins recorded one-page differences as advisory warnings.
        if kind == "short" and expected - actual == 1:
            return None
        action = (
            "This copy was excluded as likely incomplete."
            if kind == "incomplete"
            else "Check the printed page range. A different edition may be complete."
        )
        return f"{actual} PDF pages available from the match. Zotero suggests {expected}. {action}"
    return {
        "mismatch": "A PDF did not match the article title or identifiers.",
        "unreadable": "Zotero could not read the PDF pages for matching.",
        "no-text": "No searchable text in the scanned PDF pages. Check for an image-only copy.",
    }[kind]


def _scan_card(path, collect=None):
    # A scan can include skipped papers with no export. Treat these as display
    # data only. Never use a scan to authorize an import, tag or cleanup.
    info = json.loads(article._read(path, 64 * 1024), object_pairs_hook=article._object)
    library, key = info["library"], info["key"]
    zotero.validate_parent(library, key, allow_local=True)
    if (
        info["format"] != "scholar.pdf-scan/1"
        or path.name != f"pdf-scan-{library.replace('/', '-')}-{key}.json"
        or not isinstance(info["title"], str)
        or not isinstance(info["warnings"], list)
        or len(info["warnings"]) > 7
    ):
        raise ValueError("Invalid Zotero PDF scan")
    details = [msg for w in info["warnings"] if (msg := _scan_message(w))]
    messages = "".join(f"<li>{msg}</li>" for msg in details)
    if not messages:
        return None
    title = info["title"].strip() or key
    title.encode("utf-8")
    if collect is not None:
        collect.append(
            review_cases.source_case(
                path, {"library": library, "key": key}, title, _zotero_link(info), details
            )
        )
    return (
        f"<article><h3>{escape(title)}</h3><ul>{messages}</ul>"
        f'<nav><a href="{_zotero_link(info)}">Show in Zotero</a></nav></article>'
    )


def _warning_card(job, source, path, collect=None):
    info = json.loads(article._read(path, 64 * 1024))
    pdf = article._read(job / "input.pdf", article._MAX_BYTES)
    if (
        info["source"] != source
        or info["source_sha256"] != hashlib.sha256(pdf).hexdigest()
        or not isinstance(info["title"], str)
        or type(info["actual"]) is not int
        or type(info["expected"]) is not int
        or zotero.page_shortfall(info["pages"], pdf) != (info["actual"], info["expected"])
    ):
        raise ValueError("Unverified PDF warning")
    title = info["title"].strip() or source["key"]
    if collect is not None:
        collect.append(
            review_cases.source_case(
                path,
                source,
                title,
                _zotero_link(source),
                [
                    f"{info['actual']} of {info['expected']} pages. Check the PDF or the page range in Zotero."
                ],
                pdf_hash=info["source_sha256"],
            )
        )
    title.encode("utf-8")
    return f"""<article>
<h3>{escape(title)}</h3><div>{escape(source.get("doi", ""))}</div>
<p>{info["actual"]} of {info["expected"]} pages. Replace the PDF or correct the page range
in Zotero, then export again.</p>
<nav><a href="{_zotero_link(source)}">Show in Zotero</a>
<a href="{job.name}/input.pdf">Exported PDF</a></nav></article>"""


def _uncertainties(doc):
    rows = []
    for page in doc["pages"]:
        for block in page["blocks"]:
            for attr in block.get("attributes", []):
                if attr["status"] in ("unknown", "inferred"):
                    name = escape(attr["name"])
                    rows.append(f"<li>{block['id']} · {name} · {attr['status']}</li>")
    if not rows:
        return ""
    label = "attribute" if len(rows) == 1 else "attributes"
    return (
        f"<details><summary>{len(rows)} uncertain {label}</summary>"
        f"<ul>{''.join(rows)}</ul></details>"
    )


def _repaired_card(job, source, doc, original):
    title, doi = _metadata(job, source, doc)
    if original[0] != source["key"]:
        title = original[0]
    doi = doi or original[1]
    damaged = any(
        layers._DAMAGED in block["content"].get("text", "")
        for page in doc["pages"]
        for block in page["blocks"]
        if block["content"].get("role") == "reference"
    )
    note = "<p>Bibliography damage is marked [damaged reference].</p>" if damaged else ""
    return f"""<article>
<h3>{escape(title)}</h3><div>{escape(doi or "DOI unavailable")}</div>{note}
{_uncertainties(doc)}
<nav><a href="{_zotero_link(source)}">Show in Zotero</a>
<a href="{job.name}/bundle/out/document.json">Repaired parse</a>
<a href="{job.name}/">Job folder</a></nav></article>"""


def _card(job, source, doc, metadata):
    title, doi = metadata
    item = _zotero_link(source)
    pdf = f"{job.name}/input.pdf"
    out = f"{job.name}/bundle/out"
    audit = (
        "<p>Integrity audit incomplete. The first page carries a temporary tool flag. "
        "Retry the audit before indexing.</p>"
        if layers._PENDING in doc["producer"]["tools"]
        else ""
    )
    rows = []
    for page in doc["pages"]:
        if page["state"] not in ("partial", "failed"):
            continue
        n = int(page["number"])
        # Use only validated job names and fixed paths, never producer URLs.
        link = f"{out}/pages/{n:04d}.png" if page["raster"] else f"{pdf}#page={n}"
        label = f"Page {n}" if page["raster"] else f"Page {n} (PDF)"
        blocks = ", ".join(
            f"{b['content']['kind']} {b['id']}" for b in page["blocks"] if b["issues"]
        )
        issues = ", ".join(page["issues"])
        rows.append(
            f'<tr><th><a href="{link}">{label}</a></th>'
            f"<td>{escape(blocks or page['state'])}</td><td>{escape(issues)}</td></tr>"
        )
    return (
        len(rows),
        f"""<article>
<h2>{escape(title)}</h2><div>{escape(doi or "DOI unavailable")}</div>{audit}
{_uncertainties(doc)}
<nav><a href="{item}">Show in Zotero</a> <a href="{pdf}">Exported PDF</a>
<a href="{out}/document.json">Partial parse</a></nav>
<table><thead><tr><th>Page</th><th>Flagged blocks</th><th>Issue</th></tr></thead>
<tbody>{"".join(rows)}</tbody></table></article>""",
    )


_MARKER = "<!doctype html>\n<!-- fridica-scholar review -->\n"
_HEADER = (
    _MARKER
    + """
<html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'">
<title>Scholar · Papers for review</title>
<style>
body{margin:2rem auto;padding:0 1rem;max-width:54rem;color:#182832;background:#f5f8fa;
font:16px/1.5 system-ui;overflow-wrap:anywhere}
a.action{background:#00636d;color:white;padding:.8rem 1rem;border-radius:6px;text-decoration:none}
article{background:white;padding:1.3rem;margin:1.1rem 0;border:1px solid #dae3e9;
border-radius:10px;break-inside:avoid}
h1,h2{line-height:1.25;margin:.45rem 0}h2{font-size:1.2rem}div{color:#455f74;font-family:monospace}
nav{display:flex;gap:1rem;flex-wrap:wrap;margin:.8rem 0}a{color:#00636d;text-underline-offset:3px}
table{border-collapse:collapse;width:100%;font-size:.9rem;text-align:left}
th,td{border-top:1px solid #dde6eb;padding:.45rem .4rem .45rem 0}th:first-child{width:23%}
</style><main><small>FRIDICA SCHOLAR · PRIVATE</small><h1>Papers for review</h1>
"""
)


def jobs_folder(folder):
    if folder is None:
        folders = zotero.job_folders()
        if len(folders) != 1:
            raise ValueError(
                f"Found {len(folders)} jobs folders. Specify a fridica-scholar-jobs path."
            )
        folder = folders[0]
    folder = folder.absolute()
    if folder.name != zotero.JOBS or folder.is_symlink() or not folder.is_dir():
        raise ValueError("Expected a Zotero fridica-scholar-jobs directory")
    return folder


# A review session rebuilds this list after every change. Remember what it verified
# for as long as the files stay the same.
_checked = {}
_digests = {}


def _stat(path):
    info = path.lstat()
    return info.st_ino, info.st_size, info.st_mtime_ns


def _pdf_digest(job):
    pdf = job / "input.pdf"
    mark = _stat(pdf)
    if _digests.get(job, (None,))[0] != mark:
        _digests[job] = mark, hashlib.sha256(article._read(pdf, article._MAX_BYTES)).hexdigest()
    return _digests[job][1]


def _partial(job, manifest):
    """Validate a partial bundle once for each revision of its files.

    The manifest is still checked against its digest on every call. The PDF and page
    images are trusted by inode, size and time, and every use of them rechecks a digest.
    """
    bundle = job / "bundle"
    document = bundle / "out/document.json"
    with os.scandir(bundle / "out/pages") as pages:
        images = sorted((entry.name, *_stat(Path(entry.path))) for entry in pages)
    mark = (
        _stat(job / "input.pdf"), _stat(bundle / "receipt.json"), _stat(document), *images
    )
    if _checked.get(job) == (mark, manifest):
        try:
            # A remembered check must not outlive the ability to check.
            import jsonschema  # noqa: F401
        except ImportError:
            raise article.MissingPDFSupport(
                "Install fridica-scholar[pdf] to validate articles"
            ) from None
        data = article._read(document, article._MAX_FILE)
        if hashlib.sha256(data).hexdigest() == manifest:
            return json.loads(data)
    doc = article.validate_bundle(bundle, source=job / "input.pdf", allow_partial=True)
    _checked[job] = mark, manifest
    return doc


def prune(folder, read_job, *, dry_run=False):
    """Remove review copies that a newer parse of the same PDF has replaced."""
    from . import review_retry

    found = []
    report = write(folder, read_job, superseded=found)
    copies = [job for job in found if review_retry.replaceable(job)]
    size = sum(
        entry.lstat().st_size for job in copies for entry in job.rglob("*") if entry.is_file()
    )
    if not dry_run:
        copies = [job for job in copies if review_retry.retire(job)]
    return dict(report or {}, superseded=len(copies), bytes=size, removed=not dry_run)


def write(folder, read_job, *, automatic=False, collect=None, superseded=None):
    """Use the same verified revisions for the offline report and interactive review."""
    folder = jobs_folder(folder)
    path = folder / "review.html"
    if os.path.lexists(path):
        if path.is_symlink() or not path.is_file():
            raise ValueError("Expected a regular review.html file")
        with path.open("rb") as stream:
            if stream.read(len(_MARKER)) != _MARKER.encode():
                raise ValueError("Move the existing non-Scholar review.html before rebuilding")

    active = {}
    escalated = {}
    indexed = set()
    indexed_parents = {}
    warnings = {}
    partials = {}
    candidates = []
    complete = []
    invalid = 0
    seen = set()
    for job in folder.glob("scholar-*"):
        if job.is_symlink() or not job.is_dir():
            continue
        seen.add(job)
        try:
            source, indexed_receipt = read_job(job)
            key = (source["library"], source["key"], source["attachment_key"])
            parent = key[:2]
            if indexed_receipt:
                indexed.add((*key, indexed_receipt["source_sha256"]))
                # Replacing an incomplete PDF can change both attachment and digest.
                stamp = (job / "indexed.json").stat().st_mtime_ns
                indexed_parents[parent] = max(indexed_parents.get(parent, 0), stamp)
                continue
            warning = job / "pdf-warning.json"
            bundle = job / "bundle"
            receipt = bundle / "receipt.json"
            has_receipt = not bundle.is_symlink() and os.path.lexists(receipt)
            if os.path.lexists(warning) and (
                not has_receipt or warning.lstat().st_mtime_ns >= receipt.lstat().st_mtime_ns
            ):
                revision = (warning.lstat().st_mtime_ns, job.name)
                found = []
                card = _warning_card(job, source, warning, found if collect is not None else None)
                if parent not in warnings or revision > warnings[parent][0]:
                    warnings[parent] = revision, card
                    if found:
                        active[parent] = found[0]
                continue
            if not has_receipt:
                continue
            info = json.loads(article._read(receipt, 64 * 1024))
            if info["status"] == "complete":
                complete.append((receipt.stat().st_mtime_ns, job, key, source))
                continue
            if info["status"] == "partial":
                revision = (receipt.stat().st_mtime_ns, job.name)
                candidates.append((revision, job, source, key, info["manifest_sha256"]))
        except article.MissingPDFSupport:
            raise
        except (OSError, ValueError, TypeError, KeyError, RecursionError):
            # A damaged export must not hide other papers or introduce unverified links.
            invalid += 1

    # Only the newest valid parse of each PDF is listed. Older ones are not opened.
    for revision, job, source, key, manifest in sorted(candidates, key=lambda c: c[0], reverse=True):
        try:
            ident = (*key, _pdf_digest(job))
            if ident in partials or ident in indexed:
                if superseded is not None:
                    superseded.append(job)
                continue
            doc = _partial(job, manifest)
            if doc["source_sha256"] != ident[3]:
                raise ValueError("Source PDF digest mismatch")
            metadata = _metadata(job, source, doc)
            case = review_cases.article_case(
                job, source, doc, metadata, _zotero_link(source), manifest
            )
            if collect is not None:
                active[ident] = case
            escalated[ident] = review_cases.state(folder, case)["group"] == "human"
            partials[ident] = revision, _card(job, source, doc, metadata), metadata
        except article.MissingPDFSupport:
            raise
        except (OSError, ValueError, TypeError, KeyError, RecursionError):
            invalid += 1
    for memo in (_checked, _digests):
        for job in [job for job in memo if job.parent == folder and job not in seen]:
            del memo[job]

    # A complete retry may supersede older flags only for the exact PDF.
    # Avoid opening pending bundles unrelated to an unresolved attachment.
    pending = partials.keys() - indexed
    attachments = {ident[:3] for ident in pending}
    repaired = {}
    for stamp, job, key, source in sorted(complete, reverse=True):
        if key not in attachments:
            continue
        try:
            pdf = job / "input.pdf"
            digest = hashlib.sha256(article._read(pdf, article._MAX_BYTES)).hexdigest()
            ident = (*key, digest)
            if ident not in pending or ident in repaired or stamp <= partials[ident][0][0]:
                continue
            doc = article.validate_bundle(job / "bundle", source=pdf)
            if doc["source_sha256"] != digest or layers._PENDING in doc["producer"]["tools"]:
                raise ValueError("Unverified repair")
            if collect is not None:
                raw = article._read(job / "bundle/out/document.json", article._MAX_FILE)
                active[ident] = review_cases.article_case(
                    job,
                    source,
                    doc,
                    partials[ident][2],
                    _zotero_link(source),
                    hashlib.sha256(raw).hexdigest(),
                    repaired=True,
                )
            repaired[ident] = _repaired_card(job, source, doc, partials[ident][2])
        except article.MissingPDFSupport:
            raise
        except (OSError, ValueError, TypeError, KeyError, RecursionError):
            invalid += 1

    scans = []
    for scan in sorted(folder.glob("pdf-scan-*.json")):
        try:
            if card := _scan_card(scan, collect):
                scans.append(card)
        except (OSError, ValueError, TypeError, KeyError, RecursionError):
            invalid += 1

    if collect is not None:
        collect.extend(active[k] for k in sorted(pending))
        collect.extend(
            active[k]
            for k, ((stamp, _), _) in warnings.items()
            if stamp > indexed_parents.get(k, 0)
        )
    unresolved = sorted(pending - repaired.keys())
    human = [partials[k][1] for k in unresolved if escalated[k]]
    agent = [partials[k][1] for k in unresolved if not escalated[k]]
    cards = human + agent
    incomplete = [
        card
        for parent, ((stamp, _), card) in sorted(warnings.items())
        if stamp > indexed_parents.get(parent, 0)
    ]
    papers = len(cards) + len(incomplete)
    if (
        automatic
        and not papers
        and not repaired
        and not scans
        and not invalid
        and not path.exists()
    ):
        return None
    pages = sum(count for count, _ in cards)
    warning = f"<p>Omitted {invalid} unverified jobs.</p>" if invalid else ""
    paper_count = "1 paper" if papers == 1 else f"{papers} papers"
    page_count = "1 flagged page" if pages == 1 else f"{pages} flagged pages"
    section = ""
    if scans:
        count = "1 paper" if len(scans) == 1 else f"{len(scans)} papers"
        section = (
            f"<section><h2>PDF scan warnings ({count})</h2>"
            "<p>These notices include skipped and already indexed papers. "
            "Rescan the affected items in Zotero after checking the attachments.</p>"
            + "".join(scans)
            + "</section>"
        )
    if incomplete:
        section += (
            f"<section><h2>Likely incomplete PDFs ({len(incomplete)})</h2>"
            + "".join(incomplete)
            + "</section>"
        )
    if repaired:
        section += (
            f"<section><h2>Repaired · awaiting indexing ({len(repaired)})</h2>"
            "<p>These local repairs passed validation. Indexing has yet to be confirmed.</p>"
            + "".join(repaired[key] for key in sorted(repaired))
            + "</section>"
        )
    if agent:
        section += "<h2>Partial parses</h2>" + "".join(card for _, card in agent)
    summary = f"{paper_count} pending across all queues · {page_count}"
    if repaired:
        summary += f" · {len(repaired)} awaiting indexing"
    if scans:
        summary += f" · {len(scans)} with PDF warnings"
    from . import progress, review_http

    dashboard = ""
    try:
        if progress._generated(folder / "progress.html", progress._MARKER):
            dashboard = '<nav><a href="progress.html">View batch progress</a></nav>'
    except OSError:
        pass  # A dashboard problem must not prevent rebuilding the review list.
    if progress._generated(folder / "review-actions.html", review_http._MARKER):
        dashboard += (
            '<nav><a class="action" href="review-actions.html">Review papers and save decisions →</a></nav>'
            "<p>Inspect flagged regions, request agent repair or mark a PDF for replacement.</p>"
        )
    else:
        dashboard += (
            "<p>To inspect flagged regions and save decisions, run "
            "<code>fridica-scholar review --serve</code> and open the local review from the terminal.</p>"
        )
    html = (
        _HEADER
        + f"<h2>Human review ({len(human)})</h2>"
        + (
            "<p>Only unresolved regions after recovery and audit appear here.</p>"
            if human
            else "<p>No action needed from you.</p>"
        )
        + dashboard
        + "".join(card for _, card in human)
        + f"<p>{summary}</p>"
        + warning
        + (
            f"<details><summary>Agent review and processing ({len(agent) + len(incomplete) + len(scans) + len(repaired)})</summary>"
            + section
            + "</details>"
            if section
            else ""
        )
        + "</main></html>\n"
    )
    zotero.write_private(path, html.encode())
    report = {"path": str(path), "papers": papers, "pages": pages, "invalid": invalid}
    if repaired:
        report["awaiting_index"] = len(repaired)
    if incomplete:
        report["incomplete"] = len(incomplete)
    if scans:
        report["scan_warnings"] = len(scans)
    return report
