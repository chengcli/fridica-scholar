"""Build a curator plan from public editions, never from personal library metadata."""

import html
import re
import unicodedata
from collections import defaultdict
from difflib import SequenceMatcher

from .enrichment_authors import match_authors, name_key
from .enrichment_sources import _doi, _identifiers


def _text(value):
    if isinstance(value, list):
        value = next(iter(value), None)
    if not isinstance(value, str):
        return ""
    return " ".join(html.unescape(re.sub(r"</?[a-zA-Z][^>]*>", "", value)).split())


def _title(value):
    text = unicodedata.normalize("NFKD", _text(value).casefold())
    return "".join(c for c in text if c.isalnum())


def _year(source, row):
    if source == "crossref":
        for field in ("published-print", "published", "issued", "published-online"):
            try:
                return int(row[field]["date-parts"][0][0])
            except (KeyError, IndexError, TypeError, ValueError):
                continue
    try:
        return int(row.get("publication_year") or row.get("year"))
    except (TypeError, ValueError):
        return None


def _matches(paper, source, work):
    if paper["doi"] not in _identifiers(source, work):
        return False
    left, right = _title(paper["title"]), _title(work.get("title"))
    year = _year(source, work)
    if (
        not right
        or max(len(left), len(right)) > 4096
        or not year
        or not 1 <= year <= 9999
    ):
        return False
    if paper.get("year") and abs(year - paper["year"]) > 1:
        return False
    return left == right or (
        min(len(left), len(right)) >= 32
        and re.findall(r"\d+", left) == re.findall(r"\d+", right)
        and SequenceMatcher(None, left, right, autojunk=False).ratio() >= 0.96
    )


def _issn(raw):
    if not isinstance(raw, str):
        return None
    digits = raw.replace("-", "").upper()
    if not re.fullmatch(r"[0-9]{7}[0-9X]", digits):
        return None
    check = sum(int(n) * (8 - i) for i, n in enumerate(digits[:7]))
    if "0123456789X"[-check % 11] == digits[7]:
        return digits[:4] + "-" + digits[4:]


def _journal(sources):
    oa, cr = sources.get("openalex", {}), sources.get("crossref", {})
    serial = (oa.get("primary_location") or {}).get("source") or {}
    link = _issn(serial.get("issn_l"))
    media = set(map(_issn, serial.get("issn") or []))
    if (
        not link
        or link not in media
        or serial.get("type") != "journal"
        or serial.get("is_suspected_hijacked")
    ):
        return None
    registered = set(map(_issn, cr.get("ISSN") or []))
    ads = sources.get("ads", {}).get("issn") or []
    if isinstance(ads, str):
        ads = [ads]
    corroborated = (registered or set(map(_issn, ads))) - {None}
    if not media & corroborated or registered - media or None in registered:
        return None
    title = _text(cr.get("container-title")) or _text(serial.get("display_name"))
    if title:
        return {
            "title": title,
            "issn_l": link,
            "issns": sorted(media - {None}),
            "publisher": _text(cr.get("publisher")) or None,
        }


def _references(records):
    # Resolve external work codes only inside the verified DOI inventory.
    by_code = defaultdict(set)
    for doi, sources in records.items():
        for source, field in (("openalex", "id"), ("ads", "bibcode")):
            code = sources.get(source, {}).get(field)
            if isinstance(code, str) and code:
                by_code[source, code].add(doi)
    for doi, sources in records.items():
        matches = defaultdict(set)
        for ref in sources.get("crossref", {}).get("reference") or []:
            cited = _doi(ref.get("DOI")) if isinstance(ref, dict) else None
            if cited in records and cited != doi:
                matches[cited].add("Crossref reference.DOI")
        for source, field in (("openalex", "referenced_works"), ("ads", "reference")):
            for code in sources.get(source, {}).get(field) or []:
                if isinstance(code, str):
                    candidates = by_code.get((source, code), set())
                    if len(candidates) == 1 and doi not in candidates:
                        matches[next(iter(candidates))].add(f"{source} {field}")
        for target, evidence in sorted(matches.items()):
            if len(evidence) >= 2:
                yield doi, target, ", ".join(sorted(evidence))


def _consistent_names(keys):
    # Already anchored by a publisher/author ORCID. Allow missing middle
    # names and abbreviated given names, but never merge two full spellings.
    parts = [key.split() for key in keys]
    if not parts or any(len(p) < 2 for p in parts) or len({p[-1] for p in parts}) != 1:
        return False
    for i in range(max(map(len, parts)) - 1):
        col = [p[i] for p in parts if i < len(p) - 1]
        if len({s[0] for s in col}) != 1 or len({s for s in col if len(s) > 1}) > 1:
            return False
    return True


def _assignments(papers, records, profiles, report):
    known = {a["orcid"]: a for a in profiles if a.get("orcid")}
    alex = defaultdict(set)
    ids = defaultdict(set)
    names = defaultdict(set)
    choices = []
    for a in profiles:
        if a.get("openalex_id"):
            alex[a["openalex_id"]].add(a.get("orcid"))
            ids[a.get("orcid")].add(a["openalex_id"])
    for doi, sources in records.items():
        p = papers[doi]
        for candidate in match_authors(p["bylines"], sources, corroborate=True):
            oid, aid = candidate["orcid"], candidate["openalex_id"]
            names[oid].add(name_key(candidate["name"]))
            if aid:
                alex[aid].add(oid)
                ids[oid].add(aid)
            choices.append(dict(candidate, paper_id=p["id"], doi=doi))

    people = {}
    for item in choices:
        doi, oid = item["doi"], item["orcid"]
        existing = known.get(oid)
        if (
            any(len(alex[i]) > 1 for i in ids[oid])
            or not _consistent_names(names[oid])
            or existing
            and not any(
                _consistent_names(names[oid] | {name_key(s)})
                for s in [existing["name"], *existing["aliases"]]
            )
        ):
            report["held"].append([doi, "ambiguous profile", item["entry_id"]])
            continue
        if existing and any(
            a["id"] == existing["id"] and a["status"] not in ("suggested", "confirmed")
            for a in papers[doi]["authors"]
        ):
            report["held"].append([doi, "prior decision", item["entry_id"]])
            continue
        if len(ids[oid]) > 1:
            if existing and existing.get("openalex_id"):
                report["held"].append(
                    [doi, "prior OpenAlex conflict", item["entry_id"]]
                )
                continue
            # Different provider clusters can report the same verified ORCID.
            # Keep the ORCID evidence but never guess the correct cluster.
            item["openalex_id"] = None
            item["evidence"] += " Multiple OpenAlex IDs. No OpenAlex ID assigned."
        if not existing and len(item["name"]) > len(
            people.get(oid, {}).get("name", "")
        ):
            people[oid] = {
                "name": item["name"],
                "orcid": oid,
                "openalex_id": next(iter(ids[oid])) if len(ids[oid]) == 1 else None,
            }
        item["evidence"] = f"DOI {doi}. " + item["evidence"]
        report["links"].append(item)
    report["people"] = list(people.values())
    for link in report["links"]:
        profile = known.get(link["orcid"]) or people[link["orcid"]]
        link["profile_name"] = profile["name"]
        if profile.get("id"):
            link["profile_id"] = profile["id"]


def ordered_orcids(bylines, proposed):
    """Return the verified subset in source order, or None for a conflict."""
    by_pos = defaultdict(set)
    for entry in bylines:
        oid = entry.get("author_orcid") or proposed.get(entry["id"])
        if oid:
            by_pos[entry["position"]].add(oid)
    ids = [next(iter(o)) for _, o in sorted(by_pos.items()) if len(o) == 1]
    if len(ids) != len(set(ids)) or len(ids) != len(by_pos):
        return None
    return ids


def build_plan(papers, sources, authors, citations, catalogue=()):
    """Return only new decisions. Existing curated editions are never replaced."""
    plan = {"people": [], "links": [], "citations": [], "articles": [], "held": []}
    works = {p["doi"]: p for p in papers if p.get("doi")}
    if len(works) != sum(bool(p.get("doi")) for p in papers):
        raise ValueError("Duplicate DOI in inventory")
    plan["inventory"] = {p["id"]: doi for doi, p in works.items()}
    records = {}
    for doi, paper in sorted(works.items()):
        raw = sources.get(doi, {})
        matched = {
            s: raw[s]
            for s in ("crossref", "openalex", "ads")
            if raw.get(s) and _matches(paper, s, raw[s])
        }
        if (
            len(matched) < 2
            or (raw.get("openalex") or {}).get("is_retracted")
            or (raw.get("crossref") or {}).get("update-to")
        ):
            plan["held"].append([doi, "insufficient edition evidence"])
        else:
            records[doi] = matched
    _assignments(works, records, authors, plan)
    edges = {(c["citing"], c["cited"]) for c in citations}
    references = defaultdict(list)
    for citing, cited, evidence in _references(records):
        pair = works[citing]["id"], works[cited]["id"]
        references[citing].append(cited)
        if pair not in edges:
            plan["citations"].append(
                {
                    "citing": pair[0],
                    "cited": pair[1],
                    "citing_doi": citing,
                    "cited_doi": cited,
                    "evidence": f"{citing} cites {cited}. Matched by {evidence}.",
                }
            )
    positions = {p["entry_id"]: p["orcid"] for p in plan["links"]}
    journals = {doi: _journal(rows) for doi, rows in records.items()}
    owners = defaultdict(set)
    for j in [*journals.values(), *(r.get("journal") for r in catalogue)]:
        if j:
            for code in j["issns"]:
                owners[code].add(j["issn_l"])
    published = {a["doi"]: a for a in catalogue}
    plan["reference_appends"] = []
    for doi, rows in records.items():
        if doi in published:
            article = published[doi]
            # Only newly proposed edges. Do not restore a previously removed
            # catalogue reference merely because the trusted graph retains it.
            missing = sorted(
                ref for ref in references[doi]
                if (works[doi]["id"], works[ref]["id"]) not in edges
                and ref not in article["citation_dois"]
            )
            if missing:
                plan["reference_appends"].append({
                    "doi": doi,
                    "expected_revision": article["revision"],
                    "citation_dois": missing,
                })
            continue
        primary = "crossref" if "crossref" in rows else "openalex"
        meta = rows[primary]
        journal = journals[doi]
        if journal and any(len(owners[s]) > 1 for s in journal["issns"]):
            journal = None
        if not journal:
            plan["held"].append([doi, "no verified journal"])
        ids = ordered_orcids(works[doi]["bylines"], positions)
        if ids is None:
            ids = []
            plan["held"].append([doi, "conflicting author order"])
        evidence = (
            f"DOI {doi}. Title and year from {primary}, checked against "
            + ", ".join(s for s in rows if s != primary)
            + "."
        )
        if journal:
            evidence += " OpenAlex ISSN-L and matching registry ISSN."
        evidence += " Only verified ORCIDs in source order. Internal references use deposited DOI or matching OpenAlex and ADS references."
        plan["articles"].append(
            {
                "doi": doi,
                "title": _text(meta["title"]),
                "year": _year(primary, meta),
                "journal": journal,
                "author_orcids": ids,
                "citation_dois": references[doi],
                "evidence": evidence,
                "expected_revision": 0,
            }
        )
    return plan
