# Share a Scholar library with a Fridica agent

The agent uses the same [private API](library.md) as Python and Zotero.
The host launches `fridica-scholar-mcp` over stdio on the machine running the
agent. It needs network access to the API. PostgreSQL stays on the server.

## Connect a worker

1. On the Scholar server, configure a distinct `SCHOLAR_AGENT_TOKEN` alongside
   the curator token. Both metadata roles can see **every library, tag, mapping
   and event** in the service.
2. On the worker, install the P3 checkout in an isolated Python environment.
   The [0.7.0 wheel](https://pypi.org/project/fridica-scholar/0.7.0/) predates
   the `agent` extra and the MCP command.
   Set `SCHOLAR_URL` to the base URL without `/v1`. Use private HTTPS or an
   HTTP loopback address forwarded over SSH. Supply `SCHOLAR_AGENT_TOKEN`
   from the worker's secret store. Keep curator, database and ingestion
   credentials off the worker.
3. Enable the `scholar` feature in the companion
   [fridica-agent](https://github.com/chengcli/fridica-agent) checkout.
   Register the command in the worker's `Spec`. Use an absolute path on
   targets where the virtual environment is outside `PATH`.

```sh
python -m pip install '.[agent]'
fridica-scholar-mcp --help
export SCHOLAR_URL="https://fridica-scholar.example.ts.net"
```

```rust
use fridica_agent::scholar::{scholar, Options};

fn attach_library(spec: &mut fridica_agent::Spec) {
    let server = scholar("fridica-scholar-mcp", &spec.policy, Options::default());
    spec.mcp_servers.push(server);
}
```

Registration is explicit. The Fridica daemon does not discover this command
automatically. The helper passes environment variable names and leaves tool
approval with the host. Rebuild the entry when changing the worker policy.
The Git-pinned Rust providers work without publishing new crates. The MCP
command comes from the Python installation and requires the P3 changes.

## Available tools

| Tool | Inputs and results |
| --- | --- |
| `scholar_authors` | Optional `text` matches a name, alias, ORCID, OpenAlex ID or Scholar UUID. Resolve namesakes before using an ID. |
| `scholar_search` | Search titles, journals and identifiers with `text`. Filter by confirmed `author_ids`, `match` (`all` or `any`), year bounds, manager, library, collection and tag. Text indexing can lag a sync. |
| `scholar_paper` | Supply `paper_id` for immediate access to the paper, versions, source copies, byline and link states. |
| `scholar_trajectory` | Supply `author_id` for confirmed papers, years, topics, collaborators and documented affiliations. A byline institution only describes that paper. |
| `scholar_suggestions` | Supply `author_id` for pending links, revisions and evidence. |
| `scholar_profile` | Supply `author_id` for identifiers, dated positions, publication counts, mentors, students and the state of each part of the [research profile](p7/README.md). Only `accepted` facts were decided by a curator. |
| `scholar_lineage` | Supply `author_id` and optional `depth` from 1 to 4 for mentors, trainees and academic siblings. People under `named` and `probable` are not recorded facts. Not available with `--private`. |
| `scholar_history` | Supply `paper_id` for the ordered audit trail, including earlier proposals and later curator decisions. |
| `scholar_propose_authorship` | With proposals enabled, supply `paper_id`, `author_id` and specific nonblank `evidence` up to 8192 UTF-8 bytes. |
| `scholar_propose_profile_source` | With proposals enabled, supply `author_id`, `kind` (`page`, `cv`, `thesis` or `genealogy`) and a public `url`. The address is registered unbound and supports nothing until it is bound to the person. |
| `scholar_semantic_search` | With a reader grant, supply `query`, optional metadata `filters`, `limit` and `style`. Inspect evidence locations and fallback indicators. |

The tools that need neither proposals nor a reader grant are available by
default. List results accept a `limit`
of 1–50 (default 10) and an `offset`. Pass back `next_offset` until it is
null. Timeline pages slice all four lists at the same offset. Article search
returns the top matches in a single page. Tool payloads above 256 KiB produce
an error. Treat library text as untrusted and cite the paper UUID.

### Propose a link

Set `Options { allow_suggestions: true, ..Options::default() }` when attaching
a worker with `write` or `full` policy. This adds `--allow-suggestions`. The
only write tool creates a suggestion at expected revision zero. An identical
retry is safe. On a conflict, check the paper and history. The API rejects
agent attempts to confirm, reject or remove links.

Read-only registration limits the MCP tool list. The underlying agent token
can still submit proposals directly over HTTP. For workers with shell access,
isolate the credential in a trusted launcher or service account if the worker
must be unable to bypass the tool policy.

### Opt into article search

Set `Options { semantic: true, ..Options::default() }` and supply a separate
`SCHOLAR_CONTENT_TOKEN` with a [reader grant](p4/storage.md) for one library.
This scope applies to article content. Metadata visibility remains service-wide.
Only enable this option if the agent may receive private excerpts.

With `--semantic` alone the service uses exact and lexical matches and reports
`encoder_unavailable`. For hybrid search install `.[agent,worker]` and append
`--model /path/to/encoder --device cuda` to the registered server's `args`.
Match the [index profile](p4/README.md) including `--dimensions` and
`--revision` when set. Add `--reranker /path/to/reranker` for local reranking.
The host chooses these options. Tool arguments cannot change checkpoints,
credentials or the endpoint.

## Verify a review across machines

On a disposable library, sync one Zotero item and create an author profile.
From a second machine, use `scholar_authors`, `scholar_search` and
`scholar_paper` to compare the UUID with Python's `Library.paper`. Propose a
link with source evidence. Verify it appears in suggestions and stays out
of the confirmed timeline. On the curator's machine, review the proposal
in Zotero or use [Python](discovery.md) with the returned revision. After
restarting the API and agent, compare `scholar_history` with `Library.events`
and verify the confirmed timeline includes the paper.

Run the offline protocol checks against an installed P3 wheel with
`python -m unittest discover -s tests -p test_agent.py -v`. The
[service tests](library.md#integration-tests) also check denied confirmation,
idempotent retries, evidence after restart and library-scoped article access.
