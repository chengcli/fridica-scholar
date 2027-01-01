"use strict";
// Plain pages for a reader: search, works, authors, journals, catalogue and processing.
// Curator and manager pages are in curate.js and register themselves in `views`.
const main = document.getElementById("main");
function h(tag, props, ...kids) {
    const n = document.createElement(tag);
    for (const [k, v] of Object.entries(props || {})) {
        if (v == null || v === false) continue;
        if (k === "class") n.className = v;
        else if (k.startsWith("on") || (k in n && k !== "list")) n[k] = v;
        else n.setAttribute(k, v);
    }
    n.append(...kids.flat(Infinity).filter(k => k != null && k !== false));
    return n;
}
const PHRASES = new Set(["Bad Request", "Forbidden", "Not Found", "Conflict", "Too Many Requests", "Service Unavailable",
    "Request Entity Too Large", "Unsupported Media Type", "Method Not Allowed"]);
const FIXED = {400: "Scholar did not accept that request.", 403: "Access is unavailable here.", 404: "Not found.",
    409: "This record changed. Reload to see the new revision.", 429: "Scholar is busy. Try again shortly."};
async function api(path, data, signal) {
    const response = await fetch("./" + path, data ? {
        signal, method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify(data)
    } : {signal});
    if (!response.ok) {
        let reason;
        try { reason = (await response.json()).error; } catch { /* not JSON */ }
        const error = Error(reason && !PHRASES.has(reason) ? reason : FIXED[response.status] ||
            "Scholar could not complete that request. Check the connection and retry.");
        error.status = response.status;
        throw error;
    }
    return path === "figure" ? response.blob() : response.json();
}
function go(name, params) {
    const query = new URLSearchParams(Object.entries(params || {}).filter(([, v]) => v != null && v !== "")).toString();
    return "#/" + name + (query ? "?" + query : "");
}
function doiURL(doi) {
    return "https://doi.org/" + doi.split("/").map(encodeURIComponent).join("/");
}
function external(text, url) {
    return h("a", {href: url, target: "_blank", rel: "noopener noreferrer"}, text);
}
function doiLink(doi) {
    return doi ? external(doi, doiURL(doi)) : null;
}
function status(text) {
    return text ? h("span", {class: "status " + text}, String(text).replace(/_/g, " ")) : null;
}
function table(head, rows, cls) {
    return h("table", {class: cls || "wide"},
        h("thead", null, h("tr", null, head.map(c => h("th", null, c)))),
        h("tbody", null, rows.map(cells => h("tr", null, cells.map(c => h("td", null, c ?? "")))))
    );
}
function facts(pairs) {
    return h("table", {class: "facts"}, h("tbody", null, pairs.filter(([, v]) => v != null && v !== "" && !(Array.isArray(v) && !v.length))
        .map(([k, v]) => h("tr", null, h("th", {scope: "row"}, k), h("td", null, v)))));
}
function pager(offset, size, total, link, more) {
    if (!offset && (total != null ? total <= size : !more)) return null;
    const last = total != null ? Math.min(offset + size, total) : offset + size;
    return h("div", {class: "bar between"},
        offset ? h("a", {href: link(Math.max(0, offset - size))}, "← Previous") : h("span"),
        h("span", {class: "muted"}, (offset + 1) + "–" + last + (total != null ? " of " + total : "")),
        (total != null ? last < total : more) ? h("a", {href: link(offset + size)}, "Next →") : h("span"));
}
function field(label, control, wide) {
    return h("label", {class: wide ? "wide" : null}, label, control);
}
function years(p) {
    const end = p.end_year || (p.current_as_of ? "present" : "");
    return p.start_year ? p.start_year + (end && end !== p.start_year ? "–" + end : end ? "" : "–") : end ? "until " + end : "";
}
const KINDS = {undergraduate: "Undergraduate", masters: "Master's", doctoral: "PhD", postdoctoral: "Postdoc", faculty: "Faculty",
    research_staff: "Research staff", visiting: "Visiting", emeritus: "Emeritus", industry: "Industry", other: "Other"};
const MENTORING = {doctoral_advisor: "PhD advisor", doctoral_coadvisor: "PhD co-advisor", masters_advisor: "Master's advisor",
    undergraduate_advisor: "Undergraduate advisor", postdoctoral_mentor: "Postdoc mentor"};

let session, activity, timer, question = "";
const views = {};

// ---------------------------------------------------------------- evidence
function highlight(container, text) {
    const words = new Set(question.toLowerCase().match(/[\p{L}\d]{4,}/gu) || []);
    let cursor = 0;
    for (const m of text.matchAll(/[\p{L}\d]+/gu)) {
        if (!words.has(m[0].toLowerCase())) continue;
        container.append(text.slice(cursor, m.index), h("mark", null, m[0]));
        cursor = m.index + m[0].length;
    }
    container.append(text.slice(cursor));
}
function cells(data) {
    const grid = h("table");
    let row, last;
    for (const c of [...data.cells].sort((a, b) => a.row - b.row || a.column - b.column)) {
        if (c.row !== last) { row = h("tr"); grid.append(row); last = c.row; }
        // An unreadable cell stays distinct from a blank one.
        row.append(h(c.role === "header" ? "th" : "td", {class: c.text == null ? "unknown" : null,
            rowSpan: c.row_span || 1, colSpan: c.column_span || 1}, c.text ?? "Unreadable"));
    }
    return h("div", {class: "scroll", tabIndex: 0}, grid);
}
function shorten(slot, text, limit, cls) {
    const p = h("p", {class: cls});
    slot.append(p);
    if (text.length <= limit) return highlight(p, text);
    const words = question.toLowerCase().match(/[\p{L}\d]{4,}/gu) || [];
    const lower = text.toLowerCase();
    const start = words.map(w => lower.indexOf(w)).filter(i => i >= 0).sort((a, b) => a - b)[0] || 0;
    let from = Math.max(0, Math.min(start - 100, text.length - limit));
    let to = from + limit;
    if (from) from = 1 + text.lastIndexOf(" ", from) || from;
    if (to < text.length && text.lastIndexOf(" ", to) > from + limit / 2) to = text.lastIndexOf(" ", to);
    const excerpt = (from ? "…" : "") + text.slice(from, to).trim() + (to < text.length ? "…" : "");
    highlight(p, excerpt);
    const label = cls === "caption" ? "Show full caption" : "Show full text";
    const more = h("button", {class: "plain", "aria-expanded": "false"}, label);
    more.onclick = () => {
        const expand = more.getAttribute("aria-expanded") === "false";
        p.replaceChildren();
        highlight(p, expand ? text : excerpt);
        more.textContent = expand ? "Show less" : label;
        more.setAttribute("aria-expanded", String(expand));
    };
    slot.append(more);
}
function renderBlock(slot, block, key, signal) {
    const kind = block.kind;
    slot.replaceChildren(h("div", {class: "where"}, kind[0].toUpperCase() + kind.slice(1) + " · page " + block.page +
        (block.page_match ? " · example from the matched page" : "")));
    if (block.uncertainty?.length) slot.append(h("p", {class: "uncertain"}, block.uncertainty.join(" · ")));
    if (block.text) shorten(slot, block.text, 460, "transcript");
    if (kind === "figure") {
        const canvas = h("div", {class: "muted"}, "Loading figure…");
        slot.append(canvas);
        if (block.show_figure) {
            api("figure", key, signal).then(blob => {
                if (signal.aborted) return;
                const src = URL.createObjectURL(blob);
                const img = h("img", {alt: block.caption || "Figure on page " + block.page});
                img.onload = img.onerror = () => URL.revokeObjectURL(src);
                img.src = src;
                canvas.replaceChildren(img);
            }).catch(e => { if (!signal.aborted) canvas.textContent = e.message; });
        } else canvas.textContent = "Figure image unavailable.";
    }
    if (block.caption) shorten(slot, block.caption, 260, "caption");
    if (block.cells) slot.append(cells(block));
}
// A button that opens one stored block in place, and closes it again.
function evidenceButton(label, key, holder, signal, open) {
    const button = h("button", {"aria-pressed": "false"}, label);
    let slot;
    button.onclick = async () => {
        if (slot) { slot.remove(); slot = null; button.setAttribute("aria-pressed", "false"); return; }
        slot = h("section", {class: "excerpt"}, "Loading…");
        const mine = slot;
        holder.append(slot);
        button.setAttribute("aria-pressed", "true");
        try {
            const block = await api("evidence", key, signal);
            if (!signal.aborted && mine.isConnected) renderBlock(mine, block, key, signal);
        } catch (e) {
            if (!signal.aborted) mine.replaceChildren(h("p", {class: "muted"}, e.message));
        }
    };
    if (open) button.onclick();
    return button;
}

// ---------------------------------------------------------------- home
views[""] = async (view, arg, params, signal) => {
    document.title = "Scholar";
    view.className = "home";
    view.append(h("h1", null, "Scholar"),
        h("p", null, "Ask a question in the box above to rank papers by the text, figures and tables that answer it."));
    if (!session.private) return;
    const areas = h("dl");
    const add = (name, route, text) => areas.append(h("dt", null, h("a", {href: go(route)}, name)), h("dd", null, text));
    add("Works", "works", "Every paper saved in this library, with filters.");
    add("Authors", "authors", "People verified as authors of papers in this library.");
    add("Journals", "journals", "Journals of the saved papers.");
    add("Catalogue", "catalogue", "Verified article records shared by all libraries.");
    if (session.dashboard) add("Library", "library", "Parsing and indexing progress, and papers that need review.");
    if (session.curator) add("Curate", "curate", "Research profiles: sources, facts, works, lineage and identity.");
    add("Manage", "manage", "Service status, counts and what needs an operator.");
    view.append(areas);
    const o = await api("overview", null, signal);
    const c = o.counts;
    view.append(h("h2", null, "This library"), table(["Papers", "With DOI", "Indexed", "Authors", "Journals", "Citation links"],
        [[c.papers, c.with_doi, c.indexed, o.authors, o.journals, c.citation_edges]], "facts"));
};

// ---------------------------------------------------------------- search
let ranking;
views.search = async (view, arg, params, signal) => {
    const q = (params.get("q") || "").trim();
    document.title = q ? q + " · Scholar" : "Search · Scholar";
    document.getElementById("q").value = q;
    question = q;
    if (!q) return view.append(h("p", {class: "muted"}, "Enter a question, a title or a DOI."));
    if (!ranking || ranking.q !== q) {
        view.append(h("p", {class: "muted"}, "Searching…"));
        ranking = {q, ...(await api("search", {query: q}, signal))};
        view.replaceChildren();
    }
    const hits = ranking.hits.map((hit, i) => ({...hit, rank: i + 1}));
    const author = params.get("author"), name = params.get("name"), journal = params.get("journal");
    const page = Math.max(0, Number(params.get("p")) || 0);
    const link = extra => go("search", {q, author, name, journal, ...extra});
    const journalKey = hit => (hit.journal || "").toLowerCase();
    const shown = hits.filter(hit => (!author || hit.profiles.some(p => p.id === author)) &&
        (!name || hit.authors.includes(name)) && (!journal || journalKey(hit) === journal));

    const side = h("aside");
    const facet = (title, entries, param) => {
        if (!entries.length) return;
        const list = h("ul");
        entries.sort((a, b) => b.count - a.count || a.label.localeCompare(b.label));
        entries.forEach((e, i) => list.append(h("li", {hidden: i >= 8},
            h("a", {href: link({[param]: e.id, p: null})}, e.label), h("span", {class: "muted"}, e.count))));
        side.append(h("h3", null, title), list);
        if (entries.length > 8) {
            const more = h("button", {class: "plain"}, "Show " + (entries.length - 8) + " more");
            more.onclick = () => { for (const li of list.children) li.hidden = false; more.remove(); };
            side.append(more);
        }
    };
    const tally = (pick) => {
        const found = new Map();
        for (const hit of hits) for (const e of pick(hit)) {
            const entry = found.get(e.id) || {...e, count: 0};
            entry.count++;
            found.set(e.id, entry);
        }
        return [...found.values()];
    };
    const people = tally(hit => hit.profiles.map(p => ({id: p.id, label: p.name})));
    facet("Verified authors", people, "author");
    // Printed names may include namesakes. Offer them only when no author is verified.
    if (!people.length) facet("Printed names", tally(hit => hit.authors.map(a => ({id: a, label: a}))), "name");
    facet("Journals", tally(hit => hit.journal ? [{id: journalKey(hit), label: hit.journal}] : []), "journal");

    const body = h("div");
    body.append(h("p", {class: "muted"}, [
        "Top " + hits.length + " results", ranking.seconds + " s",
        ranking.fallback ? "Lexical fallback" : "Hybrid search"].join(" · ")));
    const chips = h("p");
    const chip = (label, param) => chips.append(h("span", {class: "chip"}, label + " ", h("a", {href: link({[param]: null, p: null}), "aria-label": "Remove filter"}, "×")));
    if (author) chip("Author: " + (people.find(p => p.id === author)?.label || author), "author");
    if (name) chip("Printed name: " + name + " (may include namesakes)", "name");
    if (journal) chip("Journal: " + (hits.find(hit => journalKey(hit) === journal)?.journal || journal), "journal");
    if (chips.children.length) body.append(chips);
    if (!shown.length) body.append(h("p", null, "No results."));
    const list = h("ol", {class: "hits"});
    shown.slice(page * 10, page * 10 + 10).forEach((hit, i) => {
        const holder = h("div");
        const by = hit.authors.slice(0, 3).map((a, n) => {
            const known = hit.profiles.find(p => p.name === a);
            return [n ? ", " : "", known && session.private ? h("a", {href: go("author/" + known.id)}, a) : a];
        });
        const regions = h("div", {class: "bar"});
        for (const region of hit.regions) {
            const key = region.ticket ? {ticket: region.ticket} : {item: hit.id, parse: region.parse, unit: region.unit, page: region.page};
            regions.append(evidenceButton(region.kind[0].toUpperCase() + region.kind.slice(1) + " · p. " + region.page, key, holder, signal, i === 0));
        }
        if (!hit.regions.length) regions.append(h("span", {class: "muted"}, hit.stale ? "A new parse is awaiting indexing." : "Matched on the record. No matching passage."));
        list.append(h("li", null, h("span", {class: "rank"}, hit.rank + "."), h("div", null,
            h("div", {class: "title"}, session.private && hit.id ? h("a", {href: go("work/" + hit.id)}, hit.title) : hit.title),
            h("div", null, by, hit.authors.length > 3 ? " and " + (hit.authors.length - 3) + " more" : "",
                hit.journal ? [" · ", hit.journal] : "", hit.year ? " · " + hit.year : ""),
            h("div", {class: "muted"}, doiLink(hit.doi), hit.doi ? " · " : "", hit.match_type + " match · score " + Number(hit.score).toFixed(4)),
            regions, holder)));
    });
    body.append(list, pager(page * 10, 10, shown.length, o => link({p: o / 10 || null})));
    view.append(h("div", {class: "split"}, side, body));
};

// ---------------------------------------------------------------- works
const INDEX = {indexed: "indexed", indexing: "indexing"};
views.works = async (view, arg, params, signal) => {
    document.title = "Works · Scholar";
    const filter = Object.fromEntries(["text", "author", "journal", "collection", "tag", "state"].map(k => [k, params.get(k)]));
    const number = k => params.get(k) ? Number(params.get(k)) : null;
    const query = {...filter, year_from: number("year_from"), year_to: number("year_to"), offset: number("offset") || 0};
    const [data, overview] = await Promise.all([api("works", query, signal), api("overview", null, signal)]);
    const link = extra => go("works", {...filter, year_from: query.year_from, year_to: query.year_to, ...extra});
    const text = h("input", {type: "search", value: filter.text || "", placeholder: "Title, author, journal or DOI"});
    const from = h("input", {type: "number", value: query.year_from ?? "", min: 1500, max: 2200, style: "width:6rem"});
    const to = h("input", {type: "number", value: query.year_to ?? "", min: 1500, max: 2200, style: "width:6rem"});
    const collection = h("select", null, h("option", {value: ""}, "All collections"),
        data.collections.map(c => h("option", {value: c, selected: c === filter.collection}, c)));
    const state = h("select", null, [["", "Any index state"], ["indexed", "Indexed"], ["indexing", "Indexing"], ["none", "Not indexed"]]
        .map(([v, l]) => h("option", {value: v, selected: v === (filter.state || "")}, l)));
    const form = h("form", {class: "bar"}, field("Filter", text), field("From year", from), field("To year", to),
        field("Collection", collection), field("Index", state), h("button", {class: "primary"}, "Apply"));
    form.onsubmit = e => {
        e.preventDefault();
        location.hash = link({text: text.value.trim(), year_from: from.value, year_to: to.value,
            collection: collection.value, state: state.value, offset: null});
    };
    view.append(h("h1", null, "Works"), form);
    const chips = h("p");
    for (const key of ["author", "journal", "tag"]) {
        if (filter[key]) chips.append(h("span", {class: "chip"}, key + ": " + filter[key] + " ", h("a", {href: link({[key]: null, offset: null})}, "×")));
    }
    if (chips.children.length) view.append(chips);
    view.append(h("p", {class: "muted"}, data.total + " of " + data.library + " works"));
    view.append(table(["Title", "Authors", "Year", "Journal", "Index"], data.rows.map(r => [
        h("a", {href: go("work/" + r.id)}, r.title),
        [r.names.join(", "), r.more ? " +" + r.more : ""],
        r.year,
        r.journal && h("a", {href: go("works", {journal: r.journal})}, r.journal),
        status(INDEX[r.state]) || h("span", {class: "muted"}, "—")
    ])), pager(data.offset, data.size, data.total, o => link({offset: o || null})));
    if (overview.write) {
        const doi = h("input", {placeholder: "10.1234/example", required: true});
        const note = h("span", {class: "muted"});
        const save = h("form", {class: "bar"}, field("Save a paper by DOI", doi), h("button", null, "Save"), note);
        save.onsubmit = async e => {
            e.preventDefault();
            try { location.hash = go("work/" + (await api("save", {doi: doi.value.trim()})).id); }
            catch (err) { note.textContent = err.message; }
        };
        view.append(h("h2", null, "Add"), save);
    }
};

views.work = async (view, id, params, signal) => {
    const w = await api("work", {id}, signal);
    document.title = w.title + " · Scholar";
    const message = h("div");
    const act = async (path, data, after) => {
        try { await api(path, data); after ? after() : render(); }
        catch (e) { message.replaceChildren(h("p", {class: "error"}, e.message)); }
    };
    view.append(h("h1", null, w.title), message, facts([
        ["Authors", w.contributors.map((c, i) => [i ? ", " : "", c.name])],
        ["Verified authors", w.authors.map((a, i) => [i ? ", " : "", h("a", {href: go("author/" + a.id)}, a.name)])],
        ["Year", w.year],
        ["Journal", w.journal && h("a", {href: go("works", {journal: w.journal})}, w.journal)],
        ["DOI", doiLink(w.doi)],
        ["arXiv", w.arxiv_id && external(w.arxiv_id, "https://arxiv.org/abs/" + w.arxiv_id)],
        ["Bibcode", w.bibcode], ["OpenAlex", w.openalex_id], ["ISSN", (w.issns || []).join(", ")],
        ["Topics", (w.topics || []).join(", ")],
        ["Index", w.state ? status(w.state) : w.parse ? "Parsed" : "No parsed copy"],
        ["Collections", (w.collections || []).map(c => h("a", {class: "chip", href: go("works", {collection: c})}, c))],
        ["Tags", (w.tags || []).map(t => h("a", {class: "chip", href: go("works", {tag: t})}, t))],
    ]));

    if (w.parse) {
        const holder = h("div"), list = h("div", {class: "bar"});
        const load = h("button", null, "List figures and tables");
        load.onclick = async () => {
            load.disabled = true;
            try {
                const c = await api("work/contents", {id}, signal);
                list.replaceChildren(h("span", {class: "muted"}, c.pages + " pages · " + c.visuals.length + " figures and tables"));
                for (const v of c.visuals) {
                    list.append(evidenceButton((v.kind === "figure" ? "Figure" : "Table") + " · p. " + v.page,
                        {item: id, parse: c.parse, unit: v.unit, page: v.page}, holder, signal));
                }
            } catch (e) { list.replaceChildren(h("span", {class: "muted"}, e.message)); }
        };
        view.append(h("h2", null, "Figures and tables"), load, list, holder);
    }

    view.append(h("h2", null, "Tags and notes"));
    if (w.write) {
        const tags = h("input", {value: (w.tags || []).join(", "), style: "width:100%"});
        const notes = h("textarea", {value: w.notes || ""});
        const form = h("form", null, field("Tags, separated by commas", tags, true), h("p"), field("Private notes", notes, true),
            h("div", {class: "bar"}, h("button", {class: "primary"}, "Save")));
        form.onsubmit = e => {
            e.preventDefault();
            act("work/edit", {id, revision: w.revision, notes: notes.value,
                tags: tags.value.split(",").map(t => t.trim()).filter(Boolean)});
        };
        view.append(form);
    } else view.append(h("p", null, w.notes || h("span", {class: "muted"}, "No notes.")));

    view.append(h("h2", null, "Sources"), w.sources.length ? table(["Manager", "Library", "Key", "Collections", ""], w.sources.map(s => [
        s.manager, s.library, s.key, (s.collections || []).join(", "),
        w.write && s.source_id && h("button", {onclick: () => confirm("Detach this source from the entry?") && act("work/detach", {source: s.source_id})}, "Detach")
    ])) : h("p", {class: "muted"}, "Saved by DOI. No reference manager source."));

    if (w.bylines.length) {
        const groups = new Map();
        for (const b of w.bylines) groups.set(b.source, [...(groups.get(b.source) || []), b]);
        view.append(h("h2", null, "Printed bylines"), table(["Source", "Names in order"], [...groups].map(([source, list]) =>
            [w.sources.find(x => x.source_id === source)?.manager || source, list.sort((a, b) => a.position - b.position).map(b => b.name).join(", ")])));
    }
    const cited = (title, list) => list.length && view.append(h("h3", null, title + " (" + list.length + ")"),
        h("ul", null, list.map(c => h("li", null, h("a", {href: go("work/" + c.id)}, c.title || c.id), c.year ? " · " + c.year : ""))));
    if (w.cites.length || w.cited_by.length) view.append(h("h2", null, "Citations inside this library"));
    cited("Cites", w.cites);
    cited("Cited by", w.cited_by);
    if (w.events.length) {
        view.append(h("h2", null, "History"), table(["When", "Action"], w.events.map(e => [new Date(e.at).toLocaleString(), e.action])));
    }
    if (w.write) {
        view.append(h("h2", null, "Remove"), h("p", null, "Removing takes the entry out of this library. Saving the DOI again restores it."),
            h("button", {class: "danger", onclick: () => confirm("Remove this entry from the library?") &&
                act("work/remove", {id}, () => { location.hash = go("works"); })}, "Remove from library"));
    }
};

// ---------------------------------------------------------------- authors and journals
function filtered(view, title, hint, head, rows, text) {
    const input = h("input", {type: "search", placeholder: hint});
    const slot = h("div");
    const draw = () => {
        const words = input.value.toLowerCase().split(/\s+/).filter(Boolean);
        const kept = rows.filter(r => words.every(w => text(r).toLowerCase().includes(w)));
        slot.replaceChildren(h("p", {class: "muted"}, kept.length + " of " + rows.length), table(head, kept.slice(0, 500).map(r => r.cells)));
    };
    input.oninput = draw;
    view.append(h("h1", null, title), h("div", {class: "bar"}, field("Filter", input)), slot);
    draw();
}
views.authors = async (view, arg, params, signal) => {
    document.title = "Authors · Scholar";
    const people = await api("authors", null, signal);
    filtered(view, "Authors", "Name or ORCID", ["Name", "ORCID", "Papers", "Years"], people.map(p => ({
        name: p.name + " " + (p.orcid || ""),
        cells: [h("a", {href: go("author/" + p.id)}, p.name), p.orcid && external(p.orcid, "https://orcid.org/" + p.orcid),
            p.papers, p.first ? p.first + (p.last !== p.first ? "–" + p.last : "") : ""]
    })), r => r.name);
    view.append(h("p", {class: "muted"}, "Only people verified as authors of a paper in this library are listed."));
};
views.journals = async (view, arg, params, signal) => {
    document.title = "Journals · Scholar";
    const journals = await api("journals", null, signal);
    filtered(view, "Journals", "Journal title", ["Journal", "Papers"], journals.map(j => ({
        name: j.name, cells: [h("a", {href: go("works", {journal: j.id})}, j.name), j.papers]
    })), r => r.name);
};
function positionRows(positions) {
    return positions.map(p => [KINDS[p.kind] || p.kind, p.title, [p.institution, p.department ? " · " + p.department : "",
        p.research_group ? " · " + p.research_group : ""], years(p), status(p.status)]);
}
views.author = async (view, id, params, signal) => {
    const [people, card, first] = await Promise.all([api("authors", null, signal), api("profile", {author: id}, signal),
        api("study", {author: id, offset: 0}, signal)]);
    const person = people.find(p => p.id === id);
    const name = person?.name || "Author";
    document.title = name + " · Scholar";
    view.append(h("h1", null, name));
    if (session.curator) view.append(h("p", null, h("a", {href: go("curate/" + id)}, "Curate this profile")));
    if (card) {
        const ids = card.identifiers.map(i => [i.scheme, i.scheme === "orcid" ? external(i.value, "https://orcid.org/" + i.value) : i.value, status(i.status)]);
        const now = card.current;
        view.append(facts([
            ["Current position", now && [now.title || KINDS[now.kind] || now.kind, " · ", now.institution, " · ", years(now)]],
            ["Papers here", person && person.papers],
            ["Confirmed papers", card.publications.confirmed != null && card.publications.confirmed +
                (card.publications.first_year ? " · " + card.publications.first_year + "–" + card.publications.last_year : "")],
        ]));
        if (ids.length) view.append(h("h2", null, "Identifiers"), table(["Scheme", "Value", "Status"], ids, "facts"));
        if (card.positions.length) view.append(h("h2", null, "Career"), table(["Kind", "Title", "Institution", "Years", "Status"], positionRows(card.positions)));
        const lineage = (title, links) => links.length && view.append(h("h3", null, title), table(["Person", "Relation", "Institution", "Year", "Status"],
            links.map(l => [l.id && people.some(p => p.id === l.id) ? h("a", {href: go("author/" + l.id)}, l.name) : l.name,
                MENTORING[l.kind] || l.kind, l.institution, l.year, status(l.status)])));
        if (card.lineage.mentors.length || card.lineage.trainees.length) view.append(h("h2", null, "Lineage"));
        lineage("Mentors", card.lineage.mentors);
        lineage("Trainees", card.lineage.trainees);
        if (card.reported_institutions.length) {
            view.append(h("h2", null, "Printed on papers"), table(["Institution", "Years", "Papers"], card.reported_institutions.map(r =>
                [r.name, r.first_year + (r.last_year !== r.first_year ? "–" + r.last_year : ""), r.papers])));
        }
        view.append(h("h2", null, "Profile progress"), table(["Part", "State", "Checked"], card.sections.map(s =>
            [s.section, status(s.state), s.checked_at ? new Date(s.checked_at).toLocaleDateString() : ""]), "facts"));
    } else view.append(h("p", {class: "muted"}, "No research profile has been collected for this person."));

    const rows = h("tbody"), more = h("button", null, "More papers");
    const add = page => {
        for (const p of page.papers) rows.append(h("tr", null, h("td", null, p.year), h("td", null, h("a", {href: go("work/" + p.id)}, p.title)),
            h("td", null, p.journal), h("td", null, doiLink(p.doi))));
        more.hidden = page.next == null;
        more.onclick = async () => { more.disabled = true; try { add(await api("study", {author: id, offset: page.next}, signal)); } finally { more.disabled = false; } };
    };
    add(first);
    view.append(h("h2", null, "Confirmed papers in this library"), h("table", {class: "wide"},
        h("thead", null, h("tr", null, ["Year", "Title", "Journal", "DOI"].map(c => h("th", null, c)))), rows), more);
};

// ---------------------------------------------------------------- catalogue
views.catalogue = async (view, arg, params, signal) => {
    document.title = "Catalogue · Scholar";
    const by = params.get("by") || "text", value = params.get("value") || "", offset = Number(params.get("offset")) || 0;
    const kind = h("select", null, [["text", "Title words"], ["doi", "DOI"], ["issn", "ISSN"], ["orcid", "ORCID"]]
        .map(([v, l]) => h("option", {value: v, selected: v === by}, l)));
    const input = h("input", {type: "search", value, style: "min-width:22rem"});
    const form = h("form", {class: "bar"}, field("Look up by", kind), field("Value", input), h("button", {class: "primary"}, "Look up"));
    form.onsubmit = e => { e.preventDefault(); location.hash = go("catalogue", {by: kind.value, value: input.value.trim()}); };
    view.append(h("h1", null, "Catalogue"), h("p", {class: "muted"}, "Article records that a curator verified. They are shared by every library on this service."), form);
    const data = await api("catalogue", {[by]: value || null, offset}, signal);
    const overview = await api("overview", null, signal);
    const note = h("div");
    if (!data.rows.length) view.append(h("p", null, value ? "No verified record matches." : "No verified records yet."));
    else view.append(note, table(["Title", "Year", "Journal", "Authors", "DOI", ""], data.rows.map(r => {
        const save = h("button", null, "Save to library");
        save.onclick = async () => {
            try { location.hash = go("work/" + (await api("save", {doi: r.doi})).id); }
            catch (e) { note.replaceChildren(h("p", {class: "error"}, e.message)); }
        };
        return [r.title, r.year, r.journal?.title, (r.authors || []).map(a => a.name).join(", "), doiLink(r.doi), [
            r.saved ? h("a", {href: go("work/" + r.saved)}, "In library") : overview.write ? save : null,
            session.curator ? [" ", h("a", {href: go("edition", {doi: r.doi})}, "Edit record")] : null]];
    })), pager(offset, data.size, null, o => go("catalogue", {by, value, offset: o || null}), data.more));
    if (session.curator) view.append(h("p", null, h("a", {href: go("edition")}, "Publish a verified record")));
};

// ---------------------------------------------------------------- library (processing)
const stages = {queued: "Queued", parsing: "Parsing", audit: "Audit and repair", uploading: "Uploading", indexing: "Indexing",
    human: "Needs review", failed: "Held or failed", indexed: "Indexed"};
function batchStage(item) {
    return ({parsed: "uploading", pending: "indexing", review: "audit", skipped: "failed", interrupted: "failed"})[item.status] || item.status;
}
function reviewStage(item) {
    if (item.status) return batchStage(item);
    if (item.group === "human") return "human";
    if (item.indexing === "held") return "failed";
    if (item.indexing || item.group === "accepted" || item.reason.includes("Awaiting indexing")) return "indexing";
    if (item.waiting || item.decision === "replace") return "queued";
    return "audit";
}
views.library = async (view, arg, params, signal) => {
    document.title = "Library · Scholar";
    if (!session.dashboard) return view.append(h("p", null, "Processing status is unavailable."));
    let dash, stage = "", start = 0, updating = false;
    const health = h("span", {class: "muted"}), totals = h("div", {class: "bar"}), coverage = h("p"), bar = h("progress");
    const batch = h("select", {"aria-label": "View or batch"}), collection = h("select", {"aria-label": "Collection"});
    const filter = h("input", {type: "search", placeholder: "Title, DOI or reason"});
    const reviewAll = h("button", null, "Review papers"), notice = h("div"), tasks = h("div"), extra = h("div");
    const frame = h("iframe", {title: "Inspect and correct flagged papers"});
    const panel = h("section", {hidden: true}, h("div", {class: "bar between"}, h("h2", null, "Human review"),
        h("button", {onclick: () => { panel.hidden = true; tasks.hidden = false; draw(); }}, "Back to the work list")), frame);
    view.append(h("div", {class: "bar between"}, h("h1", null, "Library processing"), health), coverage, bar, totals,
        h("div", {class: "bar"}, field("View", batch), field("Collection", collection), field("Filter", filter), reviewAll),
        notice, tasks, panel, extra);
    const options = (select, pairs) => {
        const previous = select.value, key = JSON.stringify(pairs);
        if (key === select.dataset.key) return;
        select.dataset.key = key;
        select.replaceChildren(...pairs.map(([id, label]) => new Option(label, id)));
        if (pairs.some(([id]) => id === previous)) select.value = previous;
    };
    function openReview(id) {
        panel.hidden = false;
        tasks.hidden = true;
        const child = frame.contentWindow;
        if (id && child?.select) {
            if (child.location.hash !== "#" + id && child.leave()) {
                child.document.getElementById("search").value = "";
                child.select(id);
            }
        } else if (!frame.hasAttribute("src") || id) frame.src = "./review/" + (id ? "#" + id : "");
        panel.scrollIntoView();
    }
    function draw() {
        const chosen = dash.batches.find(b => b.id === batch.value);
        const rows = chosen ? chosen.items.map(i => ({...i, stage: batchStage(i), title: i.title || i.doi || "Paper " + i.position,
            reason: [i.status, i.pages && i.pages + " pages", i.flagged && i.flagged + " flagged"].filter(Boolean).join(" · ")})) :
            dash.items.map(i => ({...i, stage: reviewStage(i)}));
        options(collection, [["", "All collections"], ...[...new Set(rows.flatMap(r => r.collections || []))].sort().map(c => [c, c])]);
        const subset = rows.filter(r => !collection.value || r.collections?.includes(collection.value));
        const counts = Object.fromEntries(Object.keys(stages).map(k => [k, subset.filter(r => r.stage === k).length]));
        totals.replaceChildren(...Object.entries(stages).map(([k, label]) => h("button", {"aria-pressed": String(stage === k),
            onclick: () => { stage = stage === k ? "" : k; start = 0; draw(); }}, label + " " + counts[k])));
        const lib = dash.library;
        // Indexed articles over eligible articles are reported apart from processed jobs.
        coverage.textContent = chosen ? counts.indexed + " of " + subset.length + " jobs indexed · " + chosen.state :
            [lib.papers != null && lib.papers + " papers", lib.with_doi != null && lib.with_doi + " with DOI",
                lib.indexed != null ? lib.indexed + " indexed in the database" : counts.indexed + " local indexing receipts in view",
                subset.filter(i => i.group).length + " review and recovery tasks in view"].filter(Boolean).join(" · ");
        const active = dash.batches.filter(b => b.state === "running").flatMap(b => b.items);
        const processed = active.filter(i => ["indexed", "skipped", "review", "failed", "pending"].includes(i.status)).length;
        if (!chosen && active.length) coverage.textContent += " · " + processed + " of " + active.length + " active batch jobs processed";
        bar.hidden = !chosen && lib.indexed == null && !active.length;
        bar.max = (chosen ? subset.length : lib.with_doi) || 1;
        bar.value = chosen ? counts.indexed : lib.indexed || 0;
        if (!chosen && lib.indexed == null && active.length) { bar.max = active.length; bar.value = processed; }
        bar.setAttribute("aria-label", !chosen && lib.indexed == null ? "Processed batch jobs" : "Indexed papers");
        const notes = [
            chosen && "Historical batch counts include the original jobs. Use current work for later repairs.",
            chosen?.state === "running" && Date.now() - Date.parse(chosen.updated) > 300000 && "No recent update. Check the companion.",
            !chosen && dash.batches.some(b => b.stale) && "Some running batches have no update in the last five minutes. Counts reflect the last report.",
            !dash.online && "Database offline. Showing local work.",
            !dash.companion && "Review offline. Start the review companion for this profile with: fridica-scholar review JOBS --serve",
            dash.paused && "Automatic recovery paused.", dash.refreshing && "Refreshing papers…",
            dash.error && "The companion could not refresh all items."].filter(Boolean);
        notice.replaceChildren(...notes.map(n => h("p", {class: "notice"}, n)));
        const words = filter.value.trim().toLowerCase();
        const kept = subset.filter(i => (!stage || i.stage === stage) && [i.title, i.doi, i.reason].join(" ").toLowerCase().includes(words));
        const priority = ["human", "failed", "parsing", "uploading", "indexing", "queued", "audit", "indexed"];
        kept.sort((a, b) => priority.indexOf(a.stage) - priority.indexOf(b.stage));
        if (start >= kept.length) start = 0;
        const step = n => h("button", {onclick: () => { start += n; draw(); }, disabled: n < 0 ? start === 0 : start + 15 >= kept.length}, n < 0 ? "← Previous" : "Next →");
        tasks.replaceChildren(kept.length ? table(["Stage", "Paper", "Reason", ""], kept.slice(start, start + 15).map(item => [
            status(item.stage) && h("span", {class: "status " + item.stage}, stages[item.stage]),
            [item.id && !item.group && !item.position ? h("a", {href: go("work/" + item.id)}, item.title) : item.title || item.doi || "Batch job " + item.position,
                item.doi ? h("div", {class: "muted"}, item.doi) : null],
            [item.reason, item.decision && item.decision !== "open" ? h("div", {class: "muted"}, "Last decision · " + item.decision + " · " + item.version.slice(0, 8)) : null],
            item.stage === "human" ? h("button", {onclick: () => openReview(item.id)}, "Inspect and correct") : null
        ])) : h("p", null, "No matching tasks."),
        kept.length > 15 ? h("div", {class: "bar between"}, step(-15), h("span", {class: "muted"}, (start + 1) + "–" + Math.min(start + 15, kept.length) + " of " + kept.length), step(15)) : null);
        reviewAll.disabled = !dash.companion;
    }
    const reset = () => { if (!dash) return; start = 0; panel.hidden = true; tasks.hidden = false; draw(); };
    batch.onchange = () => { stage = ""; reset(); };
    collection.onchange = filter.oninput = reset;
    reviewAll.onclick = () => openReview();
    async function update() {
        if (updating || signal.aborted) return;
        updating = true;
        try {
            dash = await api("dashboard", null, signal);
            health.textContent = [dash.library.library_id && "Library " + dash.library.library_id.slice(0, 8),
                dash.online ? "Database online" : "Database offline", dash.companion ? "Review connected" : "Review offline",
                "Checked " + new Date().toLocaleTimeString()].filter(Boolean).join(" · ");
            options(batch, [["", "Current work"], ...dash.batches.map(b => [b.id, "Batch " + b.id.slice(0, 6) + " · " +
                new Date(b.updated).toLocaleDateString() + " · " + b.items.length + " jobs"])]);
            draw();
            extra.replaceChildren();
            if (dash.decisions?.length) {
                extra.append(h("details", null, h("summary", null, "Latest saved decisions by article revision"),
                    table(["Decision", "Paper", "Corrections", "Ignored", "When", "Revision"], dash.decisions.map(d => [d.decision,
                        d.title || "Revision " + d.id.slice(0, 12), d.edits, d.ignored, new Date(d.time * 1000).toLocaleString(), d.version.slice(0, 8)]))));
            }
            if (dash.profiles && !session.curator) {
                const waiting = p => p.waiting.corroborated + p.waiting.reported + p.waiting.conflicting + p.waiting.identifiers;
                extra.append(h("details", null, h("summary", null, "Research profiles · " + dash.profiles.length + " in progress · " +
                    dash.profiles.reduce((n, p) => n + waiting(p), 0) + " facts awaiting review"),
                    table(["Person", "ORCID", "Parts", "Waiting", "Run"], dash.profiles.map(p => [p.name, p.orcid,
                        p.sections.map(([part, state]) => h("span", {class: "chip"}, part + ": ", status(state))), waiting(p),
                        p.run && status(p.run.state)]))));
            } else if (session.curator) extra.append(h("p", null, h("a", {href: go("curate")}, "Research profiles are under Curate")));
        } catch (e) {
            if (!signal.aborted) health.textContent = e.message;
        } finally {
            updating = false;
            if (!signal.aborted) timer = setTimeout(update, 5000);
        }
    }
    await update();
};

// ---------------------------------------------------------------- router
function render() {
    activity?.abort();
    clearTimeout(timer);
    activity = new AbortController();
    const signal = activity.signal;
    const raw = location.hash.replace(/^#\/?/, "");
    const cut = raw.indexOf("?");
    const [name, ...rest] = (cut < 0 ? raw : raw.slice(0, cut)).split("/");
    const params = new URLSearchParams(cut < 0 ? "" : raw.slice(cut + 1));
    const known = views[name] && (session.private || name === "" || name === "search");
    const view = h("div");
    main.replaceChildren(view);
    for (const a of document.querySelectorAll("nav a")) {
        if (a.dataset.view === ({work: "works", author: "authors", edition: "catalogue"}[name] || name)) a.setAttribute("aria-current", "page"); else a.removeAttribute("aria-current");
    }
    if (!known) return view.append(h("h1", null, "Not found"), h("p", null, h("a", {href: "#/"}, "Go to search")));
    const waiting = h("p", {class: "muted"}, "Loading…");
    view.append(waiting);
    const page = h("div");
    views[name](page, rest.map(decodeURIComponent).join("/"), params, signal).then(() => {
        if (!signal.aborted) { waiting.remove(); view.append(page); }
    }).catch(e => {
        if (!signal.aborted) view.replaceChildren(h("p", {class: "error"}, e.message), page);
    });
    window.scrollTo(0, 0);
}
document.getElementById("search").onsubmit = e => {
    e.preventDefault();
    const q = document.getElementById("q").value.trim();
    if (!q) return;
    ranking = null;
    const target = go("search", {q});
    if (location.hash === target) render(); else location.hash = target;
};
api("session").then(info => {
    session = info;
    const nav = document.getElementById("nav");
    const add = (name, label, on) => on && nav.append(h("a", {href: go(name), "data-view": name}, label));
    add("works", "Works", info.library);
    add("authors", "Authors", info.library);
    add("journals", "Journals", info.library);
    add("catalogue", "Catalogue", info.library);
    add("library", "Library", info.dashboard);
    add("curate", "Curate", info.curator);
    add("manage", "Manage", info.library);
    window.addEventListener("hashchange", render);
    render();
}).catch(e => main.replaceChildren(h("p", {class: "error"}, e.message)));
