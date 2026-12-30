# Article format and agent handoff

This is the data contract for [P4](README.md). A producer can be
Codex CLI, another parser or a human-assisted workflow. An embedding worker
consumes only a validated article bundle and a model profile. It has no
dependency on the producer, original file location or reference manager.

## Try the extraction instructions

The [packaged CLI](README.md#parse-and-upload) stages the resources and
checks the result. This section shows its lower-level handoff for other
producers. Use the synthetic [one-page paper](example/input.pdf) first. Each job gets
a fresh, isolated directory. The operator supplies a trusted copy of the two
schemas, [the instruction file](../../python/fridica_scholar/p4/parse-pdf.md)
and the [offline helper](../../python/fridica_scholar/p4/scholar_pdf.py). Stage one PDF as
`input.pdf`. Do not work in the Zotero data directory or a checkout holding
credentials. Keep the input and contracts read-only to the extraction tools.

The following manual example starts in `docs/p4/` on a prepared, authorized
runner. It **invokes a model** and can incur usage. Install local rendering,
text extraction and JSON Schema tools ahead of time. The helper uses
PyMuPDF, Pillow and Python's `jsonschema` from the PDF extra. Scans may also
need local OCR. A production runner must apply the isolation policy below.

```sh
(
  set -eu
  umask 077
  job=$(mktemp -d)
  printf 'Job directory %s\n' "$job"
  spec=../../python/fridica_scholar/p4
  cp example/input.pdf "$spec/document.schema.json" "$spec/receipt.schema.json" \
    "$spec/parse-pdf.md" "$spec/scholar_pdf.py" "$job/"
  cd "$job"
  mkdir out scratch
  chmod 400 input.pdf document.schema.json receipt.schema.json parse-pdf.md scholar_pdf.py
  codex exec --model gpt-6.3-astra --effort medium \
    --ephemeral --skip-git-repo-check --sandbox workspace-write \
    --web-search disabled --no-read-memories --no-subagents --ignore-user-config \
    --output-schema receipt.schema.json --output-last-message receipt.json \
    - < parse-pdf.md
)
```

The example runs the extraction pass alone. The packaged CLI prepares
`scratch/draft.json`, `scratch/map.txt`, numbered overview sheets and
`out/pages/` before calling the model. In a manual job, run
`python -I scholar_pdf.py prepare` in the fresh workspace or let the
extractor invoke it. Every draft page is provisional. Only the edited
`out/document.json` and its verified rasters are eligible for upload.
Use the packaged CLI for
[targeted recovery and the final integrity audit](README.md#how-the-parser-handles-difficult-pages).

During section recovery, `sections.json` ties each block ID to a physical
page and a box in displayed PDF points. Each image record has a path,
the padded crop box, pixel dimensions and SHA-256. Detail views use up to
360 dpi and context views use up to 144 dpi. The renderer limits each
side to 3,600 pixels, each PNG to 16 MiB and the pass to 64 blocks and
128 MiB of images. If rendering fails or exceeds a limit the blocks stay
flagged. A proposed repair follows the
[section repair schema](../../python/fridica_scholar/p4/section-repair.schema.json).
The candidate is checked again against the PDF. Screenshots and proposals
are temporary evidence and stay outside the portable bundle.

The flags are based on local Codex CLI 0.180.0. Check `codex exec --help`
on the runner. [Codex non-interactive mode](https://developers.openai.com/codex/noninteractive/)
accepts instructions on stdin. Its output schema governs the final message.
The agent writes the much larger article separately with local tools.
An independent validator must check those files. The receipt alone cannot
certify them.

To hand the same job to [Claude Code](README.md#choose-the-provider),
replace the `codex exec` command with the one below. It prints a JSON
envelope. The schema-checked receipt is its `structured_output` field. An
envelope with `is_error` set, or without that object, is a failed run.
Remove the `.claude` folder the CLI can leave in the job before validating.

```sh
  claude --print --output-format json --json-schema "$(cat receipt.schema.json)" \
    --no-session-persistence --restricted --safe-mode --strict-mcp-config \
    --disable-slash-commands --permission-mode dontAsk \
    --tools Bash,Read,Write,Edit,Glob,Grep --allowedTools Bash,Read,Write,Edit,Glob,Grep \
    --model claude-opus-5-6 --effort medium \
    --settings '{"sandbox":{"enabled":true,"autoAllowBashIfSandboxed":true,"allowUnsandboxedCommands":false,"failIfUnavailable":true},"permissions":{"blockReadsOutsideWorkingDirectories":true,"blockWritesOutsideWorkingDirectories":true},"disableClaudeAiConnectors":true}' \
    < parse-pdf.md > envelope.json
```

These flags are based on local Claude Code 2.1.358. Check `claude --help`
on the runner. Its sandbox restricts shell commands and is not a complete
security boundary, so the isolation policy below applies to both CLIs.

**Privacy boundary.** A local CLI can send PDF-derived text, images and tool
output to its configured model provider. Obtain permission for that processing
and separately for storing full content in Scholar. If remote processing is
disallowed, use an approved local provider or another local producer of this
format. A local embedding model does not make the extraction step private.

Use an isolated account or container with pinned, patched tools, a clean
agent CLI configuration, no unrelated hooks, MCP connections or secrets and
no outbound network for child tools. Allow only the approved model transport
for the CLI itself. Keep prompts, tool traces and working files private. Enforce
read-only inputs and time, memory, page, pixel and byte budgets externally.
Workspace-write, file modes and `--ephemeral` alone do not impose these
boundaries. Treat all producer output as untrusted. Remove scratch space
after acceptance or a bounded review period.

## What crosses the boundary

| File | Purpose | Persist in Scholar |
| --- | --- | --- |
| `input.pdf` | Local snapshot of the selected attachment | Only its SHA-256 and restricted source binding |
| [`receipt.json`](example/receipt.json) | Small run outcome matching [the receipt schema](../../python/fridica_scholar/p4/receipt.schema.json) | Restricted parse attempt record |
| [`out/document.json`](example/out/document.json) | Ordered pages, geometry, styles, text, equations, figures and tables matching [the document schema](../../python/fridica_scholar/p4/document.schema.json) | Original manifest bytes and typed searchable projections |
| [`out/pages/0001.png`](example/out/pages/0001.png) and subsequent pages | Visual evidence required to embed layout and reproduce figure, equation and table crops | Verified image bytes in PostgreSQL |

The example is hand-authored ground truth, independent of a model run.
Consumers never need the scratch directory, receipt, Codex conversation or a
Zotero installation to interpret an accepted `out/` bundle. For another
producer, a trusted adapter can build the same receipt. The server assigns
paper identity, access scope, parse ID and trusted job provenance separately.
Document text cannot direct a write to a different paper.

## Attribute evidence

An audited paragraph or abstract with short restored gaps uses method
`mixed`. Each insertion has an `inferred` attribute named `restoration.N`
where N is its zero-based Unicode code point offset in the restored text.
The value contains the exact insertion, including spaces. Sources name
the block itself and the reason records the supporting clues. The block
can have up to four nonoverlapping insertions in ascending order, each
up to three word fragments and 24 ASCII letters and spaces. Replacing the
spans with `[unreadable]` from right to left recovers the original text.
Parser and API builds must both support these attributes before upload.

An intact figure or equation can also have an optional `attributes` array.
The original page, box and literal transcription anchor each assessment.
The [assessment pass](../../python/fridica_scholar/p4/understand.md)
provides only attributes for named targets. It cannot insert a candidate
into the transcription. Each assessment is checked against the document
schema, cross-block rules and the original PDF in an independent audit.

For example, suppose the text in `p6b2` describes Figure 6, but the printed
color scale is too faint to read. The following three attributes could
belong to figure block `p6b4`.

```json
[
  {
    "name": "panel_a.variable", "status": "contextual",
    "value": "potential temperature", "sources": ["p6b2"],
    "reason": "The paragraph identifies the field shown at convection onset."
  },
  {
    "name": "panel_a.arrows", "status": "observed",
    "value": "arrows over a shaded field", "sources": ["p6b4"],
    "reason": "Visible in the original panel and the high resolution crop."
  },
  {
    "name": "colorbar.ticks", "status": "unknown",
    "value": null, "sources": ["p6b4"],
    "reason": "The tick labels remain illegible in the native image."
  }
]
```

Each name is unique within its block. A non-null value requires source
block IDs in the same article. An observation must cite the target itself.
Contextual claims require an identifiable passage or printed caption.
Use `inferred` for a reconstruction, with the grounding and limitations
in `reason`. An unknown has a null value and can have an empty source list.
One area can remain unknown while another is readable. If the entire
figure is uninterpretable, keep the block and record `interpretation` as
unknown. Disputed `caption`, `description` or one-based `label.N` entries
leave the primary fields. The other labels retain their order.

A disputed equation has null `content.text` and `content.latex` and separate
`text` and `latex` attributes, each inferred or unknown. For example, if the
derivation suggests a minus sign, record `symbol.minus` as inferred with
value `"-"`, citing the supporting derivation. Record legible parts as
observed `fragment.*` or `symbol.*` attributes. A new verified transcription
requires a new validated revision. Consistency checks alone never promote it.

PostgreSQL preserves all attributes in the original manifest and the
region's JSON evidence. Restored prose is searchable and its excerpt can
include inferred spans. Check these against the page image before quoting.
Only observed and contextual figure attributes contribute additional
text to lexical search, embedding and reranking. The multimodal worker
still gets the original crop, even if no text is available. Enhanced
images, OCR experiments and context packets remain temporary.

## Checks beyond JSON Schema

On a nonzero producer exit, invalid receipt or `failed` status, do not
ingest any files. A failed receipt can be the only output. Apply the
following checks to complete and partial bundles.

1. **Admission.** Require a successful producer exit and validate the receipt
   and manifest independently. Reject malformed UTF-8, duplicate keys,
   unknown format versions, missing or unexpected files, links, unsafe
   paths and missing hashes. The local validator ignores Finder's
   `.DS_Store` only as a regular file with one hard link in the bundle
   root, `out/` or `out/pages/`. It never opens, copies or uploads that
   file. Never resolve remote references. Compute
   SHA-256 on the input before staging and again after parsing, and on
   exact manifest and PNG bytes. Compare to the expected job and receipt.
   Record the operator-approved provider and toolchain separately. Producer-supplied provenance is advisory.
2. **Coverage.** Independently count the PDF pages. Both counts and the page
   array must agree and page numbers must run from 1 through that count.
   Require at least one nonblank block. Check unique ordinal block IDs
   against array order. A continuation points backward to one preceding
   block of the same kind and cannot fork. This includes splits between
   columns or around figures and tables on the same page. Each fragment
   keeps its own text and box. Enforce the state and issue
   rules in [the instructions](../../python/fridica_scholar/p4/parse-pdf.md). Reject an all-blank document.
   A missing render, unparsed region, unknown grid or unreadable cell
   requires review. A complete receipt cannot mask those conditions.
3. **Images and boxes.** Verify each non-failed page has one unique PNG
   at the expected ordinal path. Inspect dimensions and enforce limits
   before decoding. Verify RGB, actual dimensions and the rotated page
   aspect ratio allowing one pixel of rounding. Require finite coordinates
   with `0 ≤ left < right ≤ width_pt` and the analogous vertical rule.
   Multiply x by `width_px / width_pt` and y by `height_px / height_pt`.
   Round the start down and the end up. Use the half-open pixel rectangle
   on the stored raster. A crop is a deterministic view of those bytes.
4. **Fidelity.** Validate table spans as a complete, non-overlapping grid
   with missing spans taken as 1. A missing equation transcription requires
   a math issue until both representations have valid attribute evidence.
   Preserve absent labels and captions as null. A
   figure description is generated interpretation and is never a quotation.
   Sample the rendered pages for reading order and transcription errors,
   especially small signs, legends and merged headers. A digest checks
   byte identity. Scientific accuracy needs independent review.
5. **Disposition.** Only complete validated parses may activate automatically.
   Quarantine partial results for targeted re-extraction or human correction
   into a new revision. Failed jobs record compact error codes. A corrected
   parse goes through the same checks. Keep the previous usable revision
   live during a retry of the same PDF.

The [example manifest](example/out/document.json) has eight blocks. Page 1
is 504 × 576 points and 1008 × 1152 pixels. `p1b4` is equation (1).
`p1b5` maps to pixels `[72, 416, 936, 636)`. In `p1b6`, row 3, column 3
is the string `0.65`. A search for the green bar should return the figure.
A search for the exact equatorial fraction should cite the cell. These
are targets for future evaluation.
