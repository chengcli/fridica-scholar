# P5 · Trace how a research direction evolved

**Available now in this checkout.** P5.0 measures coverage and P5.1 shows
confirmed papers, topic sources and saved citations. Both use the existing
PostgreSQL schema. P5.2 through P5.5 below describe future work.

## Try the local view

Use a matching service and Python client with the usual
[library connection](../library.md#connect-a-workstation). Either metadata
token can read both endpoints. These reads work without external providers,
private article access, a GPU or a new PDF import.

```python
from fridica_scholar import Library

db = Library()
print(db.inventory())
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

The HTTP equivalents are `GET /v1/inventory` and
`GET /v1/authors/{id}/evolution`. Rust callers use `Store::inventory()`
and `Store::evolution(id, EvolutionFilter::default())`. Both reads leave
the review queue and audit history untouched.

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
per ordered pair. `scan_coverage` remains `unknown` because the current
schema cannot distinguish an empty bibliography from an unchecked one.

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
available in P5.1. Dashed arrows represent missing references planned
for P5.2. Interpreting these patterns is planned for P5.3.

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

P5.0 and P5.1 form the first PR. Each subsequent phase builds on the
previous one and has its own release check.

| Phase | Work | Exit check |
| --- | --- | --- |
| P5.0 · Inventory | Measure coverage. Create a synthetic history and select one pilot profile with a verified seed through P2. Run local matching first. | An empty library gives actionable next steps. A namesake stays outside the history. |
| P5.1 · Local view | Project confirmed papers, dates, source topics and saved citations through the Rust store, HTTP and Python. Use existing curator actions to verify a second paper and record an evidenced citation. No migration. | Two dated papers and one directed link are inspectable offline. Repeated reads give the same order. Existing trajectory clients still pass. |
| P5.2 · Discovery | Add persistent checkpoints and reference observations. Fetch older works and one hop of references on explicit request. | An interrupted scan resumes without duplicate records. An omitted work appears with its citing sources and resolves to one UUID on import. |
| P5.3 · Interpretation | Save reproducible runs, proposals, support and review history. Expose missing coverage and changed evidence. | The fictional example yields the expected proposals. A stale acceptance fails and an unchanged rejection survives a rebuild. |
| P5.4 · Article evidence | Resolve authorized P4 passages, equations, figures and tables on demand. | Replacing a parse invalidates its old locations. Metadata-only results remain identical with article access disabled. |
| P5.5 · Clients and rollout | Add Zotero navigation and read-only MCP tools. Rehearse migration and restore, then pilot the same history on the target host. | Two clients report the same UUIDs, paths and decisions after restart and restore. Unauthorized clients see no private evidence. |

## P5.0 · Check the starting library

Run this read-only inventory on the database host. It counts each paper once
even when several sources supply the same byline or topic. Keep operational
counts in the deployment report.

```sql
BEGIN READ ONLY;
SET LOCAL statement_timeout = '15s';
SELECT count(*) AS papers, count(year) AS dated, count(doi) AS with_doi,
       count(*) FILTER (WHERE jsonb_array_length(contributors) > 0) AS with_byline,
       count(*) FILTER (WHERE cardinality(topics) > 0) AS with_topics,
       (SELECT count(*) FROM scholar_authors) AS profiles,
       (SELECT count(DISTINCT paper_id) FROM scholar_authorships
        WHERE status = 'confirmed') AS confirmed_papers,
       (SELECT count(*) FROM scholar_citations) AS citation_edges
FROM scholar_records;
COMMIT;
```

If only bylines exist, use [P2 discovery](../discovery.md#try-local-discovery)
to create or select a profile, check its identity, confirm one known work
and review suggested matches. Repeat discovery after changes. A name,
collection, `Indexed` tag or embedding cannot confirm authorship. Zotero
supplies candidates and source copies. PostgreSQL owns identity and decisions.
Keep documented affiliations separate from institutions printed on papers.

## P5.1 · Build the local view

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
  saved references. Show scan coverage as **unknown** until P5.2 records
  checkpoints. A gap in coverage does not imply a break in research.

## P5.2 · Expand the evidence

Local reads have no network side effects. A curator can start a separate
scan, inspect its budget and resume or cancel it. Proposed pilot defaults
are 50 works per page, five pages, one reference hop, at most 20 seed
bibliographies and 50 references per seed. Cap a scan at 40 requests
including identity lookups and retries. Stop each operation at its limit
and pause the whole scan when the total budget runs out.
Report unscanned, partial, failed and completed bibliographies separately,
including completed lookups with zero matches.

1. Extend [OpenAlex discovery](../discovery.md#optional-openalex-lookup)
   beyond the recent page. Use the checked identity and provider paging,
   retain the P2 byline safeguards and save supplied topics by source.
   Keep the current single-page call compatible. Stop on conflicting
   identities, expired checkpoints or a changed profile or seed set.
2. Use the existing [ADS reference lookup](../../src/sdk/mod.rs) for
   resolvable identifiers. For a DOI-only seed, resolve the ADS record
   and verify the DOI before using its bibcode. Validate the response
   and citation direction.
   Send only required public identifiers and paging options. Mark skipped
   identifiers, unavailable services, rate limits and capped lists explicitly.
   Never send library names, tags, private article content or review notes.
3. Resolve each observation against `scholar_paper_ids` using Scholar's
   existing DOI, arXiv, bibcode and OpenAlex normalization. Keep conflicting
   identifiers unresolved. A title match alone cannot merge records. A
   metadata-only paper can participate without a DOI. P4 retains its
   [DOI requirement](../p4/storage.md#resolve-an-article-uuid-to-its-doi).
4. Distinguish an absent work, an existing paper without a confirmed author
   link, and a paper outside the selected years. Rank missing works by
   distinct citing seeds, then normalized identifier. Offer the relevant
   action for each case. Recheck the mapping on import and refresh the result.
5. Keep provider observations separate from curated citations. A curator
   can import a missing paper through the existing ingest path and confirm
   a citation once both UUIDs exist. Reuse
   [citation conflict rules](../../src/knowledge/relations.rs). Retain
   corroborating sources without overwriting existing evidence. Authorship
   and adding a copy to Zotero remain independent decisions.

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

Use additive SQLx migrations after [0004](../../migrations/0004_semantic.sql).
The following are proposed logical tables. All names carry the `scholar_`
prefix. The existing `scholar_jobs` queue only handles metadata indexing.

| Migration and table | Key and durable state |
| --- | --- |
| 0005 · `discovery_runs` | UUID primary key, author FK and revision, seed fingerprint, provider, query and budgets, state, counts, lease expiry, retry time and stop reason. |
| 0005 · `discovery_pages` | UUID primary key, run FK and `UNIQUE(run_id, operation, subject_id, input_cursor)`. Subject is an author or seed UUID. Store a non-null first-page marker, response digest, next cursor and completion status per stream. |
| 0005 · `reference_observations` | UUID primary key, page FK, citing paper FK, normalized target scheme and value, optional resolved paper FK, source location, observed time and resolution state. Deduplicate within each page. Never allocate a placeholder paper for a missing target. |
| 0006 · `evolution_runs` | UUID primary key, author FK, selection, rules version, input digest, coverage, creation time and publication state. Link the discovery runs used. |
| 0006 · `evolution_papers` | Primary key of run and paper FKs. Save role, authorship revision when applicable, and the dated metadata and source labels used for that snapshot. |
| 0006 · `evolution_claims` and `evolution_support` | Each claim has a UUID, run FK, kind, stable signature, explanation and limitations. Support rows reference a claim and its run papers, citation pairs or observation IDs, with the values used and their role as support or counterevidence. |
| 0006 · `evolution_decisions` | Append one row per author, claim signature and revision. Store disposition, actor, reason, source claim FK and time. Require a unique revision and an audit event in the same transaction. |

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

## P5.3 · Explain and review a transition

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

## P5.4 · Inspect private evidence

Retrieve supporting units only when requested through the
[P4 content service](../p4/storage.md). The first version resolves them
on demand from PostgreSQL and stores no excerpts in P5 metadata.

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

## P5.5 · Deliver and verify

Proposed routes use the existing authenticated Scholar API. Implement the
rules once in Rust. Python, Zotero and Fridica consume the same answers.

| Surface | Contract |
| --- | --- |
| `GET /v1/authors/{id}/evolution` | Metadata readers get a local view or a selected published run, coverage, paper IDs, links and proposals. Include the selection and stable pagination. A read never starts discovery. |
| `POST /v1/authors/{id}/discovery-runs` | Curator starts a bounded scan. Return its UUID and effective limits. |
| `GET /v1/discovery-runs/{id}` and `POST /v1/discovery-runs/{id}/{action}` | Curator reads progress or requests `resume` or `cancel`. |
| `POST /v1/authors/{id}/evolution-runs` | Curator builds a versioned snapshot from saved inputs. |
| `PUT /v1/evolution-claims/{id}/decision` | Curator supplies disposition, evidence rationale and `expected_revision`. |
| `POST /v1/content/evolution/evidence` | Authorized content client requests locations for selected paper UUIDs within its own scope. Return no global author history on a content token. |

Extend `Library.evolution()` with saved runs and add curator methods, then an **Evolution** view
beside Zotero's **Trajectory**. Link a claim to its papers, evidence and
review controls. Keep `db.trajectory()` and `scholar_trajectory` stable.
Add a paginated read-only `scholar_evolution` tool, update the
[MCP tool list](../agent.md#available-tools) and contract tests, and keep
content retrieval behind `--semantic`. Check registration with
`fridica-agent` and `fridica` before requesting any companion changes.

### Release gates

1. Add a PostgreSQL integration suite to the explicit ignored-test list in
   [CI](../../.github/workflows/ci.yml). On a disposable database, test a
   fresh install and upgrade from 0004, concurrent decisions, replay after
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
