"use strict";

const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const source = file => fs.readFileSync(path.join(__dirname, "..", file), "utf8");
const wire = value => JSON.parse(JSON.stringify(value));

test("the install manifest points to a matching HTTPS update feed", () => {
    const app = JSON.parse(source("manifest.json")).applications.zotero;
    assert.equal(app.update_url,
        "https://raw.githubusercontent.com/chengcli/fridica-scholar/main/plugins/zotero/updates.json");
    assert.ok(Array.isArray(JSON.parse(source("updates.json")).addons[app.id].updates));
});

const item = (overrides = {}) => ({
    id: 17, libraryID: 1, key: "EQ277SLR", version: 4, dateModified: "2026-12-20 12:45:40",
    isRegularItem: () => true,
    getField: name => ({
        year: "2022", title: "Paper", DOI: "10.1234/x", publicationTitle: "Journal",
        extra: "arXiv: 2210.12345v2\nADS Bibcode: 2022J....1\nPrivate note",
    })[name] || "",
    getTags: () => [{ tag: "review" }],
    getCreatorsJSON: () => [
        { creatorType: "author", firstName: "N.", lastName: "Lee", id: 11 },
        { creatorType: "editor", name: "Unrelated Editor" },
        { creatorType: "author", name: "  Example Consortium " },
        { creatorType: "author", lastName: " " },
    ],
    getCollections: () => [42],
    ...overrides,
});

function plugin(fetch) {
    const Zotero = {
        Profile: { dir: "/profile" },
        Libraries: {
            userLibraryID: 1,
            get: id => id === 2 ? { libraryType: "group" } : { libraryType: "user" },
        },
        Users: { getCurrentUserID: () => 25, getLocalUserKey: () => "ABCDEF" },
        Groups: { getGroupIDFromLibraryID: () => 162 },
        Collections: { get: id => id === 42 && { key: "ZXCVBNM4" } },
    };
    const context = vm.createContext({ Zotero, fetch, URL, crypto });
    vm.runInContext(source("scholar.js"), context);
    return context;
}

function pdfFixture(count = 1) {
    const context = plugin();
    const parents = Array.from({ length: count }, (_, index) => item({
        id: 17 + index, key: "PARENT0" + index, getAttachments: () => [30 + 2 * index, 31 + 2 * index],
    }));
    const attachments = parents.flatMap(parent => parent.getAttachments().map(id => item({
        id, key: "PDFKEY" + id, version: 7, parentItemID: parent.id,
        isRegularItem: () => false, isStoredFileAttachment: () => true, isPDFAttachment: () => true,
        attachmentFilename: "private-" + id + ".pdf", getFilePathAsync: async () => "/local/" + id,
    })));
    const items = [...parents, ...attachments];
    context.Zotero.Items = { getAsync: async id => items.find(item => item.id === id) };
    context.Zotero.File = { pathToFile: () => ({ isSymlink: () => false, parent: { isSymlink: () => false } }) };
    context.PathUtils = path.posix;
    const calls = [];
    context.IOUtils = { stat: async () => ({ type: "regular", size: 500, lastModified: 120 }) };
    for (const name of ["makeDirectory", "copy", "setPermissions", "writeUTF8", "remove"]) {
        context.IOUtils[name] = async (...args) => calls.push(wire([name, ...args]));
    }
    return { context, parents, parent: parents[0], first: attachments[0], second: attachments[1], calls };
}

test("PDF export omits linked, unavailable, trashed, moved and non-PDF attachments", async () => {
    for (const change of [
        { getFilePathAsync: async () => false }, { deleted: true }, { libraryID: 2 },
        { parentItemID: 100 }, { isPDFAttachment: () => false }, {},
    ]) {
        const { context, parent, first, second, calls } = pdfFixture();
        let linkedReads = 0;
        first.isStoredFileAttachment = () => false;
        first.getFilePathAsync = async () => { linkedReads++; };
        if (!Object.keys(change).length) context.Zotero.File.pathToFile = () => ({ isSymlink: () => true });
        Object.assign(second, change);
        assert.equal((await context.pdfChoices([parent, second], "users/25")).length, 0);
        assert.equal(linkedReads, 0);
        assert.deepEqual(calls, []);
    }
});

async function pdfPanel(count = 1, respond = body => Response.json({ id: body.external.key, authors: [] })) {
    const fixture = pdfFixture(count);
    const { context, parents } = fixture;
    const makeNode = () => ({
        value: "", children: [], setAttribute() {},
        append(...nodes) { this.children.push(...nodes); },
        replaceChildren(...nodes) { this.children = nodes; },
    });
    const fields = Object.fromEntries([...source("panel.xhtml").matchAll(/id="(fs-[^"]+)"/g)]
        .map(([, id]) => ["#" + id, makeNode()]));
    const panel = { querySelector: id => fields[id], addEventListener() {}, showModal() {} };
    context.DOMParser = class { parseFromString() { return {}; } };
    context.Zotero.Collections.getByLibrary = () => [];
    const answers = [];
    const posts = [];
    context.fetch = async (url, options) => {
        if (url === "https://scholar.test/v1/authors" && options.method === "GET") return Response.json([]);
        assert.equal(url, "https://scholar.test/v1/papers");
        assert.equal(options.method, "POST");
        const body = JSON.parse(options.body);
        posts.push(body);
        return respond(body);
    };
    vm.runInContext(source("bootstrap.js"), context);
    context.openPanel({
        AbortController, AbortSignal, confirm: () => answers.shift(),
        ZoteroPane: { getSelectedLibraryID: () => 1, getSelectedItems: () => parents },
        document: { importNode: () => panel, createElementNS: makeNode, documentElement: makeNode() },
    });
    await fields["#fs-choose-pdfs"].onclick();
    async function connect() {
        fields["#fs-server"].value = "https://scholar.test";
        fields["#fs-token"].value = "metadata";
        await fields["#fs-connect"].onclick();
        assert.equal(fields["#fs-session"].hidden, false);
    }
    function check(...indexes) {
        for (const index of indexes) {
            const [box] = fields["#fs-pdfs"].children[index].children;
            box.checked = true;
            box.onchange();
        }
    }
    return { ...fixture, fields, check, connect, answers, posts };
}

test("only explicitly checked PDFs export after local confirmation, with a minimal binding", async () => {
    const { parent, calls, fields, check, answers, posts } = await pdfPanel();
    assert.equal(fields["#fs-export-local"].disabled, true);
    assert.equal(fields["#fs-export-local"].hidden, false);
    assert.match(fields["#fs-pdfs"].children[1].children[1], /Paper.*private-31.pdf.*application\/pdf.*PDFKEY31/);
    check(1);
    assert.equal(fields["#fs-export"].disabled, true);
    assert.equal(fields["#fs-export-local"].disabled, false);
    answers.push(false, true);
    await fields["#fs-export-local"].onclick();
    assert.deepEqual(calls, []);
    await fields["#fs-export-local"].onclick();
    assert.deepEqual(posts, []);
    const job = calls[1][1];
    assert.match(job, /^\/profile\/fridica-scholar-jobs\/scholar-[0-9a-f-]+$/);
    assert.equal(fields["#fs-jobs"].value, job);
    assert.equal(fields["#fs-jobs"].hidden, false);
    assert.match(fields["#fs-status"].textContent, /Sync selection/i);
    assert.doesNotMatch(fields["#fs-status"].textContent, /--allow-provider/);
    assert.deepEqual(calls, [
        ["makeDirectory", "/profile/fridica-scholar-jobs", { ignoreExisting: true, permissions: 0o700 }],
        ["makeDirectory", job, { createAncestors: false, ignoreExisting: false, permissions: 0o700 }],
        ["copy", "/local/31", job + "/input.pdf", { noOverwrite: true }],
        ["setPermissions", job + "/input.pdf", 0o600],
        ["writeUTF8", job + "/source.json", JSON.stringify({
            manager: "zotero", library: "users/25", key: parent.key, attachment_key: "PDFKEY31", version: 7,
        }), { mode: "create" }],
        ["setPermissions", job + "/source.json", 0o600],
    ]);
});

test("connected export syncs each checked parent once before writing any jobs", async () => {
    // Six PDFs from five different parents, leaving the sixth parent unchecked.
    const { context, fields, parents, calls, check, connect, answers, posts } = await pdfPanel(6, body => {
        assert.deepEqual(calls, []);
        return Response.json({ id: body.external.key, authors: [] });
    });
    await connect();
    assert.equal(fields["#fs-export-local"].hidden, true);
    assert.equal(fields["#fs-export"].disabled, true);
    check(0, 1, 2, 4, 6, 8);
    assert.equal(fields["#fs-export"].disabled, false);
    answers.push(false, true);
    await fields["#fs-export"].onclick();
    assert.deepEqual(posts, []);
    assert.deepEqual(calls, []);
    await fields["#fs-export"].onclick();
    assert.deepEqual(posts, parents.slice(0, 5).map(parent => wire(context.itemPayload(parent))));
    assert.deepEqual(calls.filter(([name]) => name === "copy").map(([, path]) => path),
        [30, 31, 32, 34, 36, 38].map(id => "/local/" + id));
    assert.equal(fields["#fs-jobs"].value.split("\n").length, 6);
    assert.match(fields["#fs-status"].textContent, /Synced 5 parent.*exported 6.*Codex provider.*--allow-provider/);
    assert.equal(fields["#fs-count"].textContent, "6 selected items");
});

test("a missing paper ID or a failed sync stops the whole export without local fallback", async () => {
    for (const failure of [Response.json({}), Response.json({}, { status: 403 })]) {
        const { fields, calls, check, connect, answers, posts } = await pdfPanel(2, body =>
            body.external.key === "PARENT00" ? Response.json({ id: "first", authors: [] }) : failure);
        check(0, 2);
        await connect();
        assert.equal(fields["#fs-export"].disabled, false);
        answers.push(true);
        await fields["#fs-export"].onclick();
        assert.equal(posts.length, 2);
        assert.equal(fields["#fs-status"].className, "error");
        assert.match(fields["#fs-status"].textContent, /No PDF jobs created/);
        assert.equal(fields["#fs-jobs"].value, "");
        assert.deepEqual(calls, []);
    }
});

test("an export membership conflict needs explicit approval before retrying at the observed revision", async () => {
    const { fields, calls, check, connect, answers, posts } = await pdfPanel(1, body =>
        body.external.expected_revision === 5 ? Response.json({ id: "paper", authors: [] })
            : Response.json({ membership_revision: 5 }, { status: 409 }));
    await connect();
    check(0);
    answers.push(true, false);
    await fields["#fs-export"].onclick();
    assert.equal(posts.length, 1);
    assert.deepEqual(calls, []);
    answers.push(true, true);
    await fields["#fs-export"].onclick();
    assert.deepEqual(posts.map(body => body.external.expected_revision), [undefined, undefined, 5]);
    assert.equal(calls.filter(([name]) => name === "copy").length, 1);
});

test("connected export checks all revisions before syncing and rechecks before copying", async () => {
    const { fields, calls, check, connect, answers, posts, first, second } = await pdfPanel(1, () => {
        first.version++;
        return Response.json({ id: "paper", authors: [] });
    });
    await connect();
    check(0, 1);
    answers.push(true, true);
    second.version++;
    await fields["#fs-export"].onclick();
    assert.equal(fields["#fs-status"].className, "error");
    assert.deepEqual(posts, []);
    assert.deepEqual(calls, []);
    second.version--;
    await fields["#fs-export"].onclick();
    assert.equal(posts.length, 1);
    assert.equal(fields["#fs-status"].className, "error");
    assert.equal(calls.some(([name]) => name === "copy"), false);
});

test("PDF export separates Zotero Sync from this workstation's client version", async () => {
    const { context, parent, first, calls } = pdfFixture();
    first.version = 20931;
    first.clientVersion = 11011;
    parent.clientVersion = 11013;
    const [pdf] = await context.pdfChoices([parent], "users/25");
    const exportOne = () => context.exportPDFs([pdf], "/jobs", new AbortController().signal);
    await exportOne();
    const binding = JSON.parse(calls.find(call => call[0] === "writeUTF8")[2]);
    assert.equal(binding.version, 20931);
    assert.equal(binding.client_version, 11011);
    assert.equal(context.itemPayload(parent).external.version, parent.version);
    first.clientVersion++;
    await assert.rejects(exportOne, /export stopped/);
    first.clientVersion--;
    context.IOUtils.copy = async () => { parent.clientVersion++; };
    await assert.rejects(exportOne, /export stopped/);
    assert.equal(calls.filter(call => call[0] === "remove").length, 1);
    first.clientVersion = first.version = 0;
    const [zero] = await context.pdfChoices([parent], "users/25");
    assert.equal(zero.source.client_version, 0);
    assert.equal(zero.source.version, 0);
    first.clientVersion = -1;
    assert.equal((await context.pdfChoices([parent], "users/25")).length, 1);
});

test("stale parent or attachment revisions stop export and incomplete jobs are removed", async () => {
    const { context, parent, second, calls } = pdfFixture();
    const choices = await context.pdfChoices([parent], "users/25");
    const run = () => context.exportPDFs(choices, "/private/path", new AbortController().signal);
    parent.version++;
    await assert.rejects(run, /export stopped/);
    assert.deepEqual(calls, []);
    parent.version--;
    context.IOUtils.copy = async source => {
        if (source === "/local/31") second.dateModified = "2026-12-24 12:45:40";
    };
    await assert.rejects(run, /export stopped/);
    const folders = calls.filter(call => call[0] === "makeDirectory").map(call => call[1]);
    assert.equal(new Set(folders).size, 2);
    assert.deepEqual(calls.filter(call => call[0] === "remove"),
        folders.map(folder => ["remove", folder, { recursive: true }]));
    assert.equal(calls.filter(call => call[0] === "writeUTF8").length, 1);
    calls.length = 0;
    context.IOUtils.makeDirectory = async job => { throw new Error(job + " exists"); };
    await assert.rejects(run, error => !error.message.includes("/private/path"));
    assert.deepEqual(calls, []);
});

function tagFixture() {
    const { context, parent, first } = pdfFixture();
    const root = "/profile/fridica-scholar-jobs";
    const job = root + "/scholar-7e9a3c95-2950-4773-8f73-bca3fa134699";
    const digest = "a".repeat(64);
    first.clientVersion = 3;
    const binding = context.pdfSource(parent, first, "users/25");
    const files = new Map([[job + "/source.json", binding]]);
    function notify(stage, override = {}) {
        const file = job + "." + stage + ".json";
        files.set(file, { source: wire(binding), source_sha256: digest, ...override });
        return file;
    }
    const tags = [{ tag: "review", type: 1 }];
    const saves = [];
    Object.assign(parent, {
        isEditable: () => true, hasChanged: () => false, getTags: () => wire(tags),
        addTag(tag) { tags.push({ tag, type: 0 }); return true; },
        async saveTx() { saves.push(tags.map(t => t.tag)); this.clientVersion++; },
        clientVersion: 9,
    });
    context.Zotero.Items.getByLibraryAndKeyAsync = async (id, key) =>
        [parent, first].find(item => item.libraryID === id && item.key === key);
    context.PathUtils = { ...path.posix, filename: path.posix.basename };
    Object.assign(context.IOUtils, {
        getChildren: async dir => [job, ...[...files.keys()].filter(p => path.dirname(p) === dir)],
        stat: async p => ({ type: [root, job].includes(p) ? "directory" : "regular", size: 500, lastModified: 120 }),
        readJSON: async p => wire(files.get(p)),
        computeHexDigest: async (p, algorithm) => p === "/local/30" && algorithm === "sha256" ? digest : "",
        remove: async p => files.delete(p),
    });
    return { context, parent, first, notify, tags, saves, files, job };
}

test("only an indexing notice adds Indexed to the parent and repeats are harmless", async () => {
    const { context, notify, tags, saves, files, job } = tagFixture();
    const other = notify("pending");
    await context.applyPDFTags();
    assert.deepEqual(saves, []);
    notify("indexed");
    await context.applyPDFTags();
    notify("indexed");
    await context.applyPDFTags();
    assert.deepEqual(saves, [["review", "Indexed"]]);
    assert.deepEqual(tags[0], { tag: "review", type: 1 });
    assert.deepEqual([...files.keys()], [job + "/source.json", other]);
});

test("existing Indexed tag keeps its type and requires no save", async () => {
    const { context, tags, notify, saves, files } = tagFixture();
    tags.push({ tag: "Indexed", type: 1 });
    const notice = notify("indexed");
    await context.applyPDFTags();
    assert.deepEqual(saves, []);
    assert.deepEqual(tags, [{ tag: "review", type: 1 }, { tag: "Indexed", type: 1 }]);
    assert.equal(files.has(notice), false);
});

test("a Zotero Sync advance keeps notices valid for an unchanged client revision and PDF", async () => {
    const { context, first, files, job, notify, saves } = tagFixture();
    first.version = files.get(job + "/source.json").version = 0;
    const notice = notify("indexed");
    first.version++;
    await context.applyPDFTags();
    assert.deepEqual(saves, [["review", "Indexed"]]);
    assert.equal(files.has(notice), false);
    assert.equal(files.get(job + "/source.json").version, 0);
});

test("group library notices survive a failed save and retry on the next poll", async () => {
    const { context, notify, files, job, parent, first, saves, tags } = tagFixture();
    context.Zotero.Groups.getLibraryIDFromGroupID = id => id === 162 && 2;
    parent.libraryID = first.libraryID = 2;
    files.get(job + "/source.json").library = "groups/162";
    const signal = notify("indexed");
    const save = parent.saveTx;
    parent.saveTx = async () => {
        tags.splice(1); // Zotero transaction rollback
        throw new Error("database busy");
    };
    await context.applyPDFTags();
    assert.equal(files.has(signal), true);
    parent.saveTx = save;
    await context.applyPDFTags();
    assert.deepEqual(saves, [["review", "Indexed"]]);
    assert.equal(files.has(signal), false);
});

test("stale, unrelated or untrusted PDF notices never modify a Zotero item", async () => {
    for (const setup of [
        ({ parent }) => { parent.deleted = true; },
        ({ parent }) => { parent.isEditable = () => false; },
        ({ parent }) => { parent.hasChanged = () => true; },
        ({ first }) => { first.parentItemID++; },
        ({ first }) => { first.libraryID++; },
        ({ first }) => { first.version--; },
        ({ first }) => { first.version++; first.clientVersion++; },
        ({ first, files }, signal) => { files.get(signal).source.version = ++first.version; },
        ({ first, files, job }, signal) => {
            delete first.clientVersion;
            delete files.get(job + "/source.json").client_version;
            delete files.get(signal).source.client_version;
            first.version++;
        },
        ({ first }) => { first.isStoredFileAttachment = () => false; },
        ({ context }) => { context.IOUtils.computeHexDigest = async () => "b".repeat(64); },
        ({ context, first }) => {
            context.IOUtils.computeHexDigest = async () => { first.clientVersion++; return "a".repeat(64); };
        },
        ({ context }) => { context.Zotero.File.pathToFile = () => ({ isSymlink: () => true }); },
        ({ files }, signal) => { files.get(signal).source.key = "WRONGKEY"; },
        ({ files }, signal) => { files.get(signal).source.library = "users/99"; },
        ({ files }, signal) => { files.get(signal).source_sha256 = ""; },
        ({ files, notify }, signal) => { files.delete(signal); notify("failed"); },
    ]) {
        const job = tagFixture();
        setup(job, job.notify("indexed"));
        await job.context.applyPDFTags();
        assert.deepEqual(job.saves, [], String(setup));
        assert.deepEqual(job.tags, [{ tag: "review", type: 1 }], String(setup));
    }
});

test("credentials go only to the configured origin without redirects, cookies or caching", async () => {
    const calls = [];
    const { connectScholar } = plugin(async (url, options) => {
        calls.push({ url, options });
        return { ok: true, json: () => [] };
    });
    for (const endpoint of [
        "http://example.org", "http://localhost.example.org", "http://127.0.0.1@evil.test",
        "https://user:pass@example.org", "https://example.org?token=x", "file:///tmp/x",
    ]) {
        assert.throws(() => connectScholar(endpoint, "abc"), /HTTPS/);
    }
    assert.throws(() => connectScholar("https://example.org", "   "), /token/);
    for (const server of ["http://127.0.0.1:8710", "http://[::1]", "https://example.org/prefix"]) {
        const client = connectScholar(server + "/", "abc");
        await client.request("GET", "authors");
        const { url, options } = calls.pop();
        assert.equal(url, server + "/v1/authors");
        assert.equal(options.headers.Authorization, "Bearer abc");
        assert.equal(options.redirect, "error");
        assert.equal(options.credentials, "omit");
        assert.equal(options.cache, "no-store");
        assert.doesNotMatch(JSON.stringify(client), /abc/);
    }
});

test("sync exports a metadata allowlist, UTC SQL timestamp and portable library and collection keys", () => {
    const { itemPayload, libraryName, Zotero } = plugin();
    assert.deepEqual(wire(itemPayload(item())), {
        title: "Paper", year: 2022, doi: "10.1234/x", journal: "Journal",
        arxiv_id: "2210.12345v2", bibcode: "2022J....1",
        contributors: [{ name: "N. Lee" }, { name: "Example Consortium" }],
        external: {
            manager: "zotero", library: "users/25", key: "EQ277SLR", version: 4,
            modified_at: "2026-12-20 12:45:40", collections: ["ZXCVBNM4"], tags: ["review"],
        },
    });
    Zotero.Users.getCurrentUserID = () => false;
    assert.equal(libraryName(1), "local/ABCDEF");
    assert.throws(() => libraryName(3), /Choose/);
    const missing = item({
        version: 0, dateModified: null, libraryID: 2,
        getField: n => ({ title: "Work", year: "0000" })[n] || "",
    });
    const payload = wire(itemPayload(missing));
    assert.equal(payload.external.library, "groups/162");
    assert.equal(payload.external.version, 0);
    assert.equal(payload.external.modified_at, null);
    assert.equal(payload.year, undefined);
});

test("preflight excludes non-papers and trashed items, deduplicates mapped papers", async () => {
    const { syncSelection } = plugin();
    const calls = [];
    const request = async (method, url, data) => {
        calls.push([method, url, data.external.key]);
        return { id: "paper", authors: [] };
    };
    for (const bad of [{ deleted: true }, { isRegularItem: () => false }, { getField: () => "" }]) {
        await assert.rejects(syncSelection(request, [item(), item(bad)]));
    }
    assert.deepEqual(calls, []);
    const papers = await syncSelection(request, [item(), item({ key: "PQVFLS32" })]);
    assert.equal(papers.length, 1);
    assert.deepEqual(calls, [["POST", "papers", "EQ277SLR"], ["POST", "papers", "PQVFLS32"]]);
});

test("profile creation keeps its UUID and edits preserve identity and require the loaded revision", async () => {
    const { saveAuthor } = plugin();
    const calls = [];
    const request = async (...args) => calls.push(wire(args));
    const draft = { id: "uuid" };
    assert.throws(() => saveAuthor(request, draft, " ", "", ""), /name/);
    await saveAuthor(request, draft, " N. Lee ", "0000-0002-1825-0097", "Lee\n \nLee, N.", " A12345 ");
    await saveAuthor(request, { ...draft, revision: 3 }, "Name Lee", "", "N. Lee");
    assert.deepEqual(calls, [
        ["POST", "authors", {
            id: "uuid", name: "N. Lee", orcid: "0000-0002-1825-0097", aliases: ["Lee", "Lee, N."],
            openalex_id: "A12345",
        }],
        ["PUT", "authors/uuid", {
            name: "Name Lee", orcid: null, openalex_id: null, aliases: ["N. Lee"], expected_revision: 3,
        }],
    ]);
});

test("external discovery requires confirmation and transmits only the selected ID, provider and limit", async () => {
    const { discoverPapers } = plugin();
    const author = { name: "A. Lee", id: "a/b", orcid: "private" };
    const calls = [];
    const request = async (...args) => calls.push(wire(args));
    await assert.rejects(discoverPapers(request, author, "unknown", () => true));
    assert.equal(await discoverPapers(request, author, "openalex", () => false), null);
    assert.deepEqual(calls, []);
    await discoverPapers(request, author, "local");
    await discoverPapers(request, author, "openalex", text => {
        assert.match(text, /A\. Lee/);
        assert.match(text, /DOIs/);
        assert.match(text, /API quota/);
        return true;
    });
    assert.deepEqual(calls, [
        ["POST", "authors/a%2Fb/discover", { provider: "local", limit: 50 }],
        ["POST", "authors/a%2Fb/discover", { provider: "openalex", limit: 50 }],
    ]);
});

test("reviews bind the chosen author, paper and observed revision, cancel safely and preserve history", async () => {
    const { reviewSuggestion, updateLink } = plugin();
    const author = { id: "A", name: "A. Lee" };
    const item = { id: "W", title: "Clouds", authors: [{ id: "B", status: "confirmed" }] };
    const suggestion = { paper: item, revision: 3, evidence: "Byline match" };
    const calls = [];
    const request = async (...args) => {
        calls.push(wire(args));
        return { id: "A", status: args[2].status, revision: 4 };
    };
    await assert.rejects(reviewSuggestion(request, author, suggestion, "suggested", () => true));
    await assert.rejects(reviewSuggestion(request, author, { ...suggestion, revision: 0 }, "confirmed", () => true));
    await reviewSuggestion(request, author, suggestion, "rejected", () => false);
    assert.deepEqual(calls, []);
    for (const status of ["confirmed", "rejected"]) {
        const link = await reviewSuggestion(request, author, suggestion, status, text => {
            assert.match(text, /A\. Lee.*Clouds/);
            return true;
        });
        updateLink(item, link);
        assert.equal(item.authors.length, 2);
        assert.equal(item.authors[1].status, status);
        assert.deepEqual(calls.pop(), ["PUT", "papers/W/authors/A", { status, expected_revision: 3 }]);
    }
});

test("link and unlink by identity across papers, reuse revisions, skip unchanged decisions", async () => {
    const { changeLinks } = plugin();
    const calls = [];
    const request = async (method, path, body) => {
        if (method === "GET") return papers.find(p => path === "papers/" + p.id);
        const id = path.split("/").pop();
        calls.push([method, path, body.status, body.expected_revision]);
        return { id, name: "Same Name", revision: body.expected_revision + 1, status: body.status };
    };
    const papers = [
        { id: "x", authors: [{ id: "b", status: "suggested", revision: 2 }] },
        { id: "y", authors: [{ id: "a", status: "confirmed", revision: 3 }] },
    ];
    await changeLinks(request, papers, ["a", "b"], "confirmed");
    await changeLinks(request, papers, ["a", "b"], "confirmed");
    await changeLinks(request, papers, ["b", "c"], "unlinked");
    await changeLinks(request, papers, ["b"], "confirmed");
    assert.deepEqual(calls, [
        ["PUT", "papers/x/authors/a", "confirmed", 0],
        ["PUT", "papers/x/authors/b", "confirmed", 2],
        ["PUT", "papers/y/authors/b", "confirmed", 0],
        ["PUT", "papers/x/authors/b", "unlinked", 3],
        ["PUT", "papers/y/authors/b", "unlinked", 1],
        ["PUT", "papers/x/authors/b", "confirmed", 4],
        ["PUT", "papers/y/authors/b", "confirmed", 2],
    ]);
});

test("review identifies library sources and reports a stale decision without retrying", async () => {
    let calls = 0;
    const { sourceLabel, reviewSuggestion, connectScholar } = plugin(async () => {
        calls++;
        return Response.json({ error: "authorship changed" }, { status: 409 });
    });
    assert.equal(sourceLabel('["zotero","users/42","XYZ"]'), "zotero · users/42 · XYZ");
    assert.equal(sourceLabel("OpenAlex"), "OpenAlex");
    assert.equal(sourceLabel("[notes]"), "[notes]");
    const { request } = connectScholar("http://localhost", "abc");
    await assert.rejects(reviewSuggestion(request, { name: "A", id: "a" },
        { paper: { title: "X", id: "x" }, revision: 2 }, "confirmed", () => true), /Reopen Review/);
    assert.equal(calls, 1);
});

test("conflicting changes stop the batch without blind retries", async () => {
    let calls = 0;
    const { connectScholar, changeLinks } = plugin(async () => {
        calls++;
        return { status: 409, ok: false };
    });
    const { request } = connectScholar("http://localhost", "abc");
    const papers = [{ id: "x", authors: [] }];
    await assert.rejects(changeLinks(request, papers, ["a", "b"], "confirmed"), /Conflict/);
    assert.equal(calls, 1);
    assert.deepEqual(papers[0].authors, []);
});

test("unlink skips withdrawn or rejected links, relinking uses the retained revision", async () => {
    const { changeLinks } = plugin();
    for (const status of ["withdrawn", "rejected"]) {
        const papers = [{ id: "x", authors: [{ id: "a", status, revision: 4 }] }];
        const request = async (_method, _path, body) => {
            if (_method === "GET") return papers[0];
            assert.deepEqual(wire(body), { status: "confirmed", expected_revision: 4 });
            return { id: "a", status: "confirmed", revision: 5 };
        };
        await changeLinks(request, papers, ["a"], "unlinked");
        assert.equal(papers[0].authors[0].status, status);
        await changeLinks(request, papers, ["a"], "confirmed");
        assert.equal(papers[0].authors[0].revision, 5);
    }
});

test("manual links use a rescored suggestion but stop before replacing a concurrent decision", async () => {
    const { changeLinks } = plugin();
    const papers = [{ id: "x", authors: [] }, { id: "y", authors: [] }];
    const calls = [];
    const request = async (method, path, body) => {
        if (method === "GET") {
            const status = path === "papers/x" ? "suggested" : "rejected";
            return { authors: [{ id: "a", status, revision: 2 }] };
        }
        calls.push([path, body.expected_revision]);
        return { id: "a", status: "confirmed", revision: 3 };
    };
    await assert.rejects(changeLinks(request, papers, ["a"], "confirmed"), /Authorship changed/);
    assert.deepEqual(calls, [["papers/x/authors/a", 2]]);
    assert.equal(papers[0].authors[0].revision, 3);
    assert.equal(papers[1].authors.length, 0);
});

test("same-time membership conflict requires confirmation and retries once at the observed revision", async () => {
    const calls = [];
    let allowRetry = false;
    const { connectScholar, syncSelection } = plugin(async (url, options) => {
        const { external } = JSON.parse(options.body);
        calls.push(external.expected_revision);
        if (allowRetry && external.expected_revision === 5) return Response.json({ id: "paper" });
        return Response.json({ error: "conflict", membership_revision: 5 }, { status: 409 });
    });
    const { request } = connectScholar("http://localhost", "abc");
    await assert.rejects(syncSelection(request, [item()]), /Conflict/);
    await assert.rejects(syncSelection(request, [item()], () => false), /Conflict/);
    assert.deepEqual(calls, [undefined, undefined]);
    await assert.rejects(syncSelection(request, [item()], () => true), /Conflict/);
    assert.deepEqual(calls.slice(2), [undefined, 5]);
    allowRetry = true;
    const results = await syncSelection(request, [item()], payload => payload.external.key === "EQ277SLR");
    assert.deepEqual(calls.slice(4), [undefined, 5]);
    assert.equal(results[0].id, "paper");
});

test("AND and OR filters with local constraints stay scoped to a single library copy", async () => {
    const { paperFilter, localItemIDs, Zotero } = plugin();
    const filter = paperFilter(2, ["a", "b"], {
        match: "all", collection: "C", tag: "T", from: "1999", to: "2002", includeOther: true,
    });
    assert.deepEqual(wire(filter), {
        author_ids: ["a", "b"], match: "all", collection: "C", tag: "T",
        year_from: 1999, year_to: 2002, manager: "zotero", library: "groups/162",
    });
    assert.throws(() => paperFilter(2, [], { from: "2002", to: "1999" }), /year range/);
    assert.throws(() => paperFilter(2, [], { from: "0" }), /year/);
    const other = paperFilter(2, ["a", "b"], { match: "any", includeOther: true });
    assert.deepEqual(wire(other), { author_ids: ["a", "b"], match: "any" });

    const copy = { manager: "zotero", library: "groups/162", collections: ["C"], tags: ["T"] };
    const paper = { external_items: [
        { ...copy, key: "own" }, { ...copy, key: "own", library: "users/25" },
        { ...copy, key: "own", manager: "other" }, { ...copy, key: "own", tags: [] },
        { ...copy, key: "own", collections: [] }, { ...copy, key: "trash" }, { ...copy, key: "gone" },
    ] };
    Zotero.Items = {
        getByLibraryAndKeyAsync: async (id, key) => {
            assert.equal(id, 2);
            return key === "gone" ? false : item({ deleted: key === "trash" });
        },
    };
    assert.deepEqual(wire(await localItemIDs(2, paper, filter)), [17]);
    assert.deepEqual(wire(await localItemIDs(2, { external_items: [] }, other)), []);
});

test("startup registers menus and one tag poller, catches up after restart and unloads cleanly", async () => {
    const { context, notify, saves, files } = tagFixture();
    const menus = new Map();
    const l10n = [];
    const timers = new Set();
    context.ChromeUtils = { importESModule: () => ({
        setInterval(callback) { timers.add(callback); return callback; },
        clearInterval(callback) { timers.delete(callback); },
    }) };
    const window = {
        MozXULElement: { insertFTLIfNeeded: name => l10n.push(name) },
        document: { querySelector: () => ({ remove: () => l10n.pop() }) },
    };
    Object.assign(context.Zotero, {
        getMainWindows: () => [window],
        File: { ...context.Zotero.File, getResourceAsync: source },
        MenuManager: {
            registerMenu: menu => { menus.set(menu.target, menu); return menu.target; },
            unregisterMenu: target => menus.delete(target),
        },
    });
    context.Services = {
        scriptloader: {
            loadSubScriptWithOptions: file => vm.runInContext(source(file), context),
        },
    };
    vm.runInContext(source("bootstrap.js"), context);
    await context.startup({ id: "plugin", rootURI: "" });
    assert.equal(timers.size, 1);
    assert.deepEqual(l10n, ["fridica-scholar.ftl"]);
    assert.equal(menus.get("main/menubar/tools").menus[0].l10nID, "fridica-scholar-browse");
    const link = menus.get("main/library/item").menus[0];
    let visible;
    const setVisible = value => { visible = value; };
    link.onShowing(null, { items: [item({ isRegularItem: () => false })], setVisible });
    assert.equal(visible, false);
    link.onShowing(null, { items: [item()], setVisible });
    assert.equal(visible, true);
    context.shutdown();
    assert.equal(timers.size, 0);
    assert.equal(menus.size, 0);
    assert.deepEqual(l10n, []);
    notify("indexed");
    await context.startup({ id: "plugin", rootURI: "" });
    await new Promise(resolve => setImmediate(resolve));
    assert.equal(timers.size, 1);
    assert.deepEqual(saves, [["review", "Indexed"]]);
    const duplicate = notify("indexed");
    await [...timers][0]();
    await new Promise(resolve => setImmediate(resolve));
    assert.equal(files.has(duplicate), false);
    assert.deepEqual(saves, [["review", "Indexed"]]);
    context.shutdown();
    assert.equal(timers.size, 0);
});
