"use strict";

const test = require("node:test");
const assert = require("node:assert/strict");
const { createHash } = require("node:crypto");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const digest = (bytes, algorithm = "sha256") => createHash(algorithm).update(bytes).digest("hex");
const bytes = text => new TextEncoder().encode(text);
const title = "Deep motions in the atmosphere";
const doi = "10.1234/target";
const header = title + "\nDOI: " + doi + "\nAbstract";
const file = "/library/local.pdf";
const signal = { aborted: false };

async function fixture(first = 2, last = 3, total = 4) {
    const pages = Array.from({ length: total }, (_, i) => "Other page " + (i + 1));
    pages[first - 1] = header;
    const original = bytes(pages.join("\f"));
    const expected = bytes(pages.slice(first - 1, last).join("\f"));
    const files = new Map([[file, original]]);
    const removed = [], tags = [], deletedIndexes = [];
    const parent = {
        id: 1, libraryID: 1, key: "PARENT01", version: 1, getField: key => ({ DOI: doi, title })[key] || "",
        isRegularItem: () => true, isEditable: () => true, hasChanged: () => false,
        getTags: () => [], addTag: tag => tags.push(tag), saveTx: async () => true,
    };
    const attachment = {
        id: 2, libraryID: 1, key: "ATTACH01", version: 3, clientVersion: 5, parentItemID: parent.id,
        isStoredFileAttachment: () => true, isPDFAttachment: () => true,
        getFilePathAsync: async () => file, getField: () => "",
    };
    const Zotero = {
        Profile: { dir: "/profile" }, Libraries: { userLibraryID: 1 }, Users: { getCurrentUserID: () => 8 },
        Items: {
            getAsync: async id => [parent, attachment].find(item => item.id === id),
            getByLibraryAndKeyAsync: async (_, key) => [parent, attachment].find(item => item.key === key),
        },
        File: { pathToFile: () => ({ isSymlink: () => false, parent: { isSymlink: () => false } }) },
        Utilities: { Internal: { md5Async: async name => digest(files.get(name), "md5") } },
        PDFWorker: {
            async _query(action, { buf, pageIndexes, maxPages }, transfer) {
                if (action === "pdf.deletePages") {
                    assert.notEqual(buf, original.buffer);
                    assert.equal(transfer[0], buf);
                    deletedIndexes.push(...pageIndexes);
                    const copy = structuredClone(buf, { transfer: [...transfer] });
                    const kept = new TextDecoder().decode(copy).split("\f").filter((_, i) => !pageIndexes.includes(i));
                    return { buf: bytes(kept.join("\f")).buffer };
                }
                assert.equal(action, "pdf.getFulltext");
                assert.equal(maxPages, 1);
                const kept = new TextDecoder().decode(buf).split("\f");
                return { totalPages: kept.length, text: kept[0] };
            },
        },
    };
    const IOUtils = {
        stat: async name => ({ type: "regular", size: files.get(name).length, lastModified: 1 }),
        computeHexDigest: async (name, algorithm) => digest(files.get(name), algorithm),
        read: async name => files.get(name),
        readJSON: async name => JSON.parse(files.get(name)),
        writeUTF8: async (name, text) => files.set(name, text),
        write: async (name, value, options) => {
            assert.equal(options.mode, "create");
            assert.equal(path.basename(name), "input.pdf");
            files.set(name, Uint8Array.from(value));
        },
        makeDirectory: async () => {}, setPermissions: async (_, mode) => assert.equal(mode, 0o600),
        getChildren: async () => [...files.keys()],
        remove: async name => removed.push(name),
    };
    const PathUtils = { ...path.posix, filename: path.posix.basename };
    const context = vm.createContext({ Zotero, IOUtils, PathUtils, crypto, TextEncoder });
    for (const script of ["pdf-match.js", "scholar.js"]) {
        vm.runInContext(fs.readFileSync(path.join(__dirname, "..", script), "utf8"), context);
    }
    const pdf = await context.localPDF(parent.id, attachment.id, "users/8");
    pdf.sha256 = digest(original);
    pdf.pageRange = { first, last, total };
    const publish = async (batch = true) => {
        const result = await context.exportPDFs([pdf], context.pdfJobsFolder(), signal, batch);
        const [job] = result.jobs;
        const source = await IOUtils.readJSON(job + "/source.json");
        const notice = job + ".indexed.json";
        files.set(notice, JSON.stringify({ source, source_sha256: digest(expected) }));
        return { job, source, notice, manifest: result.manifest, tag: () => context.tagPDFJob(job, notice, signal) };
    };
    return { context, publish, attachment, pdf, files, original, expected, removed, tags, deletedIndexes };
}

test("export writes just the selected pages and binds the local batch to both files", async () => {
    for (const [first, last, deleted] of [[2, 3, [0, 3]], [1, 1, [1, 2, 3]], [2, 4, [0]]]) {
        const { context, publish, files, pdf, expected, deletedIndexes } = await fixture(first, last);
        const { job, source, manifest } = await publish();
        assert.deepEqual(deletedIndexes, deleted);
        assert.equal(digest(files.get(file)), pdf.sha256);
        assert.deepEqual(files.get(job + "/input.pdf"), expected);
        assert.deepEqual(source.pdf_range, {
            first, last, total: 4, original_sha256: pdf.sha256, original_md5: digest(files.get(file), "md5"),
            excerpt_sha256: digest(expected),
        });
        const batch = JSON.parse(files.get(manifest));
        assert.equal(context.validPDFBatch(batch), true);
        assert.deepEqual(batch.jobs[0], { job: path.basename(job), source, sha256: digest(expected) });
        assert.equal("pdf_range" in pdf.source, false);
    }
});

test("batch progress checks the excerpt digest and compares independently decoded ranges by value", async () => {
    const { context, publish, files, pdf, expected } = await fixture();
    const { job, source, manifest } = await publish();
    const receipt = { parse_id: crypto.randomUUID(), source_sha256: digest(expected) };
    const progress = async () => {
        files.set(job + "/indexed.json", JSON.stringify(receipt));
        return (await context.latestBatchProgress(signal)).indexed;
    };
    assert.equal(await progress(), 1);
    receipt.source_sha256 = pdf.sha256;
    assert.equal(await progress(), 0);
    receipt.source_sha256 = digest(expected);
    source.pdf_range.first++;
    files.set(job + "/source.json", JSON.stringify(source));
    assert.equal(await progress(), 0);
    for (const range of [null, { first: 0 }, { last: 5 }, { total: 3.5 }, { first: 1, last: 4 },
        { original_sha256: digest(expected) }, { original_md5: "bad" }, { excerpt_sha256: pdf.sha256 },
        { extra: "unknown" }]) {
        const batch = JSON.parse(files.get(manifest));
        const entry = batch.jobs[0];
        entry.source.pdf_range = range && { ...entry.source.pdf_range, ...range };
        assert.equal(context.validPDFBatch(batch), false);
    }
});

test("only a matching excerpt notice and unchanged original permit an Indexed tag", async () => {
    const { publish, attachment, files, pdf, expected, tags, removed } = await fixture();
    const { source, notice, tag } = await publish(false);
    const good = files.get(notice);
    for (const change of [{ source_sha256: pdf.sha256 }, { source: { ...source, pdf_range: null } },
        { source: { ...source, pdf_range: { ...source.pdf_range, last: 2 } } }]) {
        files.set(notice, JSON.stringify({ ...JSON.parse(good), ...change }));
        await tag();
    }
    files.set(notice, good);
    attachment.clientVersion++;
    await tag();
    attachment.clientVersion--;
    const original = files.get(file);
    files.set(file, expected);
    await tag();
    assert.deepEqual(tags, []);
    assert.deepEqual(removed, []);
    files.set(file, original);
    await tag();
    assert.deepEqual(tags, ["Indexed"]);
    assert.deepEqual(removed, [notice]);
});

test("missing worker support, invalid pages and changed bytes never fall back to copying a collection", async () => {
    for (const issue of ["unsupported", "invalid", "changed", "count", "title", "during", "disk"]) {
        const { context, publish, files, pdf, removed } = await fixture();
        const { IOUtils, Zotero } = context;
        let copied = false;
        IOUtils.copy = () => { copied = true; };
        if (issue === "unsupported") delete Zotero.PDFWorker._query;
        if (issue === "invalid") pdf.pageRange.first = 0;
        if (issue === "changed") files.get(file)[0]++;
        if (issue === "disk") IOUtils.write = async name => files.set(name, bytes("corrupt"));
        const query = Zotero.PDFWorker._query;
        if (query) Zotero.PDFWorker._query = async (...args) => {
            const result = await query(...args);
            if (args[0] === "pdf.getFulltext") {
                if (issue === "count") result.totalPages++;
                if (issue === "title") result.text = "A different paper";
                if (issue === "during") files.get(file)[0]++;
            }
            return result;
        };
        await assert.rejects(publish(), /PDF export stopped/, issue);
        assert.equal(copied, false);
        assert.equal(removed.length, issue === "unsupported" ? 0 : 1);
        assert.equal([...files.keys()].some(name => name.endsWith(".json")), false);
    }
});
