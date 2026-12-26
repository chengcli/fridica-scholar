"""Build a local, script-free review list from saved Zotero jobs."""

import json
import os
from html import escape

from . import _native, article, zotero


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


def _card(job, source, doc):
    title, doi = _metadata(job, source, doc)
    library = source["library"] if source["library"].startswith("groups/") else "library"
    item = f"zotero://select/{library}/items/{source['key']}"
    pdf = f"{job.name}/input.pdf"
    out = f"{job.name}/bundle/out"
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
<h2>{escape(title)}</h2><div>{escape(doi or "DOI unavailable")}</div>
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
article{background:white;padding:1.3rem;margin:1.1rem 0;border:1px solid #dae3e9;
border-radius:10px;break-inside:avoid}
h1,h2{line-height:1.25;margin:.45rem 0}h2{font-size:1.2rem}div{color:#455f74;font-family:monospace}
nav{display:flex;gap:1rem;flex-wrap:wrap;margin:.8rem 0}a{color:#00636d;text-underline-offset:3px}
table{border-collapse:collapse;width:100%;font-size:.9rem;text-align:left}
th,td{border-top:1px solid #dde6eb;padding:.45rem .4rem .45rem 0}th:first-child{width:23%}
</style><main><small>FRIDICA SCHOLAR · PRIVATE</small><h1>Papers for review</h1>
"""
)


def write(folder, read_job, *, automatic=False):
    """Rebuild from disk so earlier batches survive retries and interrupted runs."""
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
    path = folder / "review.html"
    if os.path.lexists(path):
        if path.is_symlink() or not path.is_file():
            raise ValueError("Expected a regular review.html file")
        with path.open("rb") as stream:
            if stream.read(len(_MARKER)) != _MARKER.encode():
                raise ValueError("Move the existing non-Scholar review.html before rebuilding")

    indexed = set()
    partials = {}
    invalid = 0
    for job in folder.glob("scholar-*"):
        if job.is_symlink() or not job.is_dir():
            continue
        try:
            source, indexed_receipt = read_job(job)
            key = (source["library"], source["key"], source["attachment_key"])
            if indexed_receipt:
                indexed.add((*key, indexed_receipt["source_sha256"]))
                continue
            bundle = job / "bundle"
            receipt = bundle / "receipt.json"
            if bundle.is_symlink() or not os.path.lexists(receipt):
                continue
            info = json.loads(article._read(receipt, 64 * 1024))
            if info["status"] != "partial":
                continue
            doc = article.validate_bundle(bundle, source=job / "input.pdf", allow_partial=True)
            ident = (*key, doc["source_sha256"])
            revision = (receipt.stat().st_mtime_ns, job.name)
            if ident not in partials or revision > partials[ident][0]:
                partials[ident] = revision, _card(job, source, doc)
        except article.MissingPDFSupport:
            raise
        except (OSError, ValueError, TypeError, KeyError, RecursionError):
            # A damaged export must not hide other papers or introduce unverified links.
            invalid += 1

    cards = [card for key, (_, card) in sorted(partials.items()) if key not in indexed]
    if automatic and not cards and not invalid and not path.exists():
        return None
    pages = sum(count for count, _ in cards)
    warning = f"<p>Omitted {invalid} unverified jobs.</p>" if invalid else ""
    paper_count = "1 paper" if len(cards) == 1 else f"{len(cards)} papers"
    page_count = "1 flagged page" if pages == 1 else f"{pages} flagged pages"
    html = (
        _HEADER
        + f"<p>{paper_count} · {page_count}</p>"
        + warning
        + "".join(card for _, card in cards)
        + "</main></html>\n"
    )
    zotero.write_private(path, html.encode())
    return {"path": str(path), "papers": len(cards), "pages": pages, "invalid": invalid}
