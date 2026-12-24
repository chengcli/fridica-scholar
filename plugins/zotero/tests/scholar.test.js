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
    getCollections: () => [42],
    ...overrides,
});

function plugin(fetch) {
    const Zotero = {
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
    await saveAuthor(request, draft, " N. Lee ", "0000-0002-1825-0097", "Lee\n \nLee, N.");
    await saveAuthor(request, { ...draft, revision: 3 }, "Name Lee", "", "N. Lee");
    assert.deepEqual(calls, [
        ["POST", "authors", {
            id: "uuid", name: "N. Lee", orcid: "0000-0002-1825-0097", aliases: ["Lee", "Lee, N."],
        }],
        ["PUT", "authors/uuid", { name: "Name Lee", orcid: null, aliases: ["N. Lee"], expected_revision: 3 }],
    ]);
});

test("link and unlink by identity across papers, reuse revisions, skip unchanged decisions", async () => {
    const { changeLinks } = plugin();
    const calls = [];
    const request = async (method, path, body) => {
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

test("startup registers Zotero menus, hides linking for attachments and unloads cleanly", async () => {
    const context = plugin();
    const menus = new Map();
    const l10n = [];
    const window = {
        MozXULElement: { insertFTLIfNeeded: name => l10n.push(name) },
        document: { querySelector: () => ({ remove: () => l10n.pop() }) },
    };
    Object.assign(context.Zotero, {
        getMainWindows: () => [window],
        File: { getResourceAsync: source },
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
    assert.equal(menus.size, 0);
    assert.deepEqual(l10n, []);
});
