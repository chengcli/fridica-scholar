# Scholar website · Search and curation

**Local implementation and rollout plan · P6–P9** · [Page design](redesign.md) · [Roadmap](../roadmap.md)

A reader asks a question and sees which papers address it, with the exact
words and page that support each match. A reviewer works through the same
site to fix a paper, approve the repair and see it become searchable.

| Phase | What changes | Where it runs |
| --- | --- | --- |
| P6 | One search box, ranked results with evidence, one processing dashboard | Local browser and web server |
| P7 | Research profiles in the left column, then citation paths, evidence inspection and interpretation review | Local |
| P8 | Optional ranking controls and search performance monitoring | Local |
| P9 | Staging, access checks and public website deployment | AWS |

## Start the local website

Install the Python wheel from this checkout and [connect your workstation](../library.md#connect-a-workstation).
The web process uses `SCHOLAR_URL` and a private library reader in
`SCHOLAR_LIBRARY_TOKEN`. Use the same account and Zotero profile as the
companion. Keep the profile and the launcher in a private directory.

```sh
# Set JOBS to this profile's fridica-scholar-jobs directory.
# Set MODEL to the checkpoint used to build the index.
fridica-scholar web --jobs "$JOBS" --launcher "$HOME/scholar-local.html" \
  --model "$MODEL" --device cpu --dimensions 1024
```

Open the launcher in a browser. The server chooses a free loopback port
and a fresh private URL on every start. Anyone who has that URL can use the
attached review session. Keep it private. Use Ctrl-C to stop the site.
The companion and embedding workers run independently. Omit `--jobs` for a
database-only view. To enable corrections, attach an existing
[review companion](../p4/README.md#automatic-repair-indexing) or start it
in a separate terminal with `fridica-scholar review "$JOBS" --serve`.
The companion retains responsibility for provider consent, uploads and cleanup.

Choose the dimensions and precision used by the existing index. A local
checkpoint needs the `worker` dependencies. To use a model on another
trusted machine, provide an operator-controlled command instead of `--model`.

```sh
fridica-scholar web --jobs "$JOBS" --launcher "$HOME/scholar-local.html" \
  --encoder-command 'ssh -T worker fridica-scholar query-encoder --model /models/Qwen3-VL-Embedding-8B --device cpu --dimensions 1024 --bfloat16'
```

The encoder stays loaded between queries. Only the question crosses this
pipe. The model profile and vector come back over standard output. Without
a compatible encoder, the results show **Lexical fallback**. The website
does not need a local PostgreSQL installation.

## One site and three roles

The web server listens on loopback through P8. Every page is a plain list
or record. The address after `#` holds the page, the query and the filters,
so a reload or the back button returns to the same view.

| Page | Address | Who | What it does |
| --- | --- | --- | --- |
| Search | `#/search?q=` | Reader | Ranked works with the matching text, figure and table |
| Works | `#/works` | Reader | The library as a table, with filters. Save a paper by DOI |
| Work | `#/work/ID` | Reader | The record, sources, bylines, figures and tables, citations and history. Edit tags and notes, detach a source, remove the entry |
| Authors | `#/authors`, `#/author/ID` | Reader | Verified authors, their career, lineage and papers |
| Journals | `#/journals` | Reader | Journals of the saved papers |
| Catalogue | `#/catalogue` | Reader | Verified shared records by title, DOI, ISSN or ORCID |
| Library | `#/library` | Reader | Parsing and indexing progress, and the review of flagged papers |
| Curate | `#/curate`, `#/curate/ID` | Curator | Research profiles: facts, sources, works, papers, lineage, runs and identity |
| Manage | `#/manage` | Manager | Service status and counts, and the commands that need a shell |

A reader page uses the account in `SCHOLAR_LIBRARY_TOKEN`. An account's
read-only agent token shows the same pages without the edit controls.

### Curate from the site

Start the site with `--curator` and the trusted `SCHOLAR_TOKEN` to make
curator decisions in the browser.

```sh
SCHOLAR_TOKEN=... fridica-scholar web --curator --launcher "$HOME/scholar-local.html"
```

**Curate** lists each person whose profile is being collected. A person
opens in seven tabs.

| Tab | Decisions |
| --- | --- |
| Facts | Accept or reject a position or an identifier. Accept all corroborated facts. Record a position or an identifier. Mark a part as having nothing more to find |
| Sources | Bind a source to the person with its origin, reject it or mark it unreachable. Register a page, CV, thesis or genealogy entry |
| Works | Import the record of a missing work |
| Papers | Confirm, reject or unlink an authorship. Compare candidates for a byline position, link it or clear it. Mark the text of a paper unobtainable |
| Lineage | Accept or reject a mentorship. Record a mentor |
| Runs | Start, advance or cancel a collection run |
| Identity | Edit the name and identifiers. Preview and apply a merge or an undo. Remove or restore the profile |

Write the evidence note at the top of the page before a decision. Each
decision is sent with that note and the revision shown. When the record
changed in the meantime the service refuses, and the page shows the new
state. Removing a profile asks for the person's name. A curator can also
publish or replace a verified record from **Catalogue**.

With `--curator` the browser of the workstation owner receives evidence,
revisions and row UUIDs of the trusted workspace. Without it the site
holds no curator credential. The service records each decision under the
`curator` role. It has no named reviewers.

These steps stay on a workstation, because they need local files, Zotero
or an agent CLI: parsing and uploading PDFs, reading profile pages,
`profile fetch`, DOI enrichment plans and identity splits. **Manage**
lists them with their commands.

### Preview approved public results

The anonymous route `/` is off by default. For an opt-in local preview,
provision a separate **read-only** library containing only editions approved
for public metadata, ranking, quotations and source block display. Set
`SCHOLAR_PUBLIC_LIBRARY_TOKEN` to that reader's credential. Pass
`--public-approvals /private/path/public.json` to the website command.
Replace these illustrative identifiers with the approved library and current
parse UUIDs. Include one entry per normalized DOI.

```json
{
  "library_id": "00000000-0000-4000-8000-000000000001",
  "editions": {
    "10.1234/example": {
      "approval": "Editorial approval record 23",
      "parse_id": "00000000-0000-4000-8000-000000000002",
      "figures": false
    }
  }
}
```

The site checks the entire reader library before ranking. Unapproved
members or changed parses block the preview. Remove a withdrawn grant
immediately and detach that edition from the preview library. Refresh the
grant file after approval of a replacement parse. A result grants access
to its specific evidence for up to 15 minutes. Each read checks permissions
again. Only an explicit `"figures": true` permits a matched figure crop.
The preview limits visitors to matched excerpts. It excludes private browsing
of the rest of the paper, the dashboard and review endpoints.

The browser uses the web server. The server calls Scholar's API, which checks
access and reads PostgreSQL. Keep database credentials, worker tokens and
private library tokens out of the browser. Use the catalogue article UUID
for edition links, the account's entry UUID for private edits and the exact
parse revision for evidence. A normalized DOI resolves to one edition.

**Publication policy.** Sharing an index with libraries that saved a DOI
does not grant anonymous access. Use an explicit public selection for
catalogue facts, searchable content and quotable passages. Record approval,
scope, revision and withdrawal. Figure images require separate permission.
Search only the eligible records and regions before computing candidates,
scores or counts. A private match must leave no trace in public rankings.
Use the same restrictions for direct links, cached responses and highlights.
Keep original PDFs, library membership, source keys, notes and job details
private. A signed-in reviewer can preview restricted material in the dashboard
without changing the public search scope.

## Public search

1. **Ask.** Enter a question, phrase or identifier and press Enter. The
   homepage has no model selector, filters, charts or activity feed.
2. **Retrieve.** Use the [P4 query pipeline](../p4/README.md#query-and-rerank).
   Encode the question with the profile used by the index. Fuse article and
   region vector results with lexical matches. Preserve exact identifier
   priority, one result per edition and deterministic tie breaks. Default
   to hybrid search. Label lexical fallback when semantic retrieval is
   unavailable. Access failures stop the request.
3. **Filter by author or journal.** The left column counts articles in
   the ranked results. A verified author filters by profile UUID. A journal
   filters by title. Printed names are offered only when no author is
   verified. They filter by spelling and may include namesakes. Remove
   a filter with its **×**.
4. **Read.** The list preserves the [benchmark](../../scripts/evaluate_retrieval.py)
   order and original ranks, with ten results per page. Each row shows the
   byline, journal, year, DOI, match type and score. On the private site
   the title opens the work and a verified author opens their page.
5. **Inspect evidence.** Each result has a button for up to one matching
   text block, figure and table from its current parse. A button opens
   the block under the result. The first result opens automatically. The two highest
   ranked regions qualify directly. An additional type needs at least two
   query terms in its indexed content or caption, or the single available
   term for a one-term query. Page-only hits do not identify a specific
   block. On phones the excerpts follow the scrollable results.

### What counts as an excerpt

The website reads the current database parse. It renders stored paragraphs
as selectable text and reconstructs tables from their cells, headers and
row and column spans. An unreadable cell remains distinct from a blank.
Figure pixels are stored in the database raster. The web server verifies
its checksum and dimensions, extracts the figure using the same rectangle
as the embedding worker, and sends only that crop. Captions and uncertainty
labels come from the associated block. A full article page never appears
in search. The review editor retains the page view for checking geometry.

The server rechecks the parse UUID and publication permissions before
returning evidence. Search again if the selected edition has changed.

> **1 · Cloud cover by latitude**
>
> “The equatorial band has the highest cloud fraction in this example.”
>
> Page 1 · Paragraph · [Source block p1b3](../p4/example/out/document.json)
>
> Table 1, row 3 · Equator · 65 cloudy pixels · Fraction 0.65

This example uses the [synthetic article](../p4/example/input.pdf). Use exact
stored text with visible omissions. Keep separate blocks separate. For a
table include column and row headers and units. For a visual match show the
caption or a passage that discusses the figure and label that source.
A figure description, inferred equation or contextual interpretation must
never appear as a verbatim quotation. When no authorized passage exists,
show **Metadata match** or **Visual match** and leave the quote out.

## One processing dashboard

The current local dashboard combines live import snapshots, worker results,
the review queue and the last saved decision per local article revision.
Only the reviewer on this workstation can act through the private link.
The website attaches to one profile. The owner chooses the profile, so
check it belongs to this account. The companion checks the revision again
before saving any edits. No review decision is sent to an external provider
by the web process.

The browser refreshes the queue every five seconds. The website refreshes
the library inventory and manager metadata every minute. A matching P6 API
reports the ready generation for the current parse and configured library
profile. Until that API is installed, **Indexed** uses matched local receipts
and the progress bar tracks processed jobs in running batches. Jobs may
precede their corresponding library entry. The current work list includes
both and gives an active review priority over an older receipt.
A stale snapshot is marked after five minutes without an update.

The following design also covers future server-side review, named reviewers,
worker heartbeats and curator actions. Those still use the separate P5
tools or local companion today.
 Selecting a count filters the table. Selecting a row opens its
evidence and actions in place. On narrow screens the detail fills the
screen and Back restores the filtered queue.

- **Overview.** Show the active library, last update, companion and worker
  availability, and counts for queued, parsing, auditing or repairing,
  uploading, indexing, awaiting review, failed and ready articles. Show
  confirmed indexed articles over eligible articles separately from
  processed jobs over all jobs. A finished batch may still have pending work.
- **Work list.** Filter by collection, source, batch, stage or issue.
  Show the paper, DOI, current stage, pages checked, outstanding issues,
  last activity and next action. Show parsing and embedding concurrently
  across different papers. Distinguish reused indexes, missing DOI,
  disconnected sources and catalogue sync still pending.
- **Review panel.** Explain what failed and what was tried. Show the
  page and highlighted region beside the transcription, table cells or
  equation. Preserve observed, contextual, inferred and unknown labels.
  Offer corrected text or cell values, ignore non-article material,
  request another pass, request a better PDF, or accept and advance.
  Reserve **Needs review** for exhausted automatic recovery. Keep routine
  warnings and provider retries out of that count.
- **Decision history.** Show who decided, when, the affected revision and
  what changed. Route DOI conflicts, namesake decisions and journal
  corrections through P5 curator actions with preview and audit history.
  An extraction reviewer cannot use those actions without the curator role.

### From a correction to a searchable paper

A reviewer corrects one table cell and selects **Accept and next**. Save the
decision against the displayed parse and task revision. If another person
already edited it, show the newer state and preserve the draft. Otherwise
enqueue the accepted repair once and advance to the next human task.

Follow the [existing indexing workflow](../p4/README.md#automatic-repair-indexing).
Resolve the source and DOI, reuse a ready shared index or upload the validated
repair, wait for the matching generation, then notify the reference manager.
Show catalogue synchronization separately where the trusted import path
requires it. An indexed paper does not automatically become public.

### How progress survives disconnects

- Ingest [versioned companion snapshots](../p4/progress.md) and retain the
  latest revision per library, batch and run. Reconcile each item by run
  and position through an authenticated job mapping. Version 1 snapshots
  alone contain no article identifier. Never join on a title or send local
  paths, review URLs or HTML to the server.
- Use PostgreSQL for article identities, current parses and embedding readiness.
  Move the local review journal to PostgreSQL for remote operation in P9. Store the task ID, revision and action
  ID so retries return the original outcome. Use one current stage per job.
  Count distinct eligible editions for index coverage.
- Refresh active work about every five seconds. Show the last observation
  and a stale indicator if the companion disconnects. Keep accepting server
  confirmations. Queue actions requiring local evidence until the companion
  reconnects and verifies the source revision. Never mark a stale task done.

## Phase 7 · Research profile

A verified author's page shows their
[research profile](../p7/README.md#7--left-column-of-the-results-page)
above their papers. It lists the current position, other identifiers,
the dated career and the institutions printed on their papers. Each
position and each mentor or student carries its status: `accepted`, or
`corroborated` until a curator decides. A person who is also a verified
author of this library is a link. A later phase adds corpus counts.
The public preview shows no profile yet.

Start the site with `--profiles` and `SCHOLAR_TOKEN` to add a
**Research profiles** panel to the **Library** page. It lists each person whose
profile is [being collected](../p7/README.md#collect-from-registries),
the state of every section and what waits for review. The panel is
read-only. It sends names, states and counts to the browser, never
evidence, revisions or row UUIDs. Use `--curator` to
[decide from the site](#curate-from-the-site).

**Research history** opens from verified author links in the index and on
results. The private timeline uses the reader's confirmed library papers,
with undated papers last. Select a matching publication to see its evidence.
Other publications link to their DOI when available. Public previews are
limited to the approved results. P7.6 will extend this timeline with directed citations, earlier foundations,
branches and convergences. Let a reader follow a claim back to the same
article and evidence viewer, then return to the original search. Show
missing years and coverage gaps explicitly. Public histories use only
approved evidence. Keep private analyses scoped to the account.

Add **Interpretations** to the dashboard's task filter. Show supporting
and conflicting sources side by side, with limitations and the input
revision. Follow the [P7.6 decision rules](README.md#p76--explain-and-review-a-transition).
A changed source makes a proposal stale. Accepting it never creates an
authorship or citation. Zotero and MCP use the same authorized references.

## Phase 8 · Search performance

Add **Ranking** on the results page with
automatic, hybrid, text reranking and multimodal reranking options when
available. Show the mode actually used, any fallback and whether the order
is final. If reranking runs after the initial list appears, offer the new
order without moving the result a reader has open. Keep the original order
on timeout. Preserve exact identifier matches.

Add **Search performance** to the same dashboard for operators. Compare
warm median and p95 latency, cold starts, candidate counts, region transfers,
GPU queue time, batch sizes, model profiles and fallback rates. Track image
reuse within an authorized revision and both GPUs' utilization. Keep queries
and private excerpts out of aggregate telemetry. Replay the same held-out
queries and compare full rankings, Recall@10, nDCG@10 and evidence locations.
The [P8 targets](../roadmap.md#p8--speed-up-search-and-reranking) are warm
medians under 5 seconds for hybrid and 10 seconds for multimodal reranking.

## Phase 9 · AWS deployment

Deploy the same web application to staging first. Configure the hostname,
HTTPS, session handling, rate limits and private service endpoints at
deployment. Keep PostgreSQL, raw Scholar endpoints, worker access and
desktop review listeners off the public network. Local companions initiate
authenticated connections to sync progress and receive pending actions.
The AWS site must work without reaching a user's loopback address.

Before cutover, compare local and staged rankings and evidence on the same
snapshot. Test anonymous access, two isolated libraries, a revoked excerpt,
a replaced parse and a disconnected worker. Restore a backup in isolation,
resume a review without a duplicate upload and rehearse rolling back the
site. Publish only after these checks pass. The existing
[private Lightsail plan](../lightsail.md) covers database hosting separately.
