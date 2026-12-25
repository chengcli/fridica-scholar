# Fridica Scholar for Zotero

Use a shared Scholar service to maintain author identities and find publications
in a personal or group library. The plugin targets Zotero Desktop 8–10. It reads
your selection and can select items in Zotero. After an approved PDF export,
it adds the `Indexed` tag to the parent paper. Creators, collections, existing
tags and original attachments stay intact.

## Install and connect

1. Obtain the [shared service URL](../../docs/library.md#connect-a-workstation)
   and a curator token. Connect to the private network or open the SSH tunnel.
   PostgreSQL runs on the server.
2. Download the XPI from [GitHub releases](https://github.com/chengcli/fridica-scholar/releases)
   or build it from the repository root with `python3 plugins/zotero/build.py`.
3. In Zotero, open **Tools → Plugins**. In the gear menu, choose **Install Plugin
   From File…** and select `fridica-scholar-zotero.xpi`.
4. Open **Tools → Scholar authors…**. Enter the private HTTPS base URL
   without `/v1` (or the loopback URL for an SSH tunnel), paste the service's
   `SCHOLAR_TOKEN` and choose **Connect**. Connecting reads the author list.
   Syncing items requires a separate action.

The default URL is `http://127.0.0.1:8710`. Use HTTPS for a remote service.
The plugin rejects redirects, omits cookies and keeps the token in memory until
you disconnect, disable the plugin or quit Zotero. Closing the panel preserves
the connection. Choose **Disconnect** before changing the server.

Zotero requires an update URL. Its plugin manager checks the repository's
[update manifest](updates.json) on the main branch via raw.githubusercontent.com.
The initial manifest advertises no upgrades. The Scholar token is only used
for Scholar API calls. Updates can be installed manually from a newer XPI.

## Link authors to papers

1. Select one or more regular items in a single Zotero library. Right-click and
   choose **Link to Scholar author…**. Attachments, notes and trashed items are
   excluded.
2. Review the titles and choose **Sync selection**. The list now shows each
   Scholar paper once, with its confirmed authors. Sync again after changing
   Zotero metadata or to refresh the current links.
3. Search by name, alias, ORCID, OpenAlex ID or Scholar ID. Check one or more
   people. The identifiers distinguish people with the same name. Hover to see
   the full ID. Checked authors stay visible when you search for another name.
   **Create author…** adds and checks a new identity. To change a profile,
   check only that person and choose **Edit checked author…**. Enter aliases
   one per line. **Refresh authors** reloads profiles and discards unsaved edits.
4. Choose **Link** or **Unlink** and confirm. This changes every checked identity
   on every synced paper. **Clear** resets the checked authors and search text.

Links and profiles use revisions to catch conflicting edits. If a batch stops,
earlier changes can remain saved. Re-sync the selection or refresh authors and
review the latest state before trying again.

## Export selected PDFs

1. Select regular parent items in one library and open **Tools → Scholar
   authors…**. Connect to the Scholar server you will use for import.
2. Choose **Export selected PDFs…** and check individual attachments. Review
   the parent title, attachment title, filename and key to distinguish the
   article from preprints and supplements. Only stored PDFs already available
   locally appear. The plugin skips linked files and never requests a download.
3. Choose **Sync and export checked PDFs** and confirm. The plugin sends
   [metadata](#metadata-sent-to-scholar) once per parent with a checked PDF.
   You can skip **Sync selection**. After all parents sync, the plugin creates
   a private `fridica-scholar-jobs/scholar-<uuid>` folder inside your Zotero
   profile for each PDF. It saves the copy as `input.pdf` and the Zotero
   identifiers and attachment versions in `source.json`. The panel shows
   each job path.
4. Keep Zotero open and enable its local API for account and group libraries.
   Follow [companion setup](../../docs/p4/README.md#parse-and-upload).
   Set `SCHOLAR_URL` and the library's **content curator** token in
   `SCHOLAR_CONTENT_TOKEN` in the terminal. The plugin uses a separate
   metadata token. Check that an [embedding worker](../../docs/p4/README.md#embed-every-page-locally)
   is available or run one after upload.
5. With one pending job, run the command below only if the Codex provider
   may receive the article and Scholar may store the parse and page images.
   If more than one job is pending, supply one quoted job path after `import`.

```sh
fridica-scholar import --allow-provider
```

If a sync fails or you decline a conflict prompt, the plugin creates no jobs
for that batch. Earlier metadata updates may already be saved. Resolve the
issue, review the checked PDFs and retry.

While disconnected, **Export local copies only** creates jobs without
sending metadata. Before importing those jobs, connect and use **Sync
selection** on the parent papers.

The plugin checks for completion every five seconds and on restart. Once
the database confirms a complete embedding, the plugin verifies the current
attachment and PDF before adding **Indexed** to the editable parent.
Existing tags are preserved. Sync the selection again to update tag filters
in Scholar. If the attachment changes, export a fresh copy.

The companion waits up to 15 minutes after upload. If the worker is still
busy, run `fridica-scholar import` again to reuse the validated parse.
After indexing, the companion removes the verified parse, page images and
exported `input.pdf` copy. Your original Zotero attachment is unchanged.
The binding and indexing receipt stay in the private job folder. Keep that
folder until Zotero adds **Indexed**.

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

Both **Sync selection** and **Sync and export checked PDFs** send the same
fields. Each request includes a title, available year, journal, DOI and explicitly
labelled arXiv or bibcode values in Extra. It also sends names from creators
whose role is author, the item's key, version, UTC modification timestamp,
collection keys and tag names. Scholar uses these names for local suggestions.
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
Sync two papers with one shared tag, link both authors to the first paper and
one author to the second. AND should find one paper and OR should find two.
Check that the tag and year filters narrow the result, the selection opens in
Zotero, unlinking updates the next search and native collection membership
stays unchanged. Disable the plugin and verify that both menu commands disappear.

For a batch check, select two new papers with stored PDFs and a third with a
linked PDF. Connect and open **Export selected PDFs…**. Only the two stored
PDFs should appear, both unchecked. Check both, cancel once, then choose
**Sync and export checked PDFs** and confirm. Verify that both parent papers
are in Scholar and the third is absent. Check that each copy matches the
chosen file and the binding contains no path or token.
Check that export requires no folder selection. Import a test bundle and
verify the tags remain unchanged before the worker starts. After it finishes,
verify **Indexed** is the only new tag, the original PDF is intact and the
exported copy and bundle have been removed.

The plugin uses Zotero's [bootstrap and localization
APIs](https://www.zotero.org/support/dev/zotero_7_for_developers) and
[Zotero 8 menu API](https://www.zotero.org/support/dev/zotero_8_for_developers).
