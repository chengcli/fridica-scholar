# Shared library

For independent users, follow [private library setup](p5/accounts.md).
The instructions below cover the trusted curator workspace. Never distribute
its shared credentials to personal clients.

Run one Scholar service for a trusted research team or a personal library.
A paper has one Scholar UUID even when several reference managers or Zotero
libraries contain copies. Author profiles and review history live in PostgreSQL.
Searching ADS or alphaXiv by itself never saves a result. For publication
matching, researcher timelines and upgrades, see [author discovery](discovery.md).

## Connect a workstation

For a hosted library, install [Scholar](../README.md#install) or the
[Zotero plugin](../plugins/zotero/README.md) on each computer. Leave
`SCHOLAR_DATABASE_URL` unset on clients. Database creation, migrations
and backups run on the server. Standalone ADS and alphaXiv discovery
continues to work independently of the library.

Connect to your tailnet and use the exact HTTPS URL printed by
`tailscale serve status`, without `/v1`. Replace the example below.
Supply the token for your role as `SCHOLAR_TOKEN` through a secret manager.

```sh
export SCHOLAR_URL="https://fridica-scholar.example.ts.net"
fridica-scholar health
```

The health command in this checkout calls the authenticated API and reports
`status` and `pending_jobs`. With the original 0.6.0 wheel use
`python -c 'import fridica_scholar as s; print(s.Library().health())'`.
An HTTP 401 response means the server rejected the supplied token. If a
connection fails, check the private network and URL before changing credentials.

As an alternative, open an SSH tunnel in a separate terminal and keep it
running. Replace the destination with your server's SSH address.

```sh
ssh -N -o ExitOnForwardFailure=yes -L 127.0.0.1:8710:127.0.0.1:8710 ubuntu@scholar-host
```

For this tunnel, set `SCHOLAR_URL=http://127.0.0.1:8710` on the workstation.
This is also the default when the URL is unset. In Zotero enter the same base
URL and the curator token. Zotero keeps it in memory.

Both roles can read **every record, library mapping, tag and event** on this
service. They share role identities in the audit log. Use separate databases
and services for separate trust boundaries. The curator can write all records.
An agent can only suggest a new authorship with evidence. Give agents only the
agent token, for example via `Library(token=os.environ["SCHOLAR_AGENT_TOKEN"])`.
For Fridica, install the [Scholar MCP server](agent.md) on the agent host.

Filtering by a Zotero library selects papers. Each result still includes
the keys, tags and collections from every linked library. Personal accounts use a
[separate projection](p5/catalogue.md) scoped to their library.

## Start the service

For the shared AWS deployment, follow the [Lightsail guide](lightsail.md).
For other hosts, run a dedicated PostgreSQL database owned by a non-superuser
role. On that host set `SCHOLAR_DATABASE_URL` to the PostgreSQL connection
URL, set `SCHOLAR_TOKEN` and optionally `SCHOLAR_AGENT_TOKEN`, then run
`fridica-scholar serve`. The service applies migrations on startup and listens
on loopback. Use `fridica-scholar db migrate` for a separate migration step.

Keep tokens stable across restarts. Tokens must be distinct and contain
24–512 printable ASCII characters without spaces. Omit `SCHOLAR_AGENT_TOKEN`
to disable agent access. Keep credentials, URLs containing passwords and
request bodies out of logs.

## Link and find authors

Use this example on a fresh test library. The example UUIDs make retries safe.
For real profiles, use a stable UUID of your own or a verified ORCID. A new
author without either gets a fresh identity on every creation.

Every contributor in a source byline gets a separate entry UUID. The person
UUID stays the same across papers and can carry a verified ORCID. To distinguish
namesakes, [verify the person and position](p5/identity.md#verify-a-person-and-a-position).
Confirming authorship alone leaves the source positions unassigned.

```python
from fridica_scholar import Library

db = Library()
a = db.create_author("A. Lee", id="547e0289-a2f3-480c-9f4d-20e8a159d225")
b = db.create_author("B. Wang", id="3e22c43d-16a4-44c9-a785-718c765575e9")
paper = db.import_paper({
    "title": "Example study of winds",
    "year": 2025,
    "doi": "10.1234/example-winds",
    "external": {
        "manager": "zotero", "library": "local/example", "key": "XYZ12345",
        "version": 1, "collections": ["C1"], "tags": ["review"],
    },
})

for author in (a, b):
    db.set_authorship(paper["id"], author["id"], "confirmed",
                      expected_revision=0, evidence="Checked the byline")

joint = db.papers(author_ids=[a["id"], b["id"]], match="all",
                  manager="zotero", library="local/example",
                  collection="C1", tag="review", year_from=2024)
assert [p["id"] for p in joint] == [paper["id"]]
```

With one ID, the query lists that author's publications. With several IDs,
`match="all"` finds joint publications and `match="any"` finds their union.
Only confirmed links count. Omit the library filters to include discoveries
without local copies. A collection key and an exact tag must occur on the same
copy. Year bounds are inclusive. Results sort by descending year, title and ID.
Use `limit` (default 100, maximum 500) and `offset` to page through results.

For edits, start from a fresh profile or paper. Display names can be shared.
Use `db.update_author({**a, "aliases": ["Lee, A."]})` to replace a profile.
To unlink without deleting either record, use the current revision of the link.

```python
record = db.paper(paper["id"])
link = next(link for link in record["authors"] if link["id"] == a["id"])
db.set_authorship(record["id"], a["id"], "unlinked", expected_revision=link["revision"])
print(db.events(record["id"]))
```

Revision zero means a link has never existed. A suggestion requires evidence.
To accept or decline, use the suggestion's revision and `confirmed` or
`rejected`. Unlinked and rejected links keep their revisions. This prevents a
delayed write from restoring a removed link. Repeating an identical decision
is safe. A conflicting edit returns HTTP 409. Refresh and review the record
before retrying. Author decisions are independent of mutable Zotero creator
strings. No automatic author assignment or background library upload runs.

## Automatic DOI lookup

PostgreSQL holds the accepted DOI and UUID for each paper. During a connected
[Zotero PDF scan](../plugins/zotero/README.md#how-the-plugin-matches-pdfs),
the plugin asks Scholar to resolve missing or invalid DOIs. A valid DOI in
Zotero, including an arXiv DOI, bypasses this lookup. The curator-only
`POST /v1/papers/resolve-doi` endpoint checks the saved library mapping
first. It can fill gaps in a saved citation from compatible Zotero fields.

For unresolved papers, Scholar checks that the citation includes a first
author's surname, a four-digit year and a title of at least three words
and 15 letters or digits. It skips corrections and supplements. For eligible
citations, the **Scholar server** automatically runs an agent CLI with a
research sub-agent that uses live web search. This happens before you
choose which PDFs to export. The agent is Codex by default, or Claude Code
when the service runs with `SCHOLAR_DOI_PROVIDER=claude`. It receives only
the title, first author's surname, year, journal and optional arXiv ID. PDFs, library and item keys,
tags, notes and Scholar tokens stay out of the query.

Scholar independently verifies each proposal. For a journal or proceedings
article, the proposed DOI must be the only distinct match among the first
five Crossref results for the full normalized title, first author's
surname and year. For an arXiv DOI, DataCite must confirm that exact DOI
and the same title, surname and year. The preview leaves PostgreSQL and
Zotero unchanged. **Sync and export checked PDFs** saves the DOI for each
checked match through the normal paper import. A later sync without a DOI
preserves it.

For web research, install `python3` and Codex CLI 0.180.0 on the POSIX
server and put both on the Scholar service's `PATH`. Authenticate Codex
as the service account. Check `codex --version` and `codex login status`
with the same `HOME` or `CODEX_HOME` used by Scholar. The server runs
one isolated, read-only Codex session at a time with a 120-second timeout.

To use Claude instead, install Claude Code 2.1 or later for the service
account, sign in with `claude` using the same `HOME` or `CLAUDE_CONFIG_DIR`
as Scholar, and set `SCHOLAR_DOI_PROVIDER=claude` in the service's
environment. This setting belongs to the server. The `--provider` option
of `fridica-scholar import` and `review` chooses the PDF parser on your
computer and does not affect DOI lookup. The Claude session can only search
the web and start one specialist that can only search the web. It runs
Opus 5.6 at medium effort unless `SCHOLAR_CLAUDE_MODEL` or
`SCHOLAR_CLAUDE_EFFORT` says otherwise.

With either agent, Scholar reads what happened from the CLI's own event
log and discards the proposal unless exactly one specialist finished and
no other tool ran. If the lookup is busy, unavailable or inconclusive,
Zotero skips that paper. Saved DOI lookups and ordinary metadata sync work
without an agent.

## Metadata and sync

- Import a title plus a DOI, arXiv ID, ADS bibcode, OpenAlex work ID or external mapping. Scholar
  normalizes identifiers and retains preprint revisions. A matching identifier
  or exact manager, library and item key reuses the UUID. Conflicting known
  identifiers fail atomically. Similar titles or author names never cause a merge.
- The first matching library copy supplies corrections, including for a record
  first saved from discovery. A new publication DOI supersedes preprint
  metadata. Later secondary copies can fill missing fields. A preprint alone
  cannot take ownership of a published paper.
- Re-sync selected Zotero items to refresh metadata and membership. A lower
  version is rejected. At equal version a changed item needs a later UTC
  `modified_at` in `YYYY-MM-DD HH:MM:SS` format. If only collections or tags
  changed with the same timestamp, a 409 carries `membership_revision`.
  After confirmation, send that value as `external.expected_revision`.
  A further concurrent edit invalidates the confirmation. Deleting a Zotero
  item does not remove the Scholar record or its last synced mapping.
- The built-in worker indexes title, journal and identifiers in PostgreSQL.
  A `text` query can lag an import. Check `db.health()["pending_jobs"]` or run
  `fridica-scholar db index` to process pending work with the server stopped.
  Other filters are available immediately after commit.

## API reference

Send JSON under `/v1` with `Authorization: Bearer <token>`. Successful calls
return JSON and HTTP 200. Request bodies are limited to 1 MiB. The Python
client raises `LibraryError` with `status` and optional `membership_revision`.
Expect 401 for authentication, 403 for role restrictions, 404 for missing
records, 409 for conflicts and 400 or 422 for invalid inputs.

| Endpoint | Python method | Purpose |
| --- | --- | --- |
| GET /health | health() | Database readiness and index backlog |
| GET /inventory | inventory() | [Count distinct papers, metadata coverage, profiles, confirmed works and citation edges](p5/README.md#check-library-coverage) |
| GET /authors/{id}/evolution | evolution(author_id, …) | [Read confirmed works, topic sources and one hop of saved citations](p6/README.md#try-the-local-view) |
| GET /authors | authors() | List profiles with aliases, ORCID and revision |
| POST /authors | create_author(name, id=…, orcid=…, openalex_id=…, aliases=…) | Create or retry a profile |
| PUT /authors/{id} | update_author(profile) | Replace profile fields with expected_revision |
| GET /authors/{id}/identity | author_identity(id) | Resolve a retired profile to its current UUID (curator only) |
| POST /identity-corrections/preview | preview_correction(request) | [Inspect a merge, split or undo](p5/corrections.md) without changing any records (curator only) |
| POST /identity-corrections | apply_correction(preview, evidence=…) | Commit a reviewed correction (curator only) |
| GET /identity-corrections/{id} | correction(id) | Read both snapshots, the decision and any reversal (curator only) |
| POST /papers | import_paper(record) | Save selected metadata or sync a copy |
| POST /papers/resolve-doi | HTTP only | Preview a missing DOI for a reference manager item as a curator |
| GET /papers/{id} | paper(id) | Load all link states, copies and versions |
| GET /papers/{id}/bylines | bylines(id) | Read ordered entries from every source, their UUIDs, revisions and verified person links |
| GET /bylines/{id}/candidates | byline_candidates(entry_id) | [Compare saved profiles](p5/identity.md#compare-candidates-for-one-entry) for one active entry without changing decisions |
| PUT /bylines/{id} | link_byline(id, author_id, expected_revision=…, evidence=…) | Assign a confirmed person to one entry or pass None to clear it (curator only) |
| POST /papers/query | papers(**filters) | Query confirmed authors and metadata |
| PUT /papers/{paper}/authors/{author} | set_authorship(paper, author, status, expected_revision=…, evidence=…) | Review or suggest a link |
| GET /events/{id} | events(id) | Read paper or profile history |
| GET /papers/{id}/citations | citations(id) | Read incoming and outgoing citations |
| POST /papers/{id}/citations | add_citation(citing, cited, evidence=…) | Store a directed citation |
| GET /authors/{id}/affiliations | affiliations(id) | Read a researcher's affiliations |
| POST /authors/{id}/affiliations | add_affiliation(id, institution, start_year=…, evidence=…) | Record an institution and optional ROR, department, research_group and end_year |
| GET /authors/{id}/profile | profile(id) | [Read identifiers, the dated career, printed institutions and publication counts](p7/README.md#what-works-today) |
| POST /authors/{id}/positions | add_position(id, institution, kind, evidence=…) | Record an accepted position with optional ROR, title, dates and current_as_of (curator only) |
| PUT /positions/{id} | decide_position(id, status, expected_revision=…, evidence=…) | Accept or reject a position at the reviewed revision (curator only) |
| POST /authors/{id}/identifiers | add_identifier(id, scheme, value, evidence=…) | Attach a Wikidata, ISNI or other verified identifier to one person (curator only) |
| PUT /identifiers/{scheme}/{value} | decide_identifier(scheme, value, status, expected_revision=…, evidence=…) | Accept or reject an identifier at the reviewed revision (curator only) |
| POST /authors/{id}/profile-runs | start_profile_run(id, sources=…, requests=…) | [Save a plan to collect registry records](p7/README.md#collect-from-registries) without contacting a provider (curator only) |
| GET /profile-runs/{id} | profile_run(run_id) | Read a run's state, tasks and request count (curator only) |
| POST /profile-runs/{id} | advance_profile_run(run_id, step), cancel_profile_run(run_id) | Run one task, or stop and keep what was collected (curator only) |
| GET /profile-runs | profile_queue() | List profiles in progress with their sections and waiting facts (curator only) |
| GET /authors/{id}/profile-evidence | profile_evidence(id) | Read sources, quotes and the facts they support or contradict (curator only) |
| POST /authors/{id}/profile-facts | accept_profile_facts(id, positions=…, identifiers=…, evidence=…) | Accept corroborated facts in one decision (curator only) |
| PUT /authors/{id}/profile-sections/{section} | acknowledge_section(id, section, evidence=…) | Record that nothing more was found for a part of the profile (curator only) |
| GET /authors/{id}/profile-sources | profile_sources(id) | [List a person's pages and documents](p7/README.md#read-pages-and-documents) with their binding and state, without text (curator or agent token) |
| POST /authors/{id}/profile-sources | add_profile_source(id, kind, locator) | Register a page, CV, thesis record, genealogy page, LinkedIn or Google Scholar address. It supports nothing until a text is bound (curator or agent token) |
| POST /profile-sources/{id}/snapshots | submit_profile_snapshot(source_id, text=…, claims=…, method=…, extractor=…) | Submit one text with proposed claims. Claims without a printed quote are discarded (curator or agent token) |
| GET /authors/{id}/known-works | known_works(id) | [List the works bound sources name](p7/README.md#list-works-and-build-the-corpus) with their state in the library (curator or agent token) |
| POST /authors/{id}/known-works/{work}/import | import_known_work(id, work_id) | Find or create the paper of a listed work and suggest the authorship (curator only) |
| PUT /authors/{id}/corpus-gaps/{paper} | mark_unobtainable(id, paper_id, evidence=…, unobtainable=True) | Record that no text of a confirmed paper can be obtained (curator only) |
| GET /authors/{id}/lineage | lineage(id, depth=…) | [Read mentors, trainees and academic siblings](p7/README.md#record-and-read-the-lineage) with the standing of each link (curator or agent token) |
| POST /authors/{id}/mentors | add_mentorship(mentee_id, mentor_id, kind, evidence=…) | Record with evidence who mentored a person (curator only) |
| PUT /authors/{id}/profile-removal | remove_profile(id, evidence=…), restore_profile(id, evidence=…) | [Delete what was collected about a person](p7/README.md#use-the-profile-in-other-clients-and-remove-it) and refuse to collect again, or lift that marker (curator only) |
| PUT /mentorships/{id} | decide_mentorship(id, status, expected_revision=…, evidence=…) | Accept or reject a mentorship at the reviewed revision (curator only) |
| PUT /profile-sources/{id} | decide_profile_source(source_id, decision, expected_revision=…, evidence=…, origin=…) | Bind a source to its person, reject it or mark it unreachable (curator only) |

In a profile update, omitted ORCID and OpenAlex fields keep their values.
An explicit JSON `null` clears an identifier unless this conflicts with a
linked entry. The Python client expects the complete fetched profile.
Use the paper UUID to inspect `byline.changed` decisions in its events.

Citations and affiliations require evidence. Repeating identical facts is
safe. A different fact for the same citation pair or author, institution and
start year is a conflict. Institutions without a ROR ID match by exact name.
The library's citation methods read saved relationships. The top-level
`fridica_scholar.citations` function still queries ADS.

## Backup and restore

Run the repository's helper with compatible PostgreSQL client tools. It uses
libpq environment variables such as `PGHOST`, `PGPORT`, `PGUSER` and a password
file. Check that these settings point to the intended PostgreSQL host. It
does not read `SCHOLAR_DATABASE_URL`.

```sh
PGDATABASE=scholar python3 scripts/backup.py backup scholar.dump
PGDATABASE=scholar_restore python3 scripts/backup.py restore scholar.dump
```

Keep the archive private. It contains the entire dedicated database. Backup
refuses to replace existing files. Restore only trusted archives. Restore needs
`CREATEDB` and creates a fresh database. It refuses existing database names.
The restoring role owns the restored objects. Reapply any grants separately.
A failed restore leaves its new database for inspection. For schemas
0005 and later, [compare the restored records](p5/integrity.md) with a
baseline recorded before backup. Repeat the comparison after `db migrate`.
Point a separate Scholar process at the restored database, then check a known
paper UUID, authorship history and joint search before switching clients.

## Integration tests

Use a disposable PostgreSQL server and an owned test database. Its role needs
`CREATEDB`. Set `PGHOST` (IPv4), `PGPORT`, `PGUSER`, `PGPASSWORD`, `PGDATABASE`
and the matching `DATABASE_URL`. Install the freshly built wheel with the
`agent` extra and Node 22+ before running the Python and plugin checks.

```sh
export SCHOLAR_TEST_DATABASE_URL="$DATABASE_URL"
cargo build --locked --bin fridica-scholar
cargo test --locked --lib --test knowledge --test relations --test discovery --test trajectory --test evolution --test corrections --test integrity --test profile -- --ignored
python3 scripts/test_backup.py
python -m unittest discover -s tests -p test_service.py -v
python -m unittest discover -s tests -p test_agent_service.py -v
node --test plugins/zotero/tests/*.test.js
python3 plugins/zotero/build.py
```

SQLx creates separate databases for the Rust tests. The Python service and
backup tests create and remove temporary databases through the PostgreSQL
client tools. The service tests exercise the real HTTP server and plugin
helpers with simulated Zotero items.
