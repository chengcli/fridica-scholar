# Correct author identities

Use a **curator** credential on a [configured Scholar service](../library.md#connect-a-workstation).
Personal accounts, agents and content workers cannot preview, apply or
inspect these corrections. A preview leaves the library unchanged. Applying
one requires a separate decision with evidence.

Use a **merge** for two profiles of the same researcher. Use a **split** for
papers or documented affiliations assigned to the wrong namesake. Both
operations take two distinct active person UUIDs. If the second person has
no profile yet, [create one](identity.md#verify-a-person-and-a-position)
before preparing a split. For a single mistaken byline position, use
[`link_byline`](identity.md#correct-a-decision) instead.

## Inspect both people

Run these examples in one Python session. Keep the curator token and the
resulting evidence private.

```python
import os
from pprint import pprint
from fridica_scholar import Library

db = Library(token=os.environ["SCHOLAR_TOKEN"])
source = input("Source person UUID > ").strip()
target = input("Target person UUID > ").strip()
for person in (source, target):
    pprint(db.author_identity(person))
    pprint(db.affiliations(person))
    pprint(db.papers(author_ids=[person]))
```

The identity lookup returns the requested `id`, the immediate `redirect_to`
if present and the active `canonical_id`. A merged UUID remains reserved.
Use the active profile for subsequent edits. The papers query returns up to
100 confirmed works by default. Use `offset` to inspect additional pages.

## Preview one correction

For a duplicate, the **target** is the profile to keep. Verify identifiers
from independent sources before merging. The preview accounts for aliases,
ORCID and OpenAlex identifiers, paper decisions, linked source positions,
documented affiliations and published catalogue assignments. A conflicting
identifier or an incompatible assignment needs separate review.
For example, Scholar blocks merging two people who occupy different
positions on the same source byline. When the profiles agree on an
authorship, the target keeps its decision and the audit retains both
sets of evidence.

```python
preview = db.preview_correction({"action": "merge", "source": source, "target": target})
pprint(preview["before"])
pprint(preview["after"])
```

For namesakes, select the source's confirmed **paper UUIDs** and the
affiliations that should move. A paper selection includes the person's
linked positions across its sources. Each affiliation is identified by the
institution UUID and start year returned by `db.affiliations(source)`.
Either list may be omitted. Select at least one paper, affiliation or
[research profile fact](../p7/README.md#use-the-profile-in-other-clients-and-remove-it).
A split can also name `positions`, `identifiers`, `sources` and
`mentorships` of the source profile to move with the papers.

```python
paper = input("Paper UUID to move > ").strip()
pprint(db.bylines(paper))
preview = db.preview_correction({
    "action": "split",
    "source": source,
    "target": target,
    "paper_ids": [paper],
    "affiliations": [],
})
pprint(preview["before"])
pprint(preview["after"])
```

Check the proposed change against the publication and its evidence. A
namesake split keeps both profiles active. If it contradicts a published
edition's verified ORCID, resolve the catalogue conflict first.

## Apply and audit

Apply only the preview you reviewed. Supply a specific reason and an
evidence location. The client sends the preview's request and token
together with the evidence. The server recomputes the proposed change
before committing it. After HTTP 409, inspect the latest records and
review a fresh preview before deciding again.

Corrections invalidate inferred OpenAlex hints and computed suggestions
for the two profiles. Run discovery again to recalculate them against
the corrected records. Decisions on other people and original source
claims stay unchanged.

```python
reason = input("Evidence for the reviewed correction > ").strip()
decision = db.apply_correction(preview, evidence=reason)
pprint(db.correction(decision["id"]))
```

Keep the correction UUID. The audit record includes the actor, evidence,
request, prior and resulting state, and any reversal. The original paper
and byline UUIDs and directed citations stay in place.

## Reverse a decision

An undo is another preview and evidence-backed decision. It restores the
prior assignments with fresh revisions, preserving both audit records.
It cannot undo an undo or overwrite later conflicting changes. Inspect
`undone_by` on the original and `undo_of` on the reversal.
If the target had no decision before the correction, the reversed link
appears as `withdrawn` with a fresh revision. This keeps stale approvals
from reassigning the paper. A later edit to either reviewed profile,
its decisions or a reviewed source position can prevent automatic undo.
Review the intervening changes before making another correction.

```python
original = input("Correction UUID to reverse > ").strip()
undo = db.preview_correction({"action": "undo", "correction_id": original})
pprint(undo["before"])
pprint(undo["after"])
```

After checking the proposed reversal, record why it is warranted.

```python
reverted = db.apply_correction(undo, evidence=input("Reversal evidence > ").strip())
assert db.correction(original)["undone_by"] == reverted["id"]
```

## HTTP reference

| Method and path | Request or result |
| --- | --- |
| `GET /v1/authors/{id}/identity` | Resolve a person UUID and any redirect. |
| `POST /v1/identity-corrections/preview` | Send the merge, split or undo request shown above. Returns `request`, `token`, `before` and `after`. |
| `POST /v1/identity-corrections` | Send `request`, `token` and `evidence`. Returns the recorded correction. |
| `GET /v1/identity-corrections/{id}` | Read a correction by its audit UUID, including `before_state` and `after_state`. |
