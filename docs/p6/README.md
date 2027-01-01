# P6 and P7 · Scholar website and research history

**P6 is available locally in this checkout.** The local history view reads
confirmed publications, source topics and saved citations from the
[database curated in P5](../p5/README.md). A reader can already inspect
the papers and their links. P6.1 expands discovery. P6.2 and P6.3 add the
[unified website](website.md) for public search and human work on the
database. [Run the site](website.md#start-the-local-website) with a private reader account.
The [page design](redesign.md) lists the pages for a reader, a curator
and a manager. P7 builds a [research profile](../p7/README.md) for each
indexed person. Interpretation, detailed evidence and client support
follow as P7.6.
The site runs locally through P8. [P9](website.md#phase-9--aws-deployment)
moves it to AWS.

## Try the local view

Use a matching service and Python client with the usual
[library connection](../library.md#connect-a-workstation). Either metadata
token can read the history. This works without external providers,
private article access, a GPU or a new PDF import.

```python
from fridica_scholar import Library

db = Library()
for profile in db.authors():
    print(profile["id"], profile["name"], profile["orcid"])
```

Use a verified profile UUID. For an empty library, follow the
[fictional local discovery example](../discovery.md#try-local-discovery)
on a test service to create a profile and confirm two works. To give that
example a citation, run `db.add_citation(candidate["id"], seed["id"], evidence="Synthetic reference 1")`
as curator on the test service. For a real paper, check the bibliography
and record the reference location as evidence.

```python
def inspect_history(db, author_id):
    view = db.evolution(author_id)
    print(view["coverage"], view["next_steps"])
    for year in view["years"]:
        print(year["year"], year["paper_ids"], year["new_topics"])
    for edge in view["citations"]:
        print(edge["citing"], "cites", edge["cited"], edge["evidence"])
    return view

author_id = input("Enter the verified profile UUID > ").strip()
view = inspect_history(db, author_id)
```

The HTTP endpoint is `GET /v1/authors/{id}/evolution`. Rust callers use
`Store::evolution(id, EvolutionFilter::default())`. This read leaves the
review queue and audit history untouched. For library-wide coverage, see
the [P5 inventory](../p5/README.md#check-library-coverage).

| Evolution query | Meaning |
| --- | --- |
| `year_from`, `year_to` | Inclusive bounds, 1–9999. Either bound excludes undated works. Without bounds, undated works appear last and have separate `undated_ids`. |
| `topic` | One exact topic label, trimmed and matched case-insensitively. Inspect `papers[].topic_sources` to see which observations supplied each label. |
| `seed_ids` | One to 100 paper UUIDs, supplied as a Python iterable or a single comma-separated HTTP parameter. Choose seeds or a topic. Only confirmed papers matching the selection and year bounds qualify. |
| `limit`, `offset` | Page through selected papers, default 50 and maximum 100. Use zero-based offsets. |
| `citation_limit`, `citation_offset` | Page through ordered citation pairs independently, default 100 and maximum 200. |

Read `coverage` for the whole selection. `confirmed` counts the author's
papers before filtering. `with_references` counts selected papers with a
saved outgoing reference. `citation_edges` counts both directions, once
per ordered pair. `scan_coverage` is `unknown` before a matching reference
page has been committed. It is `complete` when the latest recorded page for
every selected paper completed, including zero-result lookups. Otherwise
it is `partial`. This describes provider coverage. Confirmed citations
still require curator evidence.

For each list, pass its own `next_offset` or `next_citation_offset` back
with the same filters until that offset is null. `truncated` means the
response omits some papers or edges, including those on previous pages.
The year groups describe the current paper page, with first appearances
calculated across the selection. A citation can point to a selected paper
on another page. Only adjacent works outside the selection appear in
`context`. Each request uses a single snapshot. Restart pagination after
changing records.

## Research questions

Start with one researcher and a question such as
“How did this author's work on planetary jets split into two approaches,
and which papers connected them again?” A reader should be able to select
an apparent turning point, inspect the papers and citations behind it,
and see what evidence is missing.

Choose an author, optionally narrow the years and select seed paper UUIDs
or a topic. Start with all confirmed papers if no filter is supplied.
Show which papers matched the filter and which are included only as
context. For a topic, match normalized, source-attributed topic labels
and allow explicit seeds when labels are missing. An empty match shows
coverage and a way to select seeds. Never silently widen the search.

Consider this fictional history. Solid arrows are saved citations
available in P6.0. Dashed arrows represent missing references reported
by P6.1. Interpreting these patterns is planned for P7.6.

```mermaid
flowchart RL
    D["D · 2020 · Joint analysis"] --> B["B · 2014 · Jet simulations"]
    D --> C["C · 2016 · Jet observations"]
    B --> A["A · 2008 · Jet dynamics"]
    C --> A
    B -.-> X["X · Identifier known, paper missing"]
    C -.-> X
```

| Finding | What opens when the reader selects it |
| --- | --- |
| B and C cite A | Both directed citations, the source of each edge and the three paper UUIDs. A is a possible foundation within this sample. |
| Two lines of work may have emerged | B and C share A and have distinct recorded topics. Show both topic sources. With no distinguishing evidence, show only the shared reference. |
| D may connect those lines | D cites both B and C. Show the two paths and any contradictory evidence. A claim that D combined their methods needs support in the paper. |
| X may be missing | Two independent citing papers name the same normalized identifier. Show both observations, the lookup result and how to resolve it. X contributes no confirmed edge yet. |

Separate **recorded facts**, **interpretations** and **coverage** in the
view. An accepted interpretation still carries its supporting evidence
and limitations. A citation alone cannot establish influence or agreement.

## Delivery order

| Phase | Work | Exit check |
| --- | --- | --- |
| P6.0 · Local history | Read confirmed papers, dates, topic sources and saved citations through Rust, HTTP and Python. | Two dated papers and one directed link are inspectable offline. Repeated reads give the same order. A namesake stays outside the history. |
| P6.1 · Expand coverage | Add persistent checkpoints and reference observations. Fetch older works and one hop of references on explicit request. | An interrupted scan resumes without duplicate records. An omitted work appears with its citing sources and resolves to one UUID on import. |
| P6.2 · [Public search](website.md#public-search) | Connect a single search box to the P4 ranking pipeline over the public catalogue. | Match benchmark order for the same corpus and settings. Trace every excerpt to an authorized source passage. |
| P6.3 · [Processing dashboard](website.md#one-processing-dashboard) | Combine imports, automatic recovery, review decisions and indexing on one authenticated page. | Resolve a flagged article in place. Verify one ready index after a disconnect and no cross-library data exposure. |
| P7.0–P7.5 · [Research profile](../p7/README.md#delivery-order) | Identifiers, positions, traced sources, writing corpus and lineage for an indexed person. P7.0 is available. | A merge and its undo preserve every profile row. A namesake's source stays unbound. |
| P7.6 · Interpret changes | Save reproducible runs, proposals, support and review history. Expose missing coverage and changed evidence. | The fictional example yields the expected proposals. A stale acceptance fails and an unchanged rejection survives a rebuild. |
| P7.6 · Inspect evidence | Resolve authorized P4 passages, equations, figures and tables on demand. | Replacing a parse invalidates its old locations. Metadata-only results remain identical with article access disabled. |
| P7.6 · Clients and rollout | Add Zotero navigation and read-only MCP tools. Rehearse migration and restore, then pilot the same history on the target host. | Two clients report the same UUIDs, paths and decisions after restart and restore. Unauthorized clients see no private evidence. |

## P6.0 · Read the local history

[`Store::evolution`](../../src/knowledge/evolution.rs) shares the
[confirmed-publication query](../../src/knowledge/trajectory.rs) with
`Store::trajectory`. It reads the author's confirmed IDs, dates and topic
labels for coverage and first appearances, then fetches the requested
paper details and citations in the same read-only, repeatable-read
transaction.

- Join `scholar_authorships` to `scholar_records` by paper UUID. Only
  `confirmed` links belong in the author's history. Include undated papers
  separately. Treat same-year publications as unordered peers. Use title
  and UUID for stable display. “Earliest” always refers to the dated sample.
- Keep the source of each topic from `scholar_observations`. A new topic
  means first observed within the selected history. Missing labels limit
  the conclusions. Zotero collection names and workflow tags stay separate.
- Read `scholar_citations(citing, cited, evidence)` in both directions.
  Start from the selected papers and include adjacent works as context,
  even if outside the dates or written by someone else. Deduplicate by
  ordered pair, bound the result and disclose truncation. A context work
  never becomes a publication of the selected author by traversal.
- Report dated and undated counts, papers with topics and papers with
  saved references. Report scan coverage independently of citation count. A gap in coverage does not imply a break in research.

## P6.1 · Expand the evidence

Local reads have no network side effects. A curator can start a separate
scan, inspect its budget and resume or cancel it. The defaults
are 50 works per page, five pages, one reference hop, at most 20 seed
bibliographies and 50 references per seed. Cap a scan at 40 requests
including identity lookups and retries. Stop each operation at its limit
and pause the whole scan when the total budget runs out.
Report unscanned, partial, failed and completed bibliographies separately,
including completed lookups with zero matches.

### Run a scan

Install the matching server and run `fridica-scholar db migrate` with the
schema owner. Reapply the [runtime grants](../p4/storage.md#separate-the-runtime-from-the-owner)
for the three new tables. Configure `SCHOLAR_OPENALEX_API_KEY` for works
and `ADS_TOKEN` for bibliographies on the service. Use a trusted curator
token for these requests. Private library readers cannot run scans.

```python
from fridica_scholar import Library

curator = Library(token=curator_token)
run = curator.start_scan(author_id, works_pages=2, bibliographies=5)
print(run["id"], run["options"])  # Save the UUID before contacting providers.
while run["state"] == "ready":
    run = curator.advance_scan(run["id"], run["step"])
print(run["state"], run["reason"], run["coverage"])
for ref in run["references"]:
    print(ref["resolution"], ref["identifier"], ref["sources"])
```

Each step requests at most one OpenAlex works page or one ADS bibliography.
Use `works_pages=0` or `bibliographies=0` to skip a provider. Year bounds
select the confirmed seed bibliographies. The works search starts at the
newest page. Its [identity and byline checks](../discovery.md#optional-openalex-lookup)
are the same as the single-page operation. A DOI-only seed requires an
exact ADS DOI match before using the returned bibcode. An arXiv-only seed
without either identifier is skipped.

After a disconnect, read `curator.scan(run_id)`. Repeating a submitted
step is safe. A live lease expires after 90 seconds. Retry a transient
pause after `retry_at` with the same step. The request count reserves the
maximum lookup cost before network access. A budget pause or a stale
checkpoint requires a new plan. Use `curator.cancel_scan(run_id)` to
stop a run and retain its committed pages.

| HTTP request | Effect |
| --- | --- |
| `POST /v1/authors/{id}/scans` with options or `{}` | Save the plan and seed fingerprint. No external request. |
| `GET /v1/discovery-runs/{id}` | Read coverage and recheck identifiers against current catalogue records. |
| `POST /v1/discovery-runs/{id}` with `{"step": 0}` | Advance the expected zero-based step. A repeated completed step returns the existing report. |
| Same endpoint with JSON string `"cancel"` | Invalidate outstanding work and stop pending requests. |

**Resolving missing works.** Inspect distinct citing seeds in `sources`.
The position is the provider result position, which may differ from the
printed reference number. For an independently verified missing record,
call `curator.import_paper(ref["record"])` and read the scan again.
The reference resolves to the matching UUID. An existing work can be
unconfirmed, outside the years or undated. A conflicting identifier
requires [identity review](../p5/identity.md). No title-only merge, author
confirmation, PDF import or Zotero write occurs. Check the original
bibliography before calling `curator.add_citation(citing, cited, evidence=...)`.
The refreshed report indicates which sources have a confirmed citation.

### How new imports affect the history

| Change in PostgreSQL | Effect on the next read |
| --- | --- |
| Zotero syncs a new byline or a provider supplies topics | P2 updates eligible suggestions. Recheck affected topic evidence and leave confirmed, rejected and unlinked decisions intact. |
| A new identifier matches a missing reference | Resolve the observation to the existing paper UUID, remove it from the missing list and show the citation awaiting confirmation. |
| A curator confirms or unlinks an author, or adds a citation | Refresh the local graph and mark affected saved interpretations stale. Never rewrite the original review. |
| P4 finishes, replaces or deletes an article or embedding | Refresh authorized evidence availability on demand. Leave the metadata history and discovery checkpoints unchanged. |

Reconcile by UUID and normalized identifier on reads and rebuilds so a
missed notification cannot leave a permanent gap. No reimport or re-embedding
is required for a change to authorship or citations.

### PostgreSQL changes

Keep discovery progress and interpretations separate from curated records.
The first three tables ship in [migration 0013](../../migrations/0013_discovery_runs.sql).
P7.6 tables remain proposals. All names carry the `scholar_` prefix.
The research profile has [its own tables](../p7/README.md#postgresql-changes).
The existing `scholar_jobs` queue only handles metadata indexing.

| Phase and table | Key and durable state |
| --- | --- |
| P6.1 · `discovery_runs` | UUID primary key, author FK and revision, seed fingerprint, provider, query and budgets, state, counts, lease expiry, retry time and stop reason. |
| P6.1 · `discovery_pages` | UUID primary key, run FK and `UNIQUE(run_id, operation, subject_id, input_cursor)`. Subject is an author or seed UUID. Store a non-null first-page marker, response digest, next cursor and completion status per stream. |
| P6.1 · `reference_observations` | UUID primary key, page FK, citing paper FK, normalized target scheme and value, source record and provider position. Resolve the target and citation status on each read. Deduplicate within each page. Never allocate a placeholder paper for a missing target. |
| P7.6 · `evolution_runs` | UUID primary key, author FK, selection, rules version, input digest, coverage, creation time and publication state. Link the discovery runs used. |
| P7.6 · `evolution_papers` | Primary key of run and paper FKs. Save role, authorship revision when applicable, and the dated metadata and source labels used for that snapshot. |
| P7.6 · `evolution_claims` and `evolution_support` | Each claim has a UUID, run FK, kind, stable signature, explanation and limitations. Support rows reference a claim and its run papers, citation pairs or observation IDs, with the values used and their role as support or counterevidence. |
| P7.6 · `evolution_decisions` | Append one row per author, claim signature and revision. Store disposition, actor, reason, source claim FK and time. Require a unique revision and an audit event in the same transaction. |

Index due scans by state and retry time, unresolved references by scheme
and value, citing papers by UUID, runs by author and publication time, and
support by source for invalidation. Reuse the two existing citation indexes.
Use composite foreign keys to reject cross-run support. Enforce
`citing <> cited` while allowing citations between works by the same author.

Fetch each page outside the database transaction. In one short transaction,
verify the lease, current cursor, profile revision and seed fingerprint,
apply P2 ingest and matching, record observations and advance the checkpoint.
On failure roll back that page. Earlier committed pages stay usable. A
duplicate page is a no-op. Use bounded backoff for transient errors and
resume expired leases from the last commit. Show partial coverage on cancel
or quota exhaustion. Never infer completeness from an empty retry queue.

## P7.6 · Explain and review a transition

This work follows the [research profile](../p7/README.md), whose dated
positions and lineage give a branch its context. The
[website extension](website.md#phase-7--research-profile) uses these
decisions in the same review queue as P6, with a distinct task type.

Start with deterministic rules over dated, confirmed papers and curated
edges. A candidate foundation has at least two distinct later citing papers.
A candidate branch needs a shared predecessor and distinguishing topic
evidence on the later works. A candidate convergence needs a still later
paper citing both lines. Require strict year order for each temporal step.
Show ties, cycles and chronology conflicts without inventing an order.
If evidence is insufficient, return the facts and the missing prerequisites.

Build the draft from a repeatable-read snapshot. Store only the metadata
used to explain the result. Publish in a fresh transaction that locks the
run and coordinates with source writers. Recheck the selected membership,
profile and link revisions, identifier mappings and a digest of unversioned
inputs such as topics, dates and citation evidence. Abort if inputs drift.
Publish the entire result atomically. Repeat the check at decision time
under the same locks. On reads, flag stale results and exclude them from
the current history. A rebuild preserves previous snapshots and decisions.

Derive a claim signature from the author, selection, rule version, kind,
ordered evidence IDs and relevant evidence values. Carry forward an
acceptance or rejection only for identical support and limitations.
Changed evidence reopens the interpretation. A curator can accept or
reject a proposal at the displayed revision. Return HTTP 409 on stale
input or competing decisions. Accepting a narrative never modifies an
authorship, affiliation or citation. Keep undetermined proposals available
for inspection without generating a mandatory human task.

## P7.6 · Inspect private evidence

Retrieve supporting units only when requested through the
[P4 content service](../p4/storage.md). The first version resolves them
on demand from PostgreSQL and stores no excerpts in metadata. An authorized
reviewer may also inspect the author list in a paper to resolve a namesake.
Any resulting identity decision goes through [P5 review](../p5/identity.md).

- Use a separate content reader or curator grant, `Grant::begin`, explicit
  scope predicates, row-level security and `Cache-Control: no-store`.
  Restrict requested paper UUIDs to current parses in that library.
  A metadata or worker token cannot read this evidence.
- Join `scholar_parses` to `scholar_units` by scope and parse ID. Return
  paper UUID, source digest, parse and unit IDs, page, region and source
  blocks. Distinguish multiple attachments. Verify
  the current parse on every read and a matching ready generation and
  profile in `scholar_generations` for vector hits. A retired or deleted
  parse cannot supply evidence.
- Preserve [attribute evidence](../p4/contract.md#attribute-evidence).
  A caption can support a contextual interpretation. An inferred sign
  remains inferred. An unreadable figure can supply a visual match while
  its scale remains unknown. Similarity alone creates no citation.
- If the encoder is unavailable, offer lexical evidence and label the
  fallback. Keep private matches, counts, inferences and review notes out
  of metadata responses, logs, events, provider requests and public links.
  Defer saving private interpretations until scoped storage and deletion
  tests cover every derived record.

## P7.6 · Deliver and verify

Proposed routes use the existing authenticated Scholar API. Implement the
rules once in Rust. Python, Zotero and Fridica consume the same answers.

| Surface | Contract |
| --- | --- |
| `GET /v1/authors/{id}/evolution` | Metadata readers get a local view or a selected published run, coverage, paper IDs, links and proposals. Include the selection and stable pagination. A read never starts discovery. |
| `POST /v1/authors/{id}/scans` | Curator starts a bounded scan. Return its UUID and effective limits. |
| `GET` and `POST /v1/discovery-runs/{id}` | Curator reads progress, advances one step or cancels the run. |
| `POST /v1/authors/{id}/evolution-runs` | Curator builds a versioned snapshot from saved inputs. |
| `PUT /v1/evolution-claims/{id}/decision` | Curator supplies disposition, evidence rationale and `expected_revision`. |
| `POST /v1/content/evolution/evidence` | Authorized content client requests locations for selected paper UUIDs within its own scope. Return no global author history on a content token. |

Extend `Library.evolution()` with saved runs and add curator methods, then an **Evolution** view
beside Zotero's **Trajectory**. Link a claim to its papers, evidence and
review controls. Show the person UUID and source entry UUID when reviewing
an author match. Keep `db.trajectory()` and `scholar_trajectory` stable.
Add a paginated read-only `scholar_evolution` tool, update the
[MCP tool list](../agent.md#available-tools) and contract tests, and keep
content retrieval behind `--semantic`. Check registration with
`fridica-agent` and `fridica` before requesting any companion changes.

### Release gates

1. Extend the [PostgreSQL history suite](../../tests/evolution.rs) in
   [CI](../../.github/workflows/ci.yml). On a disposable database, test a
   fresh install and upgrades from 0004 and 0005, concurrent decisions, replay after
   interruption, identifier conflicts and a provider returning older works
   on page two. Distinguish an unscanned bibliography from a completed
   lookup with no results. Mock all external providers.
2. Use the fictional history with X withheld, a namesake, an undated paper
   and a same-year pair. Require every proposal to link to all its sources,
   X to rank first and resolve once on import, and zero false career events.
   Unlink a seed and verify stale output cannot be accepted.
3. Test Python, MCP and Zotero against the same history. With a non-owner
   runtime role, test two content scopes, missing grants, parse replacement,
   deletion and operation with and without pgvector. Check that no private
   data changes the metadata response.
4. Rehearse [backup and restore](../library.md#backup-and-restore) on an
   isolated database. Extend the restore check to compare a checkpoint,
   citation, claim, evidence and decision. Reapply runtime grants after
   migration and restore. Verify the restricted service with
   `serve --skip-migrations` and measure query time and storage growth.
5. For each schema upgrade, pause writes, back up, stop the old service,
   run `fridica-scholar db migrate` as the schema owner and start the
   matching service. Verify before reopening writes. The service checks
   migration versions and checksums exactly. Roll back a failed cutover
   with the prior database backup and matching binary. Repeat the same
   checks for [AWS](../lightsail.md) before redirecting clients.
