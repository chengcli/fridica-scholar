# Find an author's papers and trace their research

Scholar 0.6 adds a review queue and publication timelines to the
[shared library](library.md). Start with a profile and one paper you have
verified. Scholar checks other saved bylines for matches. Only confirmed
links count in author filters, joint publications or the timeline.

## Upgrade an existing library

Run the following upgrade on the host that owns the database. For the
[Lightsail deployment](lightsail.md), manage the service through systemd.
[Back up the database](library.md#backup-and-restore), stop the previous service,
install the new wheel and run `fridica-scholar db migrate` with the existing
`SCHOLAR_DATABASE_URL`. If the API runs under a separate database role,
[grant access to the new tables](p4/storage.md#separate-the-runtime-from-the-owner)
before restarting `fridica-scholar serve` with your usual tokens.

Existing UUIDs, manual decisions and history remain in place. Migration 0005
assigns a UUID to every saved byline entry, including duplicate names.
No resync is needed for existing bylines. To supply author names missing
from version 0.4 snapshots, install the new [Zotero plugin](../plugins/zotero/README.md)
and sync those papers again.

Omitting `contributors` or `topics` preserves that source's previous observation.
An explicit empty list clears the field. A legacy item can acquire a byline
without a change to its native version or timestamp. Subsequent changes to
that byline follow the usual [sync rules](library.md#metadata-and-sync).

## Try local discovery

In Zotero, sync a few papers, link one verified paper to a profile, then
check only that person. **Review suggestions** shows the outstanding matches.
**Scan Scholar** rechecks the shared library without using any provider.
Select the matching local item to inspect it. Confirm or reject each proposal.
A confirmed paper outside your library stays in Scholar until you separately
choose to add it to Zotero.

The following example uses fictional records on a fresh test service. It
requires a curator token. It makes no calls to external catalogues.

```python
from fridica_scholar import Library

db = Library()
person = db.create_author("Mira Chen", aliases=["M. Chen"])
author_id = person["id"]
seed = db.import_paper({
    "title": "Cloud layers", "year": 2022, "doi": "10.1234/example-layers",
    "authors": ["Chen, Mira", "R. Patel"], "topics": ["Clouds"],
})
db.set_authorship(seed["id"], author_id, "confirmed",
                  expected_revision=0, evidence="Verified the byline")

candidate = db.import_paper({
    "title": "Ice clouds", "year": 2024, "doi": "10.1234/example-ice",
    "contributors": [
        {"name": "M. Chen", "affiliations": ["Example Institute"]},
        {"name": "R. Patel"},
    ],
    "topics": ["Clouds", "Ice"],
})
queue = db.suggestions(author_id)
for item in queue:
    print(item["paper"]["title"], item["score"], item["source"], item["evidence"])
```

The Python client converts an ADS search result's author strings into byline
observations. For direct JSON requests, supply `contributors` objects with
`name` and optional `orcid`, `openalex_id` and `affiliations`. A work can have
an OpenAlex work ID such as `W123`. Profiles and contributors use author IDs
such as `A123`. Scholar also accepts full HTTPS OpenAlex identifiers.

After inspecting the fictional example's byline, confirm its displayed
revision. Use `"rejected"` instead for a false positive.

```python
item = next(s for s in queue if s["paper"]["id"] == candidate["id"])
db.set_authorship(candidate["id"], author_id, "confirmed",
                  expected_revision=item["revision"], evidence="Checked the full paper")
history = db.trajectory(author_id)
for year in history["years"]:
    print(year["year"], year["new_topics"], year["paper_ids"])
```

In this example, Clouds first appears in 2022 and Ice in 2024. The timeline
includes both dated and undated confirmed papers, with undated papers last.
A topic's first appearance means its earliest dated observation in this
library. It does not establish when a person began studying the subject.
Collaborator counts use confirmed profiles and link back to the joint paper
UUIDs. An institution listed on a paper appears under `reported_affiliations`.
Documented affiliation dates and their evidence are listed separately under
`affiliations`. Scholar never infers a job title or employment dates from a byline.
When namesakes make a position ambiguous, Scholar withholds that affiliation.
Use the [byline review workflow](p5/identity.md) to check each position and
pair a verified ORCID with the person's UUID.

## How Scholar ranks suggestions

Each source keeps its own byline and topic list. Scholar chooses the strongest
qualifying observation for a paper. A matching ORCID starts at 95 points and a
matching OpenAlex ID at 90. A name or alias match starts at 35 and requires a
confirmed seed paper. The matcher normalizes case, spaces, periods and names
in family-name-first comma form. It does not expand initials or guess aliases.
An ambiguous byline or a conflicting identifier can block a match.

A shared collaborator name adds 25 points, a matching institution adds 15 and
a shared topic adds 10, with a maximum of 100. The score is a sorting aid.
Even a score of 100 needs review. An agent's explicit suggestion includes its
own evidence and has no automatic score.

Changing a profile or relevant byline can change a proposal's revision or
withdraw it. On HTTP 409, reload the queue before deciding. Rejected and
unlinked pairs are excluded from automatic matching. A curator can still
correct the decision using the current link revision from `db.paper(id)`.
`db.events(id)` preserves earlier evidence and decisions.

## Optional OpenAlex lookup

Set `SCHOLAR_OPENALEX_API_KEY` in the **service** environment and restart the
server. Keep this credential out of Zotero and Python clients. An explicit
curator request, such as **Search OpenAlex…** in Zotero, can consume quota and
save results in the shared database. Local matching works without this key.

```python
report = db.discover(author_id, provider="openalex", limit=50)
print(report["openalex_id"], report["suggested"])
```

Use a real profile for this call. Scholar resolves a saved ORCID, uses a saved
OpenAlex author ID, or looks up at most three confirmed paper DOIs and compares
names and aliases locally. Conflicting identities stop the lookup. No profile
names, library keys, tags or files are sent to OpenAlex. The request asks for
one page of recent works, 1–100 with a default of 50. It is a bounded search
and can omit older works. Truncated or ambiguous bylines are skipped. See the
[OpenAlex identifier lookup](https://help.openalex.org/api/get-single-entities/)
and [authorship data](https://help.openalex.org/data/authorships/) references.

Check the returned author ID against the person's papers. A resolved ID can
guide suggestions without editing the profile. Save a verified ID with
**Edit checked author…**. A curator's explicit assignment takes precedence
over a previous inference. Provider batches are atomic. A conflict rolls back
the batch, including new paper records. Repeated lookups reuse matching work
IDs or DOIs and preserve review decisions.

## Service endpoints

All paths use the [authenticated API](library.md#api-reference). Both roles can
read suggestions and trajectories. Discovery and review decisions require the
curator token. Agents can submit evidence through the existing authorship API.

| Endpoint | Python | Result |
| --- | --- | --- |
| POST /v1/authors/{id}/discover | db.discover(id, provider="local") | Recalculate eligible matches or explicitly query OpenAlex |
| GET /v1/authors/{id}/suggestions | db.suggestions(id) | Pending papers, evidence, source, rank and review revision |
| GET /v1/authors/{id}/trajectory | db.trajectory(id) | Confirmed papers, years, topics, collaborators and affiliations |
| GET /v1/papers/{id}/bylines | db.bylines(id) | Ordered contributor entries by source, with person UUID and ORCID where linked |
| GET /v1/bylines/{id}/candidates | db.byline_candidates(entry_id) | [Rank people for one position](p5/identity.md#compare-candidates-for-one-entry) and inspect evidence and conflicts |
| PUT /v1/bylines/{id} | db.link_byline(...) | Link or clear one position with evidence and the displayed revision |
| GET /v1/inventory | db.inventory() | [Library coverage and suggested next steps](p5/README.md#check-library-coverage) |
| GET /v1/authors/{id}/evolution | db.evolution(id) | [Filter confirmed publications and inspect saved citation evidence](p6/README.md#try-the-local-view) |
| PUT /v1/papers/{paper}/authors/{author} | db.set_authorship(...) | Apply a decision at the displayed revision |

The discovery report counts eligible papers scanned, newly created or updated
suggestions, and the remainder skipped. An unchanged repeat can report zero
new suggestions while the review queue still has entries. Only the external
provider uses the requested page limit.
