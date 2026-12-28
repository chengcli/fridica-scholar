"use strict";

const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

const plugin = vm.createContext({ TextEncoder });
for (const script of ["pdf-match.js", "scholar.js"]) {
    vm.runInContext(fs.readFileSync(path.join(__dirname, "..", script), "utf8"), plugin);
}

const title = "Cloud cover by latitude";
function match(text, fields = {}) {
    const metadata = { title, ...fields };
    return plugin.matchPDF(plugin.pdfIdentity({ getField: key => metadata[key] || "" }), text);
}

test("PDF eligibility follows the server's DOI rules", () => {
    for (const prefix of ["", "DOI: ", "https://doi.org/", "http://doi.org/", "https://dx.doi.org/", "HTTP://DX.DOI.ORG/"]) {
        assert.equal(plugin.publicationDOI(" " + prefix + "10.1234/AbC "), "10.1234/abc");
    }
    for (const doi of ["10.123456789/a/b", "10.48550/other", "10.1234/" + "a".repeat(2040)]) {
        assert.equal(plugin.publicationDOI(doi), doi);
    }
    assert.equal(plugin.publicationDOI("10.1234/ÉTUDE"), "10.1234/Étude");
    for (const doi of [
        "", "10.123/abc", "10.1234567890/abc", "10.1234/", "10.1234/a b", "10.1234/a\u007fb",
        "see 10.1234/abc", "doi:https://doi.org/10.1234/abc",
        "10.1234/" + "é".repeat(1021),
    ]) {
        assert.equal(plugin.publicationDOI(doi), "");
    }
});

test("only a complete arXiv DOI qualifies, and its revision is separate from its canonical identity", () => {
    assert.equal(plugin.publicationDOI("https://doi.org/10.48550/arXiv.2501.12345v2"), "10.48550/arxiv.2501.12345");
    assert.equal(plugin.publicationDOI("doi:10.48550/arXiv.Astro-PH/0405001v12"), "10.48550/arxiv.astro-ph/0405001");
    assert.equal(plugin.publicationDOI("10.48550/arXiv.0704.0001"), "10.48550/arxiv.0704.0001");
    for (const value of ["2501.12345v2", "arXiv:2501.12345", "https://arxiv.org/abs/2501.12345",
        "10.48550/arXiv.", "10.48550/arxiv.2501.123", "10.48550/arxiv.2501.12345v",
        "10.48550/arxiv.2501.12345.pdf", "10.48550/arxiv.arxiv:2501.12345"]) {
        assert.equal(plugin.publicationDOI(value), "");
    }
});

test("DOIs are compared as whole identifiers, with case, URL and line-wrap normalization", () => {
    const fields = { DOI: "https://doi.org/10.1234/Atmos-032001" };
    assert.equal(match("doi:10.1234/ATMOS-\n032001.\nAbstract", fields), "DOI");
    assert.equal(match("10.1234/atmos-032001 (doi:10.1234/atmos-032001)", fields), "DOI");
    for (const other of ["10.1234/atmos-032001b", "10.1234/other", "10.1234/atmos-032001 10.1234/other"]) {
        assert.equal(match(title + "\n" + other, fields), null);
    }
});

test("a first-page footer DOI corroborates an exact short title without overriding conflicts", () => {
    const fields = { title: "Zonostrophic Instability", DOI: "10.1175/JAS-D-11-0200.1" };
    const header = fields.title + "\nAuthors\nABSTRACT\nBody\n1633\n";
    const footer = "DOI: " + fields.DOI;
    const page = header + footer + "\nÓ 2012 American Meteorological Society";
    assert.equal(match(header, fields), null);
    assert.equal(match(page, fields), "DOI");
    assert.equal(match(header + footer, fields), "DOI");
    assert.equal(match(page.replace("Ó", "©"), fields), "DOI");
    for (const text of [
        "On " + page, "x".repeat(500) + "\n" + page, page + "\nMore prose",
        header + "References\n" + footer, header + "Bibliography\n" + footer,
        header + "\f" + footer, "DOI: 10.1234/other\n" + page,
    ]) {
        assert.equal(match(text, fields), null, text);
    }
    assert.equal(match("arXiv:2210.12346\n" + page, { ...fields, extra: "arXiv:2210.12345" }), null);
    assert.equal(match(title + "\nAbstract\n" + footer, { DOI: "10.1234/other" }), null);
});

test("one page in either direction is silent and two missing pages are advisory", () => {
    for (const count of [18, 19, 20]) {
        assert.equal(plugin.pdfPageShortfall("25–43", count, assert.fail), 0);
    }
    const warnings = [];
    assert.equal(plugin.pdfPageShortfall("25–43", 17, warning => warnings.push({ ...warning })), 0);
    assert.deepEqual(warnings, [{ kind: "short", actual: 17, expected: 19 }]);
});

test("page checks only block a substantial shortfall against a simple inclusive range", () => {
    assert.equal(plugin.pdfPageShortfall("1633–1656", 2), 24);
    assert.equal(plugin.pdfPageShortfall("S1-S24", 12), 24);
    for (const [pages, count] of [
        ["", 2], ["1633", 1], ["1-1", 1], ["1-24, 30", 2], ["1-24", undefined],
        ["1-24", 0], ["1-24", 25], ["1-24", 22], ["1-24", 13], ["1-4", 2],
    ]) {
        assert.equal(plugin.pdfPageShortfall(pages, count), 0, pages + " with " + count + " pages");
    }
});

test("arXiv preprints match by base ID across revisions and Zotero fields", () => {
    for (const fields of [
        { DOI: "10.48550/arXiv.2301.01001" }, { extra: "arXiv: 2301.01001v1" },
        { repository: "arXiv", archiveID: "2301.01001" },
    ]) {
        assert.equal(match("arXiv:2301.01001v4 [astro-ph.EP]", fields), "arXiv ID");
        assert.equal(match("https://arxiv.org/pdf/2301.01001.pdf", fields), "arXiv ID");
        assert.equal(match(title + " arXiv:2301.01002", fields), null);
    }
    assert.equal(match("arXiv:astro-ph/0405001v2", { extra: "arXiv: astro-ph/0405001" }), "arXiv ID");
    const header = "DOI: 10.1234/journal\nhttps://doi.org/10.48550/arXiv.2301.01001v2";
    assert.equal(match(header, { DOI: "10.48550/arXiv.2301.01001" }), "arXiv ID");
    assert.equal(match(header, { DOI: "10.1234/journal" }), "DOI");
    assert.equal(match(title + "\n" + header, { DOI: "10.48550/arXiv.2301.01002" }), null);
});

test("distinctive titles tolerate formatting and word breaks without partial matching", () => {
    assert.equal(match("Journal 12\nCLOUD cov-\ner by latitude\nA. Author\nAbstract"), "title");
    assert.equal(match("The efﬁciency of CO₂ cooling", { title: "The efficiency of CO<sub>2</sub> cooling" }), "title");
    for (const text of ["", "Cloud cover by latitudes", "Cloud cover by longitude", "Cloud cover"]) {
        assert.equal(match(text), null);
    }
    assert.equal(match("Climate", { title: "Climate" }), null);
    assert.equal(match("DOI:10.1234/x", { title: "", DOI: "10.1234/x" }), null);
});

test("a single header check excludes references, secondary material and text on another page", () => {
    for (const prefix of [
        "A different paper\nReferences\n", "Smith et al. Abstract We compare ", "An article Bibliography 1. ",
        "A different paper\f", "Supplementary material for ", "Supporting information for ",
        "Supplementary\nfigures for ", "Corrigendum to ", "Erratum to ", "Comment on ", "Reply to ",
    ]) {
        assert.equal(match(prefix + title + " doi:10.1234/x", { DOI: "10.1234/x" }), null, prefix);
    }
});
