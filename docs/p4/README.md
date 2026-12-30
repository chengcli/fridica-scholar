# P4 · Search whole articles by meaning

This opt-in pilot is available from this checkout. A reference manager
supplies a PDF, a parser produces a versioned article, and a separate
local worker builds the index. You can replace the encoder without parsing
again or retrieving the original PDF. Existing metadata clients keep working.

New embeddings require a DOI on the Scholar paper. A published DOI or
an explicit arXiv DOI such as `10.48550/arXiv.2501.12345` qualifies.
A bare arXiv ID does not qualify. During connected Zotero scans,
Scholar checks PostgreSQL for missing DOIs before automatically sending
eligible citations to a [server-side Codex lookup](../library.md#automatic-doi-lookup).
Crossref or DataCite must verify the result. This preview runs before PDF
selection and sends no PDF content. Confirming the export saves the DOI
in Scholar and leaves the Zotero DOI field unchanged.

Independent parsing, uploads and lexical search still work without a DOI.
Adding the DOI to an existing record makes its current parse eligible on
the next worker poll. Previously committed embeddings are preserved.

```mermaid
flowchart LR
    Z["Zotero export or another manager"] --> E["Local identity and PDF checks"]
    E --> L["Extract and retry unresolved blocks"]
    L --> U["Assess uncertain figures and equations"]
    U --> P["Independent integrity audit"]
    P --> B["Validated article and page PNGs"]
    B --> A["Private Scholar API"]
    A <--> D[("PostgreSQL with pgvector")]
    W["Local indexing worker"] <-->|"Leases, articles, vectors"| A
    Q["Local query encoder and optional reranker"] <-->|"Query, candidates, evidence"| A
```

## Parse and upload

Use a virtual environment. From this checkout install the PDF tools and
check the hand-authored [reference bundle](example/out/document.json)
without invoking a model or server.

```sh
python -m pip install '.[pdf]'
fridica-scholar validate docs/p4/example --pdf docs/p4/example/input.pdf
```

Follow [server setup](storage.md) once. In the [Zotero plugin](../../plugins/zotero/README.md#export-selected-pdfs),
connect to the same Scholar server and open **Export selected PDFs…**.
Review the matching PDF page and selected range, then use **Sync and export checked PDFs**.
For papers inside larger PDFs the plugin exports only the identified pages.
The parser, page images and embeddings count from page 1 of that excerpt.
The local `source.json` records the original physical page range and
checksums under `pdf_range`. The server receives the excerpt's SHA-256 and
the portable Zotero binding. Update the plugin and companion together for
these jobs.
The plugin syncs the parent metadata before creating the local job.
Keep Zotero open with
the local API enabled for personal accounts and groups. Set `SCHOLAR_URL`
to the private endpoint and `SCHOLAR_CONTENT_TOKEN` to the library's
**content curator** token. Arrange for a worker to process the upload.

Review the [extraction boundary](contract.md#try-the-extraction-instructions).
Codex CLI chooses available tools, including OCR when installed, following
[these instructions](../../python/fridica_scholar/p4/parse-pdf.md).
**Codex's configured provider may receive article content.** Scholar stores
page images that can reproduce the paper. Only proceed for material approved
for this provider and destination. For local-only parsing supply another
producer's compatible bundle.

### Choose the provider

Codex is the default. Scholar requests Astra 6.3 (`gpt-6.3-astra`) with
medium reasoning effort for each PDF extraction, recovery, assessment and
audit pass. The Codex account needs access to this model. This setting
does not change the separate server-side DOI lookup.
To parse with [Claude Code](https://code.claude.com/docs/en/headless)
instead, install its CLI, sign in once by running `claude`, and add
`--provider claude` to `parse`, `repair`, `import` or `review --serve`.
Set `SCHOLAR_PDF_PROVIDER=claude` to select it for every command in a
shell. The flag takes precedence over the variable.

```sh
fridica-scholar import --batch "$BATCH" --allow-provider --provider claude
```

`--allow-provider` always applies to the selected provider. **With Claude,
Anthropic receives the article content** through the account signed in to
the CLI. Obtain permission for that provider before switching. Every pass
counts against the account's usage. Claude runs Opus 5.6
(`claude-opus-5-6`) at medium effort by default, whatever the account's
interactive settings. Set `SCHOLAR_CLAUDE_MODEL` to another model name or
alias, or `SCHOLAR_CLAUDE_EFFORT` to `low`, `high`, `xhigh` or `max`.

Both providers get the same instructions, schemas, validation and
independent audit. A rerun skips indexed jobs and reuses saved parses, so
only PDFs without a parse go to the newly selected provider.

When the provider refuses work for a reason no paper can change, such as an
exhausted usage limit or a lost sign-in, the import stops and prints the
provider's own message. Papers already with the agent may still finish.
The rest are reported as skipped with the reason `provider_unavailable`,
the result carries the message under `stopped`, and the command exits with
status 1. The import also stops when the provider gives up on eight papers
in a row. Run the same batch again to continue: it parses only the papers
that were left out.

Each Claude call runs `claude --print` in restricted safe mode with no
saved session, user settings, memory, plugins, MCP servers, subagents or
web tools. Shell commands run in Claude Code's sandbox. Writes stay in the
job directory, network requests are denied and the call fails if the
sandbox cannot start. Linux needs `bubblewrap` and `socat` for it. Scholar
forwards only `HOME`, `PATH`, `USER`, `LOGNAME` and `CLAUDE_CONFIG_DIR`.
An `ANTHROPIC_API_KEY` in your shell never reaches the CLI or its tools,
so sign-in comes from the CLI's own credential store.

With one pending job in a standard Zotero profile, run the following command.

```sh
fridica-scholar import --allow-provider
```

For a [collection batch](../../plugins/zotero/README.md#batch-export-a-collection),
set `BATCH` to the batch path shown by the plugin. Verify the files with
`fridica-scholar import --batch "$BATCH" --dry-run`. If approved for all
listed papers, run `fridica-scholar import --batch "$BATCH" --allow-provider`.
By default, the companion uses four parser threads for a batch. Each runs
the selected provider on one PDF in a separate temporary directory. As each extraction
finishes, the main thread validates and uploads its bundle. The server
queues it for embedding while parsing continues. Up to two uploads can
await confirmation at once. The companion reports results in batch order
even when a later paper finishes first. A dry run starts no parsers.

To slow down usage, limit concurrent extractions to one or two. This
controls a single import process. A separate recovery worker can still
use the provider at the same time. Lower concurrency spreads usage over
time and leaves the work required for each paper unchanged.

```sh
SCHOLAR_PDF_USAGE=1 fridica-scholar import --batch "$BATCH" --allow-provider --parsers 1
```

With `SCHOLAR_PDF_USAGE=1`, Scholar writes a `Scholar PDF usage` line to
stderr after each provider exit. It includes the pass name, provider and
reported token counts, or null if unavailable. An interrupted call may
have no report. When Codex supplies both input counts, Scholar also
reports `uncached_input_tokens` by subtracting cached input from total
input. Compare uncached input, cached input and output separately across
similar papers. Include all recovery and audit passes. The counts exclude article text,
paths and tool output. The normal JSON result stays on stdout.

Open the [live batch dashboard](progress.md) at `progress.html` next to the
batch file. Every import writes it automatically, alongside a private
`progress.json` snapshot. Active work appears first. Check **Indexed** for
confirmed indexing, and the review list for papers that need attention.

For a single job in a custom profile or among multiple pending jobs, pass
one quoted job path after `import`. The companion validates the parse, uploads it
and waits up to 900 seconds for a committed embedding. Use `--wait 0` to
return immediately. If still pending, run `fridica-scholar import` again to
reuse the bundle. Once indexing is confirmed, the companion signals Zotero
to add **Indexed**, removes the verified parse and deletes the job's exported
`input.pdf` copy. The original Zotero attachment, binding and indexing receipt
remain intact. Pending or failed imports keep the local files for retry.
If a required DOI is missing at import, the companion reports
`missing_publication_doi` and keeps the files. Connect to Scholar, rescan
the parent and confirm the new export. The local dry run checks files only.

### How the parser handles difficult pages

Each approved PDF occupies one parser slot. Its passes run in order. Each
provider call gets a fresh workspace and a separate 30-minute timeout. A clean
parse takes two calls. Difficult pages incur extra calls for recovery,
assessment and sometimes a second audit. All use the same provider permission.

Before the first model call, Scholar runs its packaged [Python helper](../../python/fridica_scholar/p4/scholar_pdf.py)
in a separate local process. It prepares native text, boxes, provisional
column order, page images, thumbnails and a compact block map. Every page
starts flagged for inspection. If the helper exits unsuccessfully, Scholar
discards the incomplete draft so the agent can use alternative tools.
A cancellation or timeout stops the job.

The agent verifies reading order and scientific content. It can use
`submit(doc)` to renumber edited blocks, update continuation links and
collect page issues. For simple tables, `native_rows` reads a rectangular
body with one native word per cell. It requires an explicit page, box,
row count and column count. It rejects clipped words, irregular rows,
overlapping columns and mismatched counts. The agent still checks every
cell against the image and its printed headers. When signed scientific
notation dominates a page, the helper lists unusual unsigned exponents
in `scratch/exponents.json` and renders up to 16 detail crops. Only the
printed symbols can establish a transcription. The auditor gets a
fresh helper to compare pixels and transcriptions across every page, plus
[repair instructions](../../python/fridica_scholar/p4/audit-repairs.md)
for flags, changes, prior repairs or uncertainty. The helper cannot issue
an audit verdict.

Recovery passes can read just the targeted blocks from `focus.json` and
consult the full document when needed. For a fully verified unchanged
block, a repair may return `"="` in `content_json`. Scholar copies the
existing content and requires the same evidence, validation and independent
audit as a replacement. These temporary inputs stay outside the bundle.

1. [Extract](../../python/fridica_scholar/p4/parse-pdf.md) every physical
   page with its raster, reading order, text, equations, figures and tables.
   Scholar checks the receipt, document structure and page images.
2. [Check page margins](../../python/fridica_scholar/p4/classify-margin.md)
   when flagged headers, footers or other short margin text might be
   publisher logos, mastheads or navigation. A small box entirely above
   the article title may contain a miniature journal cover. Scholar checks
   up to 2,048 characters in these boxes because the cover may list editors
   and issue details in tiny print. This includes a first-page graphic
   above the title with no caption, description or evidence links.
   On the first page, Scholar can send two kinds of flagged header panels
   directly to the auditor. A logo beside the journal homepage must match
   its publisher domain. A cover thumbnail on the other side must repeat
   the journal name in the center. Both must sit entirely above the title.
   Other candidates go to the margin classifier. Each classifier call sees at most
   eight blocks and their local crops, up to 64 blocks per pass. The auditor checks
   each proposed omission against the whole page before Scholar removes
   the block. A disputed page retains its original blocks. Article text,
   citations, linked evidence and original page images stay intact.
3. [Recover text](../../python/fridica_scholar/p4/recover-text.md) only
   for doubtful blocks. Compare positioned glyphs, original scans and local
   OCR where available. Keep signs, units and printed errors.
4. [Inspect visually](../../python/fridica_scholar/p4/recover-visual.md)
   only where problems remain. Separate panels, rotate labels and examine
   enlarged crops of the original PDF.
5. [Transcribe sections from screenshots](../../python/fridica_scholar/p4/recover-sections.md)
   for blocks that still have issues. Scholar renders a detailed crop and a
   wider view of each region directly from the PDF. The agent uses the page
   number and coordinates to inspect the original section, including
   captions, and can isolate individual panels or rows. A box can change
   only for a geometry flag. The auditor gets fresh screenshots at the
   proposed location on the same page.
   For equations, inline mathematics and tables, detail crops target 600 DPI
   within the 3,600-pixel limit. Cell corrections must match the exact old
   text at a unique grid position. Scholar can expand a merged column of
   overlapping, bracketed pairs from the original values. It can also
   remove trailing rows that duplicate consecutive prose and equations
   already transcribed below the table. Both operations require screenshot
   evidence and an independent check of the original and resulting grids.
   Other structural edits, missing renders and incorrect reading order
   require review or a fresh extraction.
   For a paragraph or abstract flagged unreadable despite a full transcription,
   [proofread the text](../../python/fridica_scholar/p4/proofread-text.md)
   against the original glyphs and crops. This pass can verify the existing
   reading or correct up to 12 letters in a block of at most 8,000 characters.
   It cannot change numbers, punctuation, spacing or signs. An independent
   auditor checks the paragraph again before publication.
6. [Restore short prose gaps](../../python/fridica_scholar/p4/restore-prose.md)
   where direct reading failed. The model checks the surrounding paragraphs,
   visible word fragments, screenshots and repeated phrasing. It can supply
   only the missing letters and spaces in a paragraph or abstract with one
   to four `[unreadable]` markers. Each insertion needs an evidence note.
   Scholar marks the exact inserted spans as inferred. Ambiguous gaps,
   references, equations and changes to visible text stay out of this pass.
7. [Assess uncertainty](../../python/fridica_scholar/p4/understand.md)
   when a figure or equation is still unclear. Inspect high resolution
   and native pixels, then check the surrounding paper for evidence.
   Record each detail as observed, contextual, inferred or unknown with
   its own sources and reason. The agent can assess up to eight regions
   per call and 64 per article per run. Unassessed issues stay flagged.
8. [Audit independently](../../python/fridica_scholar/p4/audit-pdf.md)
   even if the first pass was clean. A fresh agent compares the candidate
   with the PDF and page images and checks each proposed repair. Scholar
   requires matching file hashes, coverage of every page and edit, an
   explicit pass and no unresolved issues. The auditor can clear a harmless
   box offset, equivalent reading order or cosmetic figure discrepancy
   after checking the source. Individual contour-line numbers are optional.
   Omit illegible numbers and record doubtful transcribed labels as unknown.
   Legends, axes, units and explicit contour intervals still require verification.
   The auditor can clear a table flag after checking every cell against its
   row and column headers. A screenshot repair may move misplaced values
   into printed blanks if it preserves the grid, headers and every value.
   Missing tables and unreadable cells remain blocking issues.
   Each entry in `cleared` must identify the
   page, block, issue and reason. A page-level clearance cannot dismiss a
   block flag. Scholar records `fridica-scholar/verified-layout` in the
   producer tools and preserves the transcription. A general pass cannot
   clear existing flags. Missing content, unclear symbols, incorrect values
   and broken figure associations still block completion.
   The auditor must independently
   reach the same reading for every proposed prose insertion. A disputed page reverts to
   its earlier transcription with the auditor's findings added. A missing
   or invalid audit discards proposed edits and leaves a temporary tool
   flag on page one. Recheck the source before relying on scientific
   details. An agent can miss errors.
   If the audit identifies a new uncertain figure or equation, Scholar
   allows one follow-up assessment and audits any changes again.

An [audited unknown](contract.md#attribute-evidence) can be indexed. A
figure may have an unreadable scale, a clearly visible shape and a physical
interpretation supported by the text. A disputed equation keeps its pixels
and any plausible reconstruction stays separate from the transcription.
Missing pages, missing regions, bad geometry and incomplete tables still
block indexing.

Bibliography damage alone can pass the audit when the original reference
entry had only an unreadable-text flag. The screenshot pass may replace
an existing `[unreadable]` span with `[damaged reference]` while preserving
every other character. The auditor must confirm the visible text and the
damage. This exception excludes in-text citations, captions and scientific
content.

The local validator checks the final bundle against the source PDF before
publication. Only complete bundles can enter the upload queue. Existing
`scholar.article/1` bundles remain readable. Upgrade the server, workers
and query clients before enabling the updated parser. Older strict
validators reject the optional `attributes` field.

### Review partial parses

Start a private review session with `fridica-scholar review --serve`.
Open the printed `review-actions.html` file, or choose **Review papers and
save decisions** in `review.html`. The session listens on this computer only.
Keep the launcher and browser address private. Stop the session with Ctrl+C.
Local notes and decisions survive a restart. A connected session automatically
[indexes completed repairs](#automatic-repair-indexing), including saved work
from previous sessions. Add `--no-index-repairs` to keep repairs local.

The page shows one queue, **Human review**. It contains only papers with
unresolved questions after all applicable recovery passes and a whole-paper
audit. Each remaining block needs a record of completed attempts against that
exact content. Untried cases, missing pages, unavailable tools, incomplete
audits and audited repairs stay with the agent. They appear only as a count
below the list, which also says how many wait for another attempt. A paper
that used both automatic attempts without a result joins the queue too, so
none waits where nobody sees it.

With automatic recovery enabled, older papers that exhausted their retries
can get one additional check for presentation flags and possible publisher
marks. A separate bounded upgrade also covers complete flagged table grids
and figures with contour labels. Older unverified paragraphs can receive
one proofreading pass. Only a complete audit replaces the review task.
An inconclusive check leaves the
original task available and does not start another retry cycle.

**Unverified text** means the parser supplied a transcription but could
not verify every character. A literal `[unreadable]` marks a gap. For a
whole-page geometry flag the viewer outlines every detected region so
you can check for omissions and overlaps. Use **Hide outlines** to see
the underlying page. A flag tied to one block highlights just that block.

Choose **Accept and next** when the extracted content matches the source.
Scholar clears the flags, saves a complete copy and opens the next paper.
The content is unchanged and nothing is sent to the provider. The manifest
records `fridica-scholar/human-accepted` among its tools. Acceptance is
unavailable while a page is missing or the extraction holds an unreadable
placeholder. Request another retry or replace the PDF in that case.

Choose **Ignore this region** or **Ignore page** for flagged content outside
the article, such as a journal cover page. Then accept the paper or request
a retry. Scholar removes ignored content from the new copy before anything
else happens, so the provider never receives it and the index never holds it.
The manifest records `fridica-scholar/human-ignored`. Ignoring a region with
missing or unreadable content makes acceptance available again. Only regions
and pages that the review shows can be ignored. Scholar refuses a selection
that leaves out every page with content, since nothing would be left to
index. Replace the PDF if no page belongs to the article.

Choose **Correct the text** when a flagged paragraph is wrong or holds an
unreadable placeholder that you can read in the source. Edit the extracted
text below the page image, then accept the paper or request a retry. Your
text replaces that region's extraction, its method becomes `manual`, and
the manifest records `fridica-scholar/human-corrected`. A correction with
no placeholder left makes acceptance available again. Review notes stay
private and never reach the provider, so a note cannot correct a region.

For a table, select the flagged page and use **Correct unreadable cells**
in the decision panel. Match each row and column to the original, including
header rows in the count. Enter the printed value with signs and exponents.
Select **Blank in the original** only for an intentionally empty cell.
Leaving an input empty keeps the cell unresolved. Corrections preserve the
other values, merged cells, headers and caption.

Use **Leave open** and **Save draft** to keep partial corrections locally.
Return to the paper to finish the remaining regions. **Accept and next**
becomes available once all blocking issues are resolved.

For automatic recovery of existing and newly reported partials, keep
Zotero open and run this command instead. It permits the
[selected provider](#choose-the-provider) to process the papers in this profile.

```sh
fridica-scholar review --serve --allow-provider --auto-retry
```

Scholar checks the live Zotero attachment before starting an automatic
recovery cycle. Each source and PDF digest gets at most two, and the second
runs only when the first ended without a result. An open paper that used
both attempts gets one more automatic check if it has eligible prose gaps
or publisher marks and the corresponding pass was unavailable before.
A temporary Zotero outage defers that check. Explicit requests take priority over the next automatic job.

When the provider reports a usage limit or a lost sign-in, the session
pauses recovery, shows the provider's message below the list and asks again
after five minutes, then at doubling intervals up to an hour. The outage
does not use up an automatic attempt, and a retry you requested stays
queued. Accepting, ignoring and correcting keep working meanwhile.
Omit `--auto-retry` to run only requests submitted in this session. Without
`--allow-provider`, the session saves decisions locally. Submit a saved
request again in a provider-enabled session to start it. A request that a
session accepted for processing resumes after a restart.

Select a flagged region to compare its page image with extracted content.
Save a paper-level decision and an optional private note. Notes never go
to the provider.

- **Request another retry** asks the agent to revisit the extraction.
- **Source is unclear** requests an attribute assessment and independent
  audit that records unreadable details as unknown. It is available only
  for intact figures and equations with no remaining structural issues.
- **Needs a better PDF** pauses automatic recovery for that copy. Replace
  the attachment in Zotero and export the new PDF.
- **Source checked** records an attachment check. Rescan in Zotero to
  recheck the binding. **Reopen review** clears a decision.

### Automatic repair indexing

Every repair gets a new job. Scholar keeps the original partial for comparison.
Run `fridica-scholar review --serve` with the same `SCHOLAR_URL` and
`SCHOLAR_LIBRARY_TOKEN` as your private import. Keep Zotero and the GPU
worker running. A connected review session checks previously saved repairs
on startup and periodically thereafter. A new repair enters the queue as soon
as it passes the audit or you accept it. Neither action requires granting a
provider permission to retry other papers.

Scholar looks up the Zotero parent in your library, checks the DOI and paper
UUID against any saved values, and verifies the live attachment and PDF digest.
A private account reuses an existing shared index when available. Otherwise
Scholar uploads the complete bundle for embedding. Local-only exports, partials,
pending audits, superseded copies and conflicting identities stay out of the
upload queue. A display DOI alone cannot authorize an upload.

For a trusted import, use `SCHOLAR_URL` and `SCHOLAR_CONTENT_TOKEN`. Older
exports missing the paper UUID or DOI also need `SCHOLAR_TOKEN` for metadata
lookup. That token alone cannot enable uploads. A trusted server can
[copy completed indexes to the shared catalogue](../p5/accounts.md#keep-an-adopted-trusted-library-in-sync).

- To keep everything local, run `fridica-scholar review --serve --no-index-repairs`
  or leave the library and content credentials unset.
- To restrict uploads, run `fridica-scholar review --serve --index-repairs "$BATCH"`
  with the manifest path shown by Zotero. Repeat the option for distinct batches.
  Each paper can appear only once in that selection.
- `--allow-provider` enables requested retries. Adding `--auto-retry` allows
  provider retries across the profile even if indexing is limited to one batch.

If the connection drops, Scholar retries saved repairs about every 15 minutes.
After an upload, a private `review-index.json` in the job stores the parse UUID
and binding so the next session can resume checking embedding status. If
verification fails, Scholar keeps the local evidence. Check the attachment
and credentials before restarting the session.

After confirmation the plugin adds **Indexed**. Scholar removes the repaired
job's exported PDF and parse only when the server receipt matches the local
files. Reusing a different shared parse leaves the local copy intact. The
original batch dashboard keeps its earlier counts. Use the review list and
Zotero tag to check later repairs.

Open `fridica-scholar-jobs/review.html` in your Zotero profile. The companion
refreshes the list after cleanup and after each single or batch import,
even when an extraction is incomplete. Dry runs leave it unchanged. Keep
this file private. It contains paper metadata and local file links for
unresolved parses and PDF warnings across the profile.

**PDF scan warnings** include uncertain article boundaries, unreadable
pages, mismatches, copies missing at least two pages and multiple local
attachments, including skipped or already indexed papers. A one-page
difference in either direction is acceptable. An attachment count alone
cannot establish duplication. If no copy has a clear page range, the
plugin skips the paper. Check the printed pages in Zotero or attach a
single-paper PDF, then rescan.
Run `fridica-scholar review` after a preview without an import. A successful
clean rescan clears the item's scan warnings. **Likely incomplete PDFs**
shows blocked managed jobs whose source hash and page count still match
the warning. A newer indexed export of the parent clears that notice.

Each entry shows the title and DOI when available. Compare flagged blocks
with the saved page images or the exported PDF. A failed page may have no
image. The list also links to the Zotero item and the local JSON manifest.
Scholar keeps partial results on disk and skips upload and **Indexed** tagging.
When a newer, complete local bundle passes validation for the same
attachment and identical PDF bytes, **Repaired · awaiting indexing**
replaces the old flags. The entry links to the new job and notes any
explicitly marked bibliography damage.
Expand **uncertain attributes** to see the block IDs and which details
remain inferred or unknown. These details do not add to the flagged-page count.
If you export and index the same Zotero attachment with identical PDF bytes,
the older partial job drops off the list. Its files remain in its job folder.

To retry a saved partial without repeating the full extraction, export
the same PDF again into a fresh job. Set `OLD` and `NEW` to the two job
paths. An edited or replacement PDF needs a fresh import instead.

```sh
fridica-scholar repair "$NEW/input.pdf" "$OLD/bundle" "$NEW/bundle" --allow-provider
fridica-scholar review
```

Repair writes only to a new output directory and never uploads. For a
complete repair run `fridica-scholar import "$NEW"` to check the binding
again and submit the result for embedding. If it remains partial, the
list shows the latest validated attempt for that attachment and source
hash. For a standalone PDF, supply its path, a partial bundle path and a
new output path in the same order.

If text and visual recovery have already run, add `--sections-only` to
`repair` to go straight to screenshots, prose restoration or uncertainty assessment where needed
and another whole-paper audit.
The CLI removes temporary screenshots when that pass finishes.

Run `fridica-scholar review` to rebuild the list offline without credentials.
For multiple or custom profiles, specify the jobs folder.

```sh
fridica-scholar review /path/to/fridica-scholar-jobs
```

Every retry, acceptance and correction saves its result as a new job with
its own copy of the PDF, and the job it worked from stays untouched until
the new one is published. A review session then removes the copy it
replaced. It never removes a job that the plugin exported or one that is
indexed. To clear copies left by earlier sessions, list them first and then
remove them:

```sh
fridica-scholar review --prune --dry-run
fridica-scholar review --prune
```

A copy counts as replaced only when a newer parse of the same PDF validates
or that PDF is indexed. The report gives the number of copies as
`superseded` and their size as `bytes`.

Only a job that a review session labelled as a copy can be removed. The
label is the `copy_of` entry in its `review-metadata.json`. An export can
hold that file too, for a separately verified title, so the file alone
never counts. A job that any batch manifest in the folder names is kept as
well, and so is every job when a manifest cannot be read. Copies made
before this label existed are therefore kept.

The list opens only the newest parse of each PDF. A review session
validates a parse once and again only after its files change. It still
compares the manifest with its digest on every rebuild, and it checks the
digest of a page image or PDF whenever it serves or uses one.

### Check and review each step

Set `JOB` to the path displayed by the plugin. For a personal account or
group, `check-zotero` checks the library, parent, attachment and PDF against
Zotero Desktop without contacting Scholar. Review the output of the parser
before running the upload command.

```sh
fridica-scholar check-zotero --source "$JOB/source.json" --pdf "$JOB/input.pdf"
fridica-scholar parse "$JOB/input.pdf" "$JOB/bundle" --allow-provider
fridica-scholar validate "$JOB/bundle" --pdf "$JOB/input.pdf"
```

For a plugin job, append `--cleanup-after-embedding` to wait for indexing,
notify Zotero and clean up. To finish a pending job separately or remove a
copy retained by an earlier version, run
`fridica-scholar cleanup "$JOB" --parse-id PARSE_UUID`. Without a bundle,
cleanup requires the matching local `indexed.json` receipt, a current
indexed parse on the server and a matching PDF hash before deletion.

```sh
fridica-scholar upload "$JOB/bundle" --source "$JOB/source.json" --pdf "$JOB/input.pdf"
```

Keep the returned parse `id` for deletion. The client sends the manifest,
receipt, verified page PNGs and source binding. The original PDF stays local.
Connected Zotero exports bind the job to a `paper_id` and canonical `doi`.
The companion rejects a conflicting live DOI. For a DOI supplied by Scholar,
the local `doi_origin` records `library`, `crossref` or `datacite` and Zotero
can keep its DOI field blank. If Zotero has an arXiv DOI and Scholar already
knows the corresponding journal DOI, the binding uses the journal DOI and
keeps `arxiv_doi` locally to check the original Zotero value. The server
checks the UUID and DOI against the parent before accepting a new upload.
Update the server and companion before installing the new plugin.
Other managers and older jobs can omit either field. The server always
resolves the parent and uses its stored DOI for indexing.

```json
{"manager":"zotero","library":"groups/42","key":"ABC12345","attachment_key":"ATTACH01","version":2}
```

The portable `version` is the attachment's Zotero Sync version. Zotero 10
exports an additional `client_version` for comparison with its local API.
This counter stays on the workstation. Upload checks it automatically for
accounts and groups. For an older export use `--check-zotero` to check
identity and PDF bytes. Use `--offline-source` only after independently
reviewing the snapshot. Local-only libraries lack an account API route.
When an offline edit changes bytes at
the same version, sync the manager and export again. A partial parse is saved
for local review and rejected by the uploader. Fix or rerun in a new directory.

## Embed every page locally

On the GPU host install the worker extra with a PyTorch build compatible
with the device. Provide reviewed local Transformers checkpoint directories
containing safetensors, tokenizer, model configuration and, for visual
models, the image processor and chat template. The adapter loads offline
with remote code disabled. Model names in job data never select weights.
For example, set `ENCODER` to a local snapshot of
[Qwen3-VL-Embedding-8B](https://huggingface.co/Qwen/Qwen3-VL-Embedding-8B).

```sh
python -m pip install '.[worker]'
fridica-scholar worker --model "$ENCODER" --device cuda --dimensions 1024 --once
```

Set `SCHOLAR_URL` and a separate `SCHOLAR_WORKER_TOKEN` first. The command
indexes one article or prints `null` when idle. Omit `--once` to keep polling.
A supervised worker can restart after failures. A 15-minute inactivity lease
prevents abandoned jobs from blocking future claims. No database or AWS
credentials are needed. On a single GPU, stop the polling process before
loading another large model.

| Encoder | Coverage |
| --- | --- |
| Qwen3-VL embedding | Page pixels, visual crops and textual projections in one space |
| [Qwen3-Embedding-8B](https://huggingface.co/Qwen/Qwen3-Embedding-8B) | Prose, math, table cells, captions, labels, descriptions and textual layout attributes |
| Compatible Transformers text backbone | Mean-pool token states at native width. Verify the model's expected pooling and prompts before use. |
| `baseline` | Deterministic term and color features for a smoke test with Pillow. Use `--model baseline` on both commands. |

Each nonblank page has a vector for every block, one style vector and one
page vector. The worker encodes equations with transcriptions and LaTeX,
figures with labels and captions, and tables with cells, spans and coordinates.
A visual model additionally sees their crops and the full page. Style includes
fonts, positions, alignment and text roles. Blank pages remain in the manifest.
Even a completely unreadable figure keeps its image vector with a multimodal
model. A text-only encoder receives a generic figure label if nothing else
is known. Only observed and contextual figure attributes contribute to
search text, with provenance. Inferred values, unknowns and explanations
remain in the returned evidence and stay out of quotations and model input.

For a split paragraph or abstract, search and embedding use up to 512
characters from each adjacent fragment. Explicit `continues` links take
priority. For older parses, Scholar can infer a link on the same page when
an unfinished sentence resumes in the next column or below a figure or
table. Captions and table notes stay separate. Each result keeps the
original excerpt and box. Optional `context.before` and `context.after`
give the neighboring excerpt, block ID, page, box and an `inferred` flag.
For a block longer than 2,048 characters with a following fragment,
`excerpt` and `excerpt_tail` hold the opening and closing portions.
The reranker marks the omission between them and includes the adjacent
excerpts when present.

The updated worker and query client use the `scholar.article/1-blocks-v2`
profile. Run the updated worker again to index existing articles with
this profile. You can reuse their stored parses. The server adds context
to lexical search and returned evidence when indexing a new parse.
Upgrading leaves existing lexical records unchanged.

Long blocks use overlapping text windows, up to 512 tokens per window.
Large images use a scaled full view. For cosine search the worker normalizes
windows, averages within each block, then within each modality, across
modalities per page and across nonblank pages for the article. It normalizes
each mean. Style is a separate retrieval channel. Changing models, precision,
dimensions, preprocessing or the optional revision label selects another
profile. Only complete generations are searchable.

### Keep one GPU worker running

The [systemd user service](../../deploy/worker/fridica-scholar-worker.service)
keeps the model loaded and polls every ten seconds while idle. It processes
one uploaded article at a time. It uses GPU 0 and 1,024 dimensions by default.

On the Linux GPU host, use `~/.local/share/fridica-scholar/p4` as the working
directory. Put the worker environment in `venv/` and the reviewed local
checkpoint in `models/Qwen3-VL-Embedding-8B/` under that directory. Create
`config/worker.env` with mode `0600` and set `SCHOLAR_URL` and the scoped
`SCHOLAR_WORKER_TOKEN` there. Optional `SCHOLAR_DEVICE`, `SCHOLAR_MODEL`
and `SCHOLAR_DIMENSIONS` values override the defaults. Use the same embedding
profile for queries. A new profile can trigger reindexing of existing articles.

From the checkout on that host, run

```sh
install -Dm600 deploy/worker/fridica-scholar-worker.service \
  ~/.config/systemd/user/fridica-scholar-worker.service
systemctl --user daemon-reload
systemctl --user enable --now fridica-scholar-worker.service
systemctl --user status fridica-scholar-worker.service
loginctl show-user "$USER" -p Linger
```

For unattended operation across logout and reboot, enable lingering for
the service account with `loginctl enable-linger "$USER"` if permitted.
The service restarts after 30 seconds on failure. Use
`systemctl --user stop fridica-scholar-worker` to release the GPU and
`systemctl --user start fridica-scholar-worker` to resume. Once the worker
is active, imports need no manual worker command.

## Query and rerank

Run search where the model is available. Use
`SCHOLAR_URL` and a **reader** or **content curator** token in
`SCHOLAR_CONTENT_TOKEN`. Use the same weights, Transformers version,
precision, dimensions and `--revision` as the indexing worker. Set
`RERANKER` to a local [Qwen3-VL-Reranker-8B](https://huggingface.co/Qwen/Qwen3-VL-Reranker-8B)
snapshot or omit the reranker option.

```sh
fridica-scholar semantic-search 'Which band has the longest green bar?' \
  --model "$ENCODER" --device cuda --dimensions 1024 --reranker "$RERANKER"
fridica-scholar semantic-search 'two-column layout' --style --model "$ENCODER" --device cuda
fridica-scholar semantic-search 'Ntotal' --filters '{"year_from":2020,"tag":"review"}'
```

The final example uses lexical search alone. The Python API accepts local
model paths or already-loaded adapters.

```python
from fridica_scholar.semantic import SemanticLibrary

library = SemanticLibrary()
result = library.search("cloud fraction", encoder="baseline", limit=5)
for hit in result["results"]:
    print(hit["paper_id"], hit["doi"], hit["title"], hit["evidence"])
```

- The server applies the grant and paper filters before ranking. Confirmed
  authorship, year, collection and tag rules follow the metadata API. An exact
  DOI, bibcode or arXiv match stays first.
- With one author in `filters["author_ids"]`, `tiers=["A", "B"]` keeps the
  papers where that person is the sole or first author by reviewed byline
  position. See the [writing corpus](../p7/README.md#list-works-and-build-the-corpus).
  A personal library cannot ask for tiers.
- Lexical search keeps strict matching for short keyword queries. For questions
  with 3–24 distinct indexed words, it drops common English words and looks
  for word variants using alphabetic English stem prefixes of at least four
  letters. Numbers remain literal. A metadata record or evidence region must
  match at least two distinct terms, or the sole remaining term. Matches in
  different regions cannot satisfy this threshold together. Ranking rewards
  coverage, terms that are rare among the eligible papers and metadata matches.
  This uses the existing PostgreSQL text index without re-embedding.
- Each paper gets one vote per list from full-text, article, evidence and
  optionally style retrieval. Reciprocal rank fusion uses the first 50 papers
  per list and sums `1 / (60 + rank)` with UUID tie breaks. Missing encoders,
  indexes or pgvector yield a lexical response with a `fallback` reason.
- The CLI unloads its encoder before loading the reranker. It scores up to
  20 eligible papers. Each contributes its best two regions plus the highest
  ranked region of each other kind, at most seven. A chart can therefore
  compete with top-ranked paragraphs. The best pair score sets paper order.
  Exact hits and metadata-only slots stay fixed. On scoring failure, the
  fused order is preserved. Permission failures stop the request.
- Results show at most two regions, with a parse ID, source hash, attachment,
  page, unit ID, bounding box where applicable and a bounded excerpt. A
  table result points to its block. Read the grid in the stored manifest
  for exact cell coordinates. Generated descriptions are excluded from
  quotations. Scores are query-specific and do not establish factual accuracy.

## Evaluation

A smoke test on the RTX 5090 in `snowy` used a synthetic one-page paper.
The hand-authored fixture has eight blocks and eleven vectors. A separate
Codex CLI run produced ten blocks including an equation, a plot and a
12-cell table, giving thirteen vectors. Both went through the same format.
The 2B visual encoder and reranker, run sequentially, used about 4.2 GiB
peak allocated CUDA memory each. On the Codex parse, reranking put the
figure first for the green-bar query and the equation first for the
denominator query. The equatorial-fraction query returned the full page
first.

The same end-to-end check used PyTorch 2.8.0 with CUDA 12.8 and Transformers
4.57.6, one model at a time, with 1,024-dimensional embedding profiles.

| Model | Peak allocated GPU memory |
| --- | ---: |
| Qwen3-Embedding-8B | 14.2 GiB |
| Qwen3-VL-Embedding-8B | 15.5 GiB |
| Qwen3-VL-Reranker-8B | 15.5 GiB |

The 8B reranker favored the full page for all three questions. The figure
and table appeared second for their respective questions. Backup and restore
preserved the index. A new profile could re-embed the restored article from
stored assets. This single-paper check cannot establish ranking quality
across papers.

Before choosing defaults, evaluate openly licensed or approved scans, long
appendices, merged cells, near duplicates and multiple layouts. Compare
lexical, text and visual retrieval with reranking on and off on held-out
paper families. Track Recall@10, nDCG@10, correct page and region, load
time, p50/p95 latency, peak VRAM, pages per minute and bytes per paper.

### Measure retrieval for known papers

Use the account token `SCHOLAR_LIBRARY_TOKEN` and a matching indexed profile.
Prepare a private JSON array with one expected DOI for each distinct query,
for example `[{"query":"How does convection start?","doi":"10.1000/example"}]`.
Verify that every target is available to the account before measuring.

```sh
python scripts/evaluate_retrieval.py cases.json --model "$ENCODER" \
  --dimensions 1024 --device cuda:1 --reranker "$RERANKER"
```

The script reports ranks in input order, Recall@10, nDCG@10, median and p95
search time. Add `--include-rankings` to save each query, elapsed time and
all returned titles, DOIs, ranks and scores in the JSON output. The result
arrays preserve API order, including an empty array when nothing matched.
Omit `--reranker` for lexical and hybrid results alone.
The optional reranker runs after the encoder closes and uses cached query
vectors. Its timing excludes query encoding. All timings exclude model load.
A fallback during model evaluation stops the run. Keep the cases and ranks
private when they reveal library membership or research interests.

## Reproduce the checks

Build the debug server and install the matching wheel with the `pdf`,
`agent` and `worker` extras in a test environment. For live cases set the disposable database
variables described in [the service fixture](../../tests/test_service.py).
Set `SCHOLAR_TEST_PGVECTOR=1` only on a dedicated test cluster with pgvector
installed and a role allowed to create extensions and temporary roles.
Each service case uses its own fresh database. The normal CI job uses
the CPU baseline and skips optional local Transformers checkpoints.

```sh
cargo build --locked --bin fridica-scholar
cargo clippy --workspace --all-targets --all-features --locked -- -D warnings
cargo test --workspace --locked --all-features
cargo test --locked --lib --test knowledge --test relations --test discovery --test trajectory --test evolution -- --ignored
python -m unittest discover -s tests -p 'test_*.py' -v
python scripts/test_backup.py
node --test plugins/zotero/tests/*.test.js
python plugins/zotero/build.py
```

To check a real model, run the parse command on `docs/p4/example/input.pdf`
or use the included bundle. Register a matching test parent item first,
then use the upload, worker and search commands above. The provider call
and GPU downloads are outside CI.
