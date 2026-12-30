# fridica-scholar

Search NASA ADS and alphaXiv from Python, Rust or a terminal. Scholar can resolve
a paper identifier, follow citations and export a bibliography without Fridica,
a database or Docker. For persistent research, connect to one shared Scholar
API. The server keeps papers, author profiles and evidence in PostgreSQL. The
[Zotero plugin](plugins/zotero/README.md) can link selected items to researchers
and find joint publications without changing Zotero collections.

Read the [v0.6.0 release notes](docs/v0.6.0.md) for setup and upgrade
instructions or see the [project roadmap](docs/roadmap.md) for planned work.
This checkout also includes an opt-in [whole-article search pilot](docs/p4/README.md).
Export selected PDFs from Zotero, parse them with Codex CLI,
[Claude Code](docs/p4/README.md#choose-the-provider) or another producer,
and index text, equations, figures, tables and layout with a local model. The private server stores accepted articles and vectors in
PostgreSQL. Ordinary metadata sync continues to exclude PDFs.

After [setting up the plugin and content access](plugins/zotero/README.md#export-selected-pdfs),
connect to Scholar and choose **Export selected PDFs…**. Indexing accepts
published DOIs and explicit arXiv DOIs. For missing DOIs, Scholar checks
PostgreSQL first. During the scan it can automatically send a
[limited citation to Codex or Claude for web research](docs/library.md#automatic-doi-lookup)
and verify the result with Crossref or DataCite. The plugin checks the first
page and selects one matching PDF per paper. Confirm **Sync and export
checked PDFs** to save the metadata and DOI in Scholar. Zotero's DOI
field stays unchanged. Papers without a DOI can still sync metadata.

For one pending job, run `fridica-scholar import --allow-provider` if Codex
may process it. Add `--provider claude` to send it to Claude Code instead. For [a collection](plugins/zotero/README.md#batch-export-a-collection),
use `fridica-scholar import --batch "$BATCH" --allow-provider`. The plugin adds
`Indexed` to the parent after the database confirms the embedding. Use
`fridica-scholar semantic-search` for indexed papers and `fridica-scholar search`
for literature discovery.

## Private libraries

With matching builds from this checkout, [configure personal accounts](docs/p5/accounts.md).
Each user can connect Zotero and import [RIS files](docs/p5/accounts.md#save-and-organize-papers)
from other reference managers. Set `SCHOLAR_URL` and `SCHOLAR_LIBRARY_TOKEN`
on the workstation. Scholar saves personal notes, tags and sources separately
from the [shared DOI, ORCID and journal catalogue](docs/p5/catalogue.md).
Saving a DOI automatically reuses its [catalogue index](docs/p5/accounts.md#reuse-a-catalogue-index)
for the same embedding profile. Members who save that edition can read its
[full parsed document and rendered pages](docs/p5/accounts.md#read-a-shared-document)
and use visual reranking. Original PDF attachments and upload receipts stay private.

```sh
fridica-scholar import-ris references.ris --stream research
```

## Install

With Python 3.10 or newer, install the published package from
[PyPI](https://pypi.org/project/fridica-scholar/).

```sh
python -m venv .venv
source .venv/bin/activate
python -m pip install fridica-scholar
fridica-scholar --help
```

Version 0.7.0 includes article search. For the new Fridica library tools,
follow the [agent setup guide](docs/agent.md). To build from this checkout,
install a current stable Rust toolchain and run `python -m pip install .`.

For a prebuilt wheel, download the artifact for your platform from a successful
[CI run](https://github.com/chengcli/fridica-scholar/actions/workflows/ci.yml),
unzip it and run `python -m pip install *.whl` in the extracted directory.
For just the native CLI, use `cargo install --locked --path .`.

Set `ADS_TOKEN` for [NASA ADS](https://ui.adsabs.harvard.edu/user/settings/token)
or `ALPHAXIV_TOKEN` for [alphaXiv](https://www.alphaxiv.org/docs/mcp) in
the process environment. Keep credentials out of arguments and source files.
Search defaults to all configured providers. To restrict where a query is
sent, select one provider explicitly. alphaXiv discovery consumes account quota.

## Find and cite a paper

```sh
fridica-scholar search "moist convection on Jupiter" --limit 5
fridica-scholar search 'title:"Jupiter" AND title:"convection"' --provider ads
fridica-scholar resolve 2505.17213
fridica-scholar citations 10.3847/PSJ/adcc21 --limit 5
fridica-scholar references 2025PSJ.....6..109S --limit 5
fridica-scholar export 2025PSJ.....6..109S --format bibtex > references.bib
```

The CLI prints JSON except for `export`, which writes the bibliography itself.
The Python installation also supports `python -m fridica_scholar`.

```python
import fridica_scholar as scholar

results = scholar.search("moist convection on Jupiter", provider="all", limit=5)
for warning in results["warnings"]:
    print(warning)
for paper in results["papers"]:
    print(paper["year"], paper["title"], paper["sources"])

record = scholar.resolve("2505.17213")
bibcode = record["bibcode"]
citing = scholar.citations(bibcode, limit=5)
references = scholar.references(bibcode, limit=5)
print(scholar.export([bibcode], format="bibtex"))
```

- `search` accepts `ads` (alias `scix`), `alphaxiv` or `all`. It interleaves
  provider rankings, starting with ADS, and returns up to `limit` distinct
  hits (1–100). A failed provider produces a warning if another succeeds.
  Total failure raises a Python `RuntimeError` or exits the CLI with status 1.
- Scholar matches records by normalized DOI, ADS bibcode, version-independent
  arXiv ID or alphaXiv handle. When no identifier is comparable, it requires
  matching title, authors and year. Published ADS metadata takes precedence
  over a matching preprint. Both sources and the alphaXiv preview are retained.
- alphaXiv discovery supplies ranked text. Missing fields are null or empty.
  `alphaxiv_text` is a preview. Use the full paper to verify scientific claims.
- `resolve`, `citations`, `references` and `export` use ADS. The first three
  accept a DOI, arXiv ID or ADS bibcode. Citation and reference queries return
  `numFound` and `docs`. Export takes 1–2000 ADS bibcodes.

For provider-specific operations, `call` accepts an object of named arguments.
ADS returns its tool data. alphaXiv returns an MCP result with `content` and any
structured content supplied by the service.

```sh
fridica-scholar call ads get_metrics '{"bibcodes":["2025PSJ.....6..109S"]}'
```

Search and retrieval never edit a library. **Explicit ADS calls to
`manage_documents` and `add_documents_by_query` can change your online
library.** Standalone calls execute directly under your account. The alphaXiv
adapter allows only the eight research operations listed in
[src/alphaxiv/mod.rs](src/alphaxiv/mod.rs). The ADS catalog is in
[src/scix/mod.rs](src/scix/mod.rs).

## Share a library

[Connect to an existing library](docs/library.md#connect-a-workstation) using
its private HTTPS URL and a token. A Mac or Linux client needs no PostgreSQL
installation. To host a library, follow the [AWS Lightsail guide](docs/lightsail.md)
to run Scholar and PostgreSQL together on Ubuntu. The optional
[Fridica integration](docs/agent.md) lets an agent search this library,
trace confirmed papers and propose authorships for curator review.

With `SCHOLAR_URL` and a curator's `SCHOLAR_TOKEN` configured, verify the
connection with `fridica-scholar health`. Then save a selected search result
explicitly and find papers by confirmed authors.

```python
import fridica_scholar as scholar

library = scholar.Library()
hits = scholar.search("Jupiter convection", provider="ads", limit=5)
paper = library.import_paper(hits["papers"][0])
print(paper["id"], paper["title"])

authors = library.authors()
for author in authors:
    print(author["id"], author["name"], author["orcid"])
```

An imported name never confirms someone's identity. To link people by hand,
install the [Zotero plugin](plugins/zotero/README.md) and use **Tools → Scholar
authors…**. The [library guide](docs/library.md) covers the same workflow from
Python, API permissions, sync conflicts, backups and restoration.

## Discover publications and explore a timeline

After confirming a paper, select one profile in Zotero and choose **Review
suggestions**. Scholar checks saved bylines, aliases and identifiers and
explains each match. **Trajectory** groups confirmed papers by year, shows
newly observed topics and recurring collaborators, and separates documented
affiliations from institutions on papers.

Local matching runs without an external account. An optional **Search
OpenAlex…** action retrieves recent works after confirmation. Read the
[discovery guide](docs/discovery.md) for the Python workflow, ranking rules,
OpenAlex configuration and upgrade instructions.

With a matching service and client from this checkout, use `db.inventory()`
to check coverage. The [P5 database curation guide](docs/p5/README.md)
explains how to verify identities. Use `db.byline_candidates(entry_id)`
to [compare authors who share a name](docs/p5/identity.md#compare-candidates-for-one-entry)
without linking the paper. Curators can [preview, apply and reverse
identity corrections](docs/p5/corrections.md). On the database host,
use [`fridica-scholar db integrity`](docs/p5/integrity.md) to compare
the trusted records before and after a sync, upgrade or restore.
Use `db.evolution(author_id)` to follow saved citations. The
[P6 history guide](docs/p6/README.md#try-the-local-view) shows how to
distinguish the author's work from other papers in the graph.

## Local website

Run `fridica-scholar web --help` for [local search and the processing
dashboard](docs/p6/website.md#start-the-local-website). Search returns up to
50 ranked papers. Select a paper on the left to read database excerpts,
figures and tables on the right. Attach the
review companion to correct flagged regions and follow repairs through
indexing. Guest search requires a separately approved collection.
Curators can also [resume a discovery scan](docs/p6/README.md#p61--expand-the-evidence).

## Rust and Fridica

Use the `sdk` feature with default features disabled for discovery from a Tokio
runtime. The independent `server` feature exposes `knowledge::Store` and the
authenticated Axum API. The default build enables both the CLI and server.

```rust
use fridica_scholar::{search, SearchResults};

async fn find_papers() -> anyhow::Result<SearchResults> {
    search("moist convection on Jupiter", "all", 5).await
}
```

The `alphaxiv` and `scix` features can also be enabled separately. Each module
offers `call`, `probe` and a stdio MCP server. The companion `fridica-agent`
adapters keep their existing feature names, worker executables, registration
and approval policy. The separate `hosted-mcp-bridge` crate supplies transport
to alphaXiv and Jira. It depends on neither Scholar nor Fridica.

Scholar builds independently. The [agent](https://github.com/chengcli/fridica-agent)
can pin both crates to the same Git revision until registry releases are available.

## Development

See [CI and releases](docs/releases.md) for local checks, downloadable
artifacts, release labels and the manual PyPI workflow.

Rust integration tests use local HTTP servers. The Python tests run against an
installed wheel and remove provider credentials. No account is needed.
The [integration checks](docs/library.md#integration-tests) also exercise
PostgreSQL, backup and restore, the Python client, Zotero and the MCP server.

```sh
cargo fmt --all --check
cargo clippy --workspace --all-targets --all-features --locked -- -D warnings
cargo test --workspace --all-features --locked
python -m pip install 'maturin>=1.9.4,<2'
maturin build --release --locked --out dist
maturin sdist --out dist
python -m pip install --force-reinstall --no-deps dist/*.whl
python -m unittest discover -s tests -p test_python.py -v
```
