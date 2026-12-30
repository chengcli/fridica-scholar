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
    const pageCounts = new Map();
    const reads = [];
    context.Zotero.PDFWorker = {
        async getFullText(id, limit) {
            reads.push([id, limit]);
            const text = pages.get(id) ?? "DOI: 10.1234/x";
            if (text instanceof Error) throw text;
            if (Array.isArray(text)) {
                const prefix = text.slice(0, limit);
                return { text: prefix.join("\n\n\f").trim(), totalPages: text.length, extractedPages: prefix.length };
            }
            return { text, totalPages: pageCounts.get(id) ?? 1 };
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
        context, parents, attachments, calls, reads, pages, pageCounts, digests,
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

test("a cover and leading blank scans preserve physical match pages in the preview", async () => {
    const title = "Cloud cover by latitude";
    for (const front of [["Publisher banner"], [""], ["", ""], ["", "", "", "", ""]]) {
        const { parent, pages, fields, choose, reads } = pdfPanel();
        const original = parent.getField;
        parent.getField = name => name === "title" ? title : original(name);
        pages.set(30, [...front, title + "\nDOI: 10.1234/x\nAbstract", "", ""]);
        await choose();
        const [box, label] = fields["#fs-pdfs"].children[0].children;
        assert.equal(box.checked, true);
        assert.ok(label.includes("Matched by DOI on PDF page " + (front.length + 1)));
        assert.ok(reads.every(([id]) => id === 30));
    }
});

test("a collection match uses only the article header and its publication DOI", async () => {
    const { context, parent, pages, reads } = pdfFixture();
    const title = "Cloud cover by latitude";
    parent.getField = name => ({ title, DOI: "10.48550/arXiv.2210.12345", pages: "10-12" })[name] || "";
    pages.set(30, [
        "Table of contents\n" + title + "\n10.48550/arXiv.2210.12345",
        "A different article\nDOI: 10.1234/unrelated\nAbstract", "References",
        "Lee et al., " + title + ". arXiv:2210.12345", "Another paper",
        title + "\narXiv:2210.12345v2\nDOI: 10.1234/journal\nAbstract", "Methods", "References",
    ]);
    const [choice] = await context.pdfChoices([parent], "users/25");
    assert.equal(choice.matchPage, 6);
    assert.equal(choice.match, "arXiv ID");
    assert.deepEqual(wire(choice.printedDOIs), ["10.1234/journal"]);
    assert.deepEqual(wire(choice.pageRange), { first: 6, last: 8, total: 8 });
    assert.deepEqual(reads, [[30, 1], [30, 8]]);
});

test("a distinct next article ends the selected paper even when the first page matches", async () => {
    for (const front of [[], ["Contents", "Another paper DOI: 10.1234/other Abstract"]]) {
        const { pages, choose, fields } = pdfPanel();
        // Zotero can flatten separate lines in the PDF into a single text run.
        pages.set(30, [...front, "Paper DOI: 10.1234/x Abstract", "Methods",
            "References\nSmith et al. DOI: 10.1234/cited",
            "New study DOI: 10.1234/next Abstract", "Details"]);
        await choose();
        const [, label] = fields["#fs-pdfs"].children[0].children;
        assert.ok(label.includes("Only pages " + (front.length + 1) + "–" + (front.length + 3)
            + " of " + (front.length + 5)));
    }
});

test("a simple inclusive page count can bound an article within a collection", async () => {
    const { context, parent, pages } = pdfFixture();
    const get = parent.getField;
    parent.getField = key => key === "pages" ? "S10–S12" : get(key);
    pages.set(30, ["Table of contents", "First work\nAbstract", "Paper\nDOI: 10.1234/x\nAbstract",
        "Methods", "References", "Another article\nAbstract", "Other pages"]);
    const [choice] = await context.pdfChoices([parent], "users/25");
    assert.deepEqual(wire(choice.pageRange), { first: 3, last: 5, total: 7 });
});

test("unclear ranges are skipped, saved for review and cleared by a clean rescan", async () => {
    const { context, parent, fields, posts, choose, pages } = pdfPanel();
    const { files } = panelFiles(context);
    const marker = context.pdfJobsFolder() + "/pdf-scan-users-25-PARENT00.json";
    parent.getAttachments = () => [30];
    const get = parent.getField;
    const header = "Paper\nDOI: 10.1234/x\nAbstract";
    for (const [texts, length, first] of [
        [["Contents", "Other article\nAbstract", header, "More"], "", 3],
        [[header, "Body", "Another paper\nAbstract"], "", 1],
        [[header, "Body", "References\nNext work\nDOI: 10.1234/next\nAbstract"], "11–13", 1],
        [[header, "Body", "New study\nDOI: 10.1234/next\nAbstract", "Body"], "11–14", 1],
        [[header, "Body", header, "Body"], "", 1],
        [[header, "Body", "A second study\n10.1234/other"], "", 1],
        [["Publisher download DOI: 10.1234/x", "Different work DOI: 10.1234/z Abstract"], "", 1],
        [[header, "References", "Other study DOI: 10.1234/z"], "", 1],
        [[header, ...Array(1000).fill("Other")], "", null],
    ]) {
        parent.getField = key => key === "pages" ? length : get(key);
        pages.set(30, texts);
        await choose();
        assert.equal(fields["#fs-pdfs"].children.length, 0);
        assert.equal(fields["#fs-export-local"].disabled, true);
        assert.match(fields["#fs-skipped"].children[0].textContent, /page range unclear/);
        assert.deepEqual(files.get(marker).warnings, [{ kind: "range", first, total: texts.length }]);
    }
    assert.deepEqual(posts, []);
    pages.set(30, [header, "Methods", "References"]);
    await choose();
    assert.equal(fields["#fs-pdfs"].children.length, 1);
    assert.deepEqual(files.get(marker).warnings, []);
});

test("an uncertain collection yields to a matching standalone attachment without a range warning", async () => {
    const { context, parent, pages } = pdfFixture();
    const header = "Paper DOI: 10.1234/x Abstract";
    pages.set(30, ["Contents", header, "Body"]);
    pages.set(31, [header, "Methods", "[8] Smith, 2014. Another paper\nDOI: 10.1234/cited"]);
    const scans = [];
    const [choice] = await context.pdfChoices([parent], "users/25", null, null, null, null,
        (item, warnings) => scans.push(wire(warnings)));
    assert.equal(choice.attachmentID, 31);
    assert.equal(choice.pageRange, undefined);
    assert.deepEqual(scans, [[{ kind: "multiple", actual: 2 }]]);
});

test("a banner printing the target DOI cannot displace the actual article opening", async () => {
    const { context, parent, pages } = pdfFixture();
    pages.set(30, ["Publisher download DOI: 10.1234/x",
        "Contents lists available at ScienceDirect\nPaper\nDOI: 10.1234/x\nAbstract", "Text"]);
    const [choice] = await context.pdfChoices([parent], "users/25");
    assert.deepEqual(wire(choice.pageRange), { first: 2, last: 3, total: 3 });
});

test("URLs continued from a bibliography and running identifiers do not cut a paper short", async () => {
    const { context, parent, pages } = pdfFixture();
    pages.set(30, ["Paper DOI: 10.1234/x Abstract", "DOI: 10.1234/x\nMethods",
        "References\nSmith, 2022.", "https://doi.org/10.1234/study\nNext reference",
        "Lee et al. 2023. More results\nDOI: 10.1234/other"]);
    const [choice] = await context.pdfChoices([parent], "users/25");
    assert.equal(choice.attachmentID, 30);
    assert.equal(choice.pageRange, undefined);
});

test("cancelling while searching a collection stops before scanning a fallback copy", async () => {
    const { context, parent, pages, reads } = pdfFixture();
    const signal = { aborted: false };
    const worker = context.Zotero.PDFWorker, read = worker.getFullText;
    pages.set(30, ["", "Paper DOI: 10.1234/x Abstract", ""]);
    worker.getFullText = async (id, limit) => {
        if (limit > 1) signal.aborted = true;
        return read(id, limit);
    };
    const choices = await context.pdfChoices([parent], "users/25", signal, assert.fail);
    assert.equal(choices.length, 0);
    assert.deepEqual(reads, [[30, 1], [30, 3]]);
});

test("a changed page count or incomplete worker response cannot authorize a whole file", async () => {
    for (const invalid of [{ totalPages: 3 }, { extractedPages: 1 }]) {
        const { context, parent } = pdfFixture();
        context.Zotero.PDFWorker.getFullText = async (id, limit) => ({
            totalPages: 2, text: "DOI: 10.1234/x", ...(limit === 1 ? {} : invalid),
        });
        assert.equal((await context.pdfChoices([parent], "users/25")).length, 0);
    }
});

test("later citations, conflicting headers and supplementary material never authorize a PDF", async () => {
    const { context, parent, pages } = pdfFixture();
    const title = "Cloud cover by latitude";
    const original = parent.getField;
    parent.getField = name => name === "title" ? title : original(name);
    pages.set(30, [
        "An unrelated article\nDOI: 10.1234/other", "References\n" + title + "\nDOI: 10.1234/x",
        "Lee et al. " + title + ". DOI: 10.1234/x", "DOI: 10.1234/x", title,
        "Supplementary information for " + title + "\nDOI: 10.1234/x\nAbstract",
        title + "\nDOI: 10.1234/wrong\nAbstract", title + "\narXiv:2210.12346\nAbstract",
    ]);
    pages.set(31, ["Publisher cover", "Journal\nCLOUD cov-\ner by latitude\nAuthor\nAbstract"]);
    const [choice] = await context.pdfChoices([parent], "users/25");
    assert.equal(choice.attachmentID, 31);
    assert.equal(choice.match, "title");
    assert.equal(choice.matchPage, 2);
});

test("the page count before a matching article cannot hide a severely truncated copy", async () => {
    const { context, parent, pages } = pdfFixture();
    const original = parent.getField;
    parent.getField = name => name === "pages" ? "10–18" : original(name);
    const header = "Paper\nDOI: 10.1234/x\nAbstract";
    pages.set(30, [...Array(12).fill("Another article"), header, "Body"]);
    pages.set(31, ["Cover", header, ...Array(7).fill("Body")]);
    const [choice] = await context.pdfChoices([parent], "users/25");
    assert.equal(choice.attachmentID, 31);
});

test("a two-page excerpt is reported unless a complete matching attachment is available", async () => {
    const { context, parent, first, second, pages, pageCounts, reads } = pdfFixture();
    const getField = parent.getField;
    parent.getField = name => name === "pages" ? "1633–1656" : getField(name);
    pageCounts.set(first.id, 2);
    pageCounts.set(second.id, 24);
    const skipped = [];
    const scan = () => context.pdfChoices([parent], "users/25", undefined,
        (item, reason) => skipped.push([item.key, reason]));
    pages.set(second.id, "DOI: 10.1234/other");
    assert.equal((await scan()).length, 0);
    assert.deepEqual(skipped, [[parent.key, "Likely incomplete PDF (2 of 24 pages)"]]);

    skipped.length = 0;
    pages.set(second.id, "DOI: 10.1234/x");
    const choices = await scan();
    assert.deepEqual(wire(choices.map(pdf => pdf.attachmentID)), [second.id]);
    assert.deepEqual(reads.slice(-3), [[first.id, 1], [second.id, 1], [second.id, 24]]);
    assert.deepEqual(skipped, []);
});

test("minor page differences and extra stored PDFs are advisory without reading past a match", async () => {
    const { context, parents, pageCounts, reads } = pdfFixture(2);
    parents[0].getAttachments = () => [30];
    const getField = parents[0].getField;
    parents[0].getField = name => name === "pages" ? "1633-1656" : getField(name);
    pageCounts.set(30, 22);
    const hashed = [];
    context.IOUtils.computeHexDigest = async file => {
        hashed.push(file);
        return "a".repeat(64);
    };
    const scans = [];
    const choices = await context.pdfChoices(parents, "users/25", null, null, null, null,
        (item, warnings) => scans.push([item.key, wire(warnings)]));
    assert.deepEqual(wire(choices.map(pdf => pdf.attachmentID)), [30, 32]);
    assert.deepEqual(scans, [
        ["PARENT00", [{ kind: "short", actual: 22, expected: 24 }]],
        ["PARENT01", [{ kind: "multiple", actual: 2 }]],
    ]);
    assert.deepEqual(reads, [[30, 1], [30, 22], [32, 1]]);
    assert.deepEqual(hashed, ["/local/30", "/local/32"]);
});

function pdfPanel(count = 1, { collection = false, respond, resolve, plan, readOnly = false, profiles = [] } = {}) {
    const fixture = pdfFixture(count);
    const { context, parents } = fixture;
    const makeNode = () => ({
        value: "", children: [], setAttribute() {},
        append(...nodes) { this.children.push(...nodes); },
        replaceChildren(...nodes) { this.children = nodes; },
    });
    context.DOMParser = class { parseFromString() { return {}; } };
    context.Zotero.Collections.getByLibrary = () => [];
    const answers = [], prompts = [];
    const posts = [];
    const libraryID = plan && crypto.randomUUID();
    const plans = [];
    const lookups = [];
    const requests = [];
    const papers = new Map();
    context.fetch = async (url, options) => {
        requests.push(url);
        if (options.method === "GET") {
            if (url === "https://scholar.test/v1/health") return Response.json({ status: "ok", library_id: libraryID });
            if (url === "https://scholar.test/v1/library/me" && plan) {
                return Response.json({ library_id: libraryID, write: !readOnly });
            }
            if (url === "https://scholar.test/v1/authors") return Response.json(profiles);
        }
        assert.equal(options.method, "POST");
        const body = JSON.parse(options.body);
        if (url === "https://scholar.test/v1/library/content/plan" && plan) {
            plans.push(body);
            const paper = papers.get(body.source.doi);
            return plan(body, {
                paper_id: paper.id, doi: paper.doi, article_id: paper.article_id,
                status: "ready", parse_id: crypto.randomUUID(), profile_id: "b".repeat(64),
            });
        }
        if (url === "https://scholar.test/v1/papers/resolve-doi") {
            assert.equal(options.headers.Authorization, "Bearer metadata");
            lookups.push(body);
            return resolve ? resolve(body, options.signal)
                : Response.json({ doi: null, paper_id: null, origin: "unresolved" });
        }
        assert.equal(url, "https://scholar.test/v1/papers");
        posts.push(body);
        const doi = body.doi?.toLowerCase().replace(/^https:\/\/doi\.org\//, "") ?? null;
        const key = doi || body.external.key;
        if (!papers.has(key)) papers.set(key, { id: crypto.randomUUID(), doi, external_items: [], authors: [] });
        const paper = papers.get(key);
        if (plan && doi) paper.article_id ??= crypto.randomUUID();
        if (!paper.external_items.some(item => item.key === body.external.key)) paper.external_items.push(body.external);
        return respond ? respond(body, paper) : Response.json(paper);
    };
    vm.runInContext(source("bootstrap.js"), context);
    const window = {
        AbortController, AbortSignal, confirm: text => { prompts.push(text); return answers.shift(); },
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
    return { ...fixture, fields, open, choose, uncheck, connect, answers, prompts, posts, lookups, requests, papers, plans };
}

function trackIndexTag(parent, editable = true) {
    const saved = [];
    Object.assign(parent, {
        isEditable: () => editable,
        hasChanged: () => false,
        addTag: tag => saved.push(tag),
        saveTx: async () => saved.push("saved"),
    });
    return saved;
}

test("personal sessions scope author browsing and send only journal claims on metadata sync", async () => {
    const p = pdfPanel(1, {
        profiles: [{ id: crypto.randomUUID(), name: "A. Lee" }],
        plan: () => assert.fail("metadata-only sync cannot start processing"),
    });
    const original = p.parent.getField;
    p.parent.getField = key => key === "ISSN" ? "0028-0836, 2434561x, 00280836 (private note)" : original(key);
    await p.connect();
    assert.match(p.fields["#fs-endpoint"].textContent, /Private library/);
    const box = p.fields["#fs-authors"].children[0].children[0];
    box.checked = true;
    box.onchange();
    await p.fields["#fs-sync"].onclick();
    for (const id of ["create", "edit", "link", "unlink", "review", "timeline", "scan", "discover"]) {
        assert.equal(p.fields["#fs-" + id].hidden, true);
        assert.equal(p.fields["#fs-" + id].disabled, true);
    }
    assert.equal(p.fields["#fs-research-actions"].hidden, true);
    assert.equal(p.posts.length, 1);
    assert.deepEqual(p.posts[0].issns, ["0028-0836", "2434-561X"]);
    assert.equal(p.context.itemPayload(p.parent).issns, undefined);
    assert.doesNotMatch(JSON.stringify(p.posts), /private note/i);
    assert.deepEqual(p.plans, []);
});

test("a delegated private reader can browse but cannot sync or export", async () => {
    const p = pdfPanel(1, { readOnly: true, plan: () => assert.fail() });
    await p.connect();
    assert.match(p.fields["#fs-endpoint"].textContent, /Read only/);
    for (const id of ["sync", "choose-pdfs", "collection-pdfs", "export"]) {
        assert.equal(p.fields["#fs-" + id].disabled, true);
    }
    assert.equal(p.fields["#fs-workspace"].hidden, false);
    assert.deepEqual(p.posts, []);
});

test("private export reuses an authorized index without sending a digest or creating a job", async () => {
    const p = pdfPanel(1, { plan: (_, ready) => Response.json(ready) });
    const writes = trackIndexTag(p.parent);
    p.first.clientVersion = 23;
    await p.connect();
    await p.choose();
    p.answers.push(true);
    await p.fields["#fs-export"].onclick();
    assert.deepEqual(p.plans, [{ source: {
        manager: "zotero", library: "users/25", key: p.parent.key, attachment_key: p.first.key,
        version: 7, paper_id: p.papers.get("10.1234/x").id, doi: "10.1234/x",
    } }]);
    assert.deepEqual(writes, ["Indexed", "saved"]);
    assert.deepEqual(p.calls, []);
    assert.equal(p.fields["#fs-jobs"].hidden, true);
    assert.equal(p.fields["#fs-batch-info"].hidden, true);
    assert.match(p.fields["#fs-status"].textContent, /Reused.*No PDF jobs/);
});

test("private collection exports only pending work and checks local Indexed tags on the server", async () => {
    const states = ["ready", "wait", "embedding", "parse"];
    const p = pdfPanel(4, { collection: true, plan: (_, reply) => {
        assert.equal(p.posts.length, 4);
        return Response.json({ ...reply, status: states[p.plans.length - 1] });
    } });
    const writes = p.parents.map(parent => trackIndexTag(parent));
    p.parents[1].getTags = () => [{ tag: "Indexed" }];
    for (const [i, parent] of p.parents.entries()) {
        const original = parent.getField;
        parent.getField = key => key === "DOI" ? "10.1234/paper" + i : original(key);
        p.pages.set(parent.getAttachments()[0], "DOI: 10.1234/paper" + i);
    }
    await p.connect();
    await p.fields["#fs-collection-pdfs"].onclick();
    p.answers.push(true);
    await p.fields["#fs-export"].onclick();
    assert.equal(p.plans.length, 4);
    assert.deepEqual(writes, [["Indexed", "saved"], [], [], []]);
    const batch = p.calls.find(([op, path]) => op === "writeUTF8" && path === p.fields["#fs-batch"].value);
    assert.deepEqual(JSON.parse(batch[2]).jobs.map(job => job.source.key), ["PARENT01", "PARENT02", "PARENT03"]);
    assert.deepEqual(p.calls.filter(([op]) => op === "copy").map(([, path]) => path),
        ["/local/32", "/local/34", "/local/36"]);
    assert.match(p.fields["#fs-status"].textContent, /Reused.*1 item.*exported 3/);
});

test("private index reuse rejects a different edition, item, digest or failed preflight", async () => {
    for (const change of ["article_id", "paper_id", "doi", "status", "profile_id", "parse_id", "digest", "version", "error"]) {
        const p = pdfPanel(1, { plan: (_, ready) => {
            if (change === "error") return Response.json({}, { status: 403 });
            if (change === "digest") p.digests.set("/local/30", "b".repeat(64));
            else if (change === "version") p.first.version++;
            else ready[change] = change === "parse_id" ? "bad" : crypto.randomUUID();
            return Response.json(ready);
        } });
        const writes = trackIndexTag(p.parent);
        await p.connect();
        await p.choose();
        p.answers.push(true);
        await p.fields["#fs-export"].onclick();
        assert.equal(p.fields["#fs-status"].className, "error", change);
        assert.deepEqual(writes, []);
        assert.deepEqual(p.calls, []);
    }
});

test("private preprint sync needs a distinct article UUID and the selected DOI before planning", async () => {
    for (const changed of [{ article_id: null }, { doi: "10.1234/journal" }]) {
        const p = pdfPanel(1, {
            plan: () => assert.fail("an unverified article cannot request a plan"),
            respond: (_, paper) => Response.json({ ...paper, arxiv_id: "2501.12345", ...changed }),
        });
        const original = p.parent.getField;
        p.parent.getField = key => ({ DOI: "10.48550/arXiv.2501.12345v2", extra: "" })[key] ?? original(key);
        p.pages.set(30, "arXiv:2501.12345v2\nDOI: 10.1234/journal");
        await p.connect();
        await p.choose();
        p.answers.push(true);
        await p.fields["#fs-export"].onclick();
        assert.equal(p.posts.length, 1);
        assert.equal(p.fields["#fs-status"].className, "error");
        assert.deepEqual(p.plans, []);
        assert.deepEqual(p.calls, []);
    }
});

test("private reuse leaves an uneditable Zotero parent alone and does not duplicate work", async () => {
    const p = pdfPanel(1, { plan: (_, ready) => Response.json(ready) });
    const writes = trackIndexTag(p.parent, false);
    await p.connect();
    await p.choose();
    p.answers.push(true);
    await p.fields["#fs-export"].onclick();
    assert.deepEqual(writes, []);
    assert.deepEqual(p.calls, []);
    assert.match(p.fields["#fs-status"].textContent, /Could not save Indexed/);
});

test("an offline scan skips a missing DOI but manual metadata sync can still proceed", async () => {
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

function doiPanel({ collection = false, count = 1, resolve, respond } = {}) {
    const panel = pdfPanel(count, {
        collection, respond,
        resolve: resolve ?? (() => Response.json({ doi: "10.1234/x", origin: "crossref", paper_id: null })),
    });
    const { parent, fields, choose } = panel;
    const metadata = { title: "Cloud cover by latitude on hot Jupiters", DOI: "" };
    const original = parent.getField;
    const writes = [];
    Object.assign(parent, {
        getField: name => metadata[name] ?? original(name),
        isEditable: () => true,
        hasChanged: () => false,
        setField: (name, value) => writes.push([name, value]),
        saveTx: async () => writes.push("saved"),
    });
    const scan = collection ? () => fields["#fs-collection-pdfs"].onclick() : choose;
    return { ...panel, metadata, writes, scan };
}

test("connected scans resolve missing DOIs through Scholar and sync only after consent", async () => {
    for (const origin of ["crossref", "library"]) {
        const paperID = crypto.randomUUID();
        const panel = doiPanel({
            collection: origin === "library",
            resolve: () => Response.json({ doi: "10.1234/x", origin, paper_id: origin === "library" ? paperID : null }),
        });
        const { context, parent, fields, answers, lookups, writes, calls, posts, pages, papers } = panel;
        if (origin === "library") {
            papers.set("10.1234/x", { id: paperID, doi: "10.1234/x", external_items: [], authors: [] });
        }
        pages.set(30, "DOI: 10.1234/unrelated");
        const payload = wire(context.itemPayload(parent));
        await panel.connect();
        await panel.scan();
        assert.deepEqual(lookups, [{
            title: payload.title, year: payload.year, journal: payload.journal, arxiv_id: "2210.12345",
            contributors: [payload.contributors[0]],
            external: { manager: "zotero", library: "users/25", key: parent.key, version: parent.version },
        }]);
        assert.deepEqual(panel.reads, [[30, 1], [31, 1]]);
        assert.equal(fields["#fs-pdfs"].children.length, 1);
        assert.match(fields["#fs-pdfs"].children[0].children[1], /PDFKEY31/);
        answers.push(false, true);
        await fields["#fs-export"].onclick();
        assert.deepEqual(posts, []);
        assert.deepEqual(calls, []);
        await fields["#fs-export"].onclick();
        assert.deepEqual(posts, [{ ...payload, doi: "10.1234/x" }]);
        const [, , json] = calls.find(([name, file]) => name === "writeUTF8" && file.endsWith("/source.json"));
        const binding = JSON.parse(json);
        assert.equal(binding.attachment_key, "PDFKEY31");
        assert.equal(binding.doi, "10.1234/x");
        assert.equal(binding.doi_origin, origin);
        assert.equal(binding.paper_id, papers.get(binding.doi).id);
        assert.ok(panel.requests.every(url => new URL(url).origin === "https://scholar.test"));
        assert.deepEqual(writes, []);
        assert.equal(parent.getField("DOI"), payload.doi ?? "");
    }
});

test("DataCite suggestions match the preprint ID even alongside a journal DOI", async () => {
    const doi = "10.48550/arxiv.2210.12345";
    for (const hasHint of [true, false]) {
        const p = doiPanel({
            resolve: () => Response.json({ doi, origin: "datacite", paper_id: null }),
        });
        if (!hasHint) p.metadata.extra = "";
        p.pages.set(30, p.metadata.title + "\narXiv:2210.12346");
        p.pages.set(31, "arXiv:2210.12345v1\nDOI: 10.1234/journal");
        await p.connect();
        await p.scan();
        assert.equal(p.lookups[0].arxiv_id, hasHint ? "2210.12345" : undefined);
        assert.deepEqual(p.reads, [[30, 1], [31, 1]]);
        assert.match(p.fields["#fs-pdfs"].children[0].children[1], /PDFKEY31.*DataCite.*Matched by arXiv ID/);
        assert.deepEqual(p.posts, []);
        p.answers.push(true);
        await p.fields["#fs-export"].onclick();
        assert.equal(p.posts[0].doi, doi);
        assert.equal(p.posts[0].arxiv_id, hasHint ? "2210.12345v2" : undefined);
        const source = JSON.parse(p.calls.find(([name]) => name === "writeUTF8")[2]);
        assert.equal(source.doi, doi);
        assert.equal(source.doi_origin, "datacite");
        assert.equal(source.paper_id, p.papers.get(doi).id);
        assert.deepEqual(p.writes, []);
    }
});

test("reject registry mismatches and conflicting arXiv IDs", async () => {
    for (const [origin, doi] of [
        ["datacite", "10.1234/x"], ["datacite", "10.48550/arxiv.2210.12346"],
        ["crossref", "10.48550/arxiv.2210.12345"],
    ]) {
        const p = doiPanel({ resolve: () => Response.json({ doi, origin, paper_id: null }) });
        await p.connect();
        await p.scan();
        assert.equal(p.fields["#fs-skipped"].children.length, 1);
        assert.deepEqual(p.reads, []);
        assert.deepEqual(p.posts, []);
        assert.deepEqual(p.writes, []);
    }
});

function arxivPanel(options) {
    const panel = doiPanel(options);
    panel.metadata.DOI = "https://doi.org/10.48550/arXiv.2501.12345v2";
    panel.metadata.extra = "";
    panel.pages.set(30, "arXiv:2501.12345v2\nDOI: 10.1234/journal");
    return panel;
}

test("an explicit arXiv DOI exports directly and keeps the versioned ID in Scholar metadata", async () => {
    for (const connected of [false, true]) {
        const p = arxivPanel();
        const original = p.metadata.DOI;
        if (connected) await p.connect();
        await p.scan();
        assert.deepEqual(p.lookups, []);
        assert.match(p.fields["#fs-pdfs"].children[0].children[1], /Matched by arXiv ID/);
        p.answers.push(true);
        await p.fields[connected ? "#fs-export" : "#fs-export-local"].onclick();
        const source = JSON.parse(p.calls.find(([name]) => name === "writeUTF8")[2]);
        assert.equal(source.doi, "10.48550/arxiv.2501.12345");
        assert.equal(source.arxiv_doi, undefined);
        assert.equal(source.doi_origin, undefined);
        if (connected) {
            assert.equal(p.posts[0].doi, source.doi);
            assert.equal(p.posts[0].arxiv_id, "2501.12345v2");
            assert.equal(source.paper_id, p.papers.get(source.doi).id);
        }
        else assert.deepEqual(p.requests, []);
        assert.deepEqual(p.writes, []);
        assert.equal(p.parent.getField("DOI"), original);
    }
});

test("native arXiv archive IDs identify the same paper during lookup and sync", async () => {
    const p = doiPanel();
    Object.assign(p.metadata, { extra: "", repository: "arXiv", archiveID: "arXiv:2210.12345v3" });
    p.pages.set(30, "arXiv:2210.12345v3");
    await p.connect();
    await p.scan();
    assert.equal(p.lookups[0].arxiv_id, "2210.12345");
    p.answers.push(true);
    await p.fields["#fs-export"].onclick();
    assert.equal(p.posts[0].arxiv_id, "2210.12345v3");
    p.metadata.extra = "arXiv: 2201.00001";
    assert.throws(() => p.context.itemPayload(p.parent), /arXiv/);
});

test("arXiv metadata preserves explicit revisions and rejects conflicting Extra before sync", async () => {
    const p = arxivPanel();
    p.metadata.extra = "arXiv: 2501.12345";
    assert.equal(p.context.itemPayload(p.parent).arxiv_id, "2501.12345v2");
    p.metadata.extra = "arXiv: 2501.12345v4";
    assert.equal(p.context.itemPayload(p.parent).arxiv_id, "2501.12345v4");
    p.metadata.extra = "arXiv: 2201.00001v3";
    await p.connect();
    await p.scan();
    p.answers.push(true);
    await p.fields["#fs-export"].onclick();
    assert.equal(p.fields["#fs-status"].className, "error");
    assert.deepEqual(p.posts, []);
    assert.deepEqual(p.calls, []);
});

test("a journal DOI replaces a preprint DOI only for the same server-confirmed arXiv identity", async () => {
    for (const arxiv_id of ["2501.12345", "2501.12346", null]) {
        const id = crypto.randomUUID();
        const p = arxivPanel({
            respond: (_, paper) => Response.json({ ...paper, id, arxiv_id, doi: "10.1234/journal" }),
        });
        await p.connect();
        await p.scan();
        p.answers.push(true);
        await p.fields["#fs-export"].onclick();
        assert.deepEqual(p.lookups, []);
        assert.equal(p.posts[0].doi, "10.48550/arxiv.2501.12345");
        if (arxiv_id !== "2501.12345") {
            assert.equal(p.fields["#fs-status"].className, "error");
            assert.deepEqual(p.calls, []);
            continue;
        }
        const source = JSON.parse(p.calls.find(([name]) => name === "writeUTF8")[2]);
        assert.equal(source.paper_id, id);
        assert.equal(source.doi, "10.1234/journal");
        assert.equal(source.doi_origin, "library");
        assert.equal(source.arxiv_doi, "10.48550/arxiv.2501.12345");
        assert.deepEqual(p.writes, []);
    }
});

test("a linked journal DOI cannot override a conflicting DOI printed on the preprint", async () => {
    const p = arxivPanel({
        respond: (_, paper) => Response.json({ ...paper, id: crypto.randomUUID(),
            arxiv_id: "2501.12345", doi: "10.1234/different" }),
    });
    await p.connect();
    await p.scan();
    p.answers.push(true);
    await p.fields["#fs-export"].onclick();
    assert.equal(p.fields["#fs-status"].className, "error");
    assert.deepEqual(p.calls, []);
});

test("offline scans stay local and unchecked DOI resolutions never become sync requests", async () => {
    const panel = doiPanel({ collection: true, count: 2 });
    const { fields, connect, scan, lookups, writes, answers, uncheck, posts } = panel;
    await scan();
    assert.deepEqual(panel.requests, []);
    assert.equal(fields["#fs-pdfs"].children.length, 1);
    await connect();
    await scan();
    assert.deepEqual(lookups.map(paper => paper.external.key), ["PARENT00"]);
    assert.equal(fields["#fs-pdfs"].children.length, 2);
    uncheck(0);
    answers.push(true);
    await fields["#fs-export"].onclick();
    assert.deepEqual(posts.map(paper => paper.external.key), ["PARENT01"]);
    assert.deepEqual(writes, []);
});

test("unavailable, invalid or conflicting DOI resolutions skip only the affected paper", async () => {
    for (const failure of ["unresolved", "unavailable", "invalid", "conflict"]) {
        const panel = doiPanel({
            collection: true, count: 2,
            resolve() {
                if (failure === "unavailable") return Response.json({}, { status: 503 });
                if (failure === "unresolved") return Response.json({ doi: null, paper_id: null, origin: "unresolved" });
                if (failure === "invalid") return Response.json({ doi: "10.1234/x", paper_id: "bad", origin: "library" });
                return Response.json({ doi: "10.1234/x", paper_id: null, origin: "crossref" });
            },
        });
        const { pages, fields, connect, scan, posts, writes, answers } = panel;
        const page = failure === "conflict" ? "DOI: 10.1234/wrong" : panel.metadata.title;
        pages.set(30, page);
        pages.set(31, page);
        await connect();
        await scan();
        assert.equal(panel.lookups.length, 1);
        assert.equal(fields["#fs-skipped"].children.length, 1);
        assert.equal(fields["#fs-pdfs"].children.length, 1);
        answers.push(true);
        await fields["#fs-export"].onclick();
        assert.deepEqual(posts.map(paper => paper.external.key), ["PARENT01"]);
        assert.deepEqual(writes, []);
    }
});

test("a response for an older title, DOI or arXiv hint cannot authorize a changed paper", async () => {
    for (const update of [{ title: "A different paper" }, { DOI: "invalid" }, { extra: "arXiv:2210.12346" }]) {
        const panel = doiPanel({
            resolve() {
                Object.assign(panel.metadata, update);
                return Response.json({ doi: "10.1234/x", origin: "crossref", paper_id: null });
            },
        });
        await panel.connect();
        await panel.scan();
        assert.equal(panel.lookups.length, 1);
        assert.equal(panel.fields["#fs-pdfs"].children.length, 0);
        assert.equal(panel.fields["#fs-export"].disabled, true);
        assert.deepEqual(panel.writes, []);
    }
});

test("a resolved DOI cannot be used with a changed parent or a different Scholar paper UUID", async () => {
    for (const change of ["version", "DOI", "invalid DOI", "mapping"]) {
        const panel = doiPanel({
            resolve: () => Response.json({ doi: "10.1234/x", origin: "library", paper_id: crypto.randomUUID() }),
        });
        await panel.connect();
        await panel.scan();
        assert.equal(panel.fields["#fs-pdfs"].children.length, 1);
        if (change === "version") panel.parent.version++;
        if (change === "DOI") panel.metadata.DOI = "10.1234/new";
        if (change === "invalid DOI") panel.metadata.DOI = "invalid";
        panel.answers.push(true);
        await panel.fields["#fs-export"].onclick();
        assert.equal(panel.fields["#fs-status"].className, "error");
        assert.equal(panel.posts.length, change === "mapping" ? 1 : 0);
        assert.deepEqual(panel.writes, []);
        assert.deepEqual(panel.calls, []);
    }
});

test("closing Scholar aborts a pending DOI lookup without syncing or exporting", async () => {
    let signal, finish;
    const panel = doiPanel({
        resolve(body, current) {
            signal = current;
            return new Promise(resolve => { finish = resolve; });
        },
    });
    await panel.connect();
    const pending = panel.scan();
    await new Promise(resolve => setImmediate(resolve));
    assert.equal(signal.aborted, false);
    panel.fields["#fs-close"].onclick();
    assert.equal(signal.aborted, true);
    finish(Response.json({ doi: "10.1234/x", origin: "crossref", paper_id: null }));
    await pending;
    assert.equal(panel.fields["#fs-pdfs"].children.length, 0);
    assert.deepEqual(panel.writes, []);
    assert.deepEqual(panel.calls, []);
    assert.deepEqual(panel.posts, []);
});

test("collection scans accept both journal and arXiv DOIs and skip unresolved papers", async () => {
    const { parents, connect, fields, posts, reads, pages, calls, answers, lookups } = pdfPanel(4, { collection: true });
    const title = "Cloud cover by latitude";
    const dois = ["", "see 10.1234/x", "doi:10.48550/arXiv.2210.12345v2", "https://doi.org/10.1234/x"];
    parents.forEach((parent, i) => {
        parent.getField = key => ({ title, DOI: dois[i] })[key] || "";
        pages.set(parent.getAttachments()[0], title);
    });
    await connect();
    await fields["#fs-collection-pdfs"].onclick();
    assert.deepEqual(lookups.map(paper => paper.external.key), ["PARENT00", "PARENT01"]);
    assert.deepEqual(reads, [[34, 1], [36, 1]]);
    assert.equal(fields["#fs-work-bar"].value, 4);
    assert.equal(fields["#fs-skipped"].children.length, 2);
    for (const row of fields["#fs-skipped"].children) assert.match(row.textContent, /DOI/);
    assert.equal(fields["#fs-pdfs"].children.length, 2);
    assert.match(fields["#fs-pdfs"].children[0].children[1], /Matched by title/);
    answers.push(true);
    await fields["#fs-export"].onclick();
    assert.deepEqual(posts.map(p => p.external.key), ["PARENT02", "PARENT03"]);
    assert.deepEqual(calls.filter(([name]) => name === "copy").map(([, source]) => source), ["/local/34", "/local/36"]);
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

function panelFiles(context) {
    const files = new Map();
    const directories = new Set();
    const modified = new Map();
    const symlinks = new Set();
    const reads = [];
    const { stat, writeUTF8, makeDirectory } = context.IOUtils;
    const exists = file => directories.has(file) || files.has(file) || symlinks.has(file)
        || [...files.keys()].some(p => path.dirname(p) === file);
    context.Zotero.File.pathToFile = file => ({
        isSymlink() {
            if (file === context.pdfJobsFolder() && !exists(file)) throw new Error("Missing folder");
            return symlinks.has(file);
        },
        parent: { isSymlink: () => false },
    });
    Object.assign(context.IOUtils, {
        exists: async file => exists(file),
        async makeDirectory(folder, options) {
            await makeDirectory(folder, options);
            directories.add(folder);
        },
        getChildren: async dir => [...files.keys()].filter(p => path.dirname(p) === dir),
        stat: async file => ({ ...await stat(file), lastModified: modified.get(file) ?? 50 }),
        async writeUTF8(file, data, options) {
            await writeUTF8(file, data, options);
            files.set(file, JSON.parse(data));
        },
        async move(from, to, { noOverwrite }) {
            if (!files.has(from) || (noOverwrite && files.has(to))) throw new Error("Cannot move");
            files.set(to, files.get(from));
            files.delete(from);
        },
        async readJSON(file) {
            reads.push(file);
            if (!files.has(file)) throw new Error("Not found");
            return wire(files.get(file));
        },
    });
    return { files, symlinks, modified, reads };
}

test("a clean first scan needs neither a jobs folder nor a review reminder", async () => {
    const { context, fields, parent, calls, choose } = pdfPanel();
    panelFiles(context);
    parent.getAttachments = () => [30];
    await choose();
    assert.equal(fields["#fs-export-local"].disabled, false);
    assert.doesNotMatch(fields["#fs-status"].textContent, /fridica-scholar review|could not be saved/);
    assert.deepEqual(calls, []);
});

test("preview never lists, reads or writes through a linked jobs folder", async () => {
    const { context, fields, calls, choose } = pdfPanel();
    const { symlinks, reads } = panelFiles(context);
    symlinks.add(context.pdfJobsFolder());
    let listed = false;
    context.IOUtils.getChildren = async () => { listed = true; return []; };
    await choose();
    assert.equal(fields["#fs-export-local"].disabled, false);
    assert.match(fields["#fs-status"].textContent, /could not be saved/);
    assert.equal(listed, false);
    assert.deepEqual(reads, []);
    assert.equal(calls.some(([name]) => name === "writeUTF8"), false);
});

test("preview saves private warnings for skipped papers before export and clears them on rescan", async () => {
    const { context, fields, parents, pages, pageCounts, calls, posts, choose } = pdfPanel(4);
    const { files } = panelFiles(context);
    const marker = item => "/profile/fridica-scholar-jobs/pdf-scan-users-25-" + item.key + ".json";
    parents.forEach((item, i) => { item.getAttachments = () => [30 + 2 * i]; });
    const getField = parents[0].getField;
    parents[0].getField = name => name === "pages" ? "1633–1656" : getField(name);
    pageCounts.set(30, 2);
    pages.set(32, "DOI: 10.1234/wrong");
    pages.set(34, "");
    pages.set(36, new Error("private PDF details"));
    await choose();
    assert.equal(fields["#fs-export-local"].disabled, true);
    assert.doesNotMatch(fields["#fs-status"].textContent, /could not be saved/);
    assert.match(fields["#fs-status"].textContent, /fridica-scholar review/);
    assert.deepEqual(calls[0], ["makeDirectory", context.pdfJobsFolder(),
        { ignoreExisting: true, permissions: 0o700 }]);
    assert.equal(files.size, 4);
    const warnings = [
        { kind: "incomplete", actual: 2, expected: 24 }, { kind: "mismatch" },
        { kind: "no-text" }, { kind: "unreadable" },
    ];
    for (const [i, item] of parents.entries()) {
        assert.deepEqual(files.get(marker(item)), {
            format: "scholar.pdf-scan/1", library: "users/25", key: item.key,
            title: "Paper", warnings: [warnings[i]],
        });
    }
    assert.equal(calls.filter(([name, , mode]) => name === "setPermissions" && mode === 0o600).length, 4);
    pages.clear();
    pageCounts.set(30, 24);
    await choose();
    assert.equal(fields["#fs-pdfs"].children.length, 4);
    assert.match(fields["#fs-status"].textContent, /fridica-scholar review/);
    for (const item of parents) assert.deepEqual(files.get(marker(item)).warnings, []);
    const saved = calls.length;
    await choose();
    assert.doesNotMatch(fields["#fs-status"].textContent, /fridica-scholar review|could not be saved/);
    assert.equal(calls.length, saved);
    assert.equal(calls.some(([name]) => name === "copy"), false);
    assert.deepEqual(posts, []);
});

test("an unrelated scan file is preserved without blocking a usable PDF", async () => {
    const { context, fields, calls, choose } = pdfPanel();
    const { files } = panelFiles(context);
    const marker = "/profile/fridica-scholar-jobs/pdf-scan-users-25-PARENT00.json";
    files.set(marker, { notes: "Personal notes" });
    await choose();
    assert.equal(fields["#fs-export-local"].disabled, false);
    assert.match(fields["#fs-status"].textContent, /could not be saved/);
    assert.doesNotMatch(fields["#fs-status"].textContent, /fridica-scholar review/);
    assert.deepEqual(files.get(marker), { notes: "Personal notes" });
    assert.equal(calls.some(([name]) => name === "writeUTF8"), false);
});

async function exportedBatch() {
    const panel = pdfPanel(2);
    const { context, fields, choose, answers } = panel;
    const { files, symlinks, modified, reads } = panelFiles(context);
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

test("a verified Scholar resolution permits an absent Zotero DOI but never a conflicting DOI", async () => {
    for (const origin of ["library", "crossref", "datacite"]) {
        const { context, parent, notify, saves, files, job } = tagFixture();
        const source = files.get(job + "/source.json");
        Object.assign(source, { paper_id: crypto.randomUUID(), doi_origin: origin });
        if (origin === "datacite") source.doi = "10.48550/arxiv.2210.12345";
        const original = parent.getField;
        let doi = "10.1234/another-paper";
        parent.getField = name => name === "DOI" ? doi : original(name);
        const notice = notify("indexed");
        await context.applyPDFTags();
        assert.deepEqual(saves, []);
        assert.equal(files.has(notice), true);
        doi = "";
        await context.applyPDFTags();
        assert.deepEqual(saves, [["review", "Indexed"]]);
        assert.equal(files.has(notice), false);
        assert.equal(parent.getField("DOI"), "");
    }
});

test("a published preprint requires its original local arXiv DOI before adding Indexed", async () => {
    const { context, parent, notify, saves, files, job } = tagFixture();
    const source = files.get(job + "/source.json");
    Object.assign(source, {
        doi_origin: "library", paper_id: crypto.randomUUID(), arxiv_doi: "10.48550/arxiv.2501.12345",
    });
    const original = parent.getField;
    let doi;
    parent.getField = key => key === "DOI" ? doi : original(key);
    const notice = notify("indexed");
    for (doi of ["", source.doi, "10.48550/arXiv.2501.12346"]) {
        await context.applyPDFTags();
        assert.deepEqual(saves, []);
        assert.equal(files.has(notice), true);
    }
    doi = "https://doi.org/10.48550/arXiv.2501.12345v2";
    await context.applyPDFTags();
    assert.deepEqual(saves, [["review", "Indexed"]]);
    assert.equal(files.has(notice), false);
});

test("only a verified library publication can carry a separate preprint DOI in batches and notices", () => {
    const { context, files, job } = tagFixture();
    const local = files.get(job + "/source.json");
    const published = {
        ...local, doi_origin: "library", paper_id: crypto.randomUUID(), arxiv_doi: "10.48550/arxiv.2501.12345",
    };
    const valid = source => context.validPDFBatch({
        format: "scholar.zotero-batch/1",
        jobs: [{ job: path.basename(job), source, sha256: "a".repeat(64) }],
    });
    const { doi, ...current } = local;
    assert.equal(valid(published), true);
    for (const change of [
        { doi_origin: "crossref" }, { doi_origin: "datacite" }, { doi_origin: undefined }, { paper_id: undefined },
        { arxiv_doi: "2501.12345" }, { arxiv_doi: doi }, { arxiv_doi: published.arxiv_doi + "v1" },
        { doi: published.arxiv_doi },
    ]) {
        const source = wire({ ...published, ...change });
        assert.equal(valid(source), false);
        assert.equal(context.matchesLivePDF(source, current, source.arxiv_doi), false);
    }
});

test("an absent Zotero DOI requires a trusted origin and bound Scholar paper ID before tagging", async () => {
    for (const fields of [
        { paper_id: crypto.randomUUID() }, { doi_origin: "library" },
        { paper_id: crypto.randomUUID(), doi_origin: "unresolved" },
        { paper_id: crypto.randomUUID(), doi_origin: "datacite" },
    ]) {
        const { context, parent, notify, saves, files, job } = tagFixture();
        Object.assign(files.get(job + "/source.json"), fields);
        const original = parent.getField;
        parent.getField = name => name === "DOI" ? "" : original(name);
        const notice = notify("indexed");
        await context.applyPDFTags();
        assert.deepEqual(saves, []);
        assert.equal(files.has(notice), true);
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

test("namesakes sharing a UUID prefix stay distinguishable in the picker, papers, timeline and bulk edits", async () => {
    const people = [1, 2].map(n => ({
        id: "11111111-0000-4000-8000-00000000000" + n, name: "A. Lee", aliases: [],
    }));
    const host = { name: "N. Smith", id: crypto.randomUUID(), aliases: [],
        orcid: "0000-0002-1825-0097", openalex_id: "A12345" };
    const { context, fields, connect, prompts } = pdfPanel();
    const requests = [];
    context.fetch = async (url, options) => {
        requests.push([options.method, url]);
        if (url.endsWith("/health")) return Response.json({ status: "ok" });
        if (url.endsWith("/authors")) return Response.json([host, ...people]);
        if (url.endsWith("/papers")) return Response.json({
            id: "paper", title: "Clouds", authors: people.map(p => ({ ...p, status: "confirmed" })),
        });
        if (url.endsWith("/trajectory")) return Response.json({
            papers: [], affiliations: [], years: [],
            collaborators: people.map(p => ({ ...p, count: 1, paper_ids: ["paper"] })),
        });
        if (url.endsWith("/profile")) return Response.json({
            author: host, removed: null, current: null, identifiers: [], positions: [],
            publications: { confirmed: 3, first_year: 2020, last_year: 2024 }, sections: [],
        });
        throw new Error("Unexpected request");
    };
    await connect();
    await fields["#fs-sync"].onclick();
    const rows = fields["#fs-authors"].children;
    const check = i => {
        const box = rows[i].children[0];
        box.checked = true;
        box.onchange();
    };
    check(0);
    for (const value of [host.id, host.orcid, host.openalex_id]) {
        assert.ok(fields["#fs-person"].textContent.includes(value));
    }
    await fields["#fs-timeline"].onclick();
    const collaborators = fields["#fs-detail"].children[1].children.slice(1);
    for (const [i, person] of people.entries()) {
        assert.ok(rows[i + 1].children[1].includes(person.id));
        assert.ok(fields["#fs-papers"].children[0].textContent.includes(person.id));
        assert.ok(collaborators[i].children[0].textContent.includes(person.id));
        check(i + 1);
    }
    for (const action of ["link", "unlink"]) {
        await fields["#fs-" + action].onclick();
        const prompt = prompts.pop();
        for (const value of [host.id, host.orcid, host.openalex_id, ...people.map(p => p.id)]) {
            assert.ok(prompt.includes(value));
        }
    }
    assert.equal(requests.length, 4); // Neither bulk change was accepted.
    for (const row of rows.slice(1)) {
        row.children[0].checked = false;
        row.children[0].onchange();
    }
    await fields["#fs-profile"].onclick();
    assert.equal(requests.at(-1)[1], "https://scholar.test/v1/authors/" + host.id + "/profile");
    const [headline, counts] = fields["#fs-detail"].children;
    assert.equal(headline.children[0].textContent, "No current position is accepted");
    assert.equal(counts.children[1].textContent, "3 confirmed · 2020–2024");
});

test("the profile view names how far each fact got and shows nothing for a removed profile", async () => {
    const { profileOutline } = plugin();
    const place = name => ({ id: crypto.randomUUID(), name, ror: null });
    const person = { id: crypto.randomUUID(), name: "Mira Chen", orcid: "0000-0002-1825-0097" };
    const faculty = { kind: "faculty", title: "Associate Professor", institution: place("University of Example"),
        start_year: 2019, end_year: null, current_as_of: "2026-11-30", status: "accepted", evidence: "Private note" };
    const data = {
        author: person, removed: null, current: faculty,
        identifiers: [{ scheme: "orcid", value: person.orcid, status: "accepted" },
            { scheme: "google_scholar", value: "abcDEF", status: "corroborated" }],
        positions: [
            { kind: "doctoral", title: null, institution: place("Example Tech"), start_year: 2006, end_year: 2011,
                current_as_of: null, status: "corroborated" },
            { kind: "postdoctoral", title: null, institution: place("Sample Institute"), start_year: null,
                end_year: null, current_as_of: null, status: "reported" },
            faculty,
        ],
        lineage: {
            mentors: [{ kind: "doctoral_advisor", status: "accepted", person: { name: "Ruth Okafor", orcid: "0000-0001-5109-3700" },
                training: { institution: "Example Tech", start_year: 2006, end_year: 2011 } }],
            trainees: [{ kind: "postdoctoral_mentor", status: "reported", person: { name: "Sam Park" }, training: null }],
        },
        publications: { confirmed: 12, first_year: 2008, last_year: 2026,
            tiers: { A: 1, B: 4, C: 0, D: 5, unplaced: 2 },
            known: { sources: ["orcid"], known: 20, confirmed: 12, rejected: 0, review: 1, missing: 7, unlisted: 0 } },
        reported_institutions: [{ name: "Example Tech", first_year: 2008, last_year: 2011, papers: 1 }],
        sections: [
            { section: "identity", state: "current", checked_at: "2026-12-01T08:00:00Z" },
            { section: "lineage", state: "review", reason: "1 awaiting a decision", checked_at: "2026-12-02T08:00:00Z" },
        ],
    };
    assert.deepEqual(JSON.parse(JSON.stringify(profileOutline(data))), [
        { heading: "Associate Professor · University of Example",
            lines: ["Checked 2026-12-02 · 1 of 2 parts current", "lineage — review (1 awaiting a decision)"] },
        { heading: "Identifiers", lines: ["orcid · 0000-0002-1825-0097 · Accepted",
            "google scholar · abcDEF · Sources agree, awaiting review"] },
        { heading: "Career", lines: ["2019– · Associate Professor · University of Example · Accepted",
            "Undated · Postdoc · Sample Institute · One source",
            "2006–2011 · PhD · Example Tech · Sources agree, awaiting review"] },
        { heading: "Mentors", lines: ["PhD 2011 · Ruth Okafor · ORCID 0000-0001-5109-3700 · Example Tech · Accepted"] },
        { heading: "Students and postdocs", lines: ["Postdoc · Sam Park · One source"] },
        { heading: "Publications", lines: ["12 confirmed · 2008–2026",
            "By byline position — A 1, B 4, D 5, position not reviewed 2",
            "Listed by orcid — 20 works, 7 not in the library, 1 awaiting review"] },
        { heading: "Printed on papers", lines: ["2008–2011 · Example Tech · 1 paper"] },
    ]);
    assert.ok(!JSON.stringify(profileOutline(data)).includes("Private note"));
    const empty = { author: person, removed: null, current: null, identifiers: [], positions: [],
        publications: { confirmed: 0, first_year: null, last_year: null }, sections: [] };
    assert.deepEqual(JSON.parse(JSON.stringify(profileOutline(empty))), [
        { heading: "No current position is accepted", lines: ["Not checked yet"] },
        { heading: "Publications", lines: ["0 confirmed"] },
    ]);
    const removed = profileOutline({ ...data, removed: { removed_at: "2026-12-30" } });
    assert.equal(removed.length, 1);
    assert.equal(removed[0].heading, "Profile removed on 2026-12-30");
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
        assert.ok(text.includes(author.id));
        assert.ok(text.includes(author.orcid));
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
    const author = { id: crypto.randomUUID(), name: "A. Lee",
        openalex_id: "A12345", orcid: "0000-0002-1825-0097" };
    const item = { id: "W", title: "Clouds", authors: [{ id: "B", status: "confirmed" }] };
    const suggestion = { paper: item, revision: 3, evidence: "Byline match" };
    const calls = [];
    const request = async (...args) => {
        calls.push(wire(args));
        return { id: author.id, status: args[2].status, revision: 4 };
    };
    await assert.rejects(reviewSuggestion(request, author, suggestion, "suggested", () => true));
    await assert.rejects(reviewSuggestion(request, author, { ...suggestion, revision: 0 }, "confirmed", () => true));
    await reviewSuggestion(request, author, suggestion, "rejected", () => false);
    assert.deepEqual(calls, []);
    for (const status of ["confirmed", "rejected"]) {
        const link = await reviewSuggestion(request, author, suggestion, status, text => {
            assert.match(text, /A\. Lee.*Clouds/);
            assert.ok(text.includes(author.id));
            assert.ok(text.includes(author.orcid));
            assert.ok(text.includes(author.openalex_id));
            return true;
        });
        updateLink(item, link);
        assert.equal(item.authors.length, 2);
        assert.equal(item.authors[1].status, status);
        assert.deepEqual(calls.pop(), ["PUT", "papers/W/authors/" + author.id, { status, expected_revision: 3 }]);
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
