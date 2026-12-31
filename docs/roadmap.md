# Scholar roadmap

Scholar aims to answer three questions across machines and reference managers.
Which papers did this researcher write? How did their work evolve? What
evidence supports that interpretation? Scholar maintains the records and
their history in PostgreSQL. Standalone literature search should continue
to work without PostgreSQL, Docker or Fridica.

## One catalogue and private user libraries

This checkout supports [private accounts](p5/accounts.md), Zotero and RIS
imports. Users can connect multiple sources to one personal library. One
article UUID identifies each normalized DOI. Curators link editions to
people and journals through verified ORCIDs and ISSN assignments. A server
reservation coordinates parsing across users. Migration 0011 enables
[automatic index reuse](p5/accounts.md#reuse-a-catalogue-index) for the same
DOI and profile. Migration 0012 shares the full parsed article and rendered
pages with libraries that save the same edition. Each contributor's
reference manager records and original PDF stay private.

The [architecture review and migration plan](p5/catalogue.md) covers
account isolation, P5 catalogue identities, P4 content reuse and a common
connector API. Before production cutover, verify ownership of existing
records, the selected worker profile, content grants and recovery on a
restored copy. The first AWS deployment below assumes one trusted team.

## Included in v0.6.0

The [first release](v0.6.0.md) brings the shared library and author discovery
together. P0 and P1 were development milestones.

| Milestone | What works |
| --- | --- |
| P0 · Standalone search | Search NASA ADS and alphaXiv, resolve identifiers, follow citations and export bibliographies from Rust, Python or the CLI. |
| P1 · Shared library | Keep stable paper IDs, author profiles, evidence and decisions in [PostgreSQL](library.md). Sync selected [Zotero](../plugins/zotero/README.md) metadata and find joint publications without changing collections. |
| P2 · Author discovery | [Review suggested authorships](discovery.md) from saved bylines or an explicit OpenAlex lookup. Explore confirmed papers by year, topics and recurring collaborators. |

A match score only sets review order. The timeline shows when a topic first
appears in the confirmed records. OpenAlex currently returns one page of up
to 100 recent works, so older papers may be missing. Scholar keeps institutions
listed on papers separate from documented affiliations.

## Infrastructure · Private library hosting

This plan covers the private API and database. The website runs on
loopback throughout P6–P8 and can use the existing private service.
[P9](#p9--deploy-the-website-to-aws) covers deploying the website to AWS.

The [deployment plan](lightsail.md) puts the Scholar API and PostgreSQL on one
Ubuntu 24.04 LTS Lightsail instance in Ohio (`us-east-2`). Start with two
vCPUs, 2 GB RAM and 60 GB SSD. Confirm regional quota and instance availability
before provisioning. A workstation needs only the private API URL and a token.

| Stage | Verify before proceeding |
| --- | --- |
| Host | Check SSH access, systemd restart and database ownership. PostgreSQL and the raw API stay off the public network. |
| Private clients | Use Tailscale HTTPS or an SSH tunnel. From a Mac and a Linux client, verify health, the same paper UUID and review history. Reject an unauthenticated request. |
| Recovery | Schedule daily PostgreSQL backups to a private S3 bucket. Restore a dump into a separate database and compare a known paper, decision and history. |
| Cutover | Point Zotero, Python and agents at the verified service. For any existing workstation library, transfer and validate its data before retiring it. |

Keep original PDFs and embedding computation on local machines.
With P4 enabled, PostgreSQL also stores approved parsed content,
page images and embeddings. These change the library's privacy, backup
and disk requirements. Measure them before enabling ingestion.

### Other rollout checks

- Test Zotero 8–10 against a disposable library and a running Scholar service.
  The initial Zotero 10 desktop smoke test used a mock service.
- Check identity resolution and quota handling with a live OpenAlex account.
  Automated tests use fixtures.
- After [publishing P3](releases.md#publish-to-pypi), verify a clean install
  with the `agent` extra and run `fridica-scholar-mcp --help` on both platforms.

## Development milestones

### P3 · Share one library with Fridica

**Implemented as an opt-in [Scholar MCP server](agent.md) and a companion
`fridica-agent` registration.** Search metadata, look up author profiles,
trace confirmed papers and inspect review history. A write-enabled host can
allow evidence-backed proposals. Only a curator can confirm them. A separate
reader grant enables P4 search. Scholar owns the API calls and Fridica owns
tool approval.

The automated checks use the Zotero plugin with a simulated item, the
installed MCP executable and PostgreSQL. Repeat the workflow with desktop
Zotero and a deployed agent during the AWS rollout.

**Acceptance test.** Sync a paper from Zotero to the hosted library. On a second
machine, retrieve the same UUID from Python and the agent. Have the agent
propose a link, verify it cannot confirm it, then confirm it as curator.
Both machines should show the decision and its evidence after a restart.

### P4 · Search whole articles by meaning

**Available as an opt-in pilot in [v0.7.0 on PyPI](https://pypi.org/project/fridica-scholar/0.7.0/).**
The [P4 guide](p4/README.md)
covers setup and validation. AWS deployment and relevance evaluation on a
representative library remain open. The original v0.6.0 release predates P4.

This checkout adds [automatic DOI lookup](library.md#automatic-doi-lookup)
to connected Zotero scans. Scholar checks saved records first, then uses
Codex or Claude Code research and independent Crossref or DataCite verification for
eligible citations. A confirmed export saves the DOI in PostgreSQL.

The parser now records [attribute-level uncertainty](p4/contract.md#attribute-evidence)
for difficult figures and equations. Evaluate it against reviewed pages
with illegible scales and ambiguous signs. Check for false transcriptions
and verify that image-only figures remain retrievable.

The [review companion](p4/README.md#review-partial-parses) escalates a
paper only after recovery and audit leave unresolved issues. A reviewer
can request a retry or approve a correction. Connected sessions
[index completed repairs automatically](p4/README.md#automatic-repair-indexing)
and resume unfinished uploads on restart. The original partial stays available
for comparison.

PDF parsing can run on [Codex or Claude Code](p4/README.md#choose-the-provider)
with the same instructions, validation and audit. Compare their partial
rates and uncertainty on the same reviewed pages before mixing providers
in a relevance evaluation.

Each collection import has a [live local dashboard](p4/progress.md).
The [P6 dashboard](p6/website.md#one-processing-dashboard) combines
those snapshots with indexing receipts and local review decisions
across batches. Keep local HTML and file paths out of the dashboard feed.

| Phase | Available now | Rollout checks |
| --- | --- | --- |
| P4.1 · Parse | Match one PDF per paper from a Zotero selection or [collection batch](../plugins/zotero/README.md#batch-export-a-collection). Give Codex CLI [tool-selection instructions](../python/fridica_scholar/p4/parse-pdf.md) and validate the [article format](p4/contract.md). | Two different producers supply the same worker interface. Every page, equation, figure and table is accounted for or flagged for review. |
| P4.2 · Store | Use library-scoped authorization, immutable revisions and [PostgreSQL storage](p4/storage.md) for parsed content, page pixels and vectors. | A restored library can be re-embedded with no PDF or parser access. Unauthorized clients cannot see private results. |
| P4.3 · Embed | Embed only articles whose [paper UUID maps to a published or arXiv DOI](p4/storage.md#resolve-an-article-uuid-to-its-doi). Preserve visual and writing style, individual evidence and whole-article vectors with local text and vision-language encoders. | No silent truncation. A model change or newly synced DOI reuses the accepted parse. Measure GPU memory, throughput and storage. |
| P4.4 · Retrieve | Combine exact identifiers, lexical search and vector retrieval. Optionally rerank evidence with a local vision-language model. | Measure Recall@10, nDCG@10, evidence locations and latency. Preserve exact IDs and lexical fallback. |

Use the [known-paper evaluation](p4/README.md#measure-retrieval-for-known-papers)
to compare lexical, hybrid and reranked results on the same queries. Check
table and equation accuracy separately against the source pages.
See [P8](#p8--speed-up-search-and-reranking) for the performance plan.
Start the pilot with authorized synthetic and openly licensed material.
Enable private papers only after content grants, cancellation, deletion
and backup recovery have passed their checks.

### P5 · Curate the PostgreSQL library

The [database curation guide](p5/README.md) covers the records Scholar
maintains and how to verify them. **P5.0 through P5.4 are available in this
checkout.** [Compare candidate identities](p5/identity.md#compare-candidates-for-one-entry)
for an individual name on a paper. Migration 0010 adds [reversible
corrections](p5/corrections.md) for mistaken merges and splits. Before
production rollout, [compare a restored copy](p5/integrity.md) with
the original library and verify private access separately.
The [catalogue identities](p5/catalogue.md#catalogue-identities)
extend curation to DOI-bearing editions and journals.
Operators can [review and apply enrichment plans](p5/enrichment.md)
for the trusted collection and [transfer verified indexes in batches](p5/accounts.md#transfer-indexes-in-batches)
to private accounts. For an assigned trusted library, operators can
[schedule copy-only catch-up](p5/accounts.md#keep-an-adopted-trusted-library-in-sync)
for newly completed indexes. Recheck held claims when new evidence arrives.

| Phase | Deliverable |
| --- | --- |
| P5.0 · Inventory | Measure coverage of papers, metadata, profiles, confirmed authorships and citations. |
| P5.1 · Stable identities | Assign a UUID to each name in each source’s author list. Link verified entries to a person UUID and pair it with a verified ORCID when available. |
| P5.2 · Resolve namesakes | Compare saved evidence, surface conflicting identifiers and keep ambiguous matches provisional. |
| P5.3 · Correct mistakes | Support reversible merges and splits with an audit history and stable UUIDs. |
| P5.4 · Verify database integrity | Check paper identifiers, source records, affiliations, authorship decisions and citations after sync, migration and restore. |

**Acceptance test.** Two authors with the same name keep distinct identities.
Correct a mistaken assignment and restore the database. Verify each UUID,
ORCID, unresolved entry, citation and decision against its source. An
unresolved name is a valid outcome.

### P6 · Local website and research history

**Implemented locally.** [Run the website](p6/website.md#start-the-local-website)
to search a library and manage processing. Anonymous preview requires a
separate approved collection. [Discovery scans](p6/README.md#p61--expand-the-evidence)
and database-confirmed index totals require a matching service with
migration 0013. The site stays on loopback through P8. Review decisions
remain with the attached local companion until the hosted rollout.

| Phase | Deliverable |
| --- | --- |
| P6.0 · Local history | Read confirmed papers, dates, source topics, saved citations and adjacent works through Rust, HTTP and Python. |
| P6.1 · Expand coverage | Resume bounded searches for older works and missing references. Keep provider observations separate from verified records. |
| P6.2 · Public search | Start with one search bar. Rank eligible catalogue articles with semantic and lexical search. Show actual passages with page references and the complete returned ranking. |
| P6.3 · Processing dashboard | Combine parsing, audit, upload, embedding, catalogue sync and human review on one page. Let authorized reviewers inspect, correct and approve work and follow it through indexing. |

**Acceptance test.** Interrupt and resume a search. Identify a deliberately
omitted reference, show which papers cited it and verify that importing it
resolves the reference to a single paper UUID.
Compare web results with the same benchmark run and verify quotations
against their exact article revisions. Resolve a flagged table in the
dashboard, restart the companion and confirm one indexed article. A private
paper must never affect public results or another user's work queue.

### P7 · Build a research profile for an indexed person

**P7.0 to P7.5 are available.** Build a
[research profile](p7/README.md) around each person's confirmed papers.
Give the person an unambiguous identifier. Record where they studied and
worked, in time order, from several sources that are compared before a
curator accepts a fact. Assemble what they wrote from the article
database and infer who trained them. The
[website](p6/website.md#phase-7--research-profile) shows the profile in
the left column of the results.

| Phase | Deliverable |
| --- | --- |
| P7.0 · Profile records | **Available.** Other identifiers, positions with dates and review status, and one profile read. The left column shows the career. |
| P7.1 · Registry sources and progress | **Available.** [Collect ORCID, OpenAlex, ROR and Wikidata records](p7/README.md#collect-from-registries) in resumable runs. Compare claims and track each section's state. |
| P7.2 · Traced sources | **Available.** [Find and read public pages and CVs](p7/README.md#read-pages-and-documents) with an agent that has no tool. Accept saved copies and uploads. Bind each source to the right person and check every quote. |
| P7.3 · Publications and corpus | **Available.** [List the works registries name](p7/README.md#list-works-and-build-the-corpus), import missing ones, [index them from open copies](p7/README.md#index-the-missing-works) and build the writing corpus with attribution tiers from reviewed bylines. |
| P7.4 · Lineage | **Available.** [Record advisors and students](p7/README.md#record-and-read-the-lineage) from Wikidata, pages, thesis records and genealogy pages. A name alone links nobody. Co-authorship gives candidates only. |
| P7.5 · Clients and rollout | **Available.** [Zotero view, MCP tools, split of selected facts and profile removal](p7/README.md#use-the-profile-in-other-clients-and-remove-it). Backups and integrity checks cover every profile table. |
| P7.6 · Interpret changes | [Propose foundations, branches and convergence](p6/README.md#p76--explain-and-review-a-transition) with evidence, limitations and review decisions. |

**Acceptance test.** Build two namesakes at the same institution from
sources that disagree by one year, with an interruption in the middle.
Each source binds to the right person and a planted fact stays
conflicting. Both clients show the same timeline after a restore. A byline
alone must never create a career event. Private evidence stays restricted.

### P8 · Speed up search and reranking

**Planned.** Target a median response time under **5 seconds for hybrid
search** and under **10 seconds for search with multimodal reranking**.
Measure both from query submission to ranked results with models loaded,
including query encoding. Report p95 latency and cold starts separately.
The [website](p6/website.md#phase-8--search-performance) will expose
optional ranking controls on the results page and aggregate performance
in the dashboard. The home page keeps one search bar.

| Phase | Deliverable |
| --- | --- |
| P8.0 · Profile | Time query encoding, database retrieval, evidence transfer, image decoding and cropping, and GPU inference separately. Record candidate and region counts per query. |
| P8.1 · Batch inference | Score regions from multiple papers in one GPU batch. Bound batches by available memory and verify that scores map back to the correct papers and regions. |
| P8.2 · Reuse pages | Fetch evidence with bounded concurrency. Decode each page once per query and reuse it for all crops within the same authorized document revision. |
| P8.3 · Select the reranker | Use text-only reranking for textual queries and multimodal reranking for queries that need visual evidence. Keep an explicit choice of mode. |
| P8.4 · Use both GPUs | Distribute independent batches across two GPUs when available. Compare latency and throughput against the single-GPU path. |
| P8.5 · Rerank selectively | In automatic mode, rerank only when the hybrid ranking is uncertain. Calibrate the decision on held-out queries and record when and why reranking ran. |

**Acceptance test.** Repeat the [known-paper benchmark](p4/README.md#measure-retrieval-for-known-papers)
after each change with the same catalogue snapshot, queries and hardware.
Compare full rankings, top-1 and top-3 hit rates, Recall@10, nDCG@10 and
correct page and region matches for textual and visual queries separately.
Verify that exact DOI matches and library permissions are preserved. Count
the multimodal target only on queries that actually ran the multimodal model.

### P9 · Deploy the website to AWS

Move the [locally tested website](p6/website.md#phase-9--aws-deployment)
to AWS. Publish the search interface over HTTPS. Keep dashboard actions
authenticated, the Scholar API and PostgreSQL private, and local companions
and GPU workers connected through private channels.

| Phase | Deliverable |
| --- | --- |
| P9.0 · Stage | Deploy the same application with environment-specific configuration. Rehearse backup, restoration, upgrade and rollback in isolation. |
| P9.1 · Verify | Replay the P6 ranking and excerpt checks, P7 permission and revision tests and P8 performance suite over the deployed path. Resume an interrupted review and indexing job. |
| P9.2 · Publish | Verify public content grants, enable the public hostname, monitor search errors and queue age, and retain a tested rollback path. |

**Acceptance test.** An anonymous reader can find and verify an approved
excerpt. Two signed-in reviewers see only their own authorized work.
Revoke an excerpt and confirm it disappears from both search and direct links.
Roll back the web release without losing a decision or duplicating a job.
