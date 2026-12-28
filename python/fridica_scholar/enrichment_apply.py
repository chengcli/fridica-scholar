"""Apply a reviewed enrichment plan through the curator API, without replacing records."""

from .enrichment import ordered_orcids
from .enrichment_authors import name_key, normalize_orcid
from .library import LibraryError


class _Conflict(Exception):
    """Only fixed, non-sensitive reasons may go in the report."""


def _link(db, paper, link, people, profiles, owners, counts):
    oid = link["orcid"]
    if not oid or normalize_orcid(oid) != oid:
        raise _Conflict("invalid_orcid")
    person = profiles.get(oid)
    proposed = people.get(oid)
    if not person and not proposed:
        raise _Conflict("missing_profile")
    profile = person or proposed
    # The reviewed profile name can be fuller than the exact spelling on
    # this paper, e.g. a middle initial. Check each against its own source.
    if link.get("profile_id") and link["profile_id"] != profile.get("id"):
        raise _Conflict("profile_changed")
    if name_key(link.get("profile_name", link["name"])) not in {
        name_key(s) for s in (profile["name"], *profile.get("aliases", []))
    }:
        raise _Conflict("profile_changed")
    ids = {
        p["openalex_id"] for p in (person, proposed, link) if p and p.get("openalex_id")
    }
    if len(ids) > 1 or any(key in owners and owners[key] != oid for key in ids):
        raise _Conflict("identifier_conflict")
    entries = db.bylines(link["paper_id"])
    entry = next((e for e in entries if e["id"] == link["entry_id"]), None)
    if (
        not entry
        or entry["position"] != link["position"]
        or entry.get("paper_id", link["paper_id"]) != link["paper_id"]
    ):
        raise _Conflict("stale_position")
    source = entry["contributor"]
    if not name_key(link["name"]) or name_key(source["name"]) != name_key(link["name"]):
        raise _Conflict("changed_name")
    alex = profile.get("openalex_id")
    if source.get("orcid") not in (None, oid) or source.get("openalex_id") not in (
        None,
        alex,
    ):
        raise _Conflict("source_conflict")
    if entry.get("author_id"):
        if (
            person
            and entry["author_id"] == person["id"]
            and entry.get("author_orcid") == oid
        ):
            return
        raise _Conflict("already_assigned")
    if entry["revision"] != 0 or entry.get("evidence"):
        raise _Conflict("previously_reviewed")
    for other in entries:
        if other["id"] == entry["id"] or other["source"] != entry["source"]:
            continue
        peer = other["contributor"]
        if (
            (person and other.get("author_id") == person["id"])
            or peer.get("orcid") == oid
            or (alex and peer.get("openalex_id") == alex)
            or name_key(peer["name"]) == name_key(source["name"])
        ):
            raise _Conflict("competing_position")

    if not person:
        person = db.create_author(proposed["name"], orcid=oid, openalex_id=alex)
        profiles[oid] = person
        if alex:
            owners[alex] = oid
        counts["profiles"] += 1
        # Creating a profile can immediately produce a revisioned suggestion.
        paper = db.paper(link["paper_id"])
    author = person["id"]
    current = next((a for a in paper["authors"] if a["id"] == author), None)
    if current and current["status"] not in ("confirmed", "suggested"):
        raise _Conflict("prior_decision")
    if not current or current["status"] != "confirmed":
        db.set_authorship(
            link["paper_id"],
            author,
            "confirmed",
            expected_revision=current["revision"] if current else 0,
            evidence=link["evidence"],
        )
        counts["confirmations"] += 1
    db.link_byline(entry["id"], author, expected_revision=0, evidence=link["evidence"])
    counts["links"] += 1


def apply_plan(db, plan):
    """Count new writes and report skipped plan indices. A partial run can be replayed."""
    result = dict.fromkeys(
        ("profiles", "confirmations", "links", "citations", "articles"), 0
    )
    result["conflicts"] = []

    def skip(section, index, error):
        if isinstance(error, LibraryError):
            if error.status not in (400, 404, 409, 422):
                raise error
            reason = f"http_{error.status}"
        else:
            reason = str(error)
        result["conflicts"].append(
            {"section": section, "index": index, "reason": reason}
        )

    authors = db.authors()
    profiles = {a["orcid"]: a for a in authors if a.get("orcid")}
    owners = {a["openalex_id"]: a.get("orcid") for a in authors if a.get("openalex_id")}
    people = {p["orcid"]: p for p in plan["people"]}
    blocked = set()
    for index, link in enumerate(plan["links"]):
        doi = link.get("doi")
        try:
            paper = db.paper(link["paper_id"])
            doi = doi or paper.get("doi")
            if not doi or paper.get("doi") != doi:
                raise _Conflict("stale_doi")
            _link(db, paper, link, people, profiles, owners, result)
        except (LibraryError, _Conflict) as error:
            blocked.add((doi, link["orcid"]))
            skip("links", index, error)

    citations = {}
    paper_dois = {}
    failed_citing = set()
    for index, edge in enumerate(plan["citations"]):
        citing, cited = edge["citing"], edge["cited"]
        try:
            for paper_id, key in ((citing, "citing_doi"), (cited, "cited_doi")):
                if key in edge:
                    if paper_id not in paper_dois:
                        paper_dois[paper_id] = db.paper(paper_id).get("doi")
                    if not edge[key] or paper_dois[paper_id] != edge[key]:
                        raise _Conflict("stale_citation")
            if citing not in citations:
                citations[citing] = {
                    c["cited"] for c in db.citations(citing) if c["citing"] == citing
                }
            if cited not in citations[citing]:
                db.add_citation(citing, cited, evidence=edge["evidence"])
                citations[citing].add(cited)
                result["citations"] += 1
        except (LibraryError, _Conflict) as error:
            failed_citing.add(citing)
            skip("citations", index, error)

    by_doi = {doi: pid for pid, doi in plan["inventory"].items()}
    for index, article in enumerate(plan["articles"]):
        doi = article["doi"]
        try:
            if article.get("expected_revision", 0) != 0:
                raise _Conflict("replacement_forbidden")
            if any(
                oid not in profiles or (doi, oid) in blocked or (None, oid) in blocked
                for oid in article.get("author_orcids", [])
            ):
                raise _Conflict("unverified_author")
            try:
                db.catalogue_article(doi)
            except LibraryError as error:
                if error.status != 404:
                    raise
                # Existing links and citations can be withdrawn between
                # preview and publication, even when no new link is planned.
                pid = by_doi.get(doi)
                if not pid:
                    raise _Conflict("stale_doi")
                if pid in failed_citing:
                    raise _Conflict("failed_citation")
                refs = article.get("citation_dois", [])
                if refs:
                    current = {
                        c["cited"] for c in db.citations(pid) if c["citing"] == pid
                    }
                    if any(by_doi.get(ref) not in current for ref in refs):
                        raise _Conflict("missing_citation")
                orcids = article.get("author_orcids", [])
                if orcids and ordered_orcids(db.bylines(pid), {}) != orcids:
                    raise _Conflict("changed_byline")
                db.curate_article({**article, "expected_revision": 0})
                result["articles"] += 1
        except (LibraryError, _Conflict) as error:
            skip("articles", index, error)
    return result
