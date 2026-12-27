"use strict";

// Keep the arXiv revision in metadata, while comparing and binding the stable DOI.
function parseDOI(value) {
    if (typeof value !== "string") return null;
    const doi = value.trim().replace(/^(?:https?:\/\/(?:dx\.)?doi\.org\/|doi:)/i, "").trim()
        .replace(/[A-Z]/g, c => c.toLowerCase()); // matches Rust's to_ascii_lowercase
    if (!/^10\.\d{4,9}\/[^\s\p{Cc}]+$/u.test(doi) || new TextEncoder().encode(doi).length > 2048) return null;
    if (!doi.startsWith("10.48550/arxiv.")) return { doi };
    const base = pdfArxiv(doi);
    return base ? { doi: "10.48550/arxiv." + base, arxiv: doi.slice("10.48550/arxiv.".length) } : null;
}

function publicationDOI(value) {
    return parseDOI(value)?.doi || "";
}

// Only inspect the paper's first page. Never use a filename, the attachment
// label, or a reference elsewhere in the PDF as evidence of identity.
function pdfDOI(value) {
    const doi = value.toLowerCase().match(/\b10\.\d{4,9}\/[^\s"<>]+/u)?.[0] || "";
    const clean = doi.replace(/[.,;:]+$/, "");
    return clean.includes("(") ? clean : clean.replace(/\)$/, "");
}

function pdfArxiv(value) {
    if (typeof value !== "string") return "";
    return value.trim().toLowerCase()
        .match(/^(?:arxiv\s*:\s*|10\.48550\/arxiv\.)?([a-z.-]+\/\d{7}|\d{4}\.\d{4,5})(?:v\d+)?$/)?.[1] || "";
}

function pdfIdentity(item, doi = publicationDOI(item.getField("DOI"))) {
    const preprint = pdfArxiv(doi);
    const archive = /^arxiv$/i.test(item.getField("repository")) ? item.getField("archiveID") : "";
    return {
        title: item.getField("title", false, true).trim(),
        pages: item.getField("pages"),
        doi: preprint ? "" : doi,
        arxiv: preprint || pdfArxiv(archive || extraArxiv(item)),
    };
}

// Only a simple, inclusive page range gives a reliable expected length.
// Allow one page of variation. Extra pages alone do not imply missing content.
function pdfPageShortfall(pages, totalPages, onWarning) {
    if (typeof pages !== "string" || !Number.isSafeInteger(totalPages) || totalPages < 1) return 0;
    const range = pages.trim().match(/^([a-z]?)(\d{1,6})\s*[-–—]\s*\1(\d{1,6})$/i);
    if (!range || Number(range[2]) < 1) return 0;
    const expected = Number(range[3]) - Number(range[2]) + 1;
    const missing = expected - totalPages;
    if (missing <= 1) return 0;
    const severe = missing >= 3 && totalPages * 2 <= expected;
    onWarning?.({ kind: severe ? "incomplete" : "short", actual: totalPages, expected });
    return severe ? expected : 0;
}

function pdfWords(text) {
    return text.normalize("NFKD").toLowerCase().replace(/\p{M}|\u00ad/gu, "")
        .replace(/<\/?(?:i|b|em|sub|sup|span|strong)\b[^>]*>/gi, "")
        .replace(/[^\p{L}\p{N}]+/gu, " ").trim();
}

function matchPDF(identity, text, printedDOIs) {
    if (!identity.title || typeof text !== "string") return null;
    // Stop before prose and references. Publisher headers sometimes print
    // the DOI twice, once in a URL and again in a recommended citation.
    const page = text.split("\f", 1)[0];
    const header = page.slice(0, 3000).normalize("NFKC")
        .replace(/[\u00ad\u200b]/g, "")
        .replace(/-\s*\n\s*(?=\d)/g, "-")
        .split(/\b(?:abstract|references|bibliography|introduction)\b/i, 1)[0];
    const heading = header.slice(0, 500).replace(/\s+/g, " ");
    if (/\b(?:supplement(?:ary|al)?|supporting) (?:materials?|information|data|figures?|tables?|appendix|to|for)\b/i.test(heading)
        || /\b(?:(?:erratum|corrigendum|correction) (?:to|for)|comment on|reply to)\b/i.test(heading)) return null;
    const title = pdfWords(identity.title);
    // Some publishers place a standalone DOI just above the copyright line.
    // Only trust that footer when the full title appears on its own near the top.
    const footer = page.trimEnd().match(/\n[ \t]*doi:[ \t]*(10\.\d{4,9}\/[^\s"<>]+)[ \t]*(?:\r?\n[ \t]*(?:©|Ó|copyright|\(c\))[ \t]*\d{4}[^\r\n]*)?$/iu);
    let identifiers = header;
    if (footer && title && !/\b(?:references|bibliography)\b/i.test(page)
        && header.slice(0, 500).split("\n").some(line => pdfWords(line) === title)) {
        identifiers += "\n" + footer[1];
    }
    const dois = new Set();
    const arxivs = new Set();
    for (const [raw] of identifiers.matchAll(/\b10\.\d{4,9}\/[^\s"<>]+/gu)) {
        const doi = pdfDOI(raw);
        if (doi.startsWith("10.48550/arxiv.")) arxivs.add(pdfArxiv(doi));
        else dois.add(doi);
    }
    for (const [, id] of header.matchAll(/\barxiv(?:\s*:\s*|\.org\/(?:abs|pdf)\/)([\w./-]+)/gi)) {
        const arxiv = pdfArxiv(id.replace(/(?:\.pdf)?\.*$/i, ""));
        if (arxiv) arxivs.add(arxiv);
    }
    // When a preprint is matched, Scholar may only reveal its journal DOI at sync.
    if (printedDOIs) printedDOIs.push(...dois);
    // A conflicting publication identifier vetoes even a matching title.
    const conflicts = (id, found) => id && found.size && (found.size !== 1 || !found.has(id));
    if (conflicts(identity.doi, dois) || conflicts(identity.arxiv, arxivs)) return null;
    if (identity.doi && dois.has(identity.doi)) return "DOI";
    if (identity.arxiv && arxivs.has(identity.arxiv)) return "arXiv ID";

    const letters = title.replaceAll(" ", "");
    if (letters.length < 15 || (title.split(" ").length < 3 && letters.length < 24)) return null;
    const front = pdfWords(header);
    // Hyphens, ligatures, line wrapping and math typesetting can change word
    // boundaries. Require the complete title, with both outer boundaries.
    if (letters.length > front.length) return null;
    const words = front.split(" ");
    for (let i = 0; i < words.length; i++) {
        if (!letters.startsWith(words[i])) continue;
        let candidate = words[i];
        for (let j = i + 1; candidate.length < letters.length && j < words.length; j++) {
            candidate += words[j];
        }
        if (candidate === letters) return "title";
    }
    return null;
}
