"""Curator command for building research profiles in resumable steps."""

import argparse
import json
import os
import time
from pathlib import Path
from uuid import UUID

from . import article, profile_fetch, profile_sources
from .library import Library, LibraryError

ACTIVE = ("ready", "running", "paused")


def advance(db, run_id, *, wait=60, sleep=time.sleep, report=None):
    """Run tasks until the run completes, stops or needs a longer wait.

    A step that fails briefly is retried after its own delay, up to `wait`
    seconds in total. A budget pause is never waited out.
    """
    run = db.profile_run(run_id)
    waited = 0
    while run["state"] in ACTIVE:
        before = (run["step"], run["state"], run.get("reason"))
        run = db.advance_profile_run(run_id, run["step"])
        if report and run["step"] > before[0]:
            report(run["tasks"][run["step"] - 1])
        if run["state"] != "paused":
            waited = 0
            continue
        if run.get("reason") in ("budget", "daily budget") or waited >= wait:
            break
        # The server holds the retry time. Poll gently until it passes.
        delay = min(5, wait - waited)
        sleep(delay)
        waited += delay
    return run


def status(db, author_id):
    """Summarize one profile: each part, what awaits review and the last run."""
    profile = db.profile(author_id)
    waiting = [
        p
        for p in profile["positions"]
        if p["status"] in ("reported", "corroborated", "conflicting")
    ]
    runs = [
        row["run"]
        for row in db.profile_queue()
        if row["author"]["id"] == profile["author"]["id"]
    ]
    return {
        "author": {k: profile["author"].get(k) for k in ("id", "name", "orcid")},
        "sections": {
            row["section"]: row["state"]
            + (f" ({row['reason']})" if row.get("reason") else "")
            for row in profile["sections"]
        },
        "positions": {
            status: sum(p["status"] == status for p in profile["positions"])
            for status in ("accepted", "corroborated", "reported", "conflicting")
        },
        "waiting": [
            {
                "id": p["id"],
                "revision": p["revision"],
                "status": p["status"],
                "institution": p["institution"]["name"],
                "kind": p["kind"],
                "title": p["title"],
                "start_year": p["start_year"],
                "end_year": p["end_year"],
            }
            for p in waiting
        ],
        "run": runs[0] if runs else None,
        "removed": profile.get("removed"),
    }


def _people(args, parser):
    ids = list(args.author)
    if args.cohort:
        ids += [
            line.split("#")[0].strip()
            for line in Path(args.cohort).read_text(encoding="utf-8").splitlines()
        ]
    ids = [str(UUID(value)) for value in ids if value]
    if not ids:
        parser.error("Give at least one person UUID or a cohort file")
    return list(dict.fromkeys(ids))


def corpus(author_id, content=None, rounds=200):
    """Read the corpus manifest, repeating while the service is still building it."""
    if content is None:
        from .semantic import SemanticLibrary

        content = SemanticLibrary(private=False)
    for _ in range(rounds):
        manifest = content.corpus(author_id)
        if not manifest["pending"]:
            break
    return manifest


def main(argv):
    parser = argparse.ArgumentParser(
        prog="fridica-scholar profile",
        description="Build research profiles from registry records and public pages in "
        "resumable steps. Only a curator accepts a fact.",
    )
    commands = parser.add_subparsers(dest="command", required=True)
    start = commands.add_parser(
        "start", help="Save a plan for each person. No provider is contacted yet."
    )
    start.add_argument("author", nargs="*", help="Person UUID")
    start.add_argument("--cohort", help="File with one person UUID per line")
    start.add_argument(
        "--sources",
        default="orcid,openalex,wikidata",
        help="Comma-separated registries to read",
    )
    start.add_argument(
        "--requests", type=int, default=20, help="Request budget per run"
    )
    start.add_argument(
        "--advance", action="store_true", help="Also run each plan until it stops"
    )
    step = commands.add_parser(
        "advance", help="Run a saved plan until it completes or stops"
    )
    step.add_argument("run", help="Run UUID")
    step.add_argument(
        "--wait",
        type=int,
        default=60,
        help="Seconds to wait out brief provider failures",
    )
    show = commands.add_parser(
        "status", help="Show sections, waiting facts and the last run"
    )
    show.add_argument("author", help="Person UUID")
    listing = commands.add_parser(
        "sources", help="List a person's sources and their state"
    )
    listing.add_argument("author", help="Person UUID")
    adding = commands.add_parser(
        "add-source",
        help="Register a public page, CV, thesis record or genealogy page to read",
    )
    adding.add_argument("author", help="Person UUID")
    adding.add_argument("kind", choices=("page", "cv", "thesis", "genealogy"))
    adding.add_argument("url", help="Public address of the page or document")
    reading = commands.add_parser(
        "collect", help="Read the person's pending public pages on this computer"
    )
    reading.add_argument("author", help="Person UUID")
    reading.add_argument("--limit", type=int, default=5, help="Most pages to read now")
    finding = commands.add_parser(
        "find", help="Search the web for the person's own pages and register them"
    )
    finding.add_argument("author", help="Person UUID")
    listed = commands.add_parser(
        "works", help="List the works sources name and where each stands in the library"
    )
    listed.add_argument("author", help="Person UUID")
    listed.add_argument(
        "--state", choices=("confirmed", "rejected", "review", "missing")
    )
    listed.add_argument(
        "--import", dest="work", help="Import one missing work by its listed id"
    )
    written = commands.add_parser(
        "corpus",
        help="Build and show the person's writing corpus. Needs SCHOLAR_CONTENT_TOKEN.",
    )
    written.add_argument("author", help="Person UUID")
    written.add_argument(
        "--unobtainable", metavar="PAPER", help="Record that no text can be obtained"
    )
    written.add_argument("--evidence", help="Why the paper cannot be obtained")
    fetching = commands.add_parser(
        "fetch",
        help="Index the person's missing works from open copies and record the rest",
    )
    fetching.add_argument("author", help="Person UUID")
    fetching.add_argument(
        "--dir",
        default="profile-missing",
        help="Folder for one file per person that lists the works still not indexed",
    )
    fetching.add_argument(
        "--limit", type=int, default=20, help="Most works to look for now"
    )
    fetching.add_argument(
        "--again",
        action="store_true",
        help="Look again for works that were not found in the last 30 days",
    )
    fetching.add_argument(
        "--abstracts",
        action="store_true",
        help="Also look for conference abstracts. They are left alone by default",
    )
    fetching.add_argument(
        "--allow-provider",
        action="store_true",
        help="Send each PDF found to the selected agent CLI to parse it, then save it "
        "with SCHOLAR_CONTENT_TOKEN, or with --catalogue. Without this the open "
        "copies are only listed",
    )
    fetching.add_argument(
        "--provider",
        choices=("codex", "claude"),
        help="Agent CLI that parses PDFs. Defaults to SCHOLAR_PDF_PROVIDER, then codex",
    )
    fetching.add_argument(
        "--catalogue",
        action="store_true",
        help="Save to the shared catalogue through the personal account of "
        "SCHOLAR_LIBRARY_TOKEN, in place of a content library",
    )
    fetching.add_argument(
        "--library",
        metavar="MANAGER:LIBRARY",
        default=os.environ.get("SCHOLAR_FETCH_LIBRARY"),
        help="Content library that receives the articles. Not a Zotero library. "
        "Defaults to SCHOLAR_FETCH_LIBRARY. With --catalogue it only names the "
        "source in the account, open-access:profiles by default",
    )
    saved = commands.add_parser(
        "copy", help="Submit a CV you received or a page you saved in your browser"
    )
    saved.add_argument("author", help="Person UUID")
    saved.add_argument("file", help="A PDF, HTML or text file")
    saved.add_argument(
        "--kind",
        required=True,
        choices=("cv", "page", "thesis", "genealogy", "linkedin", "google_scholar"),
    )
    saved.add_argument(
        "--url",
        help="Address the copy was saved from. Optional for a CV or a thesis",
    )
    gone = commands.add_parser(
        "remove",
        help="Delete what was collected about a person and refuse to collect again",
    )
    gone.add_argument("author", help="Person UUID")
    gone.add_argument("--evidence", required=True, help="Who asked and why")
    gone.add_argument(
        "--restore",
        action="store_true",
        help="Allow the profile to be built again. Nothing comes back",
    )
    tree = commands.add_parser(
        "lineage", help="Show who trained the person and whom they trained"
    )
    tree.add_argument("author", help="Person UUID")
    tree.add_argument("--depth", type=int, help="Generations each way, 1 to 4")
    tree.add_argument(
        "--mentor", metavar="PERSON", help="Record this person as a mentor"
    )
    tree.add_argument(
        "--kind",
        choices=(
            "doctoral_advisor",
            "doctoral_coadvisor",
            "masters_advisor",
            "undergraduate_advisor",
            "postdoctoral_mentor",
        ),
    )
    tree.add_argument("--evidence", help="The document that states the mentorship")
    args = parser.parse_args(argv)
    token = os.environ.get("SCHOLAR_TOKEN")
    if not token:
        parser.error("Set SCHOLAR_TOKEN to the curator credential")
    db = Library(token=token)

    def brief(run):
        return {
            "run": run["id"],
            "author": run["author_id"],
            "state": run["state"],
            "reason": run.get("reason"),
            "step": run["step"],
            "requests": run["requests"],
            "tasks": [
                {"subject": t["subject"], "state": t["state"], "outcome": t["outcome"]}
                for t in run["tasks"]
            ],
        }

    try:
        if args.command == "start":
            options = {
                "sources": [s for s in args.sources.split(",") if s],
                "requests": args.requests,
            }
            result = []
            for author in _people(args, parser):
                try:
                    run = db.start_profile_run(author, **options)
                    if args.advance:
                        run = advance(db, run["id"])
                    result.append(brief(run))
                except LibraryError as error:
                    # One person's problem does not stop the cohort.
                    result.append(
                        {"author": author, "error": str(error), "status": error.status}
                    )
        elif args.command == "advance":
            result = brief(advance(db, str(UUID(args.run)), wait=args.wait))
        elif args.command == "status":
            result = status(db, str(UUID(args.author)))
        elif args.command == "sources":
            result = db.profile_sources(str(UUID(args.author)))
        elif args.command == "remove":
            change = db.restore_profile if args.restore else db.remove_profile
            result = change(str(UUID(args.author)), evidence=args.evidence)
        elif args.command == "lineage":
            author = str(UUID(args.author))
            if args.mentor:
                if not (args.kind and args.evidence):
                    parser.error("--mentor needs --kind and --evidence")
                result = db.add_mentorship(
                    author, str(UUID(args.mentor)), args.kind, evidence=args.evidence
                )
            else:
                result = db.lineage(author, depth=args.depth)
        elif args.command == "works":
            author = str(UUID(args.author))
            if args.work:
                result = db.import_known_work(author, str(UUID(args.work)))
            else:
                result = db.known_works(author)
                if args.state:
                    result["works"] = [
                        w for w in result["works"] if w["state"] == args.state
                    ]
        elif args.command == "corpus":
            author = str(UUID(args.author))
            if args.unobtainable:
                if not args.evidence:
                    parser.error("--unobtainable needs --evidence")
                result = db.mark_unobtainable(
                    author, str(UUID(args.unobtainable)), evidence=args.evidence
                )
            else:
                result = corpus(author)
        elif args.command == "find":
            result = profile_sources.find(db, str(UUID(args.author)))
        elif args.command == "fetch":
            content = library = None
            if args.allow_provider:
                from .semantic import SemanticLibrary

                if args.library:
                    library = tuple(args.library.partition(":")[::2])
                if not args.catalogue and not (library and all(library)):
                    parser.error(
                        "--allow-provider needs --catalogue or --library MANAGER:LIBRARY"
                    )
                article.select_provider(args.provider)
                content = SemanticLibrary(private=args.catalogue)
            elif args.catalogue:
                parser.error("--catalogue needs --allow-provider")
            result = profile_fetch.fetch_missing(
                db,
                str(UUID(args.author)),
                args.dir,
                content=content,
                library=library,
                limit=args.limit,
                again=args.again,
                abstracts=args.abstracts,
            )
        elif args.command == "add-source":
            result = db.add_profile_source(str(UUID(args.author)), args.kind, args.url)
        else:
            author = str(UUID(args.author))
            if args.command == "collect":
                read = profile_sources.collect(db, author, limit=args.limit)
            else:
                read = [
                    profile_sources.copy(db, author, args.kind, args.file, url=args.url)
                ]
            result = {"read": read}
            if any(item.get("claims") for item in read):
                # Ask the registry about institutions the texts name, then compare.
                run = db.start_profile_run(author, sources=[])
                result["comparison"] = brief(advance(db, run["id"]))
    except (LibraryError, profile_sources.SourceError, OSError, ValueError) as error:
        parser.exit(1, f"fridica-scholar profile: {error}\n")
    print(json.dumps(result, indent=2, ensure_ascii=False))
    return 0
