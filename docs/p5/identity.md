# Distinguish authors who share a name

A **byline** is a paper's author list in the order shown. A **byline entry**
is one name at one position in that list, as reported by a particular source.

Two people called A. Lee can appear on the same paper. Give each occurrence
its own UUID immediately. When a curator verifies which A. Lee wrote which
paper, link each occurrence to the right person. The same person can have
many byline entries, one stable profile UUID and one verified ORCID when
available.

## What PostgreSQL stores

| Identifier | What it identifies | What happens on review |
| --- | --- | --- |
| Paper UUID | One work across sources | Confirm or reject a person's authorship for the whole paper. |
| Byline entry UUID | One contributor at a one-based position in one source's byline for that paper | Keep the UUID and source text. Set `author_id` to the verified person UUID or leave it null. |
| Person UUID | One Scholar profile, even if its display name or aliases change | Reuse it across papers. A namesake gets a separate profile. |
| ORCID | An optional external identifier unique among profiles | Set it on the person. Linked entries return the current value in `author_orcid`. The source's own claim stays in `contributor.orcid`. |

[Migration 0005](../../migrations/0005_byline_identity.sql) backfills one
entry per saved contributor, including repeated names and copies from
different sources. It preserves paper and profile UUIDs and existing
authorship decisions. It creates no profiles or assignments. The registry
reserves UUIDs across all three record types, including retired entries.
A pre-existing collision stops the migration for investigation.

An unchanged import or a topic edit preserves entry UUIDs. Changing a
contributor or moving them to a different position retires the old entry.
When the list changes, indistinguishable duplicates in either list get
fresh entries even if one still occupies the same position. This prevents a
remaining A. Lee from inheriting a removed namesake's assignment. Read the
current entries again after a correction.

## Compare candidates for one entry

Use `db.byline_candidates(entry_id)` to compare saved profiles for a
specific name on a paper. Either metadata role can make this read. It uses
one PostgreSQL snapshot and makes no provider requests. It leaves profiles,
suggestions, assignments and events unchanged. This works on schema 0005
with a server and Python client that include P5.2.

The example uses a paper UUID from `db.papers()`. Select the position and
source before interpreting an author match.

```python
from fridica_scholar import Library

db = Library()
paper_id = input("Paper UUID > ").strip()
for entry in db.bylines(paper_id):
    print(entry["source"], entry["position"], entry["contributor"]["name"], entry["id"])

report = db.byline_candidates(input("Entry UUID > ").strip())
print(report["outcome"], report["reason"], report["review_author_id"])
for candidate in report["candidates"]:
    author = candidate["author"]
    print(author["name"], author["id"], author["orcid"], candidate["status"])
    print(candidate["evidence"], candidate["conflicts"])
```

| Outcome | How to use the result |
| --- | --- |
| `linked` | The existing assignment is in `entry.author_id`. Inspect new conflicts before making corrections. |
| `review` | `review_author_id` identifies one person to verify. Only a curator can confirm authorship and link the position. |
| `unresolved` | Keep the entry provisional. The reason explains missing evidence, competing profiles, conflicting identifiers or a cleared assignment. An empty candidate list means there is no matching profile in this library. |

Only `review` returns a non-null `review_author_id`. Never choose the first
row of an unresolved result. The final UUID sort gives tied names a stable
display order. A stale or unknown entry UUID returns HTTP 404. Refresh the
paper's bylines to check for a source correction.

### How evidence affects the result

Scholar considers the linked person and profiles matching a stored ORCID,
OpenAlex author ID, name or explicit alias. The [name rules](../discovery.md#how-scholar-ranks-suggestions)
handle periods and family-first comma forms. Initials need an explicit
match. No new profile is created for an unknown name.

The score is for ordering within this comparison. It has no probability
interpretation. Each kind of evidence counts at most once.

| Evidence | Points | Verification |
| --- | ---: | --- |
| ORCID or OpenAlex author ID | 100 per identifier | The source and profile store the same value. |
| Name or alias | 10 | The normalized name matches. |
| Confirmed coauthor | 25 | The same person UUID is confirmed on the target and another paper confirmed for the candidate. Competing candidates are excluded as peers. |
| Institution | 20 | The source institution matches a documented affiliation in the paper's publication year, including the start and end years. Undated papers get no credit. |
| Shared topic | 10 | A topic from this source also occurs on another confirmed paper by the candidate. |

An existing link takes precedence. An explicitly cleared position stays
unresolved. Otherwise a unique leader needs a matching identifier or at
least two of the last three evidence types. A tie stays unresolved.
For example, two researchers may have the same name and collaborator.
An affiliation matching only one of them in the publication year can
distinguish the pair. If both were there that year, the tie remains.

Conflicting profiles appear after compatible ones. A missing or different
profile identifier for a source claim, a rejected or unlinked authorship,
or another position with that profile or identifier blocks a recommendation
for that person. Duplicate matching positions need distinguishing identifiers.
A different source can flag a contradictory identity for its sole matching
name, even if that person appears in another position. The comparison never
assigns people by elimination.

## Verify a person and a position

Use a [connected Python client](../library.md#connect-a-workstation).
Either metadata role can inspect entries. A curator makes decisions.
For a test, run the [fictional discovery example](../discovery.md#try-local-discovery)
first. It supplies `db`, a confirmed `seed` paper and `author_id`.

```python
paper_id = seed["id"]
person = next(p for p in db.authors() if p["id"] == author_id)
print(person["id"], person["name"], person["orcid"])
entries = db.bylines(paper_id)
for entry in entries:
    print(entry["id"], entry["source"], entry["position"],
          entry["contributor"], entry["author_id"], entry["author_orcid"])
```

1. **Verify the person.** Compare the publisher's author list, the
   researcher's publication record and an ORCID record for the same work.
   Follow the identifier attached to the individual contributor. A valid
   check digit establishes formatting only. Leave the ORCID empty if the
   evidence is ambiguous. Never assign a real ORCID to the fictional example.
2. **Confirm the paper.** Use the [authorship review](../discovery.md#try-local-discovery)
   at the displayed revision. A confirmed paper can appear in a history
   while a particular source position remains unresolved.
3. **Verify the position.** Compare the source, position, contributor
   and supporting evidence. Select the full entry UUID shown above. Record
   where the evidence can be checked, such as a DOI, author position and
   profile URL. Keep private content out of metadata.

For the fictional seed, the first contributor in the `Import` source is
Mira Chen. This example uses the UUID selected during review.

```python
entry_id = input("Verified entry UUID > ").strip()
entry = next(e for e in entries if e["id"] == entry_id)
if (entry["source"], entry["position"], entry["contributor"]["name"]) != (
    "Import", 1, "Chen, Mira"
):
    raise ValueError("Expected the first author of the fictional seed")
linked = db.link_byline(
    entry["id"], person["id"], expected_revision=entry["revision"],
    evidence="Fictional Cloud layers example, first author Chen, Mira in Import",
)
print(linked["id"], linked["author_id"], linked["author_orcid"])
```

For a real profile with a newly verified ORCID, update the fetched profile
while retaining its UUID, aliases and other identifiers.

```python
def add_verified_orcid(db, person, verified_orcid):
    if person["orcid"] is not None:
        raise ValueError("Review the existing ORCID before replacing it")
    return db.update_author(dict(person, orcid=verified_orcid))
```

Scholar checks the ORCID checksum and uniqueness. A source ORCID or OpenAlex
author ID must agree with the profile before linking. An identifier pointing
to a different position in that source also blocks the link. A person can
occupy only one position per paper per source. On HTTP 409, reload the
profile and byline and resolve the conflict before retrying.

## Correct a decision

- To clear just the position, call `db.link_byline(linked["id"], None,
  expected_revision=linked["revision"], evidence="…")` with the reason.
  The paper's authorship remains confirmed. See `db.events(paper_id)` for
  the previous and new assignments in `byline.changed` events.
- To revoke authorship of the paper, use `db.set_authorship` with the
  paper's current link revision. Revocation clears the person's active
  assignments on that paper. Reconfirmation leaves those positions for
  fresh review.
- To correct a profile identifier, resolve conflicting active assignments
  first. A source correction that introduces a conflicting identifier can
  clear a position automatically. Inspect the entry's revision and evidence.

The trajectory uses reviewed positions for reported institutions. It
withholds ambiguous affiliations, including when assigning one namesake
would leave another as the only remaining candidate. A listed institution
does not establish employment dates.

## Namesake plan

[P2](../discovery.md#how-scholar-ranks-suggestions) ranks papers for one
profile. [P5.2](README.md#delivery-order) compares profiles for one entry.
The [synthetic regression cases](../../tests/discovery.rs) count correct
first choices, false recommendations and unresolved entries separately.
Use the [correction workflow](corrections.md) to separate namesakes or
merge duplicate profiles. [Check the resulting records](integrity.md)
after reimporting a source or restoring a backup.

| Phase | Change | Acceptance check |
| --- | --- | --- |
| P5.1 · Stable identities | Backfill entries, preserve source claims, link verified positions and guard conflicting edits. | Every current contributor has a distinct UUID. Reimport and restart preserve unchanged IDs. Removing one of two identical names transfers zero assignments. |
| P5.2 · Resolve namesakes | Check stored ORCID and OpenAlex IDs for conflicts. Rank plausible alternatives using saved aliases, confirmed collaborators, institutions at publication and shared topics. | Test identical names, initials, reordered names, shared institutions, conflicting IDs and missing identifiers. Every conflict or tie stays unresolved. Report correct first choices, false matches and unresolved counts separately. No automatic confirmations. |
| P5.3 · Correct mistakes | Preview merges and splits with every affected paper, position and decision. Require curator evidence, preserve old UUIDs as traceable redirects for merges, and support reversal. Keep the original source entries and decision history. | Split two namesakes and reverse a mistaken merge. Restore every prior assignment and citation, reject stale decisions and never reuse a UUID. |
| P5.4 · Verify database integrity | Compare assignments, unresolved positions and evidence across sync, migration and restore. | Each entry retains its UUID, position, contributor data and any verified person link after restore. |

The [research history plan](../p6/README.md#delivery-order) assigns provider
searches to P6 and article inspection and client views to P7. New evidence
can inform a later curation decision.
