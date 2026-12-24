# Scholar roadmap

Scholar aims to answer three questions across machines and reference managers.
Which papers did this researcher write? How did their work evolve? What
evidence supports that interpretation? Scholar owns the records and their
history so Zotero, Python and Fridica agents can share one library. Standalone
literature search should continue to work without PostgreSQL, Docker or Fridica.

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

## Rollout checks

- Test Zotero 8–10 against a disposable library and a running Scholar service.
  The initial Zotero 10 desktop smoke test used a mock service.
- Check identity resolution and quota handling with a live OpenAlex account.
  Automated tests use fixtures.
- Verify a clean install from PyPI after [manual publication](releases.md#publish-to-pypi).

## Proposed milestones

### P3 · Share one library with Fridica

The service already lets an agent read every record and propose authorships.
The [Fridica provider integration](https://github.com/chengcli/fridica-agent/pull/26)
still pins P0. Add library search, timeline lookup and evidence-backed
suggestions to the agent through Scholar's API. Keep provider logic in
Scholar and tool approval in Fridica.

**Acceptance test.** Sync a paper from Zotero on one machine. On a second
machine, retrieve the same UUID from Python and the agent. Have the agent
propose a link, verify it cannot confirm it, then confirm it as curator.
Both machines should show the decision and its evidence after a restart.

### P4 · Find related papers by meaning

Today's text index covers titles, journals and identifiers. Start with
titles and available abstracts, combine keyword results with optional
pgvector similarity, and record the source and embedding model for each
indexed text. Keep private notes and attachments out of the index until
access can be limited beyond the [current service-wide roles](library.md#start-the-service).

**Acceptance test.** Compare both approaches on a fixed set of research
questions with known relevant papers. Report recall in the first ten results
and latency. Require better recall on paraphrased queries, preserve exact
identifier matches and verify keyword search still works without pgvector.

### P5 · Trace how a research direction evolved

Extend discovery to older works with resumable, bounded requests. Combine
confirmed authorships, dated papers and citation links to surface possible
foundational papers, branches, convergence and gaps in the library. Let a
reader inspect the evidence for each proposed transition before accepting it.

**Acceptance test.** For a curated author history, follow each narrative
claim back to its supporting papers, identify a deliberately omitted
reference and explain why it was suggested. Label uncertain interpretations
and missing coverage. A byline alone must never create a career event.
