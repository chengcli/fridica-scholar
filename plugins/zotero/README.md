# Fridica Scholar for Zotero

Use a shared Scholar service to maintain author identities and find publications
in a personal or group library. The plugin targets Zotero Desktop 8–10. It reads
your selection and can select items in Zotero. It never edits Zotero creators,
collections, tags, attachments or files.

## Install and connect

1. Start the [Scholar service](../../README.md) with a curator token.
2. Build the plugin from the repository root with `python3 plugins/zotero/build.py`.
   The build uses only the Python standard library.
3. In Zotero, open **Tools → Plugins**. In the gear menu, choose **Install Plugin
   From File…** and select `target/fridica-scholar-zotero.xpi`.
4. Open **Tools → Scholar authors…**. Check the server URL, paste the service's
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
3. Search by name, alias, ORCID or identity ID. Check one or more people. An
   ORCID or shortened ID distinguishes people with the same name. Hover to see
   the full ID. Checked authors stay visible when you search for another name.
   **Create author…** adds and checks a new identity. To change a profile,
   check only that person and choose **Edit checked author…**. Enter aliases
   one per line. **Refresh authors** reloads profiles and discards unsaved edits.
4. Choose **Link** or **Unlink** and confirm. This changes every checked identity
   on every synced paper. **Clear** resets the checked authors and search text.

Links and profiles use revisions to catch conflicting edits. If a batch stops,
earlier changes can remain saved. Re-sync the selection or refresh authors and
review the latest state before trying again.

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

## Data sent by Sync selection

Each request includes a title, available year, journal, DOI and explicitly
labelled arXiv or bibcode values in Extra. It also sends the item's key, version,
UTC modification timestamp, collection keys and tag names. It omits files,
abstracts, notes, Zotero creator lists and the rest of Extra.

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

The plugin uses Zotero's [bootstrap and localization
APIs](https://www.zotero.org/support/dev/zotero_7_for_developers) and
[Zotero 8 menu API](https://www.zotero.org/support/dev/zotero_8_for_developers).
