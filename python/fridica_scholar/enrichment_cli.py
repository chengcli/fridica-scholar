"""Curator command for reviewing and applying versioned, DOI-based enrichment plans."""

import argparse
import hashlib
import json
import os
import re
import tempfile
from pathlib import Path

from .enrichment import build_plan
from .enrichment_apply import apply_plan
from .enrichment_sources import fetch_sources
from .library import Library


def _pages(query):
    offset = 0
    while True:
        rows = query(limit=100, offset=offset)
        yield from rows
        if len(rows) < 100:
            return
        offset += len(rows)


def preview(db, workspace, **options):
    if "library_id" in db.health():
        raise ValueError("Cannot send personal library records to enrichment providers")
    inventory = db.inventory()
    papers = [paper for paper in _pages(db.papers) if paper.get("doi")]
    if len(papers) != inventory["with_doi"]:
        raise ValueError("Inventory changed. Rebuild the plan after the sync finishes.")
    citations = []
    for paper in papers:
        paper["bylines"] = db.bylines(paper["id"])
        citations.extend(
            edge for edge in db.citations(paper["id"]) if edge["citing"] == paper["id"]
        )
    catalogue = list(_pages(db.catalogue))
    authors = db.authors()
    data = fetch_sources([p["doi"] for p in papers], workspace / "providers", **options)
    plan = build_plan(papers, data, authors, citations, catalogue)
    plan["format"] = "scholar.enrichment/1"
    plan["provider_errors"] = {
        doi: row["errors"] for doi, row in data.items() if row["errors"]
    }
    body = json.dumps(plan, indent=2, ensure_ascii=False, sort_keys=True).encode()
    digest = hashlib.sha256(body).hexdigest()
    path = workspace / f"plan-{digest}.json"
    _save(path, body)
    return {
        "plan": str(path),
        "sha256": digest,
        **{
            k: len(plan[k])
            for k in ("people", "links", "citations", "articles", "reference_appends", "held")
        },
        "journals": len(
            {row["journal"]["issn_l"] for row in plan["articles"] if row["journal"]}
        ),
    }


def _save(path, body):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        tmp = Path(stream.name)
        try:
            stream.write(body)
            stream.flush()
            tmp.replace(path)
        finally:
            tmp.unlink(missing_ok=True)


def apply_reviewed(db, workspace, digest):
    if not re.fullmatch("[0-9a-f]{64}", digest):
        raise ValueError("Expected the SHA-256 of a reviewed plan")
    body = (workspace / f"plan-{digest}.json").read_bytes()
    if hashlib.sha256(body).hexdigest() != digest:
        raise ValueError("Plan changed since review")
    plan = json.loads(body)
    if plan.get("format") != "scholar.enrichment/1":
        raise ValueError("Unsupported enrichment plan")
    if "library_id" in db.health():
        raise ValueError("Use the trusted curator endpoint")
    current = {p["id"]: p["doi"] for p in _pages(db.papers) if p.get("doi")}
    if not plan["inventory"].items() <= current.items():
        raise ValueError("Paper identities changed. Review a fresh plan.")
    report = apply_plan(db, plan)
    _save(workspace / f"result-{digest}.json", json.dumps(report, indent=2).encode())
    return report


def main(argv):
    parser = argparse.ArgumentParser(
        prog="fridica-scholar enrich",
        description="Preview public metadata for DOI records in the trusted workspace. Only --apply writes to Scholar.",
    )
    parser.add_argument(
        "--workspace",
        type=Path,
        required=True,
        help="Private directory for cached evidence, plans and reports",
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--apply",
        metavar="SHA256",
        help="Apply the reviewed plan with this digest. No provider requests.",
    )
    mode.add_argument(
        "--offline", action="store_true", help="Use cached provider records only"
    )
    mode.add_argument(
        "--refresh", action="store_true", help="Request updated provider records"
    )
    parser.add_argument(
        "--ads",
        action="store_true",
        help="Also check all DOIs with ADS using ADS_TOKEN",
    )
    args = parser.parse_args(argv)
    token = os.environ.get("SCHOLAR_TOKEN")
    if not token:
        parser.error("Set SCHOLAR_TOKEN to the trusted workspace curator credential")
    if args.ads and (args.apply or not args.offline and not os.getenv("ADS_TOKEN")):
        parser.error("--ads is for previews and requires ADS_TOKEN for online requests")
    db = Library(token=token)
    args.workspace.mkdir(mode=0o700, parents=True, exist_ok=True)
    if args.workspace.is_symlink() or args.workspace.stat().st_mode & 0o077:
        parser.error("Use a private directory with permissions 0700")
    if args.apply is not None:
        result = apply_reviewed(db, args.workspace, args.apply)
    else:
        result = preview(
            db,
            args.workspace,
            offline=args.offline,
            refresh=args.refresh,
            ads_all=args.ads,
        )
    print(json.dumps(result, indent=2))
    return int(bool(result.get("conflicts")))
