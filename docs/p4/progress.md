# Watch a batch import

Open **`progress.html`** next to the Zotero batch manifest in
`fridica-scholar-jobs`. Every `fridica-scholar import --batch` run creates
this private dashboard automatically. A dry run leaves all reports untouched.
No web server, credentials or extra command are needed to view the page.

The page refreshes every five seconds during an import. The companion writes a
snapshot when work changes stage. A long parse can leave the last update time
unchanged for many minutes. **This batch** opens `progress-<batch-uuid>.html`
so you can follow one import even when a newer batch starts in the same
folder. The CLI prints this path when the batch starts.
**Open review list** appears when a Scholar `review.html` exists.
The [review list](README.md#review-partial-parses) covers the whole jobs
folder and refreshes when the batch exits.

The table keeps active work at the top and shows each article's original
position in the batch. The progress bar counts processed items. Check
**Indexed** for confirmed indexing. The page totals cover only jobs with
verified counts in this run. Rows with uncertainty show how many attributes
remain inferred or unknown. An import can finish with pending, skipped,
flagged or failed articles. The HTML uses a Zotero key until a validated parse supplies a title
or matching review metadata. Counts survive cleanup during the run. A dash
means the current run has no verified page counts, as can happen when only
an earlier indexing receipt remains.

Completed and interrupted runs stop refreshing. The latest report for each
batch stays on disk until a rerun of that batch replaces it or you remove
the report files. If the process is killed without a chance to exit, the last
snapshot can still say running. Check the companion before restarting. Server
work may continue after the companion exits. This page records what the
companion last confirmed.

## Snapshot contract for the processing dashboard

Each HTML file has a sibling JSON snapshot with the same stem. Consumers can
poll `progress.json` for the latest batch or `progress-<batch-uuid>.json` for
a particular batch. Each write atomically replaces a single file. Read one
JSON file for a consistent snapshot. A reporting error issues a warning and
leaves the import running.

| Field | Meaning in `scholar.batch-progress/1` |
| --- | --- |
| `format` | The literal `scholar.batch-progress/1` |
| `batch_id`, `run_id` | Batch UUID and a fresh UUID for this invocation |
| `revision` | Increasing integer within the run, starting at 1 |
| `state` | `running`, `finished` or `interrupted` |
| `started_at`, `updated_at` | UTC timestamps in `YYYY-MM-DDTHH:MM:SSZ` format |
| `total`, `counts` | Manifest length and a count for every item status, including zeros |
| `items` | One entry per job in manifest order |

Each item has a one-based `position` and a `status`. The other three fields
are nullable until the companion sees a validated parse. `pages` counts all
pages. `flagged_pages` counts pages marked partial or failed. `attributes`
counts individual `observed`, `contextual`, `inferred` and `unknown` attributes.
Unknown attributes can occur on a successfully indexed page.

| Item status | Meaning |
| --- | --- |
| `queued` | Waiting for processing |
| `parsing` | Checking the source or extracting and validating the PDF |
| `parsed` | Extraction complete and waiting for an indexing slot |
| `uploading` | Validating and uploading the bundle |
| `indexing` | Waiting for the server to confirm indexing or completing cleanup |
| `indexed` | Indexing confirmed, including an existing verified receipt |
| `pending` | Confirmation still outstanding when the wait ended |
| `review` | Saved partial parse with flagged pages |
| `skipped` | No eligible publication DOI |
| `failed` | An import error occurred. Consult the CLI result for details |
| `interrupted` | Active work stopped when the import was interrupted |

Keep the folder private. HTML can contain article titles and Zotero keys.
JSON excludes them, along with DOIs, file paths, content, credentials, raw
errors and provider output. Batch IDs and processing times can still reveal
activity. The companion stores both formats locally and sends no dashboard
data to AWS. The [P6 dashboard](../p6/website.md#start-the-local-website)
reads these snapshots locally, ignores older revisions within a run
and reconciles them with PostgreSQL. It stays local through P8 and moves
to AWS in P9. PostgreSQL remains authoritative for identity and indexing.
