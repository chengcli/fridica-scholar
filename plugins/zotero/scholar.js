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
            const conflict = new Error(path.startsWith("authors")
                ? "Conflict. Refresh authors and check existing profiles before editing."
                : "Conflict. Check your Zotero copy and sync the selection again before editing.");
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
        if (!response.ok) throw new Error("Scholar request failed (HTTP " + response.status + ").");
        return response.json();
    }
    return { server, request };
}

function saveAuthor(request, draft, name, orcid, aliases) {
    const body = {
        name: name.trim(),
        orcid: orcid.trim() || null,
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
        papers.set(paper.id, paper); // multiple Zotero copies may resolve to one paper
    }
    return Array.from(papers.values());
}

async function changeLinks(request, papers, authorIDs, status) {
    for (const paper of papers) {
        for (const id of authorIDs) {
            const index = paper.authors.findIndex(author => author.id === id);
            const previous = paper.authors[index];
            if ((previous?.status ?? "unlinked") === status) continue;
            const link = await request("PUT", "papers/" + encodeURIComponent(paper.id)
                + "/authors/" + encodeURIComponent(id), {
                status, expected_revision: previous?.revision ?? 0,
            });
            if (index === -1) paper.authors.push(link);
            else paper.authors[index] = link; // keep unlinked revisions for the next edit
        }
    }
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

async function localItemIDs(libraryID, paper, filter) {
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
