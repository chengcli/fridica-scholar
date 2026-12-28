# One catalogue and a private library for each user

**Architecture and schema 0005 review.** Migrations 0006–0009 implement
the shared catalogue, personal libraries and authorized index reuse.
See [setup and migration](accounts.md) for the supported API and controls.
The original trusted workspace remains separate. Migration 0010 adds
[reversible identity corrections](corrections.md). Migration 0011 adds
[automatic index reuse](accounts.md#reuse-a-catalogue-index). Migration 0012
includes [parsed documents and rendered pages](accounts.md#read-a-shared-document).
The design below also
covers future work, including self-service ORCID proof and journal succession.

Use **one PostgreSQL database**. The catalogue answers “What article is
this, who wrote it, and where was it published?” A private library answers
“Which articles have I saved, how do I organize them, and which content
may I search?” A user can change reference managers without changing
their library or any article UUID. A database or schema per user would
make global uniqueness, atomic imports and shared indexing harder to enforce.

For example, Alice adds an article from Zotero. Bob imports the same DOI
from an EndNote RIS export. Alice later imports it from her RIS archive.
The default result is **one article, two
private library entries, three source records, one parse and one index per
embedding profile**. Alice's folders and Bob's notes stay private. A user
can also save a DOI directly without connecting a manager.

```mermaid
flowchart LR
    Z["Zotero"] --> A["Alice's private library"]
    B["RIS archive"] --> A
    E["EndNote export"] --> C["Bob's private library"]
    A -->|saved article| D["Article UUID and DOI"]
    C -->|saved article| D
    D -->|verified authorship| P["Person UUID and optional ORCID"]
    D -->|published in| J["Journal UUID and ISSN identifiers"]
    D --> V["PDF revision and accepted parse"]
    V --> I["Published index by model profile"]
    A -.->|content grant| V
    C -.->|content grant| V
```

## Findings in schema 0005

| Priority | Original behavior | Consequence for independent users |
| --- | --- | --- |
| Blocker | [Metadata roles](../../src/knowledge/http.rs#L124) are shared. The [library filter](../../src/knowledge/mod.rs#L230) selects a paper while the [record view](../../migrations/0001_knowledge.sql#L116) returns all its source keys, collections and tags. [Observations](../../migrations/0003_discovery.sql#L33) and event history also span sources. | Filtering by a manager library cannot protect a private library. |
| Blocker | The [first external copy](../../src/knowledge/ingest.rs#L459) can update the common title, year and journal. [Source keys](../../migrations/0001_knowledge.sql#L22) and [content scopes](../../src/knowledge/semantic/mod.rs#L103) depend on manager identifiers. | A personal edit can change everyone's record. Two users can present the same local keys. |
| High | The [companion](../../python/fridica_scholar/semantic.py#L701) can parse before the [upload check](../../src/knowledge/semantic/upload.rs#L68). [Content storage](../../migrations/0004_semantic.sql#L4) ties parses to attachments and cascades deletion from the source row. | Identical files can be parsed and embedded twice. Reusing the first user's parse directly would put other readers at risk when that source is removed. |
| High | [Upload](../../src/knowledge/semantic/upload.rs#L353) retires the previous parse before embedding. [Vector search](../../src/knowledge/semantic/search.rs#L76) needs a current parse and a ready matching profile. [Status](../../src/knowledge/semantic/upload.rs#L382) accepts any ready profile. | A failed refresh can interrupt vector search. A different model's completion can make an item look ready. |
| High | One [DOI slot per paper](../../migrations/0001_knowledge.sql#L11) lets a [publication DOI replace an arXiv DOI](../../src/knowledge/ingest.rs#L406) while retaining the arXiv identifier. [Zotero](../../plugins/zotero/scholar.js#L669) and [OpenAlex](../../src/knowledge/openalex.rs#L243) supply journal titles as text. | A work UUID alone cannot tell which edition was indexed. Spelling variants and namesakes make journal counts unreliable. |

**Reproduced on a disposable database.** With migrations 0001–0005, one
synthetic paper and two manager libraries, the filtered metadata query
returned both libraries' tags. A non-owner reader scoped to A saw only A's
parses. The schema accepted two current parses and two ready generations
for the same file digest and profile. Switching A to a fresh parse left
zero searchable vector generations for A until embedding. Deleting A's
source row removed its parses and vectors while B's copy and the paper
survived. This exercised SQL constraints, policies and query conditions.
It did not simulate client timing or delete a real manager item.

## Catalogue identities

Keep the existing [identifier normalization](../../src/knowledge/ingest.rs#L18),
[transaction locks](../../src/knowledge/ingest.rs#L301),
[UUID registry](../../migrations/0005_byline_identity.sql#L6) and
[provisional author entries](identity.md). Enforce uniqueness in PostgreSQL,
including when two connectors race to insert a previously unseen identifier.

| Record | Identity and uniqueness | Resolution rule |
| --- | --- | --- |
| Work | Existing `paper_id` UUID | Preserve old links and group related editions when there is evidence. Private imports reserve an article first. Link a work only when the relationship is established. |
| Article | `article_id` UUID, `doi_normalized UNIQUE NOT NULL` | One record per verified DOI. Keep the submitted spelling as evidence. Attach the journal, author list, citations and files to the relevant edition. |
| Person | Existing person UUID, at most one active verified ORCID per person and one person per normalized ORCID | Keep an unknown ORCID null. Each reported author position retains its provisional UUID. Two identical names can refer to different people. |
| Journal | `journal_id` UUID and a unique mapping from each verified ISSN to one journal | Record which identifier is the linking ISSN (ISSN-L) and which identify print or online editions. The same identifier can serve both roles. |

**Articles.** Resolve DOI URLs and case variants consistently. Keep the
preprint DOI and journal DOI queryable under separate article UUIDs and
record the verified `is_preprint_of` relationship, following
[Crossref's versioning guidance](https://www.crossref.org/documentation/principles-practices/best-practices/versioning/).
Expose a preferred article through the legacy paper lookup. Keep revisions
of the same DOI, such as successive arXiv files, under the article. A
correction with its own DOI gets its own record and a typed relationship.
Never transfer a preprint's index or authorship to a publication by assumption.

**People.** A Scholar account controls access. A person describes a researcher,
who may never have an account. Keep the existing [ORCID checksum check](../../src/knowledge/authors.rs#L87).
Store a source's ORCID claim separately from a verified profile association.
A future account-linking feature should require [ORCID authentication](https://info.orcid.org/what-is-orcid/services/public-api/using-the-orcid-api-to-collect-authenticated-ids/)
for a user claiming control of an iD. Preserve curator verification of
bibliographic evidence for researchers who never sign in.

**Journals.** Collect ISSNs, ISSN-L, provider IDs and raw publication titles
when available. Normalize and check the ISSN checksum, then verify its
assignment. Use [ISSN-L](https://www.issn.org/understanding-the-issn/assignment-rules/the-issn-l-for-publications-on-multiple-media/)
to group media. Keep the title and publisher reported for each publication. Dated title aliases are future work.
A publisher can publish many journals and a journal can change publisher.
In a future migration, relate predecessor and successor journals when a title change brings a new
ISSN-L. Leave `journal_id` unset for unresolved titles or non-journal works.

**Corrections.** Preserve source claims privately. Promote independently
verified facts with field-level provenance, a revision and an audit record.
An ordinary sync can propose a correction or override the user's display.
Only trusted verification or a catalogue curator can change shared facts.
Conflicting IDs block automatic linking. P5.3 preserves retired UUIDs and
assignment evidence through merges, splits and reversals.

## Private libraries and connectors

| Relation | Invariant |
| --- | --- |
| `accounts`, `libraries` | Create exactly one personal library per account in one transaction. Make the personal owner unique. Keep the library UUID stable across devices. |
| `library_articles` | Unique `(library_id, article_id)`. Store private state, display overrides, notes, tags and collections here or in child tables. Saving an article twice is idempotent. |
| `connections` | A connection belongs to one library and represents one external account, library or import stream. One user can have many connections, including several of the same type. |
| `sources`, `parse_receipts` | Unique `(connection_id, key)` for each source. Keep revisions, original claims, memberships and attachment provenance private. Composite foreign keys enforce matching library IDs. |
| `content_grants` | Authorize a library to use particular content, with basis, expiry and revocation. A saved DOI alone grants no access to private pages, text or vectors. |

Use one import contract for every connector. A submission carries the
connection and its item key, a source revision, identifier claims,
bibliographic fields and private labels. A separate processing request
identifies a matching file by its local key and revision. Local paths
and manager credentials stay with the connector. The server derives the
library from the authenticated account and registered connection. It returns
the caller's entry ID, revision, resolved article UUID when known and next
action. A connector can poll that entry without learning who else saved it.

| Connector capability | Proposed behavior |
| --- | --- |
| Versioned sync such as Zotero | Keep stable remote keys, compare source revisions, detect stale edits, check attachment changes and write back `Indexed` when supported. |
| File import such as RIS | Support metadata alone. Use a stable import stream and saved local mapping or content fingerprint for replay. A citation key is local and mutable. A missing row in a later export implies no deletion. |
| Direct DOI or PDF | Allow a manual library entry without fabricated manager keys. Resolve the DOI automatically where possible. A PDF can arrive later through any connection. |

All connectors can omit unsupported fields. Distinguish an omitted field
from an explicit clear. Track each source's tags separately so one connector
cannot erase another's tags. A deletion signal detaches that source only.
Removing an article from Scholar is a separate user action. Remember this
choice across retries and require an explicit re-add before restoring it.

## Add an article and reuse the index

Run an authenticated **server check before PDF export or parsing** in
every connected client. Repeat it in the companion for offline imports.
The catalogue can already know an article while its index is missing.

1. **Resolve.** Save an unresolved submission privately. Use the
   [automatic DOI lookup](../library.md#automatic-doi-lookup) for missing
   identifiers. An explicit verified arXiv DOI qualifies. A bare arXiv ID
   or a title match alone keeps the entry pending. Check that the DOI and
   source describe the same article before binding them.
2. **Save.** In one short transaction resolve or create the catalogue
   article, upsert the private library entry and source, and record the
   request. Use the library, connection and stable item key for retries.
3. **Plan.** Before PDF processing, use a second short transaction to check for a compatible edition,
   content permission, accepted parse and requested embedding profile.
   Reserve any missing work and commit before starting a parser or worker.
   Return only the caller's status. Use the article UUID as the default
   scope. An operator can isolate a restricted copy before processing.
   Saving a shared edition enables full document and page access.
   The original PDF and upload receipt remain private.

| Available to the requesting library | Next action |
| --- | --- |
| Matching published index | Link the entry and return ready. Skip export, parsing and embedding. |
| Compatible accepted parse only | Queue only the missing embedding profile. |
| Compatible work in progress | Subscribe the entry to that work and show progress. |
| Metadata only and a suitable file is available | Reserve parsing for one eligible companion. Check candidate PDFs and ignore mismatches. |
| No reusable content and no eligible file | Keep the saved metadata. Request a source without disclosing another library's files or jobs. |

**Coordinate the work.** The active reservation key is
`(article_id, reuse_scope)` for the current article format. Explicit refresh
requests use the same slot. The server
selects a stable scope for open material, an approved group or a private
library and checks current grants on every use. A normal save requests
the current approved edition. A refresh must validate its source revision. Bind the winning file's digest and source revision to the
attempt. A different file never silently replaces the published copy.
Treat annotated copies as private. Keep original PDFs local. A client
cannot make an upload globally reusable by setting a flag or providing
a matching file hash.

Allow one renewable lease per reservation. A timeout permits a new attempt
from an eligible source. Reject results from expired attempts, changed
files or revoked grants. Keep work waiting for a file if the only companion
goes offline. Retries may repeat computation, but only one result can win.
Run existing extraction, recovery and integrity checks before accepting
the immutable parse. Preserve evidence and uncertainty.

**Publish.** Store accepted parses, pages, units and vectors in PostgreSQL
independently of any source item. Reuse the [worker lease and coverage
checks](../../src/knowledge/semantic/jobs.rs#L215) with one generation per
`(parse_id, profile_id)`. Keep the last authorized index searchable during
a refresh. Atomically switch the published generation for the article,
scope, revision and profile only after full coverage. The metadata text
index has its own queue and cannot satisfy an embedding request.

**Acknowledge.** Issue a private receipt for each requesting library entry
and source revision. Use it to report readiness and, where supported, set
`Indexed`. A reused result confirms article availability. Only a matching
receipt for the actual uploaded file and manifest permits cleanup of
temporary extraction files. Never send another user's keys or receipt.

## Enforce privacy end to end

- Bind every credential to an account or scoped service principal. Give
  connectors access to their own mappings, agents explicit delegated access
  and workers only their leased inputs. Catalogue curation is a separate
  privilege. Keep raw claims, tokens and file paths out of shared records.
- Bind the authenticated account to a library and set its UUID locally in each transaction.
  Use [PostgreSQL row security](https://www.postgresql.org/docs/current/ddl-rowsecurity.html)
  with non-owner runtime roles without `BYPASSRLS`. Check both reads and
  writes. Use [invoker views](https://www.postgresql.org/docs/current/sql-createview.html)
  over protected tables. Missing context must deny access.
- Default search, inventory and history to the user's saved articles.
  Offer separate catalogue discovery over approved facts only. Apply grants
  before scoring, ranking, counting or retrieving evidence. Scope direct UUID
  lookups, suggestions, citations, audit logs, dashboards, exports, caches,
  Python and MCP responses too. Hide which users saved or supplied a paper.
- On removal, detach only that library's entry and access. Keep the catalogue
  identity and other valid grants. Invalidate the departing user's reads,
  cached results and subscriptions immediately. Continue work for other
  authorized subscribers if the underlying file remains eligible. Purge
  private derivatives after the last valid retention basis expires. Record
  revocations for replay on restore.

## Delivery and migration checks

| Order | Deliverable | Required test |
| --- | --- | --- |
| 1 · Accounts and libraries | Add personal ownership, connection UUIDs, scoped credentials and private projections alongside schema 0005. Keep trusted workspace access separate and transfer only explicitly assigned sources. Quarantine unknown ownership. | Two accounts use identical local keys. Neither can read or write the other's tags, source evidence, history, counts or files, even with guessed IDs or a reused pooled connection. |
| 2 · Catalogue curation (P5) | Backfill article UUIDs from confirmed DOIs, retain work and person UUIDs, and resolve journal identifiers. Keep ambiguous legacy files and bylines attached to their original work pending verification. | Replay a preprint and publication in either order. Preserve both DOIs, namesakes, verified ORCIDs and citation evidence. Group print and online ISSNs while distinguishing journals with the same title. |
| 3 · Content and processing (P4) | Move content ownership off source rows. Preserve parse IDs, profiles and existing grants. Backfill private access first. Add reservations, per-library receipts and atomic publication. | Two concurrent authorized imports produce one accepted parse and one index. A private import stays inaccessible. Expired workers cannot publish. A failed refresh leaves the prior index usable. |
| 4 · Connector rollout | Migrate Zotero and add the RIS file importer through the same API. Scope the P3 clients and withhold team-wide P6 reads from personal clients. Restrict the shared metadata credentials to the trusted team. | Run the Alice and Bob example. Switch managers, replay a stale sync, revoke access, remove the original source and restore from backup. Verify counts, permissions and evidence after each change. |

Rehearse on a restored copy. Freeze writes briefly or capture changes during
backfill. Reconcile UUIDs, source links, author entries, decisions, parses,
vector coverage and grants before cutover. Migration 0008 removes the [source-to-parse
cascade](../../migrations/0004_semantic.sql#L18). Personal bylines have their own
source bindings. Leave [trusted observations](../../migrations/0005_byline_identity.sql#L42)
intact to preserve existing authorship decisions. Keep legacy rows and compare reads until validation passes.
If checks fail, stay on the trusted single-library service. After onboarding
independent users, roll back only to a build that still enforces isolation.
