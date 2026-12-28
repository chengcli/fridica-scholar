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

// Compare identifiers on one candidate article page at a time.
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

function pdfExpectedLength(pages) {
    if (typeof pages !== "string") return 0;
    const range = pages.trim().match(/^([a-z]?)(\d{1,6})\s*[-–—]\s*\1(\d{1,6})$/i);
    if (!range || Number(range[2]) < 1 || Number(range[3]) < Number(range[2])) return 0;
    return Number(range[3]) - Number(range[2]) + 1;
}

// Only a simple, inclusive page range gives a reliable expected length.
// Allow one page of variation. Extra pages alone do not imply missing content.
function pdfPageShortfall(pages, totalPages, onWarning) {
    if (!Number.isSafeInteger(totalPages) || totalPages < 1) return 0;
    const expected = pdfExpectedLength(pages);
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

function pdfContents(text) {
    // "Contents lists available at ScienceDirect" is a journal masthead.
    return /^[ \t]*(?:table of contents\b|contents\b(?!\s+lists available))/im.test(text);
}

// Zotero can join a title, byline, DOI and abstract into one line.
function pdfAbstract(text) {
    return /\b(?:Abstract|ABSTRACT)\b/.test(text) || /^[ \t]*abstract\b/m.test(text);
}

function pdfOpening(page) {
    const top = page.slice(0, 3000).split(/\b(?:references|bibliography)\b/i, 1)[0];
    return pdfAbstract(top)
        || /^[ \t]*(?:(?:1\.?[ \t]+)?introduction\b|key ?words\b|received\s+\d)/im.test(top);
}

function pdfCitation(header) {
    return /^\s*(?:\[\d+\]|\d+[.)]\s+\p{L}+,)/u.test(header);
}

function matchPDF(identity, text, printedDOIs, later = false) {
    if (!identity.title || typeof text !== "string") return null;
    // Stop before prose and references. Publisher headers sometimes print
    // the DOI twice, once in a URL and again in a recommended citation.
    const page = text.split("\f", 1)[0];
    const header = page.slice(0, 3000).normalize("NFKC")
        .replace(/[\u00ad\u200b]/g, "")
        .replace(/-\s*\n\s*(?=\d)/g, "-")
        .split(/\b(?:abstract|references|bibliography|introduction)\b/i, 1)[0];
    const heading = header.slice(0, 500).replace(/\s+/g, " ");
    if (pdfContents(header)
        || /\b(?:supplement(?:ary|al)?|supporting) (?:materials?|information|data|figures?|tables?|appendix|to|for)\b/i.test(heading)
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
    const identifier = identity.doi && dois.has(identity.doi) ? "DOI"
        : identity.arxiv && arxivs.has(identity.arxiv) ? "arXiv ID" : null;
    if (identifier && !later) return identifier;

    const letters = title.replaceAll(" ", "");
    if (!letters || (!identifier && (letters.length < 15
        || (title.split(" ").length < 3 && letters.length < 24)))) return null;
    // A DOI in a running header, a bibliography continuation or a bare title
    // in an index cannot identify a new article. Require the full title near
    // the top and corroboration from this page, never another page's DOI.
    const front = pdfWords(later ? header.slice(0, 1200) : header);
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
        if (candidate !== letters) continue;
        if (later) {
            if (pdfCitation(header)) return null;
            const titleLine = header.split("\n").some(line => pdfWords(line) === title);
            if (!pdfOpening(page) && !(identifier && titleLine)) return null;
        }
        return identifier || "title";
    }
    return null;
}

// A later article needs its own header. Ignore running identifiers and
// bibliography entries. A different DOI without an opening is only a warning.
function pdfBoundary(page, identity, matchedDOIs, inReferences = false) {
    const top = page.slice(0, 3000);
    const references = top.split(/\b(?:references|bibliography)\b/i);
    if (references.slice(1).some(pdfAbstract)) return "shared";
    const header = top.split(/\b(?:abstract|introduction|references|bibliography)\b/i, 1)[0];
    if (!header.trim() || pdfCitation(header)) return null;
    const doi = pdfDOI(header);
    const arxiv = pdfArxiv(header.match(/\barxiv:\s*([\w./-]+)/i)?.[1]);
    const different = doi && doi !== identity.doi && !matchedDOIs.includes(doi)
        && (!pdfArxiv(doi) || pdfArxiv(doi) !== identity.arxiv);
    const foreign = different || (arxiv && arxiv !== identity.arxiv);
    if (pdfOpening(top)) {
        if (foreign) return "next";
        if (pdfAbstract(top)) return "uncertain";
    }
    // DOI links often wrap to a fresh line in a multi-page bibliography.
    if (!foreign || (inReferences && (/^\s*(?:doi\s*:|https?:|arxiv:|10\.\d{4,9}\/)/i.test(header)
        || /\b(?:19|20)\d\d[a-z]?\b|et al\./i.test(header)))) return null;
    if (/^[ \t]*(?:doi\s*:|https?:\/\/(?:dx\.)?doi\.org\/|arxiv:|10\.\d{4,9}\/)/im.test(header)
        || /^[^\n]{1,160}\s(?:doi\s*:|arxiv:)\s*\S+\s*$/i.test(header)) return "uncertain";
    return null;
}

function pdfArticleRange(identity, pages, hit) {
    const first = hit.matchPage, total = pages.length;
    const length = pdfExpectedLength(identity.pages);
    const before = pages.slice(0, first - 1).filter(text => text.trim());
    // A banner or blank separator is not a preceding article.
    const collection = before.length > 2 || before.some(text => pdfContents(text.slice(0, 3000))
        || pdfOpening(text) || /\b(?:references|bibliography)\b/i.test(text)
        || pdfBoundary(text, identity, hit.printedDOIs));
    const uncertain = { uncertain: true, matchPage: first, totalPages: total };
    const start = pages[first - 1];
    if (/\b(?:Abstract|ABSTRACT)\b[\s\S]*\b(?:Abstract|ABSTRACT)\b/.test(start)) return uncertain;
    let last = total;
    let inReferences = false;
    for (let i = first; i < total; i++) {
        inReferences ||= /\b(?:references|bibliography)\b/i.test(pages[i - 1]);
        const boundary = pdfBoundary(pages[i], identity, hit.printedDOIs, inReferences);
        if (!boundary) continue;
        if (boundary === "shared") return uncertain;
        // A publisher's citation on the cover isn't a one-page paper.
        if (first === 1 && !pdfOpening(start) && !matchPDF(identity, start, undefined, true)) return uncertain;
        // A page count may confirm a weak signal, but never extend into a
        // neighboring paper. A one-page difference can be a separator.
        const distance = i + 1 - first;
        if (length && Math.abs(distance - length) > 1) return uncertain;
        if (boundary !== "next" && distance !== length) return uncertain;
        last = i;
        break;
    }
    if (last === total) {
        if (collection && (!length || total - first + 1 < length - 1)) return uncertain;
        if (collection && total - first + 1 > length) last = first + length - 1;
        if (!collection && length && total - first + 1 > length + 1) return uncertain;
    }
    if (first > 1 || last < total) hit.pageRange = { first, last, total };
    return hit;
}

// Zotero separates pages with form feeds but trims the entire result. Read
// the opening page separately so we can distinguish a blank cover from a
// blank final page and keep the normal single-page path cheap.
async function identifyPDF(id, identity, signal) {
    const first = await Zotero.PDFWorker.getFullText(id, 1);
    const totalPages = first.totalPages;
    const firstText = first.text?.trim() || "";
    const printedDOIs = [];
    const match = matchPDF(identity, firstText, printedDOIs);
    const initial = match && { match, matchPage: 1, printedDOIs, totalPages };
    if (signal?.aborted) return {};
    if (!Number.isSafeInteger(totalPages) || totalPages < 1) throw new Error("Unknown PDF length");
    if (totalPages === 1) return initial ? pdfArticleRange(identity, [firstText], initial) : { hasText: !!firstText };
    // The incomplete-copy check can reject a severe shortfall immediately.
    if (initial && pdfPageShortfall(identity.pages, totalPages)) return initial;
    if (totalPages > 1000) return { uncertain: true, totalPages };
    const read = async limit => {
        const result = await Zotero.PDFWorker.getFullText(id, limit);
        if (result.totalPages !== totalPages || typeof result.text !== "string"
            || (result.extractedPages != null && result.extractedPages !== limit)) {
            throw new Error("Incomplete or changed PDF during scan");
        }
        return result.text.trim();
    };
    const full = await read(totalPages);
    if (signal?.aborted || !full) return { hasText: false };
    const pages = full.split("\f").map(text => text.trim());
    if (pages.length > totalPages || (firstText && firstText !== pages[0])) {
        throw new Error("Inconsistent PDF page text");
    }
    if (!firstText) {
        // Find the earliest nonempty prefix when trimming obscured the offset.
        let low = 2, high = totalPages - pages.length + 1;
        if (low > high) throw new Error("Inconsistent blank cover");
        while (low < high) {
            const mid = Math.floor((low + high) / 2);
            if (await read(mid)) high = mid;
            else low = mid + 1;
            if (signal?.aborted) return {};
        }
        pages.unshift(...Array(low - 1).fill(""));
    }
    while (pages.length < totalPages) pages.push("");
    let hit = initial;
    for (let i = 1; i < totalPages; i++) {
        const printedDOIs = [];
        const match = matchPDF(identity, pages[i], printedDOIs, true);
        if (!match) continue;
        if (hit) {
            // A cover can print the citation before the real title page.
            if (!pdfOpening(pages[i])) {
                if (hit.matchPage !== 1 || pdfOpening(pages[0])) continue;
                return { uncertain: true, matchPage: hit.matchPage, totalPages };
            }
            if (hit.matchPage !== 1 || pdfOpening(pages[0])) {
                return { uncertain: true, matchPage: hit.matchPage, totalPages };
            }
        }
        hit = { match, matchPage: i + 1, printedDOIs, totalPages };
    }
    return hit ? pdfArticleRange(identity, pages, hit) : { hasText: true };
}
