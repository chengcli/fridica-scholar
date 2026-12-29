# Private libraries on one Scholar service

This checkout supports independent users on one PostgreSQL database. Each
account has one private library, any number of reference manager connections
and an optional read-only agent credential. The [catalogue](catalogue.md)
keeps one article UUID per normalized DOI. A saved entry has a different
UUID in every library. Use the entry UUID for edits and search results,
the article UUID for bibliographic identity and the parse UUID for evidence.

## Configure the server

Use matching builds from this checkout on the server, workers and clients.
Use PostgreSQL 15 or later with the [restricted runtime role](../p4/storage.md#separate-the-runtime-from-the-owner).
Apply the embedded migrations as the schema owner and then apply the grants
in that guide. Run the API as the restricted role with `serve --skip-migrations`.
Enable pgvector for embedding. Keep PostgreSQL private.

Generate each account ID once with `python -c 'import uuid; print(uuid.uuid4())'`
and each token separately with `openssl rand -hex 32`. Store the configuration
in the service's protected environment file. Replace all placeholder values.
The following example enables two accounts and one worker.

```sh
SCHOLAR_TOKEN="<operator-curator-token>"
SCHOLAR_ACCOUNTS='[{"id":"<alice-uuid>","token":"<alice-token>","agent_token":"<alice-reader-token>"},{"id":"<bob-uuid>","token":"<bob-token>"}]'
SCHOLAR_CONTENT_GRANTS='[{"manager":"scholar","library":"catalogue","role":"worker","token":"<worker-token>"}]'
```

- Give each user only their personal token. `SCHOLAR_TOKEN` on the server
  is the trusted curator credential. It can publish verified catalogue
  records and access the original team workspace. Reserve it for operators.
- Account IDs are independent of ORCIDs. The server provisions missing
  accounts and libraries on startup. Keep the UUID stable when rotating a
  token. Remove the credential and restart all API instances to revoke it.
  Never reassign a former user's account UUID.
- The worker uses only `SCHOLAR_WORKER_TOKEN` and the usual
  [embedding worker](../p4/README.md) command. Its dedicated catalogue grant
  lets it claim eligible articles across libraries. It can fetch evidence
  only through its live job leases.
- Use `fridica-scholar-mcp --private --semantic` with `SCHOLAR_URL` and
  the account's **read-only** token in `SCHOLAR_AGENT_TOKEN`. Omit
  `--semantic` for metadata only. Personal agents cannot curate identities,
  change memberships or use team-wide discovery tools.

## Save and organize papers

Set `SCHOLAR_URL` and `SCHOLAR_LIBRARY_TOKEN` in your client environment.
For [Zotero](../../plugins/zotero/README.md#use-a-private-scholar-library)
use the same personal token in the plugin. For another manager, export an
RIS file and keep the stream name stable. Increase the source version for
a changed export.

```sh
fridica-scholar health
fridica-scholar import-ris references.ris --stream research --version 1
```

RIS import can send citation fields to the [DOI lookup service](../library.md#automatic-doi-lookup)
for missing DOIs. Use `--no-doi-lookup` to disable that step. An unresolved
source stays private. If a later update supplies a DOI already in this
library, the matching entry keeps both sources and their private labels.

```python
from fridica_scholar import Library

db = Library()
print(db.me())
paper = db.import_paper({"doi": "10.1000/example", "title": "Example"})
print(paper["id"], paper["article_id"])
updated = db.update_paper(
    paper["id"], expected_revision=paper["revision"],
    tags=["reading"], notes="Check the methods."
)
print(db.papers(tag="reading"))
```

`external_items` contains only your own connections. Each has a `source_id`,
a `connection_id`, the manager's key and version, and a Scholar revision.
Call `db.detach_source(source_id)` to disconnect one copy or
`db.remove_paper(paper["id"])` to remove your saved entry. Removal hides
the entry and detaches all sources. It preserves a tombstone and private
edits for explicit recovery with `db.import_paper(record, restore=True)`.
A stale replay cannot undo removal. Removing an entry does not erase the
catalogue identity or revoke another library's independent grant.

## Connect a different manager

Submit a JSON record with `POST /v1/papers` or `Library.import_paper`.
For a connector, include `external` with `manager`, `library`, `key` and
a nonnegative integer `version`. Use stable, local identifiers. Optional
`tags` and `collections` belong to that source. A source can report an
ordered `contributors` list, `journal` and `issns` without changing verified
facts. Source revisions and library edit revisions are separate.

For a matched PDF, save the following fields to a local JSON file. Use the
returned entry UUID, normalized DOI, the saved source keys and the file's
own revision. Check that the file describes the article before offering it.

```json
{
  "manager": "endnote", "library": "research", "key": "ref42",
  "paper_id": "<entry-uuid>", "doi": "10.1000/example",
  "attachment_key": "file1", "version": 1
}
```

```sh
fridica-scholar import-pdf paper.pdf extraction --source source.json --allow-provider
```

Only use `--allow-provider` when the configured parser may process this
file. The client checks for an eligible index before parsing. It returns
`ready`, `wait` or `embedding` when no extraction is needed. A `parse`
reservation lasts five minutes and the active companion renews it. Repeat
the command to check progress. Use `--refresh` to request a replacement,
with a new file version for changed bytes. Manually supplied files stay
under your control. Zotero uses the managed job and cleanup workflow.
Set `SCHOLAR_EMBEDDING_PROFILE_ID` to require a specific worker profile
in the companion. Set the same target on the server for Zotero previews
with the following schema-owner query. When neither a target nor a profile
on the original upload receipt is available, any ready generation on the
current parse satisfies the availability check.

```sql
UPDATE scholar_libraries SET default_profile_id=:'profile_id'
WHERE account_id=:'account_id';
```

## Publish catalogue facts

An import reserves a DOI and keeps bibliographic claims private. Only a
curator may promote verified facts. With the curator token, call
`Library.curate_article(record)` or `POST /v1/catalogue/articles`. Supply
`doi`, `title`, `evidence` and `expected_revision` (zero initially).
Optional fields include `year`, `author_orcids` in order, `preprint_doi`,
`citation_dois` and `journal` with `title`, `issn_l`, `issns` and `publisher`.
Verify the registration and journal assignment first. ORCIDs must resolve
to curated profiles. Personal source positions retain provisional UUIDs.

Use `db.catalogue_article(doi)` to read approved facts without saving
an entry. Browse the verified base separately from your saved entries with
`db.catalogue(text="clouds", issn="0036-8075")` or
`db.catalogue(orcid="0000-0002-1825-0097")`. The corresponding
`POST /v1/catalogue/query` accepts any combination of those filters, plus
`limit` and `offset`. The lookup returns 404 for unreviewed and unknown DOIs alike.
A private library can still display and search its own pending claims.
Lists of papers, author profiles, citation edges, bylines, events and
inventory counts are scoped to the requesting account.

## Reuse a catalogue index

Under [migration 0011](../../migrations/0011_shared_indexes.sql), saving
the same normalized DOI in another library makes its catalogue index
searchable immediately. This works across reference managers, including
when the second user saves only a DOI. A preprint and a journal edition
with different DOIs keep independent indexes.

For each edition, the first upload reserves a single slot. Other clients
wait for that parse. Each embedding profile needs one ready generation.
An existing parse can serve another profile without a new PDF import.
Only the contributing library may explicitly refresh the default parse.
Removing an entry ends that library's access and leaves the index available
to the other libraries that saved the DOI.

## Read a shared document

[Migration 0012](../../migrations/0012_catalogue_documents.sql) extends
catalogue reuse to the full parsed JSON and every rendered PNG, including
existing catalogue indexes. A user or their read-only agent can read these
artifacts after saving the DOI. Visual reranking can use the same pages.
The owner can still restrict a copy to a private scope or a specific group.

With a personal token, use the saved entry's `id` to resolve its current
parse. Search evidence also carries a `parse_id`. Use that exact ID when
following a citation so its page numbers refer to the matching revision.

```python
from fridica_scholar.semantic import SemanticLibrary

db = SemanticLibrary(private=True)
parse_id = db.current_parse(saved_item["id"])
document = db.parsed_document(parse_id)
first_page_png = db.rendered_page(parse_id, 1)
```

The HTTP equivalents are `GET /v1/library/content/items/{item_id}` and
`GET /v1/library/content/articles/{parse_id}/{page}`. The latter returns
base64 in `data`. Page zero is the full document. Positive page numbers
select PNGs. Each read checks current access. A removed entry, an unrelated
library's item ID or an unavailable parse returns 404.

The document preserves its source SHA-256, producer details, block locations
and uncertainty annotations. The original PDF, manager keys, library notes,
collections, tags and upload receipts remain private. Anyone with access to
the edition can see markings or download notices printed on the pages.
Use a private override before processing sensitive or annotated copies.

## Publish previously private indexes

The upgrade preserves existing private indexes and in-flight reservations
with a per-library override. To make a library's ready indexes available
to other members, confirm the contributor's approval to share the full
document and page images. Stop uploads and workers. As the schema owner, supply the
owning library UUID as the psql variable `library_id` and rehearse with
rollback.

```sql
BEGIN;
\i docs/p5/publish_indexes.sql
SELECT * FROM pg_temp.scholar_publish_indexes(:'library_id');
ROLLBACK;
```

Inspect the returned article and parse IDs before repeating with a commit.
The [publication helper](publish_indexes.sql) moves current ready indexes
in place. It preserves the original private receipts, parse UUIDs, pages
and vectors. It skips conflicting scopes, pending jobs, inactive memberships
and indexes with dependent grants. Repeat runs leave published rows alone.
An index transferred from the original trusted workspace with the current
adoption helpers goes directly into the catalogue.

## Authorize reuse

To keep a sensitive or annotated copy out of the common index, set a
private override **before** requesting processing. Use the owning
library's UUID as both `library_id` and `reuse_scope`.

```sql
INSERT INTO scholar_content_grants(library_id,article_id,reuse_scope)
VALUES (:'library_id', :'article_id', :'library_id');
```

The article UUID is reserved for automatic catalogue reuse. Explicit
sharing groups can restrict access to the group. Grants cover the full
parsed document and page images as well as the index.

To let a reader reuse an existing owner's private index, set the following
psql variables to verified UUIDs. Use the owner's library UUID as the scope
only when the owner has authorized reuse of that article, including future
revisions. The reader must save the article in their own library.

```sql
INSERT INTO scholar_content_grants(library_id,article_id,reuse_scope,can_upload)
VALUES (:'reader_library', :'article_id', :'owner_library', false);
```

For a new shared edition, assign the same fresh group UUID to each
participating library's `reuse_scope` before processing. Set
`can_upload=true` only for approved contributors. Each library can use
one scope at a time per article. Set `expires_at` to limit the duration
or revoke the grant immediately.

```sql
UPDATE scholar_content_grants SET revoked_at=now()
WHERE library_id=:'reader_library' AND article_id=:'article_id';
```

Revocation or expiration restores the independent private scope. Deleting
an override rejoins the default catalogue. Revocation cannot recall data
already downloaded. Workers reject stale attempts and publish only after
checking all expected vectors. Search keeps the last ready generation
for each profile available while a replacement is incomplete.

## Upgrade a trusted workspace

1. Stop writes and workers. Rehearse on a restored copy with matching
   clients and the schema owner. Apply `fridica-scholar db migrate` and
   the runtime grants. Provision accounts by starting the service, then
   stop it before transferring data.
2. Verify the account and each external library independently. A team
   library can have only one adoption target. Leave mixed or unknown
   ownership in the trusted workspace. A migration alone grants no
   account access to old manager records.
3. In a schema-owner psql session, supply `account_id`, `manager` and
   `external_library` as variables. Inspect the counts in a transaction.
   Roll back to rehearse. Commit only the verified assignment.

   ```sql
   BEGIN;
   \i docs/p5/adopt_library.sql
   SELECT * FROM pg_temp.scholar_adopt_library(
       :'account_id', :'manager', :'external_library');
   ROLLBACK;
   ```

4. For multiple files, [transfer indexes in batches](#transfer-indexes-in-batches).
   For a single verified current file, use [the parse transfer helper](adopt_parse.sql)
   with the destination library and entry, original parse UUID, DOI, file
   key, file version and SHA-256. Keep the service stopped. It copies
   pages and vectors inside the transaction and removes the old parse
   after inserting the new records. Budget for temporary disk usage.
   Compare parse IDs, profile counts, pages and vector coverage.
5. Restart the API and worker. Test two independent tokens, a revoked grant,
   a stale source and a restored backup before admitting users. Reapply
   revocations made after the backup before enabling reads. Never roll back
   to an API without library isolation while personal clients are connected.

The [metadata helper](adopt_library.sql) preserves existing trusted records,
copies assigned snapshots and preserves matching byline UUIDs. It will not
assign the same manager library twice. The trusted workspace and personal
libraries have separate access rules after adoption.

## Transfer indexes in batches

After assigning the manager library, build a private JSON array of
independently verified files. Include the original `parse_id`, normalized
`doi`, `parent_key`, `attachment_key`, attachment `version` and
`source_sha256` for each. Check the original file against its saved
receipt. Keep the original identifiers and hash if the manager has
replaced the file. Hold any unverified replacement for inspection.

Set the psql variables from the assignment above and supply the JSON
array as `manifest`. Use a schema-owner session with `ON_ERROR_STOP` on.

```sql
BEGIN;
\i docs/p5/adopt_parse.sql
\i docs/p5/adopt_batch.sql
SELECT * FROM pg_temp.scholar_adopt_batch(
    :'account_id', :'manager', :'external_library', :'manifest'::jsonb, 'copy');
ROLLBACK;
```

Rehearse with rollback. Inspect each outcome before committing a real
transfer. The [batch helper](adopt_batch.sql) checks ownership, source
and DOI mappings, receipts, page parts and complete vector generations.
It leaves ambiguous, incomplete and conflicting rows alone.

- `copy` keeps the trusted index available while a client finishes a
  batch. Allow disk space for both copies. Run again with a fresh
  manifest for indexes that finished later. No ongoing sync is enabled.
- `finalize` retires the trusted copy after comparing the saved artifacts
  against the original. Stop writers and workers first. Check private
  reads and search before retiring any original.
- `move` transfers an index and removes its original in one transaction.
  Use it only with ingestion and workers stopped for the entire cutover.

## Retire stored content

Removing a private entry revokes that membership immediately. Retention
is operator-managed. After the applicable retention period, stop the API
and workers, load [the purge helper](purge_content.sql) in a schema-owner
psql session and call `pg_temp.scholar_purge_content(article_id, reuse_scope)`
with the verified UUIDs. Rehearse with rollback before committing. The
helper refuses active grants, private memberships and live leases. It
deletes the selected parses, receipts, pages and generations. Other scopes,
catalogue identities and the private removal history remain. Apply the
same retention decisions to stored backups and restores.

### Keep an adopted trusted library in sync

For an ongoing trusted import, the optional owner-operated timer copies new
completed indexes to the catalogue. Enable it only when **all future audited
imports in that manager library are authorized for sharing**. Private clients
already use the account API directly. Keep mixed ownership, restricted files
or a library requiring individual approval on the reviewed manifest workflow.

Use the same owner connection as the initial transfer. First rehearse against
the existing account assignment. The script rolls back unless explicitly
given `apply=true`.

```sh
psql -Xqw -v account_id="$ACCOUNT_ID" -v manager=zotero \
  -v external_library="$EXTERNAL_LIBRARY" -v apply=false \
  -f docs/p5/sync_catalogue.psql
```

The script locks the assignment, checks the attachment, source metadata,
DOI, grants, reservations, completeness and configured profile, and calls
the checked batch transfer in copy mode. A missing private source and its
index commit together. A removed item, changed source or competing index
stays untouched. The script copies at most ten articles per run. Already
shared DOIs are skipped. The trusted originals stay available.

To schedule the check on a systemd user host, install the four SQL helpers
(`adopt_library.sql`, `adopt_parse.sql`, `adopt_batch.sql`, `sync_catalogue.sql`)
and `sync_catalogue.psql` under
`~/.local/share/fridica-scholar/p4/catalogue-sync/`. Use a private
`config/catalogue-sync.env` in the same p4 directory with `ACCOUNT_ID`,
`MANAGER`, `EXTERNAL_LIBRARY` and libpq connection settings such as
`PGSERVICE` and `PGPASSFILE`. Protect these files and the SQL directory from
other users. Install both `deploy/worker/fridica-scholar-catalogue-sync.*`
units in `~/.config/systemd/user/` and start the timer.

```sh
systemctl --user daemon-reload
systemctl --user enable --now fridica-scholar-catalogue-sync.timer
journalctl --user -u fridica-scholar-catalogue-sync.service
```

Investigate recurring `conflict`, `ambiguous`, `invalid` or `deferred`
outcomes before changing an assignment. Disable the timer before an
ownership change or finalizing a legacy transfer.
