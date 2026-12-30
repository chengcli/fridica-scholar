# Fridica Scholar for Zotero

Connect a personal or group Zotero library to your private Scholar library.
A trusted team can also use the plugin to maintain author identities. The
plugin targets Zotero Desktop 8–10. It reads your selection and can select
items in Zotero. After Scholar confirms indexing, the plugin adds the
`Indexed` tag to the parent paper. Creators, collections, existing tags
and original attachments stay intact.

## Install and connect

1. Obtain the [shared service URL](../../docs/library.md#connect-a-workstation)
   and your personal Scholar token. Trusted team curators use their curator
   token. Connect to the private network or open the SSH tunnel.
   PostgreSQL runs on the server.
2. Download the XPI from [GitHub releases](https://github.com/chengcli/fridica-scholar/releases)
   or build it from the repository root with `python3 plugins/zotero/build.py`.
3. In Zotero, open **Tools → Plugins**. In the gear menu, choose **Install Plugin
   From File…** and select `fridica-scholar-zotero.xpi`.
4. Open **Tools → Scholar authors…**. Enter the private HTTPS base URL
   without `/v1` (or the loopback URL for an SSH tunnel), paste your token
   and choose **Connect**. Connecting checks the service and reads the author list.
   Syncing items requires a separate action.

The default URL is `http://127.0.0.1:8710`. Use HTTPS for a remote service.
The plugin rejects redirects, omits cookies and keeps the token in memory until
you disconnect, disable the plugin or quit Zotero. Closing the panel preserves
the connection. Choose **Disconnect** before changing the server.

Zotero requires an update URL. Its plugin manager checks the repository's
[update manifest](updates.json) on the main branch via raw.githubusercontent.com.
The initial manifest advertises no upgrades. The Scholar token is only used
for Scholar API calls. Updates can be installed manually from a newer XPI.

## Use a private Scholar library

The **Private library** label confirms that the service recognized your
personal account. Select items and choose **Sync selection** to save metadata.
Saving the same DOI through another reference manager keeps one entry in
your library and retains each manager's own keys, tags and collections.
You can [browse papers](#browse-joint-publications) by verified authors in
your library. Click **Refresh authors** after saving new articles. Author
editing, discovery and trajectory controls are available to trusted teams.
A delegated read-only account can browse and select papers.

For PDF export, the plugin checks whether your library can already search
each saved article. A catalogue index for the same DOI and embedding profile
can come from another user's library or reference manager. Users who save
the same edition can read the parsed article and all rendered pages, including
markings visible on the page. The original PDF, Zotero tags, notes and
source keys stay private. When the server confirms a matching index, the plugin
rechecks the local file and Zotero item, adds **Indexed** where editable,
and skips the PDF copy. A completely reused selection needs no companion
run. If a Zotero group is shared, its members can see tags you add there.
The tag alone never grants access to an article in Scholar.

## Link authors to papers

1. Select one or more regular items in a single Zotero library. Right-click and
   choose **Link to Scholar author…**. Attachments, notes and trashed items are
   excluded.
2. Review the titles and choose **Sync selection**. The list now shows each
   Scholar paper once, with its confirmed authors. Sync again after changing
   Zotero metadata or to refresh the current links.
3. Search by name, alias, ORCID, OpenAlex ID or Scholar ID. Check one or more
   people. Hover over a name to see the full person UUID and any ORCID or
   OpenAlex ID. Check these again in the confirmation dialog when two people
   share a name. Checked authors stay visible when you search for another name.
   **Create author…** adds and checks a new identity. To change a profile,
   check only that person and choose **Edit checked author…**. Enter aliases
   one per line. **Refresh authors** reloads profiles and discards unsaved edits.
4. Choose **Link** or **Unlink** and confirm. This changes every checked identity
   on every synced paper. **Clear** resets the checked authors and search text.

Linking confirms authorship of a paper. Scholar also keeps a separate UUID
for each contributor in the original byline. Use the
[Python review workflow](../../docs/p5/identity.md) to identify a specific
position, for example when two authors on one paper share a name.

Links and profiles use revisions to catch conflicting edits. If a batch stops,
earlier changes can remain saved. Re-sync the selection or refresh authors and
review the latest state before trying again.

## Export selected PDFs

1. Select regular parent items in one library and open **Tools → Scholar
   authors…**. Connect to the Scholar server you will use for import.
2. Choose **Export selected PDFs…**. This starts [automatic DOI lookup](#how-the-plugin-matches-pdfs)
   for papers missing a valid DOI. Review the preselected match for each
   paper and uncheck any paper you want to leave out. The list shows the
   filename, attachment key, physical PDF page and reason for each match.
3. Choose **Sync and export checked PDFs** and confirm. The plugin sends
   [metadata](#metadata-sent-to-scholar) once per parent with a checked PDF.
   You can skip **Sync selection**. The plugin checks that Scholar returned
   a paper UUID with the expected DOI, library and Zotero item key for each
   parent. After all parents sync, a private account checks index availability.
   For each remaining PDF, including those waiting on work already in progress,
   the plugin creates
   a private `fridica-scholar-jobs/scholar-<uuid>` folder inside your Zotero
   profile. It saves the selected pages as `input.pdf` and records the
   canonical DOI, Scholar `paper_id`, Zotero identifiers and attachment
   versions in `source.json`.
   The panel shows each job path.
4. Keep Zotero open and enable its local API for account and group libraries.
   Follow [companion setup](../../docs/p4/README.md#parse-and-upload).
   Set `SCHOLAR_URL` and put the same personal token in `SCHOLAR_LIBRARY_TOKEN`
   in the terminal. The companion checks again before parsing and can wait
   for another authorized companion's work. Trusted teams leave
   `SCHOLAR_LIBRARY_TOKEN` unset and use a separate **content curator**
   token in `SCHOLAR_CONTENT_TOKEN`. Check that an [embedding worker](../../docs/p4/README.md#embed-every-page-locally)
   is available or run one after upload.
5. With one pending job, run the command below only if the Codex provider
   may receive the article and Scholar may store the parse and page images.
   If more than one job is pending, supply a quoted job path after `import`
   or [use the batch path](#batch-export-a-collection).

```sh
fridica-scholar import --allow-provider
```

If a sync fails or you decline a conflict prompt, the plugin creates no jobs
for that batch. Earlier metadata updates may already be saved. Resolve the
issue, review the checked PDFs and retry.

While disconnected, **Export local copies only** saves the DOI locally
without sending metadata or recording a Scholar `paper_id`. Before importing those
jobs, connect and use **Sync selection** on the parent papers.

The plugin checks for completion every five seconds and on restart. Once
the database confirms a complete embedding, the plugin checks the attachment,
PDF and saved DOI before adding **Indexed** to the editable parent. Older
jobs without a saved DOI still use the attachment and PDF checks. Existing
tags are preserved. Sync the selection again to update tag filters in
Scholar. If the DOI or attachment changes, export a fresh copy.

The companion waits up to 15 minutes after upload. If the worker is still
busy, run `fridica-scholar import` again to reuse the validated parse.
After indexing, the companion removes the verified parse, page images and
exported `input.pdf` copy. Your original Zotero attachment is unchanged.
The binding and indexing receipt stay in the private job folder. Keep that
folder until Zotero adds **Indexed**. If the parser flags a page, check the
[review list](../../docs/p4/README.md#review-partial-parses).

### How the plugin matches PDFs

An explicit DOI in Zotero's **DOI** field lets the plugin check PDFs
directly, even when disconnected. An arXiv DOI such as
`10.48550/arXiv.2501.12345` counts. A bare arXiv ID such as `2501.12345`
can help identify a paper but does not qualify by itself.

If the DOI is missing or invalid, a connected selection or collection scan
automatically asks Scholar for a DOI **before you review the list**. Scholar
checks PostgreSQL first. If no DOI is saved, the server can send a
[limited citation](#metadata-sent-to-scholar) to a research sub-agent for
live web search. The server uses Codex unless it is set up to use Claude. Scholar independently checks the proposed DOI against
Crossref for published articles or DataCite for arXiv papers. See the
[server requirements and verification rules](../../docs/library.md#automatic-doi-lookup).

The list shows each suggested DOI and its source. The preview is read-only.
Confirm **Sync and export checked PDFs** to save checked matches in Scholar.
Zotero's DOI field stays unchanged. Private libraries distinguish a preprint
DOI from a journal DOI. In trusted team mode, if Scholar already has a journal
DOI for the same arXiv paper, the export uses that DOI and keeps the paper's UUID.
Ambiguous, conflicting or unavailable results are skipped. You can still
use **Sync selection** for metadata-only papers.

The plugin uses Zotero's local PDF worker to check the opening page for a
matching DOI, arXiv ID or distinctive full title. It searches the remaining
pages for the paper and neighboring article headers, even when the first
page matches. The preview counts physical PDF pages, including blank covers.
PDFs over the companion's 1,000-page limit go to review.

On a later page, the full title must appear near the top with evidence
of an article opening, such as an abstract. A matching identifier with
the complete title on its own line also qualifies. A DOI alone in a
reference list cannot identify a paper. Conflicting identifiers disqualify
that page. Identifiers from neighboring articles stay separate.

The plugin ignores case, punctuation and line wrapping in titles. It skips linked files,
missing files and notices such as supplementary material. It never requests
a download. An attachment's name alone cannot establish a match.

Some journal pages print the DOI below the abstract. A standalone footer
DOI can qualify when the full title also appears on a line near the top
and the page contains no reference section. Conflicting IDs still veto it.

Scholar leaves publisher covers out of the exported PDF. For a collection,
it uses the next distinct article opening or the length of a simple printed
page range such as `1633–1656` to locate the end. It skips a copy if the
boundaries are unclear or contradictory. If no other copy qualifies, check
**PDF scan warnings** in `review.html`, correct the pages in Zotero or
attach a single-paper PDF, then scan again.

For example, **Only pages 3–5 of 6** exports three pages. The parser numbers
them 1–3. The original stays in Zotero. The local job's `source.json`
records the inclusive physical range and checksums in `pdf_range`. Scholar
uses the exported PDF's SHA-256 for parsing, upload and indexing. The worker
can preserve document metadata such as bookmarks from the collection.

For length checks, one page more or less is accepted without a warning.
A shortfall of two or more pages produces a warning. The plugin rejects
likely incomplete copies missing at least three pages and at least half
the expected length. The companion repeats that check for managed account
and group imports. The parser must account for every exported page.

The first eligible match wins. Remaining local PDFs count toward an
attachment warning. If no PDF matches, the
paper appears in the skipped list and no job or metadata sync is created
for it. Scanned pages, damaged text and unusual title layouts may need
manual review. Check the source paper and add a searchable copy or correct
the metadata before retrying. The matching step runs locally before export.

The preview saves warnings in private `pdf-scan-*.json` files in the jobs
folder, including warnings for skipped and already indexed papers. These
hold the item title, library and key, warning types and applicable counts.
Run `fridica-scholar review` to see them in `review.html` even when nothing
was exported. A clean rescan clears the corresponding warnings.
Unavailable PDFs and inconclusive lookups can leave earlier warnings in place.

## Batch export a collection

1. Click **Astrophysics** in Zotero's left sidebar, open **Tools → Scholar
   authors…** and connect to Scholar. No row selection is needed.
2. Choose **Batch export “Astrophysics”…**. The plugin scans the papers
   directly in that collection, including rows outside the current search.
   [DOI lookup](#how-the-plugin-matches-pdfs) runs during the scan, including
   for **Indexed** papers. Private libraries preselect every match so the
   server can check access regardless of a local tag. In trusted team mode,
   **Indexed** papers start unchecked. You can check one to process it again.
3. Review the matches and skipped papers, then confirm **Sync and export
   checked PDFs**. Copy the **Batch path** if there are any jobs left.
   A multi-paper export from a
   row selection also produces a batch path.
4. With the [companion configured](../../docs/p4/README.md#parse-and-upload),
   paste the path between the quotes below. The dry run checks the exported
   files locally. It needs no token and makes no requests.

```sh
BATCH='/path/to/fridica-scholar-jobs/batch-<uuid>.json'
fridica-scholar import --batch "$BATCH" --dry-run
```

If the configured Codex provider may receive **all** checked PDFs and the
Scholar server may store their contents, run the following command.

```sh
fridica-scholar import --batch "$BATCH" --allow-provider
```

To use Claude Code instead, add `--provider claude` after checking that
[Anthropic may receive the PDFs](../../docs/p4/README.md#choose-the-provider).

Keep Zotero and the private connection open. The companion uses four local
parser threads by default. Each handles one approved PDF at a time,
including [recovery and an independent audit](../../docs/p4/README.md#how-the-parser-handles-difficult-pages).
A shorter paper can finish before an earlier one, and the final
report follows the original selection order. The GPU worker can embed
uploaded papers while parsing continues. Up to two uploads can await
confirmation at once. Each exported copy stays on disk until Scholar
confirms its embedding.

The panel shows progress as it checks papers, syncs metadata and exports
PDFs. The **Latest batch** bar counts indexing receipts and refreshes every
five seconds. You can close the panel and reopen it to see the current count.
It measures completed papers, so it can stay still while a long paper parses.

For a live view of parsing, upload and indexing, open
[`progress.html`](../../docs/p4/progress.md) beside the batch file. The
companion creates it automatically and prints a separate link for this
batch. It refreshes every five seconds while active. A paper can have
unknown or inferred attributes and still pass the integrity audit.

The final JSON reports each job in batch order and includes totals. A failed
paper leaves the others free to continue and sets a nonzero exit code. Repeat
the same command to skip completed jobs and reuse valid parses. A pending
job has already uploaded and may still be waiting for the worker. Keep the
batch file and job folders together.

For partial parses, open `review.html` beside the batch file. This private
list combines unresolved papers across batches in the same Zotero profile.
Open **Human review** for questions that remain after automated recovery
and audit. Run `fridica-scholar review --serve` and open the printed
`review-actions.html` file to inspect a highlighted region and save a
decision or note. See [automatic recovery and review](../../docs/p4/README.md#review-partial-parses)
to enable provider-backed retries.
Run `fridica-scholar review` to rebuild it offline.

## Discover and review publications

Check exactly one author. The research controls appear below the author list.
Verify the selected profile's name and identifiers before reviewing matches.

- **Review suggestions** shows pending matches, including local matches from
  synced bylines and agent suggestions. Each paper shows its source, evidence
  and score when available. Scores rank suggestions and do not establish
  authorship. Use **Select in Zotero** to inspect a mapped paper locally.
- **Scan Scholar** looks for additional matches within the shared service.
  It does not contact an external provider.
- **Search OpenAlex…** asks before each lookup. With your confirmation, the
  server can send an OpenAlex author ID, ORCID or DOIs of confirmed papers
  to OpenAlex, use API quota and save results in Scholar. The server needs
  `SCHOLAR_OPENALEX_API_KEY`. The plugin requests up to 50 works. Check the
  returned ID against the researcher's publications. Use **Edit checked
  author…** to save a verified ID, such as `A123456789`, on the profile.
- Choose **Confirm** or **Reject** on a paper and check the confirmation
  prompt. A decision applies to this author and paper only. If another
  curator has changed the link, reopen **Review suggestions** before deciding.
  Matches marked **Outside this library** remain in Scholar. Approving a
  suggestion never creates or modifies Zotero items.

## Explore a trajectory

**Trajectory** displays the selected person's confirmed publications across
libraries, including records without a Zotero copy. Dated works appear in
order, followed by undated works. First appearances of topics refer only to
the dated papers in this timeline. Expand **Collaborators and joint papers**
to inspect the confirmed papers behind each count. Documented affiliations
show their evidence separately from institutions reported on individual
papers. A reported institution alone does not establish employment or tenure.

## Read a profile

**Profile** displays the selected person's
[research profile](../../docs/p7/README.md): the current position, when
each part was last checked, identifiers, the dated career, mentors,
students and publication counts. Each fact names how far it got.
**Accepted** was decided by a curator. **Sources agree, awaiting
review** and **One source** were not. Institutions printed on papers are
listed apart and are not employment. The view only reads. Decide facts
with the [Python client](../../docs/p7/README.md#what-works-today). A
removed profile shows only that it was removed.

## Browse joint publications

Choose **All checked (AND)** for joint publications or **Any checked (OR)** for
a union. With no authors checked, **Browse** searches all papers matching the
other filters. Only confirmed links count. Year bounds are inclusive. Collection
membership and the exact tag must apply to the same Zotero copy.

Results use the last synced metadata. Click a local paper to select its matching
Zotero items, or select all local matches on the current page. Clear collection
and tag filters and check **Include papers outside this library** to include
other Scholar records. Those results and mapped items that are unavailable
locally appear separately. They are read-only and never imported automatically.

## Metadata sent to Scholar

For a missing or invalid DOI, the plugin sends Scholar the title, year,
journal, first author, available arXiv ID, manager, library, parent key and
version. The preview excludes tags, collections, notes, attachments and
other authors. Only the title, first author's surname, year, journal and
optional arXiv ID go to Codex, or to Claude if the server is set up for it,
for web research. Scholar checks the public
citation with Crossref or the proposed arXiv DOI with DataCite. No Scholar
tokens, Zotero keys or PDFs accompany those external requests.

Both **Sync selection** and **Sync and export checked PDFs** send the same
fields. Each request includes a title, available year, journal, DOI and explicitly
labelled arXiv or bibcode values in Extra. For an arXiv DOI the plugin
sends the stable DOI and keeps the revision in the arXiv ID. A confirmed
PDF export includes any DOI found during the scan. Sync also sends author
names, the item's key, version, UTC modification timestamp, collection
keys and tag names. In personal mode, the plugin also sends ISSNs extracted
from the ISSN field as unverified journal claims. The index check sends
the manager, Zotero library, parent and attachment keys, attachment
version, saved entry UUID and DOI. This check omits file paths, file hashes
and PDF bytes.
The plugin omits files, abstracts, notes, other creator roles, internal
creator IDs and the rest of Extra.

Library identifiers are `users/<account ID>` and `groups/<group ID>`. A personal
library without a Zotero account uses `local/<local user key>`. Linking an account
later changes the library identifier. Re-sync selected records after the change.
An unsynced Zotero edit can retain its previous version. Scholar checks the
UTC timestamp for changes at that version. A collection move can leave both
values unchanged. When only collections or tags differ, the plugin asks
before replacing Scholar's saved membership for that item. Other conflicts
may require completing Zotero sync first.

## Verification

From the repository root, run the mock-based Node tests and build the XPI.

```sh
node --test plugins/zotero/tests/*.test.js
python3 plugins/zotero/build.py
```

For a desktop smoke test, use a disposable profile and a test Scholar database.
Connect with a personal token and save two articles, one with an authorized
index and one awaiting processing. Expect one local job, one **Indexed**
tag and no author editing controls. Check that a different private account
cannot see those private entries.

For the trusted team workflow, disconnect and use a test curator token.
Sync two papers with one shared tag, link both authors to the first paper and
one author to the second. AND should find one paper and OR should find two.
Check that the tag and year filters narrow the result, the selection opens in
Zotero, unlinking updates the next search and native collection membership
stays unchanged. Disable the plugin and verify that both menu commands disappear.

For a batch check, add two new papers with matching stored PDFs and a third
with a mismatched PDF to a collection. Attach a second copy of the first
paper and a wrong PDF to the second paper. Connect and open the collection
batch. Expect two preselected matches and one skipped paper. Cancel once, then choose
**Sync and export checked PDFs** and confirm. Verify that both parent papers
are in Scholar and the third is absent. Check that each copy matches the
chosen file, the `paper_id` in both `source.json` and the batch manifest
matches Scholar, and the binding contains no path or token.
Check that export requires no folder selection. Import a test bundle and
verify the tags remain unchanged before the worker starts. After it finishes,
verify **Indexed** is the only new tag, the original PDF is intact and the
exported copy and bundle have been removed.

The plugin uses Zotero's [bootstrap and localization
APIs](https://www.zotero.org/support/dev/zotero_7_for_developers) and
[Zotero 8 menu API](https://www.zotero.org/support/dev/zotero_8_for_developers).
