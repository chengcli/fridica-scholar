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
    const context = vm.createContext({ Zotero, fetch, URL, crypto, TextEncoder });
    vm.runInContext(source("pdf-match.js"), context);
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
    const pages = new Map();
    const reads = [];
    context.Zotero.PDFWorker = {
        async getFullText(id, limit) {
            reads.push([id, limit]);
            const text = pages.get(id) ?? "DOI: 10.1234/x";
            if (text instanceof Error) throw text;
            return { text };
        },
    };
    context.PathUtils = { ...path.posix, filename: path.posix.basename };
    const calls = [];
    const digests = new Map();
    context.IOUtils = {
        stat: async () => ({ type: "regular", size: 500, lastModified: 120 }),
        computeHexDigest: async (path, algorithm) => {
            assert.equal(algorithm, "sha256");
            const copy = calls.find(([name, , destination]) => name === "copy" && destination === path);
            return digests.get(copy?.[1] || path) ?? "a".repeat(64);
        },
    };
    for (const name of ["makeDirectory", "copy", "setPermissions", "writeUTF8", "remove"]) {
        context.IOUtils[name] = async (...args) => calls.push(wire([name, ...args]));
    }
    return {
        context, parents, attachments, calls, reads, pages, digests,
        parent: parents[0], first: attachments[0], second: attachments[1],
    };
}

test("PDF export omits linked, unavailable, trashed, moved and non-PDF attachments", async () => {
    for (const change of [
        { getFilePathAsync: async () => false }, { deleted: true }, { libraryID: 2 },
        { parentItemID: 100 }, { isPDFAttachment: () => false }, {},
    ]) {
        const { context, parent, first, second, calls, reads } = pdfFixture();
        let linkedReads = 0;
        first.isStoredFileAttachment = () => false;
        first.getFilePathAsync = async () => { linkedReads++; };
        if (!Object.keys(change).length) context.Zotero.File.pathToFile = () => ({ isSymlink: () => true });
        Object.assign(second, change);
        assert.equal((await context.pdfChoices([parent, second], "users/25")).length, 0);
        assert.equal(linkedReads, 0);
        assert.deepEqual(reads, []);
        assert.deepEqual(calls, []);
    }
});

test("even a lone PDF with a matching filename and attachment title must match on content", async () => {
    const { context, parent, first, pages, reads } = pdfFixture();
    parent.getAttachments = () => [first.id];
    first.attachmentFilename = parent.getField("title") + ".pdf";
    pages.set(first.id, "An unrelated article\nDOI: 10.1234/other");
    assert.equal((await context.pdfChoices([parent], "users/25")).length, 0);
    assert.deepEqual(reads, [[first.id, 1]]);
});

function pdfPanel(count = 1, { collection = false, respond } = {}) {
    const fixture = pdfFixture(count);
    const { context, parents } = fixture;
    const makeNode = () => ({
        value: "", children: [], setAttribute() {},
        append(...nodes) { this.children.push(...nodes); },
        replaceChildren(...nodes) { this.children = nodes; },
    });
    context.DOMParser = class { parseFromString() { return {}; } };
    context.Zotero.Collections.getByLibrary = () => [];
    const answers = [];
    const posts = [];
    const papers = new Map();
    context.fetch = async (url, options) => {
        if (url === "https://scholar.test/v1/authors" && options.method === "GET") return Response.json([]);
        assert.equal(url, "https://scholar.test/v1/papers");
        assert.equal(options.method, "POST");
        const body = JSON.parse(options.body);
        posts.push(body);
        const doi = body.doi?.toLowerCase().replace(/^https:\/\/doi\.org\//, "") ?? null;
        const key = doi || body.external.key;
        if (!papers.has(key)) papers.set(key, { id: crypto.randomUUID(), doi, external_items: [], authors: [] });
        const paper = papers.get(key);
        if (!paper.external_items.some(item => item.key === body.external.key)) paper.external_items.push(body.external);
        return respond ? respond(body, paper) : Response.json(paper);
    };
    vm.runInContext(source("bootstrap.js"), context);
    const window = {
        AbortController, AbortSignal, confirm: () => answers.shift(),
        ZoteroPane: {
            getSelectedLibraryID: () => 1,
            getSelectedItems: () => collection ? [] : parents,
            getSelectedCollections: () => collection ? [{
                id: 42, libraryID: 1, name: "Astrophysics", getChildItems: () => parents,
            }] : [],
        },
        document: { createElementNS: makeNode, documentElement: makeNode() },
    };
    function open() {
        const fields = Object.fromEntries([...source("panel.xhtml").matchAll(/id="(fs-[^"]+)"/g)]
            .map(([, id]) => ["#" + id, makeNode()]));
        const panel = new EventTarget();
        panel.querySelector = id => fields[id];
        panel.showModal = panel.remove = () => {};
        panel.close = () => panel.dispatchEvent(new Event("close"));
        window.document.importNode = () => panel;
        context.openPanel(window);
        return fields;
    }
    const fields = open();
    const choose = () => fields["#fs-choose-pdfs"].onclick();
    async function connect() {
        fields["#fs-server"].value = "https://scholar.test";
        fields["#fs-token"].value = "metadata";
        await fields["#fs-connect"].onclick();
        assert.equal(fields["#fs-session"].hidden, false);
    }
    function uncheck(index) {
        const [box] = fields["#fs-pdfs"].children[index].children;
        assert.equal(box.checked, true);
        box.checked = false;
        box.onchange();
    }
    return { ...fixture, fields, open, choose, uncheck, connect, answers, posts, papers };
}

test("a selection without a DOI can sync metadata but cannot export a PDF job", async () => {
    const { parent, choose, connect, fields, posts, reads, pages, calls } = pdfPanel();
    const original = parent.getField;
    parent.getField = key => key === "DOI" ? "" : original(key);
    pages.set(30, "arXiv:2210.12345v1");
    await choose();
    assert.deepEqual(reads, []);
    assert.match(fields["#fs-skipped"].children[0].textContent, /DOI/);
    assert.equal(fields["#fs-export-local"].disabled, true);
    await connect();
    assert.equal(fields["#fs-export"].disabled, true);
    assert.deepEqual(calls, []);
    assert.deepEqual(posts, []);
    await fields["#fs-sync"].onclick();
    assert.equal(posts.length, 1);
    assert.equal(posts[0].doi, undefined);
    assert.equal(posts[0].arxiv_id, "2210.12345v2");
});

test("collection scans count skipped papers and export only parents with a publication DOI", async () => {
    const { parents, connect, fields, posts, reads, pages, calls, answers } = pdfPanel(4, { collection: true });
    const title = "Cloud cover by latitude";
    const dois = ["", "see 10.1234/x", "doi:10.48550/arXiv.2210.12345v2", "https://doi.org/10.1234/x"];
    parents.forEach((parent, i) => {
        parent.getField = key => ({ title, DOI: dois[i] })[key] || "";
        pages.set(parent.getAttachments()[0], title);
    });
    await connect();
    await fields["#fs-collection-pdfs"].onclick();
    assert.deepEqual(reads, [[36, 1]]);
    assert.equal(fields["#fs-work-bar"].value, 4);
    assert.equal(fields["#fs-skipped"].children.length, 3);
    for (const row of fields["#fs-skipped"].children) assert.match(row.textContent, /DOI/);
    assert.equal(fields["#fs-pdfs"].children.length, 1);
    assert.match(fields["#fs-pdfs"].children[0].children[1], /Matched by title/);
    answers.push(true);
    await fields["#fs-export"].onclick();
    assert.deepEqual(posts.map(p => p.external.key), ["PARENT03"]);
    assert.deepEqual(calls.filter(([name]) => name === "copy").map(([, source]) => source), ["/local/36"]);
});

test("a wrong first PDF is ignored and only the verified local copy is offered for confirmation", async () => {
    const { parent, calls, fields, choose, answers, posts, reads, pages } = pdfPanel();
    const original = parent.getField;
    parent.getField = key => key === "DOI" ? "https://doi.org/10.1234/X" : original(key);
    pages.set(30, "DOI: 10.1234/unrelated");
    await choose();
    assert.deepEqual(reads, [[30, 1], [31, 1]]);
    assert.equal(fields["#fs-pdfs"].children.length, 1);
    const [box, label] = fields["#fs-pdfs"].children[0].children;
    assert.equal(box.checked, true);
    assert.match(label, /Paper.*private-31.pdf.*PDFKEY31/);
    assert.match(label, /DOI/);
    assert.equal(fields["#fs-export-local"].hidden, false);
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
            doi: "10.1234/x",
        }), { mode: "create" }],
        ["setPermissions", job + "/source.json", 0o600],
    ]);
});

test("two matching PDFs produce one preselected job per parent and unchecked parents stay local", async () => {
    const { context, fields, parents, calls, choose, uncheck, connect, answers, posts, reads } = pdfPanel(6, {
        respond(body, paper) {
            assert.deepEqual(calls, []);
            return Response.json(paper);
        },
    });
    parents[0].getTags = () => [{ tag: "Indexed" }];
    await connect();
    await choose();
    assert.deepEqual(reads, [30, 32, 34, 36, 38, 40].map(id => [id, 1]));
    assert.equal(fields["#fs-pdfs"].children.length, 6);
    uncheck(5);
    assert.equal(fields["#fs-export-local"].hidden, true);
    assert.equal(fields["#fs-export"].disabled, false);
    answers.push(false, true);
    await fields["#fs-export"].onclick();
    assert.deepEqual(posts, []);
    assert.deepEqual(calls, []);
    await fields["#fs-export"].onclick();
    assert.deepEqual(posts, parents.slice(0, 5).map(parent => wire(context.itemPayload(parent))));
    assert.deepEqual(calls.filter(([name]) => name === "copy").map(([, path]) => path),
        [30, 32, 34, 36, 38].map(id => "/local/" + id));
    assert.equal(fields["#fs-jobs"].value.split("\n").length, 5);
    assert.match(fields["#fs-batch"].value, /\/batch-[0-9a-f-]+\.json$/);
    assert.match(fields["#fs-status"].textContent, /Codex provider.*--batch.*--allow-provider/);
    assert.equal(fields["#fs-count"].textContent, "6 selected items");
});

test("two Zotero copies of one paper keep separate PDF jobs linked to the same Scholar UUID", async () => {
    const { fields, choose, connect, answers, posts, papers, calls } = pdfPanel(2);
    await connect();
    await choose();
    answers.push(true);
    await fields["#fs-export"].onclick();
    assert.equal(posts.length, 2);
    assert.equal(papers.size, 1);
    const sources = calls.filter(([name, file]) => name === "writeUTF8" && file.endsWith("/source.json"))
        .map(([, , data]) => JSON.parse(data));
    const id = papers.get("10.1234/x").id;
    assert.deepEqual(sources.map(source => [source.key, source.paper_id, source.doi]), [
        ["PARENT00", id, "10.1234/x"], ["PARENT01", id, "10.1234/x"],
    ]);
    const batch = calls.find(([name, file]) => name === "writeUTF8" && file === fields["#fs-batch"].value);
    assert.deepEqual(JSON.parse(batch[2]).jobs.map(entry => entry.source), sources);
});

test("a collection exports its checked matches without a row selection and writes one private batch", async () => {
    const { fields, parents, pages, digests, uncheck, connect, answers, posts, calls, papers } =
        pdfPanel(6, { collection: true });
    parents[1].getTags = () => [{ tag: "Indexed" }];
    pages.set(34, "DOI: 10.1234/unrelated");
    pages.set(35, "");
    parents[4].getField = key => ({ title: "Second study", DOI: "https://doi.org/10.1234/Other" })[key] || "";
    pages.set(38, "DOI: 10.1234/other");
    digests.set("/local/38", "b".repeat(64));
    parents[5].deleted = true;
    await connect();
    assert.equal(fields["#fs-collection-pdfs"].hidden, false);
    await fields["#fs-collection-pdfs"].onclick();
    const rows = fields["#fs-pdfs"].children;
    assert.deepEqual(rows.map(row => row.children[0].checked), [true, false, true, true]);
    uncheck(2);
    answers.push(false, true);
    await fields["#fs-export"].onclick();
    assert.deepEqual(posts, []);
    assert.deepEqual(calls, []);
    await fields["#fs-export"].onclick();
    assert.deepEqual(posts.map(body => body.external.key), ["PARENT00", "PARENT04"]);
    const paths = fields["#fs-jobs"].value.split("\n");
    assert.equal(paths.length, 2);
    assert.equal(fields["#fs-batch-info"].hidden, false);
    const file = fields["#fs-batch"].value;
    assert.match(file, /^\/profile\/fridica-scholar-jobs\/batch-[0-9a-f-]+\.json$/);
    const [, , data, options] = calls.find(([name, path]) => name === "writeUTF8" && path === file);
    assert.deepEqual(options, { mode: "create" });
    assert.deepEqual(JSON.parse(data), {
        format: "scholar.zotero-batch/1",
        jobs: paths.map((folder, i) => ({
            job: path.posix.basename(folder),
            source: {
                manager: "zotero", library: "users/25", key: ["PARENT00", "PARENT04"][i],
                attachment_key: ["PDFKEY30", "PDFKEY38"][i], version: 7,
                paper_id: papers.get(["10.1234/x", "10.1234/other"][i]).id,
                doi: ["10.1234/x", "10.1234/other"][i],
            },
            sha256: ["a", "b"][i].repeat(64),
        })),
    });
    assert.deepEqual(calls.find(([name, path]) => name === "setPermissions" && path === file),
        ["setPermissions", file, 0o600]);
});

test("a collection containing one indexed paper requires an opt-in and still exports a batch", async () => {
    const { fields, parent, connect, answers, posts } = pdfPanel(1, { collection: true });
    parent.getTags = () => [{ tag: "Indexed" }];
    await connect();
    await fields["#fs-collection-pdfs"].onclick();
    assert.equal(fields["#fs-export"].disabled, true);
    const [box] = fields["#fs-pdfs"].children[0].children;
    box.checked = true;
    box.onchange();
    assert.equal(fields["#fs-export"].disabled, false);
    answers.push(true);
    await fields["#fs-export"].onclick();
    assert.equal(posts.length, 1);
    assert.match(fields["#fs-batch"].value, /\/batch-[0-9a-f-]+\.json$/);
});

test("the progress bar counts parents while scanning and only matched papers during sync and export", async () => {
    const progress = [];
    function snapshot(stage) {
        const bar = fields["#fs-work-bar"];
        progress.push([stage, bar.value, bar.max, fields["#fs-work-progress"].hidden]);
    }
    const { context, fields, pages, choose, connect, answers } = pdfPanel(3, {
        respond(body, paper) {
            snapshot("sync");
            return Response.json(paper);
        },
    });
    const worker = context.Zotero.PDFWorker;
    const read = worker.getFullText;
    worker.getFullText = (...args) => { snapshot("scan"); return read(...args); };
    const copy = context.IOUtils.copy;
    context.IOUtils.copy = (...args) => { snapshot("copy"); return copy(...args); };
    pages.set(32, "");
    pages.set(33, "DOI: 10.1234/unrelated");
    await connect();
    await choose();
    assert.equal(fields["#fs-work-progress"].hidden, true);
    answers.push(true);
    await fields["#fs-export"].onclick();
    assert.equal(fields["#fs-work-progress"].hidden, true);
    assert.deepEqual(progress, [
        ["scan", 0, 3, false], ["scan", 1, 3, false], ["scan", 1, 3, false], ["scan", 2, 3, false],
        ["sync", 0, 2, false], ["sync", 1, 2, false],
        ["copy", 0, 2, false], ["copy", 1, 2, false],
    ]);
});

test("closing the dialog during a scan stops before the next paper", async () => {
    const { context, fields, calls, choose, posts } = pdfPanel(3);
    const scanned = [];
    context.Zotero.PDFWorker.getFullText = async id => {
        scanned.push(id);
        fields["#fs-close"].onclick();
        return { text: "DOI: 10.1234/x" };
    };
    await choose();
    assert.deepEqual(scanned, [30]);
    assert.deepEqual(posts, []);
    assert.deepEqual(calls, []);
    assert.equal(fields["#fs-pdfs"].children.length, 0);
});

async function exportedBatch() {
    const panel = pdfPanel(2);
    const { context, fields, choose, answers } = panel;
    const files = new Map();
    const modified = new Map();
    const symlinks = new Set();
    const reads = [];
    const { stat, writeUTF8 } = context.IOUtils;
    context.Zotero.File.pathToFile = file => ({
        isSymlink: () => symlinks.has(file), parent: { isSymlink: () => false },
    });
    Object.assign(context.IOUtils, {
        getChildren: async dir => [...files.keys()].filter(p => path.dirname(p) === dir),
        stat: async file => ({ ...await stat(file), lastModified: modified.get(file) ?? 50 }),
        async writeUTF8(file, data, options) {
            await writeUTF8(file, data, options);
            files.set(file, JSON.parse(data));
        },
        async readJSON(file) {
            reads.push(file);
            if (!files.has(file)) throw new Error("Not found");
            return wire(files.get(file));
        },
    });
    await choose();
    answers.push(true);
    await fields["#fs-export-local"].onclick();
    await new Promise(resolve => setImmediate(resolve));
    const manifest = fields["#fs-batch"].value;
    const jobs = fields["#fs-jobs"].value.split("\n");
    function index(i) {
        const receipt = { parse_id: crypto.randomUUID(), source_sha256: files.get(manifest).jobs[i].sha256 };
        files.set(jobs[i] + "/indexed.json", receipt);
        return receipt;
    }
    return { ...panel, files, symlinks, modified, reads, manifest, jobs, index };
}

test("indexing progress survives closing and reopening the panel and follows the existing tag poll", async () => {
    const { context, fields, open, index, posts } = await exportedBatch();
    function check(view, count) {
        assert.equal(view["#fs-index-progress"].hidden, false);
        assert.equal(view["#fs-index-bar"].max, 2);
        assert.equal(view["#fs-index-bar"].value, count);
        assert.match(view["#fs-index-label"].textContent, new RegExp("Indexed " + count + " of 2"));
    }
    check(fields, 0);
    let poll;
    context.ChromeUtils = { importESModule: () => ({
        setInterval(callback) { poll = callback; return callback; },
        clearInterval() { poll = null; },
    }) };
    const stop = context.watchPDFTags();
    await new Promise(resolve => setImmediate(resolve));
    index(0);
    await poll();
    check(fields, 1);
    fields["#fs-close"].onclick();
    index(1);
    await poll();
    check(fields, 1);
    const reopened = open();
    await new Promise(resolve => setImmediate(resolve));
    check(reopened, 2);
    assert.deepEqual(posts, []);
    stop();
    assert.equal(poll, null);
});

test("local batches store the canonical DOI and older batches without it still show progress", async () => {
    const { context, files, jobs, manifest, index } = await exportedBatch();
    for (const [i, entry] of files.get(manifest).jobs.entries()) {
        const source = files.get(jobs[i] + "/source.json");
        assert.equal(source.doi, "10.1234/x");
        assert.equal(source.paper_id, undefined);
        assert.deepEqual(entry.source, source);
        delete source.doi;
        if (i === 1) source.paper_id = crypto.randomUUID();
        entry.source = wire(source);
        index(i);
    }
    assert.deepEqual(wire(await context.latestBatchProgress()), { indexed: 2, total: 2 });
});

test("the newest valid batch counts only matching receipts and ignores unsafe or stale files", async () => {
    const { context, files, symlinks, modified, reads, jobs, manifest, index } = await exportedBatch();
    const progress = async () => wire(await context.latestBatchProgress());
    const root = path.dirname(manifest);
    const older = root + "/batch-" + crypto.randomUUID() + ".json";
    const invalid = root + "/batch-" + crypto.randomUUID() + ".json";
    const linked = root + "/batch-" + crypto.randomUUID() + ".json";
    const [first] = files.get(manifest).jobs;
    files.set(older, { format: "scholar.zotero-batch/1", jobs: [first] });
    files.set(linked, files.get(older));
    symlinks.add(linked);
    modified.set(older, 10);
    modified.set(invalid, 60);
    modified.set(linked, 70);
    index(0);
    const receipt = index(1);
    for (const entries of [
        [{ ...first, job: "../" + first.job }],
        [{ ...first, source: { manager: "zotero" } }],
        [{ ...first, source: { ...first.source, paper_id: "invalid" } }],
        [{ ...first, source: { ...first.source, doi: "" } }],
        [{ ...first, source: { ...first.source, doi: "not-a-doi" } }],
        [{ ...first, source: { ...first.source, doi: "https://doi.org/10.1234/X" } }],
        [first, { ...first, job: path.basename(jobs[1]) }],
        [first, { ...first, source: { ...first.source, key: "OTHER001" } }],
    ]) {
        files.set(invalid, { format: "scholar.zotero-batch/1", jobs: entries });
        assert.deepEqual(await progress(), { indexed: 2, total: 2 });
    }
    assert.equal(reads.includes(linked), false);
    assert.ok(reads.every(p => p.startsWith(root + "/")));
    const pending = { indexed: 1, total: 2 };
    for (const target of [jobs[1], jobs[1] + "/source.json", jobs[1] + "/indexed.json"]) {
        symlinks.add(target);
        assert.deepEqual(await progress(), pending);
        symlinks.delete(target);
    }
    for (const mismatch of [{ parse_id: "invalid" }, { source_sha256: "b".repeat(64) }]) {
        files.set(jobs[1] + "/indexed.json", { ...receipt, ...mismatch });
        assert.deepEqual(await progress(), pending);
    }
    files.set(jobs[1] + "/indexed.json", receipt);
    files.get(jobs[1] + "/source.json").version++;
    assert.deepEqual(await progress(), pending);
    assert.equal(await context.latestBatchProgress(AbortSignal.abort()), null);
});

test("a failed collection manifest write rolls back the new jobs and leaves no paths to import", async () => {
    const { context, fields, connect, answers, calls } = pdfPanel(2, { collection: true });
    await connect();
    await fields["#fs-collection-pdfs"].onclick();
    const write = context.IOUtils.writeUTF8;
    context.IOUtils.writeUTF8 = async (file, ...args) => {
        if (file.includes("/batch-")) throw new Error("disk full");
        return write(file, ...args);
    };
    answers.push(true);
    await fields["#fs-export"].onclick();
    const jobs = calls.filter(([name, path]) => name === "makeDirectory" && path.includes("/scholar-"));
    assert.equal(jobs.length, 2);
    for (const [, job] of jobs) {
        assert.deepEqual(calls.find(([name, path]) => name === "remove" && path === job),
            ["remove", job, { recursive: true }]);
    }
    assert.equal(fields["#fs-status"].className, "error");
    assert.equal(fields["#fs-work-progress"].hidden, true);
    assert.equal(fields["#fs-batch"].value, "");
    assert.equal(fields["#fs-jobs"].value, "");
});

test("an unreadable PDF falls through to the next match and an unmatched parent never syncs", async () => {
    const { fields, choose, pages, calls, connect, answers, posts } = pdfPanel(2);
    pages.set(30, new Error("encrypted"));
    pages.set(32, "DOI: 10.1234/other");
    pages.set(33, "");
    await connect();
    await choose();
    assert.equal(fields["#fs-skipped"].hidden, false);
    assert.equal(fields["#fs-skipped"].children.length, 1);
    assert.match(fields["#fs-skipped"].children[0].textContent, /Paper.*\s\w+/);
    assert.equal(fields["#fs-pdfs"].children.length, 1);
    answers.push(true);
    await fields["#fs-export"].onclick();
    assert.deepEqual(posts.map(body => body.external.key), ["PARENT00"]);
    assert.deepEqual(calls.filter(([name]) => name === "copy").map(([, path]) => path), ["/local/31"]);
    assert.deepEqual(calls.filter(([name]) => name === "writeUTF8").map(([, , source]) =>
        JSON.parse(source).attachment_key), ["PDFKEY31"]);
});

test("a rescan with no verified PDFs clears the previous selection and blocks both export paths", async () => {
    const { fields, choose, pages, calls, connect, answers, posts } = pdfPanel();
    await choose();
    assert.equal(fields["#fs-export-local"].disabled, false);
    pages.set(30, "DOI: 10.1234/wrong");
    pages.set(31, "");
    await choose();
    assert.equal(fields["#fs-skipped"].hidden, false);
    assert.equal(fields["#fs-pdfs"].children.length, 0);
    assert.equal(fields["#fs-export-local"].disabled, true);
    answers.push(true);
    await fields["#fs-export-local"].onclick();
    await connect();
    assert.equal(fields["#fs-export"].disabled, true);
    await fields["#fs-export"].onclick();
    assert.deepEqual(posts, []);
    assert.deepEqual(calls, []);
    assert.deepEqual(answers, [true]);
});

test("a failed sync or unverified Scholar mapping stops the whole export without local fallback", async () => {
    const external = { manager: "zotero", library: "users/25", key: "PARENT01" };
    for (const invalid of [
        null, { id: undefined }, { id: "not-a-uuid" },
        { doi: undefined }, { doi: "see 10.1234/x" }, { doi: "10.1234/other" },
        { external_items: [{ ...external, manager: "other" }] },
        { external_items: [{ ...external, library: "users/99" }] },
        { external_items: [{ ...external, key: "OTHER001" }] },
    ]) {
        const { fields, calls, choose, connect, answers, posts } = pdfPanel(2, {
            respond(body, paper) {
                if (body.external.key === "PARENT00") return Response.json(paper);
                if (!invalid) return Response.json({}, { status: 403 });
                return Response.json({ ...paper, ...invalid });
            },
        });
        await choose();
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
    const { fields, calls, choose, connect, answers, posts } = pdfPanel(1, {
        respond: (body, paper) => body.external.expected_revision === 5 ? Response.json(paper)
            : Response.json({ membership_revision: 5 }, { status: 409 }),
    });
    await connect();
    await choose();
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
    const { fields, calls, choose, connect, answers, posts, first, attachments } = pdfPanel(2, {
        respond(body, paper) {
            first.version++;
            return Response.json(paper);
        },
    });
    await connect();
    await choose();
    answers.push(true, true);
    attachments[2].version++;
    await fields["#fs-export"].onclick();
    assert.equal(fields["#fs-status"].className, "error");
    assert.deepEqual(posts, []);
    assert.deepEqual(calls, []);
    attachments[2].version--;
    await fields["#fs-export"].onclick();
    assert.equal(posts.length, 2);
    assert.equal(fields["#fs-status"].className, "error");
    assert.equal(calls.some(([name]) => name === "copy"), false);
});

test("a changed parent DOI invalidates the match even before Zotero updates its version", async () => {
    const { fields, calls, parent, choose, connect, answers, posts } = pdfPanel();
    await connect();
    await choose();
    const original = parent.getField;
    parent.getField = field => field === "DOI" ? "10.1234/replacement" : original(field);
    answers.push(true);
    await fields["#fs-export"].onclick();
    assert.equal(fields["#fs-status"].className, "error");
    assert.deepEqual(posts, []);
    assert.deepEqual(calls, []);
});

test("local export rechecks DOI validity even if the same identifier is still present", async () => {
    const { fields, calls, parent, choose, answers } = pdfPanel();
    await choose();
    const original = parent.getField;
    parent.getField = field => field === "DOI" ? "see 10.1234/x" : original(field);
    answers.push(true);
    await fields["#fs-export-local"].onclick();
    assert.equal(fields["#fs-status"].className, "error");
    assert.equal(calls.some(([name]) => name === "copy"), false);
});

test("a changed copy with identical size and mtime is removed before writing its binding", async () => {
    const { context, parent, calls } = pdfFixture();
    const choices = await context.pdfChoices([parent], "users/25");
    context.IOUtils.computeHexDigest = async path => (path.endsWith("/input.pdf") ? "b" : "a").repeat(64);
    await assert.rejects(context.exportPDFs(choices, "/jobs", new AbortController().signal));
    const [job] = calls.filter(([name]) => name === "makeDirectory").map(([, path]) => path);
    assert.ok(job);
    assert.deepEqual(calls.filter(([name]) => name === "remove"), [["remove", job, { recursive: true }]]);
    assert.equal(calls.some(([name]) => name === "writeUTF8"), false);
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
    const { context, parent, parents, attachments, calls } = pdfFixture(2);
    const choices = await context.pdfChoices(parents, "users/25");
    const run = () => context.exportPDFs(choices, "/private/path", new AbortController().signal);
    parent.version++;
    await assert.rejects(run, /export stopped/);
    assert.deepEqual(calls, []);
    parent.version--;
    context.IOUtils.copy = async source => {
        if (source === "/local/32") attachments[2].dateModified = "2026-12-24 12:45:40";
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
    const binding = { ...context.pdfSource(parent, first, "users/25"), doi: "10.1234/x" };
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

test("a connected job accepts only a notice with its bound Scholar paper UUID", async () => {
    const { context, notify, saves, files, job } = tagFixture();
    const source = files.get(job + "/source.json");
    source.paper_id = crypto.randomUUID();
    const notice = notify("indexed", { source: { ...source, paper_id: crypto.randomUUID() } });
    await context.applyPDFTags();
    assert.deepEqual(saves, []);
    assert.equal(files.has(notice), true);
    notify("indexed");
    await context.applyPDFTags();
    assert.deepEqual(saves, [["review", "Indexed"]]);
    assert.equal(files.has(notice), false);
});

test("connected and local indexing notices require the same publication DOI on the current parent", async () => {
    for (const connected of [true, false]) {
        const { context, parent, notify, saves, files, job } = tagFixture();
        if (connected) files.get(job + "/source.json").paper_id = crypto.randomUUID();
        const notice = notify("indexed");
        const original = parent.getField;
        let doi = "10.1234/other";
        parent.getField = key => key === "DOI" ? doi : original(key);
        await context.applyPDFTags();
        assert.deepEqual(saves, []);
        assert.equal(files.has(notice), true);
        doi = "https://doi.org/10.1234/X";
        await context.applyPDFTags();
        assert.deepEqual(saves, [["review", "Indexed"]]);
        assert.equal(files.has(notice), false);
    }
});

test("indexing notices reject malformed or noncanonical saved DOIs even if both files agree", async () => {
    for (const doi of ["", "not-a-doi", "10.1234/X", "https://doi.org/10.1234/x"]) {
        const { context, notify, saves, files, job } = tagFixture();
        files.get(job + "/source.json").doi = doi;
        const notice = notify("indexed");
        await context.applyPDFTags();
        assert.deepEqual(saves, []);
        assert.equal(files.has(notice), true);
    }
});

test("older indexing notices without a saved DOI work across a Zotero Sync version advance", async () => {
    for (const connected of [true, false]) {
        const { context, first, notify, saves, files, job } = tagFixture();
        const source = files.get(job + "/source.json");
        delete source.doi;
        if (connected) source.paper_id = crypto.randomUUID();
        const notice = notify("indexed");
        first.version++;
        await context.applyPDFTags();
        assert.deepEqual(saves, [["review", "Indexed"]]);
        assert.equal(files.has(notice), false);
    }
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
        ({ files, job }, signal) => {
            files.get(signal).source.paper_id = files.get(job + "/source.json").paper_id = "invalid";
        },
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
