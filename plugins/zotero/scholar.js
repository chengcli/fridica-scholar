"use strict";

// The endpoint and token stay paired for the lifetime of a connection.
function connectScholar(endpoint, token) {
    const url = new URL(endpoint);
    const loopback = ["localhost", "127.0.0.1", "[::1]"].includes(url.hostname);
    if (!(url.protocol === "https:" || (loopback && url.protocol === "http:"))
        || url.username || url.password || url.search || url.hash) {
        throw new Error("Use an HTTPS server URL (HTTP only on loopback) without credentials, query or fragment.");
    }
    token = token.trim();
    if (!token || /\s/.test(token)) throw new Error("Enter a Scholar access token.");
    const server = url.href.replace(/\/+$/, "");
    async function request(method, path, body, signal) {
        const response = await fetch(server + "/v1/" + path, {
            method, signal, redirect: "error", credentials: "omit", cache: "no-store",
            headers: {
                Authorization: "Bearer " + token,
                Accept: "application/json",
                "Content-Type": "application/json",
            },
            body: JSON.stringify(body),
        });
        if (response.status === 409) {
            if (path.endsWith("/discover")) {
                const data = await response.json().catch(() => null);
                throw new Error(data?.error || "Author identity conflict. Check the profile and confirmed papers.");
            }
            const conflict = new Error(path.startsWith("authors")
                ? "Conflict. Refresh authors and check existing profiles before editing."
                : "Conflict. Check your Zotero copy and sync the selection again before editing.");
            conflict.status = 409;
            if (method === "POST" && path === "papers") {
                const data = await response.json().catch(() => null);
                if (Number.isSafeInteger(data?.membership_revision) && data.membership_revision > 0) {
                    conflict.membershipRevision = data.membership_revision;
                }
            }
            throw conflict;
        }
        if ([401, 403].includes(response.status)) {
            throw new Error("Access denied. Check the token and its permissions.");
        }
        if (response.status === 502 && path.endsWith("/discover")) {
            throw new Error("OpenAlex is unavailable. Check the server's OpenAlex configuration or try again later.");
        }
        if (response.status === 400) {
            const data = await response.json().catch(() => null);
            if (data?.error) throw new Error(data.error);
        }
        if (!response.ok) throw new Error("Scholar request failed (HTTP " + response.status + ").");
        return response.json();
    }
    return { server, request };
}

function authorIdentity(author) {
    return [author.name, author.orcid && "ORCID " + author.orcid,
        author.openalex_id && "OpenAlex " + author.openalex_id, author.id].filter(Boolean).join(" · ");
}

// `var`, because Zotero loads this script again into the same scope on reload.
var PROFILE_ROLES = {
    undergraduate: "Undergraduate", masters: "Master's", doctoral: "PhD", postdoctoral: "Postdoc",
    faculty: "Faculty", research_staff: "Research staff", visiting: "Visiting", emeritus: "Emeritus",
    industry: "Industry",
};
var PROFILE_MENTORS = {
    doctoral_advisor: "PhD", doctoral_coadvisor: "PhD, co-advisor", masters_advisor: "Master's",
    undergraduate_advisor: "Undergraduate", postdoctoral_mentor: "Postdoc",
};
var PROFILE_STATUS = {
    accepted: "Accepted", corroborated: "Sources agree, awaiting review", reported: "One source",
    conflicting: "Sources disagree",
};

// Turn a research profile into headed lines of text. Only a curator's
// decision reads as accepted. Every other fact names how far it got.
function profileOutline(profile) {
    if (profile.removed) {
        return [{ heading: "Profile removed on " + profile.removed.removed_at,
            lines: ["Nothing is collected for this person until a curator restores the profile."] }];
    }
    const span = (from, to, open) => from && to ? (from === to ? String(from) : from + "–" + to)
        : from ? from + (open ? "–" : "") : to ? "–" + to : open ? "Current" : "Undated";
    const post = p => [p.title || PROFILE_ROLES[p.kind] || p.kind, p.institution.name].filter(Boolean).join(" · ");
    const now = profile.current;
    const parts = profile.sections || [];
    const checked = parts.map(part => part.checked_at).filter(Boolean).sort().pop();
    const open = parts.filter(part => part.state !== "current");
    const papers = profile.publications;
    const tiers = Object.entries(papers.tiers || {}).filter(([, count]) => count)
        .map(([tier, count]) => (tier === "unplaced" ? "position not reviewed " : tier + " ") + count);
    const listed = papers.known;
    const outline = [{
        heading: now ? post(now) : "No current position is accepted",
        lines: [
            checked ? "Checked " + checked.slice(0, 10) + " · " + (parts.length - open.length) + " of "
                + parts.length + " parts current" : "Not checked yet",
            ...open.map(part => part.section + " — " + part.state + (part.reason ? " (" + part.reason + ")" : "")),
        ],
    }];
    const add = (heading, lines) => { if (lines.length) outline.push({ heading, lines }); };
    add("Identifiers", profile.identifiers.map(id =>
        [id.scheme.replace("_", " "), id.value, PROFILE_STATUS[id.status] || id.status].join(" · ")));
    add("Career", [...profile.positions].reverse().map(p =>
        [span(p.start_year, p.end_year, p.current_as_of), post(p), PROFILE_STATUS[p.status] || p.status].join(" · ")));
    const trained = links => links.map(link => [
        [PROFILE_MENTORS[link.kind] || link.kind, link.training?.end_year].filter(Boolean).join(" "),
        link.person.name, link.person.orcid && "ORCID " + link.person.orcid, link.training?.institution,
        PROFILE_STATUS[link.status] || link.status,
    ].filter(Boolean).join(" · "));
    add("Mentors", trained(profile.lineage?.mentors || []));
    add("Students and postdocs", trained(profile.lineage?.trainees || []));
    add("Publications", [
        papers.confirmed + " confirmed" + (papers.first_year ? " · " + span(papers.first_year, papers.last_year) : ""),
        tiers.length && "By byline position — " + tiers.join(", "),
        listed && "Listed by " + listed.sources.join(", ") + " — " + listed.known + " works, "
            + listed.missing + " not in the library, " + listed.review + " awaiting review",
    ].filter(Boolean));
    add("Printed on papers", (profile.reported_institutions || []).slice(0, 8).map(r =>
        [span(r.first_year, r.last_year), r.name, r.papers + (r.papers === 1 ? " paper" : " papers")].join(" · ")));
    return outline;
}

// Use all profiles, even when the author picker is filtered. A short UUID
// is a display hint only and must still distinguish two namesakes.
function authorLabels(authors) {
    const names = new Set(), namesakes = new Set();
    const hints = new Set(), collisions = new Set();
    for (const author of authors) {
        const name = author.name.trim().toLowerCase();
        if (names.has(name)) namesakes.add(name);
        names.add(name);
        const prefix = author.id.slice(0, 8);
        if (hints.has(prefix)) collisions.add(prefix);
        hints.add(prefix);
    }
    return new Map(authors.map(author => {
        const prefix = author.id.slice(0, 8);
        const hint = author.orcid || author.openalex_id || (collisions.has(prefix) ? author.id : prefix);
        const label = author.name + " · " + hint;
        const byline = namesakes.has(author.name.trim().toLowerCase()) ? label : author.name;
        return [author.id, { label, byline }];
    }));
}

function saveAuthor(request, draft, name, orcid, aliases, openalex = "") {
    const body = {
        name: name.trim(),
        orcid: orcid.trim() || null,
        openalex_id: openalex.trim() || null,
        aliases: aliases.split("\n").map(alias => alias.trim()).filter(Boolean),
    };
    if (!body.name) throw new Error("Enter a name for the author.");
    if (draft.revision !== undefined) {
        return request("PUT", "authors/" + encodeURIComponent(draft.id),
            { ...body, expected_revision: draft.revision });
    }
    return request("POST", "authors", { ...body, id: draft.id });
}

function libraryName(libraryID) {
    if (libraryID === Zotero.Libraries.userLibraryID) {
        const user = Zotero.Users.getCurrentUserID();
        if (user) return "users/" + user;
        const key = Zotero.Users.getLocalUserKey();
        if (key) return "local/" + key;
    }
    else if (Zotero.Libraries.get(libraryID)?.libraryType === "group") {
        const group = Zotero.Groups.getGroupIDFromLibraryID(libraryID);
        if (group) return "groups/" + group;
    }
    throw new Error("Choose a personal or group library in Zotero.");
}

function isPaper(item) {
    return item && !item.deleted && item.isRegularItem();
}

function extraArxiv(item) {
    return /^arxiv:[ \t]*(\S+)/im.exec(item.getField("extra"))?.[1];
}

// The portable version belongs to Zotero Sync. Zotero 10's local API exposes
// a separate per-client counter, including for edits that have not synced.
function pdfSource(parent, attachment, library) {
    const source = {
        manager: "zotero", library, key: parent.key,
        attachment_key: attachment.key, version: attachment.version,
    };
    if (attachment.clientVersion != null) source.client_version = attachment.clientVersion;
    for (const value of [source.version, source.client_version ?? 0]) {
        if (!Number.isSafeInteger(value) || value < 0) throw new Error("Invalid Zotero version.");
    }
    return source;
}

// Keep paths and file attributes in memory. Only the binding goes into the job.
async function localPDF(parentID, attachmentID, library) {
    const parent = await Zotero.Items.getAsync(parentID);
    const attachment = await Zotero.Items.getAsync(attachmentID);
    if (!isPaper(parent) || libraryName(parent.libraryID) !== library
        || !attachment || attachment.deleted || attachment.libraryID !== parent.libraryID
        || attachment.parentItemID !== parentID
        || !attachment.isStoredFileAttachment() || !attachment.isPDFAttachment()) return null;

    // getFilePathAsync only checks local availability. Never open the reader or request a download.
    const path = await attachment.getFilePathAsync();
    if (!path) return null;
    const file = Zotero.File.pathToFile(path);
    if (file.isSymlink() || file.parent.isSymlink()) return null;
    const stat = await IOUtils.stat(path);
    if (stat.type !== "regular" || !stat.size) return null;
    const source = pdfSource(parent, attachment, library);
    const doi = publicationDOI(parent.getField("DOI"));
    const identity = pdfIdentity(parent, doi);
    return {
        parent, attachmentID, source, path, identity, doi,
        label: [parent.getField("title"), attachment.getField("title"), attachment.attachmentFilename,
            "application/pdf", attachment.key].filter(Boolean).join(" · "),
        revision: JSON.stringify([source, identity, parent.getField("DOI"), parent.version, parent.clientVersion,
            parent.dateModified, attachment.dateModified,
            path, stat.size, stat.lastModified]),
    };
}

// Preview a suggestion without syncing collection membership or private fields.
function doiHint(item) {
    const { title, year, journal, contributors, external } = itemPayload(item);
    const { manager, library, key, version } = external;
    return { title, year, journal, arxiv_id: pdfIdentity(item).arxiv || undefined,
        contributors: contributors.slice(0, 1),
        external: { manager, library, key, version } };
}

function doiProvider(origin, doi) {
    if (origin === "library") return "Scholar";
    if (origin === "crossref" && !pdfArxiv(doi)) return "Crossref";
    if (origin === "datacite" && pdfArxiv(doi)) return "DataCite";
    return "";
}

function verifiedOrigin(source) {
    if (!pdfJobUUID(source.paper_id) || !doiProvider(source.doi_origin, source.doi)
        || !source.doi || publicationDOI(source.doi) !== source.doi) return false;
    if (source.arxiv_doi === undefined) return true;
    return source.doi_origin === "library" && !pdfArxiv(source.doi)
        && !!pdfArxiv(source.arxiv_doi) && publicationDOI(source.arxiv_doi) === source.arxiv_doi;
}

async function pdfChoices(items, library, signal, onSkipped, onProgress, request, onScan) {
    const choices = [];
    const seen = new Set();
    for (const item of items.filter(isPaper)) {
        if (signal?.aborted) break;
        if (seen.has(item.id)) continue;
        seen.add(item.id);
        const raw = item.getField("DOI");
        const local = publicationDOI(raw);
        let reason = "No local stored PDF";
        let shortfall;
        let uncertain;
        let suggestion;
        const findings = new Map();
        const warn = warning => {
            if (!findings.has(warning.kind)) findings.set(warning.kind, warning);
        };
        const attachments = item.getAttachments();
        let visited = 0;
        let stored = 0;
        for (const id of attachments) {
            if (signal?.aborted) return [];
            visited++;
            const pdf = await localPDF(item.id, id, library).catch(() => null);
            if (!pdf) continue;
            stored++;
            if (!pdf.identity.title) {
                reason = "Missing Zotero title";
                break;
            }
            if (!local && !suggestion) {
                if (!request) {
                    reason = "Missing or invalid DOI";
                    break;
                }
                let hint;
                try {
                    hint = doiHint(item);
                }
                catch {
                    reason = "Invalid or conflicting Zotero identifiers";
                    break;
                }
                try {
                    suggestion = await request("POST", "papers/resolve-doi", hint);
                }
                catch {
                    reason = "Scholar DOI lookup unavailable";
                    break;
                }
                if (signal?.aborted) return [];
                if (!isPaper(item) || item.getField("DOI") !== raw
                    || JSON.stringify(hint) !== JSON.stringify(doiHint(item))) {
                    reason = "Zotero item changed during DOI lookup";
                    break;
                }
                const arxiv = pdfArxiv(suggestion?.doi);
                if (!suggestion?.doi || publicationDOI(suggestion.doi) !== suggestion.doi
                    || !doiProvider(suggestion.origin, suggestion.doi)
                    || (arxiv && hint.arxiv_id && arxiv !== hint.arxiv_id)
                    || ((suggestion.origin === "library" || suggestion.paper_id != null)
                        && !pdfJobUUID(suggestion.paper_id))) {
                    reason = "No unique DOI found";
                    break;
                }
                suggestion = { ...suggestion, hint: JSON.stringify(hint) };
            }
            if (suggestion) {
                if (pdf.parent.getField("DOI") !== raw || suggestion.hint !== JSON.stringify(doiHint(pdf.parent))) {
                    reason = "Zotero item changed during DOI lookup";
                    break;
                }
                pdf.doi = suggestion.doi;
                pdf.identity = pdfIdentity(pdf.parent, pdf.doi);
                pdf.suggestion = suggestion;
                pdf.label += " · " + doiProvider(suggestion.origin, pdf.doi) + " DOI " + pdf.doi;
            }
            let sha256, result;
            try {
                sha256 = await IOUtils.computeHexDigest(pdf.path, "sha256");
                if (signal?.aborted) return [];
                // Zotero's local reader does not index or upload the PDF.
                result = await identifyPDF(id, pdf.identity, signal);
            }
            catch {
                reason = "Could not read the PDF pages";
                warn({ kind: "unreadable" });
                continue;
            }
            if (signal?.aborted) return [];
            if (result.uncertain) {
                uncertain = { kind: "range", first: result.matchPage || null, total: result.totalPages };
                reason = "Article page range unclear";
                continue;
            }
            if (!result.match) {
                reason = result.hasText ? "No matching article header" : "No searchable PDF text";
                warn({ kind: result.hasText ? "mismatch" : "no-text" });
                continue;
            }
            const available = (result.pageRange?.last ?? result.totalPages) - result.matchPage + 1;
            const expected = pdfPageShortfall(pdf.identity.pages, available, warn);
            if (expected) {
                shortfall = "Likely incomplete PDF (" + available + " of " + expected + " pages)";
                continue;
            }
            choices.push({ ...pdf, sha256, ...result });
            reason = "";
            break;
        }
        if (onScan && stored) {
            if (reason && uncertain) warn(uncertain);
            // Count local alternatives without hashing or reading past the first match.
            for (const id of attachments.slice(visited)) {
                if (signal?.aborted) return [];
                if (await localPDF(item.id, id, library).catch(() => null)) stored++;
            }
            if (signal?.aborted) return [];
            if (stored > 1) warn({ kind: "multiple", actual: stored });
            if (!reason || findings.size) onScan(item, [...findings.values()]);
        }
        if (reason) onSkipped?.(item, uncertain ? "Article page range unclear" : shortfall || reason);
        onProgress?.(seen.size);
    }
    return choices;
}

function pdfJobsFolder() {
    return PathUtils.join(Zotero.Profile.dir, "fridica-scholar-jobs");
}

// Publish scan findings independently of export. A clean rescan only clears
// Scholar's own record, and the companion can read either complete revision.
async function savePDFScan(library, scans, signal) {
    const result = { saved: true, updated: false };
    if (!scans.length || signal?.aborted) return result;
    if (!IOUtils.move || !/^(?:(?:users|groups)\/[1-9][0-9]*|local\/[A-Za-z0-9]+)$/.test(library)) {
        return { saved: false };
    }
    const folder = pdfJobsFolder();
    // Zotero's isSymlink requires an existing path, even on a first scan.
    if (scans.some(scan => scan.warnings.length)) {
        await IOUtils.makeDirectory(folder, { ignoreExisting: true, permissions: 0o700 });
    }
    else if (!await IOUtils.exists(folder)) return result;
    if (Zotero.File.pathToFile(folder).isSymlink()) return { saved: false };
    const files = new Set(await IOUtils.getChildren(folder, { ignoreAbsent: true }));
    const format = "scholar.pdf-scan/1";
    for (const { item, warnings } of scans) {
        if (signal?.aborted) return { saved: false };
        const key = item.key;
        if (!isPaper(item) || !/^[A-Z0-9]{8}$/.test(key) || libraryName(item.libraryID) !== library) continue;
        const path = PathUtils.join(folder, "pdf-scan-" + library.replace("/", "-") + "-" + key + ".json");
        const exists = files.has(path);
        if (!exists && !warnings.length) continue;
        try {
            if (exists) {
                const old = await readJobJSON(path);
                if (old?.format !== format || old.library !== library || old.key !== key
                    || !Array.isArray(old.warnings)) {
                    result.saved = false;
                    continue;
                }
                if (!warnings.length && !old.warnings.length) continue;
            }
            const title = item.getField("title", false, true).trim().slice(0, 1000);
            const data = JSON.stringify({ format, library, key, title, warnings });
            const tmp = PathUtils.join(folder, ".pdf-scan-" + crypto.randomUUID() + ".tmp");
            await IOUtils.writeUTF8(tmp, data, { mode: "create" });
            try {
                await IOUtils.setPermissions(tmp, 0o600);
                await IOUtils.move(tmp, path, { noOverwrite: !exists });
                result.updated = true;
            }
            catch (error) {
                await IOUtils.remove(tmp);
                throw error;
            }
        }
        catch {
            result.saved = false;
        }
    }
    return result;
}

async function checkedPDFParent(pdf, signal) {
    const current = await localPDF(pdf.parent.id, pdf.attachmentID, pdf.source.library).catch(() => null);
    if (signal.aborted || !current || current.revision !== pdf.revision
        || (!current.doi && !pdf.suggestion)
        || (pdf.suggestion && pdf.suggestion.hint !== JSON.stringify(doiHint(current.parent)))) {
        throw new Error("PDF export stopped. Review the latest Zotero items again.");
    }
    return current.parent;
}

function bindPDFPaper(pdf, paper, personal = false) {
    const { manager, library, key } = pdf.source;
    const doi = publicationDOI(paper.doi);
    const arxiv = pdfArxiv(pdf.doi);
    // Scholar may already know the journal DOI for this exact preprint.
    const published = !personal && !pdf.suggestion && arxiv && !pdfArxiv(doi)
        && pdfArxiv(paper.arxiv_id) === arxiv;
    if (!pdfJobUUID(paper.id) || (personal && !pdfJobUUID(paper.article_id))
        || !pdf.doi || !doi || (doi !== pdf.doi && !published)
        || (published && pdf.printedDOIs.some(printed => printed !== doi))
        || (arxiv && paper.arxiv_id && pdfArxiv(paper.arxiv_id) !== arxiv)
        || (pdf.suggestion?.paper_id && pdf.suggestion.paper_id !== paper.id)
        || !Array.isArray(paper.external_items) || !paper.external_items.some(copy =>
            copy?.manager === manager && copy.library === library && copy.key === key)) {
        throw new Error("Scholar did not confirm the paper ID, DOI and Zotero item for " + key + ".");
    }
    const source = { ...pdf.source, paper_id: paper.id };
    if (published) {
        source.doi_origin = "library";
        source.arxiv_doi = pdf.doi;
    }
    return { ...pdf, doi, source, articleID: paper.article_id };
}

// Check only the caller's saved item and its edition. Keep local paths, client
// counters and hashes off the wire. The companion reserves work with the hash.
async function planLibraryPDFs(request, choices, signal, onProgress) {
    const pending = [], ready = [];
    for (const pdf of choices) {
        await checkedPDFParent(pdf, signal);
        const { manager, library, key, attachment_key, version, paper_id } = pdf.source;
        const source = { manager, library, key, attachment_key, version, paper_id, doi: pdf.doi };
        const plan = await request("POST", "library/content/plan", { source });
        if (!["parse", "wait", "embedding", "ready"].includes(plan?.status)
            || plan.paper_id !== paper_id || plan.article_id !== pdf.articleID || plan.doi !== pdf.doi
            || (plan.status === "ready" && (!pdfJobUUID(plan.parse_id)
                || !/^[a-f0-9]{64}$/.test(plan.profile_id)))) {
            throw new Error("Scholar did not confirm the processing plan for " + key + ".");
        }
        (plan.status === "ready" ? ready : pending).push(pdf);
        onProgress?.(pending.length + ready.length);
    }
    let untagged = 0;
    for (const pdf of ready) {
        // The reused index attests to the edition. Recheck our own matched
        // attachment and parent immediately before editing the Zotero item.
        await checkedPDFParent(pdf, signal);
        if (await IOUtils.computeHexDigest(pdf.path, "sha256") !== pdf.sha256) {
            throw new Error("PDF changed. Review the latest Zotero items again.");
        }
        const parent = await checkedPDFParent(pdf, signal);
        if (!await ensureIndexedTag(parent).catch(() => false)) untagged++;
    }
    return { pending, reused: ready.length, untagged };
}

function validPDFPages(range) {
    return range && [range.first, range.last, range.total].every(Number.isSafeInteger)
        && 1 <= range.first && range.first <= range.last && range.last <= range.total
        && range.total <= 1000 && (range.first > 1 || range.last < range.total);
}

function validPDFRange(source, digest) {
    if (!("pdf_range" in source)) return true;
    const range = source.pdf_range;
    const hex = (s, length) => typeof s === "string" && s.length === length && /^[a-f0-9]+$/.test(s);
    return source.key !== source.attachment_key && source.doi && source.doi === publicationDOI(source.doi)
        && validPDFPages(range) && Object.keys(range).length === 6
        && hex(range.original_sha256, 64) && hex(range.original_md5, 32)
        && hex(range.excerpt_sha256, 64) && range.excerpt_sha256 === digest
        && range.original_sha256 !== digest;
}

async function pdfSHA256(buffer) {
    const hash = await crypto.subtle.digest("SHA-256", buffer);
    return Array.from(new Uint8Array(hash), byte => byte.toString(16).padStart(2, "0")).join("");
}

async function exportPDFRange(pdf, input) {
    const worker = Zotero.PDFWorker;
    if (!validPDFPages(pdf.pageRange)) throw new Error("Invalid PDF page range.");
    const { first, last, total } = pdf.pageRange;
    // The public deletePages method edits the attachment and its annotations.
    // Transfer only a private copy of the verified bytes to Zotero's worker.
    const buf = new Uint8Array(await IOUtils.read(pdf.path)).buffer;
    if (await pdfSHA256(buf) !== pdf.sha256) throw new Error("The source PDF changed.");
    const original_md5 = await Zotero.Utilities.Internal.md5Async(pdf.path);
    const pageIndexes = [];
    for (let i = 0; i < total; i++) {
        if (i < first - 1 || i >= last) pageIndexes.push(i);
    }
    const { buf: excerpt } = await worker._query("pdf.deletePages", { buf, pageIndexes }, [buf]);
    const check = await worker._query("pdf.getFulltext", { buf: excerpt, maxPages: 1 }, []);
    if (check.totalPages !== last - first + 1 || !matchPDF(pdf.identity, check.text, undefined, first > 1)
        || await IOUtils.computeHexDigest(pdf.path, "sha256") !== pdf.sha256) {
        throw new Error("The selected PDF pages could not be verified.");
    }
    const excerpt_sha256 = await pdfSHA256(excerpt);
    if (!excerpt.byteLength || excerpt_sha256 === pdf.sha256) throw new Error("Invalid PDF excerpt.");
    await IOUtils.write(input, new Uint8Array(excerpt), { mode: "create" });
    return { first, last, total, original_sha256: pdf.sha256, original_md5, excerpt_sha256 };
}

async function exportPDFs(choices, folder, signal, batch = false, onProgress) {
    if (choices.some(pdf => pdf.pageRange !== undefined)
        && (typeof Zotero.PDFWorker?._query !== "function"
            || typeof Zotero.Utilities?.Internal?.md5Async !== "function")) {
        throw new Error("PDF export stopped. This Zotero version cannot safely extract selected pages.");
    }
    const created = [];
    const entries = [];
    let manifest;
    try {
        for (const pdf of choices) {
            await checkedPDFParent(pdf, signal);
            const name = "scholar-" + crypto.randomUUID();
            const job = PathUtils.join(folder, name);
            await IOUtils.makeDirectory(job, { createAncestors: false, ignoreExisting: false, permissions: 0o700 });
            created.push(job);
            const input = PathUtils.join(job, "input.pdf");
            const source = { ...pdf.source, doi: pdf.doi };
            if (pdf.pageRange !== undefined) source.pdf_range = await exportPDFRange(pdf, input);
            else await IOUtils.copy(pdf.path, input, { noOverwrite: true });
            await IOUtils.setPermissions(input, 0o600);
            const sha256 = await IOUtils.computeHexDigest(input, "sha256");
            if (source.pdf_range ? !validPDFRange(source, sha256) : sha256 !== pdf.sha256) throw new Error();
            await checkedPDFParent(pdf, signal);
            const binding = PathUtils.join(job, "source.json");
            if (pdf.suggestion) {
                source.doi_origin = pdf.suggestion.origin;
                if (!verifiedOrigin(source)) throw new Error();
            }
            await IOUtils.writeUTF8(binding, JSON.stringify(source), { mode: "create" });
            await IOUtils.setPermissions(binding, 0o600);
            await checkedPDFParent(pdf, signal);
            entries.push({ job: name, source, sha256 });
            onProgress?.(entries.length);
        }
        if (batch) {
            const path = PathUtils.join(folder, "batch-" + crypto.randomUUID() + ".json");
            const data = JSON.stringify({ format: "scholar.zotero-batch/1", jobs: entries });
            await IOUtils.writeUTF8(path, data, { mode: "create" });
            manifest = path;
            await IOUtils.setPermissions(path, 0o600);
            if (signal.aborted) throw new Error();
        }
        return { jobs: created, manifest };
    }
    catch {
        const removals = created.map(job => IOUtils.remove(job, { recursive: true }));
        if (manifest) removals.push(IOUtils.remove(manifest));
        const cleanup = await Promise.allSettled(removals);
        if (cleanup.some(result => result.status === "rejected")) {
            throw new Error("PDF export failed. Check the destination for incomplete job folders.");
        }
        throw new Error("PDF export stopped. Check the destination and review the latest Zotero items again.");
    }
}

// The companion writes an atomic notice after indexing. Only the plugin
// resolves the current Zotero item, checks the local bytes and saves tags.
async function readJobJSON(path, limit = 16384) {
    if (Zotero.File.pathToFile(path).isSymlink()) return null;
    const stat = await IOUtils.stat(path);
    if (stat.type !== "regular" || !stat.size || stat.size > limit) return null;
    return IOUtils.readJSON(path);
}

function sameFields(a, b) {
    return !!a && !!b && Object.keys(a).length === Object.keys(b).length
        && Object.keys(a).every(key => a[key] === b[key]);
}

function samePDFSource(a, b) {
    if (!a || !b) return false;
    const { pdf_range: rangeA, ...sourceA } = a;
    const { pdf_range: rangeB, ...sourceB } = b;
    return sameFields(sourceA, sourceB)
        && (rangeA === rangeB || sameFields(rangeA, rangeB));
}

function pdfJobUUID(value) {
    return typeof value === "string" && /^[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}$/.test(value);
}

function validPDFBatch(data) {
    if (data?.format !== "scholar.zotero-batch/1" || !Array.isArray(data.jobs) || !data.jobs.length) return false;
    const jobs = new Set();
    const parents = new Set();
    for (const entry of data.jobs) {
        const source = entry?.source;
        if (typeof entry?.job !== "string" || !entry.job.startsWith("scholar-")
            || !pdfJobUUID(entry.job.slice(8)) || typeof entry.sha256 !== "string" || !/^[a-f0-9]{64}$/.test(entry.sha256)
            || source?.manager !== "zotero" || !Number.isSafeInteger(source.version) || source.version < 0
            || !validPDFRange(source, entry.sha256)
            || ("paper_id" in source && !pdfJobUUID(source.paper_id))
            || ("doi" in source && (!source.doi || source.doi !== publicationDOI(source.doi)))
            || (("doi_origin" in source || "arxiv_doi" in source) && !verifiedOrigin(source))
            || ("client_version" in source && (!Number.isSafeInteger(source.client_version) || source.client_version < 0))
            || typeof source.library !== "string" || !/^(?:(?:users|groups)\/[1-9][0-9]*|local\/[A-Za-z0-9]+)$/.test(source.library)
            || ![source.key, source.attachment_key].every(k => typeof k === "string" && /^[A-Z0-9]{8}$/.test(k))) {
            return false;
        }
        const parent = source.library + "/" + source.key;
        if (jobs.has(entry.job) || parents.has(parent)) return false;
        jobs.add(entry.job);
        parents.add(parent);
    }
    return true;
}

// The plugin consumes tag notices, but indexed.json stays with the job.
// Only inspect the small local receipts, never the PDFs or parse bundles.
async function latestBatchProgress(signal) {
    const folder = pdfJobsFolder();
    if (signal?.aborted || Zotero.File.pathToFile(folder).isSymlink()) return null;
    const batches = [];
    for (const path of await IOUtils.getChildren(folder, { ignoreAbsent: true })) {
        if (signal?.aborted) return null;
        const name = PathUtils.filename(path);
        if (!name.startsWith("batch-") || !name.endsWith(".json") || !pdfJobUUID(name.slice(6, -5))
            || path !== PathUtils.join(folder, name) || Zotero.File.pathToFile(path).isSymlink()) continue;
        const stat = await IOUtils.stat(path).catch(() => null);
        if (stat?.type === "regular") batches.push({ path, modified: stat.lastModified });
    }
    for (const batch of batches.sort((a, b) => b.modified - a.modified)) {
        if (signal?.aborted) return null;
        const data = await readJobJSON(batch.path, 16 * 1024 * 1024).catch(() => null);
        if (!validPDFBatch(data)) continue;

        let indexed = 0;
        for (const entry of data.jobs) {
            if (signal?.aborted) return null;
            const job = PathUtils.join(folder, entry.job);
            try {
                if (Zotero.File.pathToFile(job).isSymlink()) continue;
                const receipt = await readJobJSON(PathUtils.join(job, "indexed.json"));
                if (receipt?.source_sha256 !== entry.sha256 || !pdfJobUUID(receipt.parse_id)) continue;
                const source = await readJobJSON(PathUtils.join(job, "source.json"));
                if (samePDFSource(source, entry.source)) indexed++;
            }
            catch {
                // Missing, unreadable or incomplete receipts are still pending.
            }
        }
        return { indexed, total: data.jobs.length };
    }
    return null;
}

function matchesLivePDF(source, current, currentDOI) {
    if (!current || !Number.isSafeInteger(source.version) || source.version < 0) return false;
    // The notice and source.json must agree on paper_id. Zotero itself has no Scholar ID.
    const { paper_id, doi, doi_origin, arxiv_doi, pdf_range, ...zotero } = source;
    if (paper_id !== undefined && !pdfJobUUID(paper_id)) return false;
    if ((doi_origin !== undefined || arxiv_doi !== undefined) && !verifiedOrigin(source)) return false;
    if (arxiv_doi !== undefined && arxiv_doi !== currentDOI) return false;
    // Legacy jobs only captured the Zotero attachment, without the parent's DOI.
    if (!arxiv_doi && doi !== undefined && (!doi || doi !== currentDOI) && !(doi_origin && !currentDOI)) return false;
    // Zotero Sync can advance the server version during parsing without a local edit.
    if (source.client_version != null && current.version > source.version) {
        zotero.version = current.version;
    }
    return samePDFSource(zotero, current);
}

async function ensureIndexedTag(paper) {
    // addTag also changes the type of existing tags. Leave those untouched.
    if (paper.getTags().some(t => t.tag === "Indexed")) return true;
    if (!paper.isEditable() || paper.hasChanged()) return false;
    paper.addTag("Indexed");
    return await paper.saveTx() !== false;
}

async function tagPDFJob(job, path, signal) {
    if (Zotero.File.pathToFile(job).isSymlink()) return;
    const notice = await readJobJSON(path);
    if (!notice || Object.keys(notice).length !== 2 || !/^[a-f0-9]{64}$/.test(notice.source_sha256)) return;
    const source = await readJobJSON(PathUtils.join(job, "source.json"));
    if (source?.manager !== "zotero" || !validPDFRange(source, notice.source_sha256)
        || !samePDFSource(source, notice.source)) return;
    const group = /^groups\/([1-9][0-9]*)$/.exec(source.library);
    const libraryID = group ? Zotero.Groups.getLibraryIDFromGroupID(Number(group[1]))
        : Zotero.Libraries.userLibraryID;
    if (!libraryID || libraryName(libraryID) !== source.library) return;
    const paper = await Zotero.Items.getByLibraryAndKeyAsync(libraryID, source.key);
    const attachment = await Zotero.Items.getByLibraryAndKeyAsync(libraryID, source.attachment_key);
    if (!isPaper(paper) || !attachment || !paper.isEditable() || paper.hasChanged()) return;
    const pdf = await localPDF(paper.id, attachment.id, source.library);
    if (!matchesLivePDF(source, pdf?.source, pdf?.doi)) return;
    const original = source.pdf_range?.original_sha256 ?? notice.source_sha256;
    if (await IOUtils.computeHexDigest(pdf.path, "sha256") !== original) return;
    const current = await localPDF(paper.id, attachment.id, source.library);
    if (signal?.aborted || current?.revision !== pdf.revision
        || !isPaper(paper) || !paper.isEditable() || paper.hasChanged()) return;

    if (await ensureIndexedTag(paper)) await IOUtils.remove(path);
}

async function applyPDFTags(signal) {
    const folder = pdfJobsFolder();
    if (Zotero.File.pathToFile(folder).isSymlink()) return;
    for (const path of await IOUtils.getChildren(folder, { ignoreAbsent: true })) {
        if (signal?.aborted) return;
        const name = PathUtils.filename(path);
        const match = /^(scholar-[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12})\.indexed\.json$/.exec(name);
        if (!match || path !== PathUtils.join(folder, name)) continue;
        try {
            await tagPDFJob(PathUtils.join(folder, match[1]), path, signal);
        }
        catch {
            // A locked file or failed save must not block other jobs. Retry on the next pass.
        }
    }
}

function itemPayload(item, personal = false) {
    if (!isPaper(item)) throw new Error("Select regular, non-trashed Zotero items.");
    const title = item.getField("title", false, true).trim();
    if (!title) throw new Error("Add a title to Zotero item " + item.key + " before syncing.");
    const year = Number(item.getField("year"));
    const extra = item.getField("extra");
    // Never upload Extra itself. Only extract explicitly labelled identifiers.
    const rawDOI = item.getField("DOI");
    const identifier = parseDOI(rawDOI);
    let arxiv = extraArxiv(item);
    const archive = /^arxiv$/i.test(item.getField("repository")) && item.getField("archiveID");
    if (archive) {
        const id = pdfArxiv(archive);
        if (!id || (arxiv && pdfArxiv(arxiv) !== id)) {
            throw new Error("Review the arXiv identifiers on this Zotero item.");
        }
        const revision = /v\d+$/i.exec(archive.trim())?.[0].toLowerCase();
        if (revision || !arxiv) arxiv = id + (revision || "");
    }
    if (identifier?.arxiv) {
        if (arxiv && pdfArxiv(arxiv) !== pdfArxiv(identifier.arxiv)) {
            throw new Error("The arXiv DOI and identifier disagree. Review the Zotero item.");
        }
        if (!arxiv || !/v\d+$/i.test(arxiv)) arxiv = identifier.arxiv;
    }
    const bibcode = /^(?:ads )?bibcode:[ \t]*(\S+)/im.exec(extra)?.[1];
    // These are source claims only. Catalogue verification is separate.
    const issns = personal ? [...new Set(Array.from(
        (item.getField("ISSN") || "").matchAll(/\b(\d{4})-?(\d{3}[\dxX])\b/g),
        match => match[1] + "-" + match[2].toUpperCase()
    ))] : undefined;
    return {
        title,
        year: Number.isInteger(year) && year > 0 && year <= 9999 ? year : undefined,
        doi: identifier?.arxiv ? identifier.doi : rawDOI || undefined,
        journal: item.getField("publicationTitle") || undefined,
        ...(personal && { issns }),
        bibcode,
        arxiv_id: arxiv,
        contributors: (item.getCreatorsJSON?.() ?? [])
            .filter(creator => creator.creatorType === "author")
            .map(creator => ({
                name: (creator.name || [creator.firstName, creator.lastName].filter(Boolean).join(" ")).trim(),
            }))
            .filter(creator => creator.name),
        external: {
            manager: "zotero",
            library: libraryName(item.libraryID),
            key: item.key,
            version: item.version || 0,
            // Zotero's native dateModified is UTC SQL datetime. toJSON() would convert it to ISO.
            modified_at: item.dateModified || null,
            collections: item.getCollections().map(id => Zotero.Collections.get(id).key),
            tags: item.getTags().map(({ tag }) => tag),
        },
    };
}

async function syncSelection(request, items, confirmMembership, onSynced, choices, personal = false) {
    // Validate the entire selection before the first network write.
    const payloads = items.map(item => itemPayload(item, personal));
    for (const [index, pdf] of (choices ?? []).entries()) {
        if (pdf.suggestion) payloads[index].doi = pdf.doi;
    }
    const papers = new Map();
    for (const [index, payload] of payloads.entries()) {
        let paper;
        try {
            paper = await request("POST", "papers", payload);
        }
        catch (error) {
            // Collection moves can leave both dateModified and version unchanged.
            if (!error.membershipRevision || !confirmMembership?.(payload)) throw error;
            paper = await request("POST", "papers", {
                ...payload, external: { ...payload.external, expected_revision: error.membershipRevision },
            });
        }
        if (!paper?.id) throw new Error("Scholar did not return a paper ID for " + payload.external.key + ".");
        onSynced?.(index + 1, paper); // report each Zotero copy before deduplicating
        papers.set(paper.id, paper);
    }
    return Array.from(papers.values());
}

function decideLink(request, paperID, authorID, status, revision) {
    return request("PUT", "papers/" + encodeURIComponent(paperID)
        + "/authors/" + encodeURIComponent(authorID), { status, expected_revision: revision });
}

function updateLink(paper, link) {
    const index = paper.authors.findIndex(author => author.id === link.id);
    if (index === -1) paper.authors.push(link);
    else paper.authors[index] = link; // keep unlinked revisions for the next edit
}

async function changeLinks(request, papers, authorIDs, status) {
    for (const paper of papers) {
        // A new profile or an earlier confirmation in this batch may have
        // rescored another paper. Refresh only pending machine decisions for
        // a manual link. The review buttons keep the exact revision shown.
        if (status === "confirmed") {
            const refreshable = link => !link || ["suggested", "withdrawn"].includes(link.status);
            const pending = [...authorIDs].filter(id =>
                refreshable(paper.authors.find(author => author.id === id)));
            if (pending.length) {
                const latest = await request("GET", "papers/" + encodeURIComponent(paper.id));
                for (const id of pending) {
                    const link = latest.authors.find(author => author.id === id);
                    if (!refreshable(link)) throw new Error("Authorship changed. Sync before linking again.");
                    if (link) updateLink(paper, link);
                }
            }
        }
        for (const id of authorIDs) {
            const previous = paper.authors.find(author => author.id === id);
            if (previous?.status === status) continue;
            if (status === "unlinked" && (!previous || ["withdrawn", "rejected"].includes(previous.status))) continue;
            updateLink(paper, await decideLink(request, paper.id, id, status, previous?.revision ?? 0));
        }
    }
}

async function discoverPapers(request, author, provider, confirm) {
    if (provider !== "local" && provider !== "openalex") throw new Error("Unknown provider.");
    if (provider === "openalex" && !confirm(
        "Search OpenAlex for " + authorIdentity(author) + "?\n\n"
        + "Scholar may send an OpenAlex ID, ORCID or DOIs of confirmed papers to OpenAlex. "
        + "This uses the server's API quota and saves results in Scholar. Zotero stays unchanged."
    )) return null;
    return request("POST", "authors/" + encodeURIComponent(author.id) + "/discover",
        { provider, limit: 50 });
}

async function reviewSuggestion(request, author, suggestion, status, confirm) {
    const { paper, revision } = suggestion;
    if (!["confirmed", "rejected"].includes(status) || !Number.isSafeInteger(revision) || revision < 1) {
        throw new Error("Refresh suggestions before reviewing.");
    }
    const verb = status === "confirmed" ? "Confirm" : "Reject";
    if (!confirm(verb + " " + authorIdentity(author) + " as an author of “" + paper.title + "”?")) return null;
    try {
        return await decideLink(request, paper.id, author.id, status, revision);
    }
    catch (error) {
        if (error.status === 409) throw new Error("This suggestion changed. Reopen Review suggestions.");
        throw error;
    }
}

function sourceLabel(source) {
    if (source.startsWith("[")) {
        try {
            const parts = JSON.parse(source);
            if (Array.isArray(parts) && parts.every(value => typeof value === "string")) {
                return parts.join(" · ");
            }
        }
        catch { /* Other sources are plain text. */ }
    }
    return source;
}

function paperFilter(libraryID, authorIDs, { match, collection, tag, from, to, includeOther }) {
    const query = { author_ids: authorIDs, match };
    for (const year of [from, to]) {
        if (year && (!/^\d{1,4}$/.test(year) || Number(year) === 0)) {
            throw new Error("Use a year between 1 and 9999.");
        }
    }
    if (from) query.year_from = Number(from);
    if (to) query.year_to = Number(to);
    if (query.year_from > query.year_to) throw new Error("Check the year range.");
    if (collection) query.collection = collection;
    if (tag) query.tag = tag;
    if (!includeOther || collection || tag) {
        query.manager = "zotero";
        query.library = libraryName(libraryID);
    }
    return query;
}

async function localItemIDs(libraryID, paper, filter = {}) {
    const library = libraryName(libraryID);
    const ids = [];
    for (const copy of paper.external_items) {
        if (copy.manager !== "zotero" || copy.library !== library) continue;
        if (filter.collection && !copy.collections.includes(filter.collection)) continue;
        if (filter.tag && !copy.tags.includes(filter.tag)) continue;
        const item = await Zotero.Items.getByLibraryAndKeyAsync(libraryID, copy.key);
        if (isPaper(item)) ids.push(item.id);
    }
    return ids;
}
