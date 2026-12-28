"""Propose assignments on a single DOI whose work metadata was already checked."""

import re
import unicodedata
from collections import defaultdict
from typing import NamedTuple


def normalize_orcid(value):
    """Return the canonical ORCID after checking ISO 7064 MOD 11-2."""
    if not isinstance(value, str):
        return None
    raw = re.sub(
        r"^https?://orcid\.org/", "", value.strip(), flags=re.IGNORECASE
    ).upper()
    if not re.fullmatch(r"[0-9]{15}[0-9X]|(?:[0-9]{4}-){3}[0-9]{3}[0-9X]", raw):
        return None
    digits = raw.replace("-", "")
    total = 0
    for digit in digits[:-1]:
        total = (total + int(digit)) * 2
    if digits[-1] != "0123456789X"[(12 - total % 11) % 11]:
        return None
    return "-".join(digits[i : i + 4] for i in range(0, 16, 4))


def _display(value):
    if not isinstance(value, str) or value.count(",") > 1:
        return ""
    if "," in value:
        family, given = value.split(",")
        value = f"{given} {family}"
    return " ".join(unicodedata.normalize("NFC", value).split())


def name_key(value):
    """Use the same conservative comma, period and space rules as discovery."""
    return " ".join(_display(value).lower().replace(".", "").split())


def _openalex_id(value):
    if isinstance(value, str):
        key = value.strip().removeprefix("https://openalex.org/").upper()
        if re.fullmatch("A[1-9][0-9]{0,19}", key):
            return key
    return None


class _Claim(NamedTuple):
    name: str
    orcid: str | None
    origin: str
    primary: bool = False
    openalex: str | None = None


def _identifier(value):
    # ADS preserves absent identifiers with a dash at that position.
    if value in (None, "", "-"):
        return None
    return normalize_orcid(value) or "invalid"


def _providers(sources):
    """Keep each array intact. Filtering blank rows would shift the author order."""
    crossref = (sources.get("crossref") or {}).get("author")
    if isinstance(crossref, list) and crossref:
        rows = []
        for person in crossref:
            person = person if isinstance(person, dict) else {}
            given, family = person.get("given"), person.get("family")
            name = (
                f"{given} {family}"
                if all(
                    isinstance(part, str) and part.strip() for part in (given, family)
                )
                else ""
            )
            origin = "Crossref author.ORCID"
            if person.get("authenticated-orcid") is True:
                origin += " (authenticated)"
            rows.append(_Claim(name, _identifier(person.get("ORCID")), origin, True))
        yield rows

    ads = sources.get("ads") or {}
    authors = ads.get("author")
    if isinstance(authors, list) and authors:
        for field in ("orcid_pub", "orcid_user", "orcid_other"):
            ids = ads.get(field)
            if isinstance(ids, list) and len(ids) == len(authors):
                yield [
                    _Claim(
                        name, _identifier(oid), f"ADS {field}", field != "orcid_other"
                    )
                    for name, oid in zip(authors, ids)
                ]

    work = sources.get("openalex") or {}
    authorships = work.get("authorships")
    if (
        isinstance(authorships, list)
        and authorships
        and not work.get("is_authors_truncated")
    ):
        rows = []
        for slot in authorships:
            slot = slot if isinstance(slot, dict) else {}
            person = slot.get("author")
            person = person if isinstance(person, dict) else {}
            name = slot.get("raw_author_name") or person.get("display_name")
            rows.append(
                _Claim(
                    name,
                    _identifier(person.get("orcid")),
                    "OpenAlex authorships",
                    openalex=_openalex_id(person.get("id")),
                )
            )
        yield rows


def _ambiguous(rows):
    # An initial plus family name may describe a second, fully spelled out person.
    keys = [name_key(r.name).split() for r in rows]
    groups = defaultdict(list)
    for i, parts in enumerate(keys):
        if len(parts) >= 2:
            groups[parts[0][0], parts[-1]].append(i)
    return {
        i
        for group in groups.values()
        if len(group) > 1
        and (
            any(len(keys[j][0]) == 1 for j in group)
            or len({tuple(keys[j]) for j in group}) != len(group)
        )
        for i in group
    }


def match_authors(bylines, sources, *, corroborate=False):
    """Return evidence for unassigned positions. Never infer a person from a name.

    The caller checks the DOI and title first, then checks profile uniqueness,
    curator decisions and entry revisions again before accepting any proposal.
    """
    local = defaultdict(list)
    for entry in bylines:
        local[entry["source"]].append(entry)
    providers = list(_providers(sources))
    if not local or not providers:
        return []
    # A repeated identifier, a contradictory source or an explicit unlink makes
    # that position unsafe even if another source has a plausible assignment.
    claims = defaultdict(list)
    positions = defaultdict(set)
    alex_ids = defaultdict(set)
    blocked = set()
    for rows in providers:
        blocked.update(_ambiguous(rows))
        for i, row in enumerate(rows):
            if row.orcid:
                claims[i].append((row, len(rows)))
                positions[row.orcid].add(i)
            if row.openalex:
                positions[row.openalex].add(i)
                alex_ids[i].add(row.openalex)

    for entries in local.values():
        entries.sort(key=lambda x: x["position"])
        rows = []
        for i, entry in enumerate(entries):
            if entry["position"] != i + 1:
                return []
            person = entry["contributor"]
            key = name_key(person.get("name"))
            claimed = _identifier(person.get("orcid"))
            linked = _identifier(entry.get("author_orcid"))
            alex = _openalex_id(person.get("openalex_id"))
            if entry.get("author_id") and not linked:
                blocked.add(i)
            if not entry.get("author_id") and (
                entry.get("revision") or entry.get("evidence")
            ):
                blocked.add(i)
            if person.get("openalex_id") and not alex:
                blocked.add(i)
            rows.append(_Claim(key, claimed, "source", openalex=alex))
            for oid in (claimed, linked):
                if oid:
                    claims[i].append((_Claim(key, oid, "source"), len(entries)))
                    positions[oid].add(i)
            if alex:
                positions[alex].add(i)
                alex_ids[i].add(alex)
        blocked.update(_ambiguous(rows))
    for indices in positions.values():
        if len(indices) > 1:
            blocked.update(indices)

    result = []
    for entries in local.values():
        for i, entry in enumerate(entries):
            if i in blocked or entry.get("author_id") or len(alex_ids[i]) > 1:
                continue
            person = entry["contributor"]
            key = name_key(person.get("name"))
            if len(key.split()) < 2 or not all(
                any(c.isalpha() for c in t) for t in key.split()
            ):
                continue
            ids = {row.orcid for row, _ in claims[i]}
            if len(ids) != 1 or "invalid" in ids:
                continue
            matches = [
                row
                for row, size in claims[i]
                if name_key(row.name) == key
                and size == len(entries)
                and row.origin != "source"
            ]
            if corroborate and len({row.origin.split()[0] for row in matches}) < 2:
                continue
            name = next((_display(row.name) for row in matches if row.primary), "")
            if not name or len(name.encode("utf-8")) > 512:
                continue
            alex = next((row.openalex for row in matches if row.openalex), None)
            if (
                person.get("openalex_id")
                and _openalex_id(person["openalex_id"]) != alex
            ):
                continue
            oid = ids.pop()
            origins = ", ".join(row.origin for row in matches)
            result.append(
                {
                    "entry_id": entry["id"],
                    "position": i + 1,
                    "name": name,
                    "orcid": oid,
                    "openalex_id": alex,
                    "evidence": (
                        f"{origins} report ORCID {oid} at position {i + 1} of {len(entries)}. "
                        "The source name and position agree."
                    ),
                }
            )
    return result
