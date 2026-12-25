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
    return {
        parent, attachmentID, source, path,
        label: [parent.getField("title"), attachment.getField("title"), attachment.attachmentFilename,
            "application/pdf", attachment.key].filter(Boolean).join(" · "),
        revision: JSON.stringify([source, parent.version, parent.clientVersion,
            parent.dateModified, attachment.dateModified,
            path, stat.size, stat.lastModified]),
    };
}

async function pdfChoices(items, library) {
    const choices = [];
    for (const item of items.filter(isPaper)) {
        for (const id of item.getAttachments()) {
            const pdf = await localPDF(item.id, id, library).catch(() => null);
            if (pdf) choices.push(pdf);
        }
    }
    return choices;
}

function pdfJobsFolder() {
    return PathUtils.join(Zotero.Profile.dir, "fridica-scholar-jobs");
}

async function checkedPDFParent(pdf, signal) {
    const current = await localPDF(pdf.parent.id, pdf.attachmentID, pdf.source.library).catch(() => null);
    if (signal.aborted || current?.revision !== pdf.revision) {
        throw new Error("PDF export stopped. Review the latest Zotero items again.");
    }
    return current.parent;
}

async function exportPDFs(choices, folder, signal) {
    const created = [];
    try {
        for (const pdf of choices) {
            await checkedPDFParent(pdf, signal);
            const job = PathUtils.join(folder, "scholar-" + crypto.randomUUID());
            await IOUtils.makeDirectory(job, { createAncestors: false, ignoreExisting: false, permissions: 0o700 });
            created.push(job);
            const input = PathUtils.join(job, "input.pdf");
            await IOUtils.copy(pdf.path, input, { noOverwrite: true });
            await IOUtils.setPermissions(input, 0o600);
            await checkedPDFParent(pdf, signal);
            const binding = PathUtils.join(job, "source.json");
            await IOUtils.writeUTF8(binding, JSON.stringify(pdf.source), { mode: "create" });
            await IOUtils.setPermissions(binding, 0o600);
            await checkedPDFParent(pdf, signal);
        }
        return created;
    }
    catch {
        const cleanup = await Promise.allSettled(created.map(job => IOUtils.remove(job, { recursive: true })));
        if (cleanup.some(result => result.status === "rejected")) {
            throw new Error("PDF export failed. Check the destination for incomplete job folders.");
        }
        throw new Error("PDF export stopped. Check the destination and review the latest Zotero items again.");
    }
}

// The companion writes an atomic notice after indexing. Only the plugin
// resolves the current Zotero item, checks the local bytes and saves tags.
async function readJobJSON(path) {
    if (Zotero.File.pathToFile(path).isSymlink()) return null;
    const stat = await IOUtils.stat(path);
    if (stat.type !== "regular" || !stat.size || stat.size > 16384) return null;
    return IOUtils.readJSON(path);
}

function samePDFSource(a, b) {
    return a && b && Object.keys(a).length === Object.keys(b).length
        && Object.keys(a).every(key => a[key] === b[key]);
}

function matchesLivePDF(source, current) {
    if (!current || !Number.isSafeInteger(source.version) || source.version < 0) return false;
    // Zotero Sync can advance the server version during parsing without a local edit.
    if (source.client_version != null && current.version > source.version) {
        return samePDFSource({ ...source, version: current.version }, current);
    }
    return samePDFSource(source, current);
}

async function tagPDFJob(job, path, signal) {
    if (Zotero.File.pathToFile(job).isSymlink()) return;
    const notice = await readJobJSON(path);
    if (!notice || Object.keys(notice).length !== 2 || !/^[a-f0-9]{64}$/.test(notice.source_sha256)) return;
    const source = await readJobJSON(PathUtils.join(job, "source.json"));
    if (source?.manager !== "zotero" || !samePDFSource(source, notice.source)) return;
    const group = /^groups\/([1-9][0-9]*)$/.exec(source.library);
    const libraryID = group ? Zotero.Groups.getLibraryIDFromGroupID(Number(group[1]))
        : Zotero.Libraries.userLibraryID;
    if (!libraryID || libraryName(libraryID) !== source.library) return;
    const paper = await Zotero.Items.getByLibraryAndKeyAsync(libraryID, source.key);
    const attachment = await Zotero.Items.getByLibraryAndKeyAsync(libraryID, source.attachment_key);
    if (!isPaper(paper) || !attachment || !paper.isEditable() || paper.hasChanged()) return;
    const pdf = await localPDF(paper.id, attachment.id, source.library);
    if (!matchesLivePDF(source, pdf?.source)) return;
    if (await IOUtils.computeHexDigest(pdf.path, "sha256") !== notice.source_sha256) return;
    const current = await localPDF(paper.id, attachment.id, source.library);
    if (signal?.aborted || current?.revision !== pdf.revision
        || !isPaper(paper) || !paper.isEditable() || paper.hasChanged()) return;

    // addTag also changes the type of existing tags. Leave those untouched.
    if (!paper.getTags().some(t => t.tag === "Indexed")) {
        paper.addTag("Indexed");
        if (await paper.saveTx() === false) return;
    }
    await IOUtils.remove(path);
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

function itemPayload(item) {
    if (!isPaper(item)) throw new Error("Select regular, non-trashed Zotero items.");
    const title = item.getField("title", false, true).trim();
    if (!title) throw new Error("Add a title to Zotero item " + item.key + " before syncing.");
    const year = Number(item.getField("year"));
    const extra = item.getField("extra");
    // Never upload Extra itself. Only extract explicitly labelled identifiers.
    const arxiv = /^arxiv:[ \t]*(\S+)/im.exec(extra)?.[1];
    const bibcode = /^(?:ads )?bibcode:[ \t]*(\S+)/im.exec(extra)?.[1];
    return {
        title,
        year: Number.isInteger(year) && year > 0 && year <= 9999 ? year : undefined,
        doi: item.getField("DOI") || undefined,
        journal: item.getField("publicationTitle") || undefined,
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

async function syncSelection(request, items, confirmMembership) {
    // Validate the entire selection before the first network write.
    const payloads = items.map(itemPayload);
    const papers = new Map();
    for (const payload of payloads) {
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
        papers.set(paper.id, paper); // multiple Zotero copies may resolve to one paper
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
        "Search OpenAlex for " + author.name + "?\n\n"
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
    if (!confirm(verb + " " + author.name + " as an author of “" + paper.title + "”?")) return null;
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
