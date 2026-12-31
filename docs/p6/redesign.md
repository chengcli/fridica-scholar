# Scholar website · Plain redesign

**Design** · [Guide](website.md) · [Roadmap](../roadmap.md)

The site becomes a plain working tool. Every page is a list or a record, as
on OpenAlex: a white page, one top bar with the search box, tables, key and
value rows, filter chips and ordinary buttons. It covers what a reader, a
curator and a manager do, where the service can do it over HTTP. Work that
needs a workstation (local PDFs, Zotero, an agent CLI, a GPU) or a shell is
shown as status with the command to run.

## What stays

- One Python process on loopback with a private launch URL. No framework and
  no build step. Tokens stay in the web process.
- The `Host`, `Origin`, body and Content-Security-Policy checks.
- The public preview at `/`, with tickets and approvals. It gets the same
  plain search page and nothing else.
- Search behaviour: hybrid by default, a labelled lexical fallback, original
  ranks, ten per page, exact stored text as excerpts.
- The review companion and its decisions. The embedded review screen is
  restyled to match.

## Roles

The page shows the areas that the web process holds a credential for.

| Role | Credential in the web process | Areas |
| --- | --- | --- |
| Reader | `SCHOLAR_LIBRARY_TOKEN` (required). A read-only agent token hides the edit controls. | Search, Works, Authors, Journals, Catalogue, Library |
| Curator | `SCHOLAR_TOKEN`, only with `--curator` | Curate |
| Manager | Either of the above | Manage |

`--profiles` keeps its meaning: a read-only progress panel. `--curator` is
new and is the only way the browser can change a shared fact. It sends
evidence, revisions and row UUIDs to the owner's browser, which the site
did not do before. The service records the actor as `curator`, as it does
for Python.

## Pages

Routes live in the hash, with the query and filters in it, so a reload or
the back button returns to the same view.

| Route | Shows | Actions |
| --- | --- | --- |
| `#/` | Search box, counts for the library, links to each area | Search |
| `#/search?q=` | Ranked works with matched text, figure and table per work. Filters: author, journal, year | Open a work, open evidence in place, page through results |
| `#/works?text=&year=&author=&collection=&tag=` | The library as a table: title, authors, year, journal, index state | Filter, page, save a DOI |
| `#/work/ID` | Record, verified authors, printed bylines, identifiers, sources, collections, tags, notes, index state, figures and tables, citations inside the library, history | Edit tags and notes, detach a source, remove or restore the entry, read a figure or table |
| `#/authors` | Verified authors with paper counts | Filter by name |
| `#/author/ID` | Identifiers, current position, career, lineage, publications by year, section states, papers | Open papers, open a related person |
| `#/journals` | Journals with paper counts | Open the works of a journal |
| `#/catalogue?by=&value=` | Verified shared records by title, DOI, ISSN or ORCID | Save a record to the library. A curator publishes or replaces a record |
| `#/library` | Processing: stage counts, coverage, batches, work list, decision history | Filter, open the review of a flagged paper |
| `#/curate` | Profile queue: sections, facts waiting, run state | Open a person, start a person |
| `#/curate/ID` | One person, in the tabs below | Decisions |
| `#/manage` | Service health, both inventories, index backlog, embedding progress, profile runs, review companion, encoder, what needs a shell | Open the profile queue |

### Curate one person

Each tab is a table. Each row carries its evidence and the revision read. A
decision asks for an evidence note. A stale revision reloads the row.

| Tab | Rows | Decisions |
| --- | --- | --- |
| Facts | Positions and identifiers with status and quotes per source | Accept, reject, accept all corroborated, add a position or identifier, acknowledge an empty section |
| Sources | Kind, address, origin, binding, state, claims | Bind with an origin, reject, mark unreachable, register a source |
| Works | Known works by state, with identifiers and open copy | Import a missing work |
| Papers | Suggested and decided authorships. Bylines of a paper with candidates | Confirm, reject, unlink, link or clear a byline position, refresh suggestions, mark a paper unobtainable |
| Lineage | Mentors, trainees, named and probable people | Accept, reject, record a mentor |
| Runs | Collection run tasks and requests | Start, advance, cancel |
| Identity | Name, aliases, ORCID, OpenAlex. Merge and undo | Edit, preview and apply a correction, remove or restore the profile |

Removing a profile cannot be undone. The page asks the curator to type the
person's name.

### Manage

Read from the service: health, counts for the personal library and the
shared workspace, the text index backlog, embedding progress, the profile
run queue and the review companion. The service has no route for accounts,
grants, workers, backups, catalogue sync or integrity reports. The page
lists these with the command from the operator guides.

## Not on the site

- Parsing, repair and upload of PDFs, Zotero sync, page reading with an
  agent CLI and `profile fetch`. They need the workstation. The site shows
  their results.
- DOI enrichment plans. They are workstation files approved by digest.
- Identity splits, discovery scans over several pages, affiliations and
  single citations. They stay in Python.
- Trajectory and evolution. A personal account cannot read them.
- Named reviewers. The service knows only `curator` and `agent`.

## Style

- System sans-serif at 14px, black on white, one blue for links, one grey
  for secondary text and rules. No serif wordmark, shadows, pills or tint.
- Borders of one pixel, corners of two. Tables with a ruled header.
- Status is a word, with one colour for attention (amber) and one for
  refusal (red).
- One column of content up to 1200px. Search and Library keep a narrow
  filter column.

## Server changes

Browser routes are added to `website.py`. Each maps to client calls that
exist today. No migration change. One server fix came out of this work:
the curator reads of evidence, lineage and the profile now see the claims
of stored pages under the restricted database role.

| Route | Client calls |
| --- | --- |
| `overview` | `me`, `inventory`, the cached library list |
| `works`, `work` | `papers`, `paper`, `bylines`, `citations`, `events`, `current_parse` |
| `work/edit`, `work/remove`, `work/detach`, `save` | `update_paper`, `remove_paper`, `detach_source`, `import_paper` |
| `authors`, `journals` | The cached library list |
| `catalogue` | `catalogue`, `catalogue_article` |
| `curate/read`, `curate/act` | A fixed table of curator reads and decisions |
| `manage` | `health`, `inventory`, `profile_queue`, companion state |

`curate/act` accepts only named actions with named fields. It never
forwards a path or a method from the browser.

## Files

| File | Holds |
| --- | --- |
| `website.html`, `website.css` | The page shell and the plain style |
| `website.js` | Reader pages and the router |
| `website_curate.js` | Curate, verified records and Manage |
| `web_pages.py` | Library lists and records, curator actions and status |
| `website.py` | Routes, checks and the `--curator` option |
