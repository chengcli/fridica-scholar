# PostgreSQL and access to article content

For independent accounts, use the [private library guide](../p5/accounts.md)
with a catalogue worker. The attachment routes below apply to the trusted
team workspace. Both modes use the same restricted PostgreSQL service.

The [P4 pilot](README.md) uses the same private Scholar API as the shared
library. The original PDF remains on the workstation. Accepted text, math,
tables, figure descriptions, layout, rendered pages and embeddings are
durable in PostgreSQL. Treat the database, dumps and exported job directories
as complete copies of the papers.

## Resolve an article UUID to its DOI

Use `paper_id` for the article. A paper keeps its UUID across reimports,
new PDF versions and model changes. A `parse_id` identifies a particular
parsed copy in its library. Every vector references that copy.

The unique keys on `scholar_paper_ids` associate a DOI with one paper UUID.
An explicit arXiv DOI qualifies for indexing. For example, Scholar stores
`10.48550/arXiv.2501.12345v2` as `10.48550/arxiv.2501.12345` and keeps
the revision separately. A bare arXiv ID can help identify the paper but
does not supply a DOI. When a journal DOI supersedes a preprint DOI, the
paper retains its UUID and arXiv identifier.

The DOI may be absent for a metadata record or older parse. Look it up with
`Library.paper(paper_id)["doi"]` on an authenticated library client.
Article status, worker completion and semantic search also report the pair.
An [automatic DOI lookup](../library.md#automatic-doi-lookup) only previews
a result. A confirmed sync stores it and makes the existing parse eligible
for the next worker poll.

For a database check, set the psql variable `paper_id` to the UUID and run

```sql
SELECT id AS paper_id, doi
FROM scholar_records
WHERE id = :'paper_id'::uuid;
```

For a current parse UUID, request `GET /v1/content/articles/{parse_id}/status`
with the library's reader or content curator token. The API checks the
library scope and returns `parse_id`, `paper_id`, `doi`, `embedding_eligible`
and `embedding_ready` alongside the attachment details.

## Enable on the server

Use the wheel and server from this checkout. Back up an existing library
before migration. The ordinary server runs migrations at startup. Without
`SCHOLAR_CONTENT_GRANTS`, no content routes are mounted. The existing
`SCHOLAR_TOKEN` and `SCHOLAR_AGENT_TOKEN` never authorize these routes.

Run `fridica-scholar db migrate` with `SCHOLAR_DATABASE_URL` set for the
schema owner. [Migration 0004](../../migrations/0004_semantic.sql) works
without extensions. Install [pgvector](https://github.com/pgvector/pgvector)
on the database host and enable it as an administrator for indexing and
vector search. The following example assumes the PostgreSQL 16 host in
the [Lightsail guide](../lightsail.md).

```sh
sudo apt-get install -y postgresql-16-pgvector
sudo -u postgres psql -X -v ON_ERROR_STOP=1 -d scholar -c 'CREATE EXTENSION IF NOT EXISTS vector'
sudo -u scholar env SCHOLAR_DATABASE_URL='postgresql://scholar@localhost/scholar?host=/var/run/postgresql' \
  /opt/fridica-scholar/venv/bin/fridica-scholar db migrate
```

### Separate the runtime from the owner

On a new Lightsail installation create a restricted API identity. Keep the
original owner for migrations and full backups. SQL statements in the API
filter by scope explicitly and set a transaction-local `scholar.scope`.
PostgreSQL row-level policies provide another check when the API role has
no ownership, superuser or `BYPASSRLS` rights.

```sh
sudo useradd --system --user-group --home-dir /nonexistent --shell /usr/sbin/nologin scholar_api
sudo -u postgres createuser --no-superuser --no-createdb --no-createrole scholar_api
sudo -u postgres psql -X -v ON_ERROR_STOP=1 -d scholar <<'SQL'
GRANT USAGE ON SCHEMA public TO scholar_api;
GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO scholar_api;
REVOKE INSERT, UPDATE, DELETE ON _sqlx_migrations FROM scholar_api;
REVOKE UPDATE, DELETE ON scholar_entity_ids FROM scholar_api;
REVOKE UPDATE, DELETE ON scholar_identity_corrections FROM scholar_api;
REVOKE DELETE ON scholar_byline_entries FROM scholar_api;
REVOKE INSERT, UPDATE, DELETE ON scholar_content_grants FROM scholar_api;
REVOKE ALL ON scholar_legacy_ownership FROM scholar_api;
REVOKE UPDATE, DELETE ON scholar_accounts FROM scholar_api;
REVOKE DELETE ON scholar_libraries FROM scholar_api;
GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO scholar_api;
SQL
```

These grants assume a dedicated Scholar database. Reapply the full block
after running the current migrations as owner, including for an existing
installation. When upgrading from 0004 also verify the trigger permissions
from [migration 0005](../../migrations/0005_byline_identity.sql).

```sql
GRANT SELECT, INSERT ON scholar_entity_ids TO scholar_api;
GRANT SELECT, INSERT, UPDATE ON scholar_byline_entries TO scholar_api;
GRANT EXECUTE ON FUNCTION scholar_byline_matches(scholar_byline_entries, text, text) TO scholar_api;
```

Use a systemd drop-in for `fridica-scholar.service` to select the runtime
account. The service manager reads the protected environment file. Leave
the backup unit under the original account.

```ini
[Service]
User=scholar_api
Environment="SCHOLAR_DATABASE_URL=postgresql://scholar_api@localhost/scholar?host=/var/run/postgresql"
ExecStart=
ExecStart=/opt/fridica-scholar/venv/bin/fridica-scholar serve --skip-migrations --listen 127.0.0.1:8710
```

`--skip-migrations` checks every applied version and checksum against the
running binary before accepting traffic. No workstation or GPU process needs
a database password or AWS access.

### Content grants

Each grant binds one distinct bearer token to a manager and library. Match
the exact `manager` and `library` strings in the export. Choose a separate
random value for each principal, for example with `openssl rand -hex 32`.
A content reader can read **all** accepted text and page images in that
library. Do not use the library as a scope if its papers have different
distribution permissions.

| Role | Actions | Client environment |
| --- | --- | --- |
| `curator` | Read, upload and delete article parses | `SCHOLAR_CONTENT_TOKEN` |
| `reader` | Search and retrieve current evidence | `SCHOLAR_CONTENT_TOKEN` |
| `worker` | Claim indexing work, read leased articles and submit vectors | `SCHOLAR_WORKER_TOKEN` |

Put the JSON array in the protected server environment. This example shows
the syntax for the Lightsail systemd `server.env` file. Replace the three
short placeholders before starting. The API rejects short or duplicate tokens.

```sh
SCHOLAR_CONTENT_GRANTS='[{"manager":"zotero","library":"groups/42","role":"curator","token":"CURATOR"},{"manager":"zotero","library":"groups/42","role":"reader","token":"READER"},{"manager":"zotero","library":"groups/42","role":"worker","token":"WORKER"}]'
```

Run `sudo systemctl daemon-reload` and `sudo systemctl restart fridica-scholar`
after changing the drop-in. To revoke or rotate a token, update the file
and restart the service. Give each client its own token and the private
`SCHOLAR_URL`. Keep endpoint logs private. Do not record queries, paths
with lease identifiers, credentials, page contents or vectors.

## Stored records and API lifecycle

1. **Reserve** with `POST /v1/content/uploads`. The server resolves the exact
   external parent in the authorized library. It checks the attachment
   version and any supplied paper UUID and DOI. A matching source and receipt
   reuse the current parse. Different bytes at the same version require
   resolution in the manager.
2. **Stage** exact bytes in `scholar_parts` using
   `PUT /v1/content/uploads/{id}/{page}/{part}`. JSON carries base64 of
   512 KiB chunks, numbered from zero. Page zero is the UTF-8 manifest.
   Page one onwards holds PNGs. Identical retries are safe. Requests retain
   the 1 MiB limit. Drafts expire after 24 hours and the next reservation
   in that scope collects expired drafts. A conflicting draft can be
   deleted by its ID.
3. **Activate** with `POST /v1/content/uploads/{id}/finish`. The API checks
   the predecessor, version, hashes, schema, block geometry, table grids,
   PNG decoding and coverage. Only the workstation can compare the original
   PDF bytes and physical page count. Limits include 1,000 pages, 50,000
   blocks, 16 MiB per artifact, 32 million pixels per page and 512 MiB
   per bundle. One transaction creates `scholar_units`, retires any prior
   parse, cancels competing drafts and marks the new `scholar_parses` row
   current. Metadata and history remain separate.
4. **Index** with `POST /v1/content/claim`. A worker advertises an encoder
   profile. The server hashes the profile and claims one current parse
   missing that generation. A fresh UUID fences each attempt. The same
   worker reads `GET /v1/content/jobs/{lease}/{page}`, submits batches of up
   to 128 vectors to `PUT /v1/content/jobs/{lease}/vectors` and calls
   `POST /v1/content/jobs/{lease}/finish`. Activity renews the lease.
   Expiry allows a new claim, discarding partial vectors. A different
   worker token, retired source or stale lease cannot publish results.
   Content readers and curators can poll `GET /v1/content/articles/{id}/status`
   for the current parse in their library. The companion verifies the parent
   and attachment keys and the source and manifest hashes. It records completion
   and removes local parse files and the exported job copy of the PDF only
   when `embedding_ready` confirms at least one complete, committed generation.
5. **Search** with `POST /v1/search/semantic`. A generation is ready only when
   every planned unit has one finite, normalized vector of the right width.
   `scholar_vectors` stores PostgreSQL `real[]` values keyed by scope, parse,
   profile and unit. The pilot uses exact cosine distance via pgvector casts
   on the eligible subset. Indexing pauses without the extension. Authorized
   lexical queries still work. Queries, query vectors and reranking scores
   stay outside the stored index. A reader can retrieve the current manifest
   or page from `GET /v1/content/articles/{id}/{page}`.
6. **Delete** one parse with `fridica-scholar delete PARSE_UUID` or
   `DELETE /v1/content/articles/{id}`. This removes its stored parts, units,
   generations and vectors. Retired parses remain inaccessible and stored
   until explicitly deleted by ID. Deleting a current parse does not reactivate
   a previous parse. Zotero deletions do not notify Scholar. Preserve parse
   IDs for retention management and apply deletions again after restoring
   older backups.

## Capacity and recovery

The initial Lightsail host has limited disk and memory. At 12 pages per
paper and 500 KiB per PNG, 1,000 papers use about 5.72 GiB for pages.
Allow extra space for staged uploads, manifests, vectors, multiple generations,
indexes, WAL and a full backup. Measure representative article sizes before
bulk ingestion. The pilot has no automatic disk quota or approximate index.

Provision the same extension on the recovery host and use the
[full recovery procedure](../lightsail.md#test-recovery). Restore under an
identity able to create the extension, reapply the runtime grants and check
the latest access and deletion records. Test both allowed and denied reads.
Verify an exact manifest digest, an image, a known table cell, a search hit
and re-embedding with a fresh profile while the PDF is offline.
