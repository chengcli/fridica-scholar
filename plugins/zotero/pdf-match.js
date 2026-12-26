"use strict";

// Validate the entire Zotero field as in knowledge/ingest.rs. Scholar stores
// 10.48550/arXiv.* as a preprint ID, leaving the publication DOI empty.
function publicationDOI(value) {
    if (typeof value !== "string") return "";
    const doi = value.trim().replace(/^(?:https?:\/\/(?:dx\.)?doi\.org\/|doi:)/i, "").trim();
    if (!/^10\.\d{4,9}\/[^\s\p{Cc}]+$/u.test(doi) || /^10\.48550\/arxiv\./i.test(doi)
        || new TextEncoder().encode(doi).length > 2048) return "";
    return doi.replace(/[A-Z]/g, c => c.toLowerCase()); // matches Rust's to_ascii_lowercase
}

// Only inspect the paper's first page. Never use a filename, the attachment
// label, or a reference elsewhere in the PDF as evidence of identity.
function pdfDOI(value) {
    const doi = value.toLowerCase().match(/\b10\.\d{4,9}\/[^\s"<>]+/u)?.[0] || "";
    const clean = doi.replace(/[.,;:]+$/, "");
    return clean.includes("(") ? clean : clean.replace(/\)$/, "");
}

function pdfArxiv(value) {
    return value.toLowerCase().match(/^(?:arxiv\s*:\s*)?((?:[a-z.-]+\/\d{7}|\d{4}\.\d{4,5}))(?:v\d+)?\b/)?.[1] || "";
}

function pdfIdentity(item) {
    const doi = pdfDOI(item.getField("DOI") || "");
    const preprint = doi.startsWith("10.48550/arxiv.");
    const archive = /^arxiv$/i.test(item.getField("repository")) ? item.getField("archiveID") : "";
    return {
        title: item.getField("title", false, true).trim(),
        doi: preprint ? "" : doi,
        arxiv: pdfArxiv(preprint ? doi.slice("10.48550/arxiv.".length) : archive || extraArxiv(item) || ""),
    };
}

function pdfWords(text) {
    return text.normalize("NFKD").toLowerCase().replace(/\p{M}|\u00ad/gu, "")
        .replace(/<\/?(?:i|b|em|sub|sup|span|strong)\b[^>]*>/gi, "")
        .replace(/[^\p{L}\p{N}]+/gu, " ").trim();
}

function matchPDF(identity, text) {
    if (!identity.title || typeof text !== "string") return null;
    // Stop before prose and references. Publisher headers sometimes print
    // the DOI twice, once in a URL and again in a recommended citation.
    const header = text.split("\f", 1)[0].slice(0, 3000).normalize("NFKC")
        .replace(/[\u00ad\u200b]/g, "")
        .replace(/-\s*\n\s*(?=\d)/g, "-")
        .split(/\b(?:abstract|references|bibliography|introduction)\b/i, 1)[0];
    const heading = header.slice(0, 500).replace(/\s+/g, " ");
    if (/\b(?:supplement(?:ary|al)?|supporting) (?:materials?|information|data|figures?|tables?|appendix|to|for)\b/i.test(heading)
        || /\b(?:(?:erratum|corrigendum|correction) (?:to|for)|comment on|reply to)\b/i.test(heading)) return null;
    const dois = new Set();
    const arxivs = new Set();
    for (const [raw] of header.matchAll(/\b10\.\d{4,9}\/[^\s"<>]+/gu)) {
        const doi = pdfDOI(raw);
        if (doi.startsWith("10.48550/arxiv.")) arxivs.add(pdfArxiv(doi.slice("10.48550/arxiv.".length)));
        else dois.add(doi);
    }
    for (const [, id] of header.matchAll(/\barxiv(?:\s*:\s*|\.org\/(?:abs|pdf)\/)([\w./-]+)/gi)) {
        const arxiv = pdfArxiv(id);
        if (arxiv) arxivs.add(arxiv);
    }
    // A conflicting publication identifier vetoes even a matching title.
    const conflicts = (id, found) => id && found.size && (found.size !== 1 || !found.has(id));
    if (conflicts(identity.doi, dois) || conflicts(identity.arxiv, arxivs)) return null;
    if (identity.doi && dois.has(identity.doi)) return "DOI";
    if (identity.arxiv && arxivs.has(identity.arxiv)) return "arXiv ID";

    const title = pdfWords(identity.title);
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
