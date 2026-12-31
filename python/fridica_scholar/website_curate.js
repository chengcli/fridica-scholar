"use strict";
// Curator and manager pages. Every decision carries an evidence note and the revision that was read.
let evidenceNote = "", lastResult = null;
const read = (what, data, signal) => api("curate/read", {what, ...data}, signal);
function shown(value) {
    if (value == null) return "";
    if (typeof value === "string" && /^[[{]/.test(value)) {
        try { value = JSON.parse(value); } catch { return value; }
    }
    if (Array.isArray(value) && value.every(v => typeof v !== "object")) return value.join(" · ");
    return typeof value === "string" ? value : JSON.stringify(value);
}
function when(value) {
    return value ? new Date(value).toLocaleDateString() : "";
}
function quotes(claims) {
    return (claims || []).map(c => h("blockquote", null,
        c.role === "contradiction" ? h("span", {class: "status conflicting"}, "Contradicts · ") : null,
        c.quote || shown(c.value), h("div", {class: "muted"}, [c.source?.kind, c.origin, c.location].filter(Boolean).join(" · "),
            c.source?.locator?.startsWith("http") ? [" · ", external("source", c.source.locator)] : null)));
}
function choose(pairs, value) {
    return h("select", null, pairs.map(([v, l]) => h("option", {value: v, selected: v === value}, l)));
}

// ---------------------------------------------------------------- queue
views.curate = async (view, id, params, signal) => {
    if (!session.curator) return view.append(h("p", null, "Start the site with --curator to make decisions here."));
    if (id) return person(view, id, params, signal);
    document.title = "Curate · Scholar";
    const [queue, people] = await Promise.all([read("queue", {}, signal), read("people", {}, signal)]);
    const waiting = r => r.waiting.corroborated + r.waiting.reported + r.waiting.conflicting + r.waiting.identifiers;
    const parts = ["identity", "sources", "employment", "education", "publications", "corpus", "lineage"];
    view.append(h("h1", null, "Research profiles"),
        h("p", {class: "muted"}, queue.length + " people in progress · " + queue.reduce((n, r) => n + waiting(r), 0) + " facts awaiting a decision"),
        table(["Person", ...parts, "Conflicts", "Corroborated", "Reported", "Identifiers", "Run"], queue.map(r => [
            h("a", {href: go("curate/" + r.author.id)}, r.author.name),
            ...parts.map(p => status(r.sections?.[p] || "empty")),
            r.waiting.conflicting || "", r.waiting.corroborated || "", r.waiting.reported || "", r.waiting.identifiers || "",
            r.run ? [status(r.run.state), r.run.reason ? " · " + r.run.reason : ""] : ""])));
    const input = h("input", {type: "search", placeholder: "Name or ORCID"}), slot = h("div");
    const draw = () => {
        const words = input.value.toLowerCase().split(/\s+/).filter(Boolean);
        const kept = people.filter(p => words.every(w => (p.name + " " + (p.orcid || "") + " " + (p.aliases || []).join(" ")).toLowerCase().includes(w)));
        slot.replaceChildren(h("p", {class: "muted"}, kept.length + " of " + people.length),
            table(["Name", "ORCID", "OpenAlex"], kept.slice(0, 50).map(p => [h("a", {href: go("curate/" + p.id)}, p.name), p.orcid, p.openalex_id])));
    };
    input.oninput = draw;
    view.append(h("h2", null, "All people"), h("div", {class: "bar"}, field("Filter", input)), slot);
    draw();
    const name = h("input", {required: true}), orcid = h("input", {placeholder: "0000-0000-0000-0000"}), openalex = h("input", {placeholder: "A1234567890"});
    const note = h("span", {class: "muted"});
    const form = h("form", {class: "bar"}, field("Name", name), field("ORCID", orcid), field("OpenAlex ID", openalex), h("button", null, "Create"), note);
    form.onsubmit = async e => {
        e.preventDefault();
        try {
            const made = await api("curate/act", {action: "author", name: name.value.trim(), orcid: orcid.value.trim() || null, openalex_id: openalex.value.trim() || null});
            location.hash = go("curate/" + made.id);
        } catch (err) { note.textContent = err.message; }
    };
    view.append(h("h2", null, "Create a person"), form);
};

// ---------------------------------------------------------------- one person
const TABS = [["facts", "Facts"], ["sources", "Sources"], ["works", "Works"], ["papers", "Papers"], ["lineage", "Lineage"], ["runs", "Runs"], ["identity", "Identity"]];
async function person(view, id, params, signal) {
    const tab = params.get("tab") || "facts";
    const data = await read("person", {author: id}, signal);
    const profile = data.profile, author = profile.author;
    document.title = author.name + " · Curate · Scholar";
    const message = h("div");
    if (lastResult) { message.append(h("p", {class: lastResult.ok ? "ok" : "error"}, lastResult.text)); lastResult = null; }
    const note = h("input", {value: evidenceNote, placeholder: "Why this decision is right, for the audit history", maxLength: 2000});
    note.oninput = () => { evidenceNote = note.value; };
    // Each decision is sent with the note and the revision read on this page. Then the page is read again.
    const act = async (action, fields, options = {}) => {
        if (!options.bare && !note.value.trim()) {
            message.replaceChildren(h("p", {class: "error"}, "Write an evidence note first."));
            note.focus();
            return;
        }
        if (options.confirm && !confirm(options.confirm)) return;
        try {
            const result = await api("curate/act", {action, ...fields, ...(options.bare ? {} : {evidence: note.value.trim()})});
            lastResult = {ok: true, text: options.done ? options.done(result) : "Saved."};
        } catch (e) {
            lastResult = {ok: false, text: e.message};
        }
        render();
    };
    const button = (label, run, cls) => h("button", {class: cls, onclick: run}, label);
    view.append(h("p", null, h("a", {href: go("curate")}, "← Research profiles")), h("h1", null, author.name),
        h("p", {class: "muted"}, [author.orcid && "ORCID " + author.orcid, author.openalex_id && "OpenAlex " + author.openalex_id,
            profile.removed && "Profile removed " + when(profile.removed.removed_at)].filter(Boolean).join(" · ")),
        h("div", {class: "note"}, field("Evidence note for the next decision", note)), message,
        h("div", {class: "tabs"}, TABS.map(([key, label]) => h("a", {href: go("curate/" + id, {tab: key}), "aria-current": key === tab ? "page" : null}, label))));
    const evidence = data.evidence || {positions: [], identifiers: [], mentorships: [], sources: [], unused: []};
    const decide = (action, key, row) => h("div", {class: "actions"},
        row.status !== "accepted" && button("Accept", () => act(action, {...key, status: "accepted", revision: row.revision})),
        row.status !== "rejected" && button("Reject", () => act(action, {...key, status: "rejected", revision: row.revision})));

    if (tab === "facts") {
        view.append(h("h2", null, "Progress"), table(["Part", "State", "Reason", "Checked", ""], profile.sections.map(s => [s.section, status(s.state), s.reason,
            when(s.checked_at), ["empty", "blocked"].includes(s.state) && s.checked_at && !["publications", "corpus"].includes(s.section) &&
                button("Nothing more to find", () => act("acknowledge", {author: id, section: s.section}))])));
        const proof = new Map(evidence.positions.map(p => [p.id, p]));
        const listed = new Set(profile.positions.map(p => p.id));
        const rejected = evidence.positions.filter(p => !listed.has(p.id));
        const ready = profile.positions.filter(p => p.id && p.status === "corroborated");
        const readyIds = (profile.identifiers || []).filter(i => i.status === "corroborated" && i.revision != null);
        view.append(h("h2", null, "Positions"));
        if (ready.length || readyIds.length) {
            view.append(h("p", null, button("Accept all " + (ready.length + readyIds.length) + " corroborated facts", () => act("accept", {author: id,
                positions: ready.map(p => ({id: p.id, expected_revision: p.revision})),
                identifiers: readyIds.map(i => ({scheme: i.scheme, value: i.value, expected_revision: i.revision}))}), "primary"),
                h("span", {class: "muted"}, " Two independent sources agree on each. One stale fact refuses the whole decision.")));
        }
        view.append(table(["Kind", "Title", "Institution", "Years", "Status", "Evidence", ""], [
            ...profile.positions.map(p => [KINDS[p.kind] || p.kind, p.title, [p.institution.name, p.department ? " · " + p.department : ""], years(p), status(p.status),
                [p.source === "affiliation" ? h("div", {class: "muted"}, "Recorded affiliation") : null, shown(p.evidence) && h("div", null, shown(p.evidence)), quotes(proof.get(p.id)?.claims)],
                p.id ? decide("position", {position: p.id}, p) : null]),
            ...rejected.map(p => ["", "", h("span", {class: "muted"}, "Not shown on the profile"), "", status(p.status), quotes(p.claims), decide("position", {position: p.id}, p)])]));
        view.append(h("h2", null, "Identifiers"), table(["Scheme", "Value", "Status", "Evidence", ""], [
            ...evidence.identifiers.map(i => [i.scheme, i.value, status(i.status), quotes(i.claims), decide("identifier", {scheme: i.scheme, value: i.value}, i)]),
            ...profile.identifiers.filter(i => !evidence.identifiers.some(e => e.scheme === i.scheme && e.value === i.value))
                .map(i => [i.scheme, i.value, status(i.status), shown(i.evidence), i.revision != null ? decide("identifier", {scheme: i.scheme, value: i.value}, i) : h("span", {class: "muted"}, "Edit under Identity")])]));
        if (evidence.unused?.length) view.append(h("details", null, h("summary", null, evidence.unused.length + " claims that support no fact"), quotes(evidence.unused)));

        const f = {institution: h("input", {required: true}), kind: choose(Object.entries(KINDS), "faculty"), title: h("input"), department: h("input"),
            start_year: h("input", {type: "number", style: "width:6rem"}), end_year: h("input", {type: "number", style: "width:6rem"}), ror: h("input", {placeholder: "https://ror.org/…"})};
        const add = h("form", {class: "bar"}, field("Institution", f.institution), field("Kind", f.kind), field("Title", f.title), field("Department", f.department),
            field("From year", f.start_year), field("To year", f.end_year), field("ROR", f.ror), h("button", null, "Add as accepted"));
        add.onsubmit = e => {
            e.preventDefault();
            act("add_position", {author: id, institution: f.institution.value.trim(), kind: f.kind.value, title: f.title.value.trim(), department: f.department.value.trim(),
                ror: f.ror.value.trim(), start_year: f.start_year.value ? Number(f.start_year.value) : null, end_year: f.end_year.value ? Number(f.end_year.value) : null});
        };
        const scheme = choose(["wikidata", "isni", "astrogen", "mgp", "scopus", "google_scholar", "linkedin"].map(s => [s, s])), value = h("input", {required: true});
        const addId = h("form", {class: "bar"}, field("Scheme", scheme), field("Value", value), h("button", null, "Add as accepted"));
        addId.onsubmit = e => { e.preventDefault(); act("add_identifier", {author: id, scheme: scheme.value, value: value.value.trim()}); };
        view.append(h("h2", null, "Record a position"), add, h("h2", null, "Record an identifier"), addId);
    }

    if (tab === "sources") {
        const sources = data.sources || [];
        const counts = new Map((evidence.sources || []).map(s => [s.id, s]));
        view.append(h("h2", null, "Sources"), sources.length ? table(["Kind", "Address", "Origin", "Access", "Binding", "State", "Claims", "Checked", ""], sources.map(s => {
            const origin = choose([["self", "Their own page"], ["institution", "Their institution"], ["third_party", "Someone else"]], s.origin);
            return [s.kind, s.locator.startsWith("http") ? external(s.locator, s.locator) : s.locator, s.origin, s.access, status(s.binding), status(s.state),
                counts.get(s.id)?.claims, when(s.checked_at), h("div", {class: "actions"},
                    !["curator", "identifier"].includes(s.binding) && [origin, button("Bind to this person", () => act("source", {source: s.id, decision: "bind", origin: origin.value, revision: s.revision}))],
                    s.binding !== "rejected" && button("Reject", () => act("source", {source: s.id, decision: "reject", revision: s.revision})),
                    s.state === "pending" && button("Unreachable", () => act("source", {source: s.id, decision: "unreachable", revision: s.revision})))];
        })) : h("p", {class: "muted"}, "No sources yet."));
        const kind = choose(["page", "cv", "thesis", "genealogy", "linkedin", "google_scholar"].map(k => [k, k])), locator = h("input", {required: true, placeholder: "https://…", style: "min-width:24rem"});
        const form = h("form", {class: "bar"}, field("Kind", kind), field("Public address", locator), h("button", null, "Register"));
        form.onsubmit = e => { e.preventDefault(); act("add_source", {author: id, kind: kind.value, locator: locator.value.trim()}, {bare: true}); };
        view.append(h("h2", null, "Register a source"), form, h("p", {class: "muted"}, "Pages are read on a workstation with: ",
            h("code", null, "fridica-scholar profile collect " + id), ". A saved CV, LinkedIn or Google Scholar page is submitted with ", h("code", null, "profile copy FILE --kind"), "."));
    }

    if (tab === "works") {
        const known = data.works || {summary: null, works: []};
        const state = params.get("state") || "missing";
        const s = known.summary;
        if (s) view.append(facts([["Known works", s.known], ["Confirmed", s.confirmed], ["Awaiting review", s.review], ["Missing here", s.missing], ["Rejected", s.rejected],
            ["Only in this library", s.unlisted], ["Listed by", (s.sources || []).join(", ")]]));
        else view.append(h("p", {class: "muted"}, "No works list yet. Start a run under Runs."));
        view.append(h("div", {class: "tabs"}, ["missing", "review", "confirmed", "rejected"].map(k =>
            h("a", {href: go("curate/" + id, {tab, state: k}), "aria-current": k === state ? "page" : null}, k + " " + known.works.filter(w => w.state === k).length))));
        const rows = known.works.filter(w => w.state === state);
        view.append(table(["Year", "Title", "Venue", "Identifiers", "Open copy", ""], rows.slice(0, 300).map(w => [w.year, w.title, w.venue,
            [w.ids?.doi && doiLink(w.ids.doi), w.ids?.arxiv && [" arXiv:", w.ids.arxiv], w.ids?.bibcode && [" ", w.ids.bibcode]],
            w.open_access ? "yes" : "",
            w.state === "missing" ? button("Import record", () => act("import_work", {author: id, work: w.id}, {bare: true, done: () => "Imported with a suggested authorship. Confirm it under Papers."})) : null])),
            h("p", {class: "muted"}, "Open copies are fetched, parsed and indexed on a workstation with: ", h("code", null, "fridica-scholar profile fetch " + id + " --allow-provider --catalogue")));
    }

    if (tab === "papers") {
        const mine = p => (p.authors || []).find(a => a.id === id) || {};
        const suggestions = data.suggestions || [];
        view.append(h("h2", null, "Suggested papers (" + suggestions.length + ")"),
            h("div", {class: "bar"}, button("Find matches in saved bylines", () => act("discover", {author: id, provider: "local"}, {bare: true, done: r => r.suggested + " suggested of " + r.scanned + " scanned."})),
                button("Search OpenAlex", () => act("discover", {author: id, provider: "openalex"}, {bare: true, done: r => r.suggested + " suggested of " + r.scanned + " scanned."}))),
            table(["Year", "Title", "Source", "Score", "Evidence", ""], suggestions.map(s => [s.paper.year, s.paper.title, shown(s.source), s.score != null ? Number(s.score).toFixed(2) : "", shown(s.evidence),
                h("div", {class: "actions"}, button("Confirm", () => act("authorship", {paper: s.paper.id, author: id, status: "confirmed", revision: s.revision})),
                    button("Reject", () => act("authorship", {paper: s.paper.id, author: id, status: "rejected", revision: s.revision})))])));
        const papers = data.papers || [];
        const holder = h("div");
        const bylines = async paper => {
            holder.replaceChildren(h("p", {class: "muted"}, "Loading…"));
            try {
                const found = await read("paper", {paper: paper.id}, signal);
                holder.replaceChildren(h("h3", null, "Byline positions · " + paper.title), table(["Source", "#", "Printed name", "Linked to", ""], found.bylines.map(b => {
                    const slot = h("div");
                    const compare = async () => {
                        const c = await read("candidates", {entry: b.id}, signal);
                        slot.replaceChildren(h("div", null, "Outcome: ", status(c.outcome), c.reason ? " · " + c.reason : ""),
                            ...c.candidates.map(x => h("div", null, x.author.name + " · score " + x.score + " · " + (x.evidence || []).map(shown).join("; ") +
                                (x.conflicts?.length ? " · conflicts: " + x.conflicts.map(shown).join("; ") : ""))));
                    };
                    return [b.source, b.position, b.contributor?.name || shown(b.contributor), [b.author_id === id ? author.name : b.author_id || "", slot],
                        h("div", {class: "actions"}, button("Compare", compare),
                            b.author_id !== id && button("Link to " + author.name, () => act("byline", {entry: b.id, author: id, revision: b.revision})),
                            b.author_id && button("Clear", () => act("byline", {entry: b.id, author: null, revision: b.revision})))];
                })));
                holder.scrollIntoView();
            } catch (e) { holder.replaceChildren(h("p", {class: "error"}, e.message)); }
        };
        view.append(h("h2", null, "Decided papers (" + papers.length + ")"), table(["Year", "Title", "DOI", "Authorship", ""], papers.map(p => [p.year, p.title, doiLink(p.doi), status(mine(p).status),
            h("div", {class: "actions"}, button("Byline positions", () => bylines(p)),
                button("Unlink", () => act("authorship", {paper: p.id, author: id, status: "unlinked", revision: mine(p).revision})),
                button("Text unobtainable", () => act("unobtainable", {author: id, paper: p.id, unobtainable: true})),
                button("Obtainable", () => act("unobtainable", {author: id, paper: p.id, unobtainable: false})))])), holder,
            h("p", {class: "muted"}, "Confirming a paper does not assign its byline position. The corpus tier depends on the position."));
    }

    if (tab === "lineage") {
        const tree = data.lineage || {mentors: [], trainees: [], named: [], probable: []};
        const links = (title, list) => view.append(h("h2", null, title + " (" + list.length + ")"), table(["Person", "Relation", "Training", "Status", "Evidence", ""], list.map(l => [
            l.person.id ? h("a", {href: go("curate/" + l.person.id)}, l.person.name) : l.person.name, MENTORING[l.kind] || l.kind,
            l.training && [l.training.institution, " ", years(l.training)], status(l.status),
            [shown(l.evidence), (l.sources || []).map(s => h("div", {class: "muted"}, [s.kind, s.origin, s.about].filter(Boolean).join(" · ")))],
            l.id ? decide("mentorship", {mentorship: l.id}, l) : null])));
        links("Mentors", tree.mentors);
        links("Trainees", tree.trainees);
        if (tree.named?.length) view.append(h("h2", null, "Named without a profile (" + tree.named.length + ")"), table(["Relation", "Name", "Kind", "Year", "Possible profiles"],
            tree.named.map(n => [n.relation, n.name, MENTORING[n.kind] || n.kind, n.year, (n.candidates || []).map(c => h("a", {class: "chip", href: go("curate/" + c.id)}, c.name))])));
        if (tree.probable?.length) view.append(h("h2", null, "Inferred, not saved (" + tree.probable.length + ")"), table(["Person", "Papers together", "Basis"],
            tree.probable.map(p => [p.person?.name, p.papers, shown(p.basis)])));
        const people = await read("people", {}, signal);
        const mentor = h("input", {list: "people", required: true, placeholder: "Start typing a name", style: "min-width:20rem"});
        const kind = choose(Object.entries(MENTORING));
        const form = h("form", {class: "bar"}, field("Mentor", mentor), h("datalist", {id: "people"}, people.map(p => h("option", {value: p.name + " · " + p.id}))),
            field("Relation", kind), h("button", null, "Record as accepted"));
        form.onsubmit = e => { e.preventDefault(); act("add_mentor", {author: id, mentor: mentor.value.split(" · ").pop().trim(), kind: kind.value}); };
        view.append(h("h2", null, "Record a mentor of " + author.name), form);
    }

    if (tab === "runs") {
        const run = data.run;
        view.append(h("h2", null, "Collection run"));
        const live = run && ["ready", "running", "paused"].includes(run.state);
        const advance = async all => {
            let state = run;
            try {
                for (let n = 0; n < (all ? 60 : 1) && ["ready", "running", "paused"].includes(state.state) && !signal.aborted; n++) {
                    if (state.retry_at && Date.parse(state.retry_at) > Date.now()) break;
                    message.replaceChildren(h("p", {class: "muted"}, "Step " + state.step + "…"));
                    state = await api("curate/act", {action: "advance_run", run: state.id, step: state.step}, signal);
                }
                lastResult = {ok: true, text: "Run " + state.state + (state.reason ? " · " + state.reason : "") + "."};
            } catch (e) { lastResult = {ok: false, text: e.message}; }
            if (!signal.aborted) render();
        };
        view.append(h("div", {class: "bar"}, !live && button("Start a run", () => act("start_run", {author: id}, {bare: true}), "primary"),
            live && button("Advance one step", () => advance(false)), live && button("Advance to the end", () => advance(true), "primary"),
            live && button("Cancel", () => act("cancel_run", {run: run.id}, {bare: true, confirm: "Cancel this run?"}))));
        if (run) {
            view.append(facts([["State", status(run.state)], ["Reason", run.reason], ["Step", run.step], ["Requests", run.requests],
                ["Retry after", run.retry_at && new Date(run.retry_at).toLocaleString()], ["Updated", run.updated_at && new Date(run.updated_at).toLocaleString()]]),
                table(["#", "Task", "Subject", "State", "Requests", "Outcome"], (run.tasks || []).map(t => [t.seq, t.kind, shown(t.subject), status(t.state), t.requests, shown(t.outcome)])));
        } else view.append(h("p", {class: "muted"}, "No run yet. A run reads ORCID, OpenAlex and Wikidata, one request per step. The person needs a verified ORCID or OpenAlex ID."));
    }

    if (tab === "identity") {
        const name = h("input", {value: author.name, required: true}), orcid = h("input", {value: author.orcid || ""}), openalex = h("input", {value: author.openalex_id || ""});
        const aliases = h("textarea", {value: (author.aliases || []).join("\n")});
        const edit = h("form", null, h("div", {class: "bar"}, field("Name", name), field("ORCID", orcid), field("OpenAlex ID", openalex)),
            field("Other names, one per line", aliases, true), h("div", {class: "bar"}, h("button", {class: "primary"}, "Save")));
        edit.onsubmit = e => {
            e.preventDefault();
            act("author", {id, revision: author.revision, name: name.value.trim(), orcid: orcid.value.trim() || null, openalex_id: openalex.value.trim() || null,
                aliases: aliases.value.split("\n").map(a => a.trim()).filter(Boolean)}, {bare: true});
        };
        view.append(h("h2", null, "Name and identifiers"), edit);

        const people = await read("people", {}, signal);
        const target = h("input", {list: "targets", placeholder: "Start typing a name", style: "min-width:20rem"});
        const undo = h("input", {placeholder: "Correction UUID", style: "min-width:20rem"}), slot = h("div");
        const preview = async request => {
            try {
                const p = await api("curate/act", {action: "preview_correction", request});
                const count = side => Object.entries(side || {}).map(([k, v]) => k + " " + (Array.isArray(v) ? v.length : shown(v))).join(" · ");
                slot.replaceChildren(h("p", null, h("b", null, "Before: "), count(p.before)), h("p", null, h("b", null, "After: "), count(p.after)),
                    h("details", null, h("summary", null, "Full preview"), h("pre", null, JSON.stringify({before: p.before, after: p.after}, null, 1))),
                    button("Apply this correction", () => act("apply_correction", {token: p.token}, {confirm: "Apply this identity correction?"}), "primary"));
            } catch (e) { slot.replaceChildren(h("p", {class: "error"}, e.message)); }
        };
        view.append(h("h2", null, "Merge or undo"), h("p", {class: "muted"}, "Merging moves every paper and fact of " + author.name + " to the other person. Preview first. A split is prepared in Python."),
            h("div", {class: "bar"}, field("Merge " + author.name + " into", target), h("datalist", {id: "targets"}, people.filter(p => p.id !== id).map(p => h("option", {value: p.name + " · " + p.id}))),
                button("Preview merge", () => preview({action: "merge", source: id, target: target.value.split(" · ").pop().trim()}))),
            h("div", {class: "bar"}, field("Undo a correction", undo), button("Preview undo", () => preview({action: "undo", correction_id: undo.value.trim()}))), slot);

        const typed = h("input", {placeholder: author.name});
        view.append(h("h2", null, "Remove the research profile"));
        if (profile.removed) view.append(h("p", null, "This profile was removed. Lifting the block lets it be collected again. It recovers no data."),
            button("Lift the block", () => act("removal", {author: id, removed: false})));
        else view.append(h("p", null, "Removal deletes the collected sources, positions, identifiers, mentorships and runs of this person. It cannot be undone."),
            h("div", {class: "bar"}, field("Type the person's name to confirm", typed),
                button("Remove the profile", () => act("removal", {author: id, removed: true, name: typed.value}, {confirm: "Remove the research profile of " + author.name + "? This cannot be undone."}), "danger")));
    }
}

// ---------------------------------------------------------------- catalogue edition
views.edition = async (view, arg, params, signal) => {
    if (!session.curator) return view.append(h("p", null, "Start the site with --curator to publish records."));
    document.title = "Verified record · Scholar";
    const doi = params.get("doi") || "";
    const now = doi ? await read("article", {doi}, signal) : null;
    const f = {doi: h("input", {value: doi, required: true}), title: h("input", {value: now?.title || "", required: true, style: "min-width:36rem"}),
        year: h("input", {type: "number", value: now?.year ?? ""}), journal: h("input", {value: now?.journal?.title || ""}), publisher: h("input", {value: now?.journal?.publisher || ""}),
        issn_l: h("input", {value: now?.journal?.issn_l || ""}), issns: h("input", {value: (now?.journal?.issns || []).join(", ")}),
        orcids: h("textarea", {value: (now?.authors || []).map(a => a.orcid).filter(Boolean).join("\n")}), preprint: h("input", {value: now?.preprint_doi || ""}),
        cited: h("textarea", {value: (now?.citation_dois || []).join("\n")}), evidence: h("input", {required: true, style: "min-width:36rem"})};
    const message = h("div");
    const lines = t => t.value.split(/[\n,]/).map(x => x.trim()).filter(Boolean);
    const form = h("form", null, h("div", {class: "bar"}, field("DOI", f.doi), field("Year", f.year)), h("div", {class: "bar"}, field("Title", f.title)),
        h("div", {class: "bar"}, field("Journal", f.journal), field("Publisher", f.publisher), field("Linking ISSN", f.issn_l), field("All ISSNs", f.issns)),
        field("Author ORCIDs in byline order, one per line. Each needs a profile.", f.orcids, true), h("p"), h("div", {class: "bar"}, field("Preprint DOI", f.preprint)),
        field("Cited DOIs, one per line", f.cited, true), h("p"), h("div", {class: "bar"}, field("Evidence", f.evidence), h("button", {class: "primary"}, now ? "Replace the record" : "Publish the record")));
    form.onsubmit = async e => {
        e.preventDefault();
        const record = {doi: f.doi.value.trim(), title: f.title.value.trim(), year: f.year.value ? Number(f.year.value) : null,
            author_orcids: lines(f.orcids), preprint_doi: f.preprint.value.trim() || null, citation_dois: lines(f.cited),
            evidence: f.evidence.value.trim(), expected_revision: now ? now.revision : 0};
        if (f.journal.value.trim()) record.journal = {title: f.journal.value.trim(), publisher: f.publisher.value.trim() || null, issn_l: f.issn_l.value.trim(), issns: lines(f.issns)};
        try {
            await api("curate/act", {action: "article", record});
            location.hash = go("catalogue", {by: "doi", value: record.doi});
        } catch (err) { message.replaceChildren(h("p", {class: "error"}, err.message)); }
    };
    view.append(h("h1", null, now ? "Edit a verified record" : "Publish a verified record"),
        h("p", {class: "muted"}, "Saving replaces the whole record" + (now ? " at revision " + now.revision : "") + ". Check the registration, the journal and each ORCID first."), message, form);
};

// ---------------------------------------------------------------- manage
const SHELL = [
    ["Start, stop or upgrade the service", "systemd unit and fridica-scholar serve", "docs/lightsail.md"],
    ["Migrate the schema", "fridica-scholar db migrate, as the database owner", "docs/p6/README.md"],
    ["Check integrity", "fridica-scholar db integrity --compare REPORT.json", "docs/p5/integrity.md"],
    ["Accounts and tokens", "SCHOLAR_ACCOUNTS and SCHOLAR_CONTENT_GRANTS in the environment file, then restart", "docs/p5/accounts.md"],
    ["Share or revoke an article index", "SQL on scholar_content_grants, as the database owner", "docs/p5/accounts.md"],
    ["Embedding worker", "fridica-scholar worker --model MODEL, as a systemd user unit", "docs/p4/README.md"],
    ["Copy new indexes to the catalogue", "sync_catalogue.psql on a timer", "docs/p5/accounts.md"],
    ["Back up and restore", "scripts/backup.py backup | restore", "docs/lightsail.md"],
    ["Parse, repair and upload PDFs", "fridica-scholar import JOB and fridica-scholar review JOBS --serve, on the workstation", "docs/p4/README.md"],
    ["Fetch open copies of missing works", "fridica-scholar profile fetch PERSON --allow-provider --catalogue", "docs/p7/README.md"],
];
views.manage = async (view, arg, params, signal) => {
    document.title = "Manage · Scholar";
    const s = await api("manage", null, signal);
    const counts = c => [["Papers", c.papers], ["Dated", c.dated], ["With DOI", c.with_doi], ["With byline", c.with_byline], ["With topics", c.with_topics],
        ["Profiles", c.profiles], ["Confirmed papers", c.confirmed_papers], ["Citation links", c.citation_edges], ["Journals", c.journals],
        ["Indexed", c.indexed], ["Awaiting embedding", c.embedding]];
    view.append(h("h1", null, "Manage"), h("h2", null, "Service"), facts([
        ["Website version", s.version],
        ["Scholar service", s.health ? status(s.health.status) : h("span", {class: "status failed"}, "unreachable")],
        ["Account library", s.account && s.account.library_id],
        ["Account access", s.account && (s.account.write ? "Read and write" : "Read only")],
        ["Live parse reservations", s.health && s.health.pending_jobs],
        ["Search", s.encoder ? "Hybrid, with a query encoder" : "Lexical only. Start with --model or --encoder-command for hybrid search."],
        ["Review companion", s.companion == null ? "Not attached. Start with --jobs." : s.companion ? "Connected" : "Not running"],
        ["Curator decisions", session.curator ? "Allowed from this site" : "Off. Start with --curator."],
    ]), h("h2", null, "Personal library"), facts(counts(s.library)),
        h("p", {class: "muted"}, s.indexing + " papers are being indexed now."));
    if (s.shared) {
        view.append(h("h2", null, "Shared workspace"), facts([["Service", s.shared.health ? status(s.shared.health.status) : "unreachable"],
            ["Text index backlog", s.shared.health && s.shared.health.pending_jobs], ...counts(s.shared.inventory)]));
        if (s.shared.next_steps.length) view.append(h("h3", null, "Suggested next steps"), h("ul", null, s.shared.next_steps.map(n => h("li", null, shown(n)))));
        const queue = s.shared.queue || [];
        const by = {};
        for (const r of queue) by[r.run ? r.run.state : "no run"] = (by[r.run ? r.run.state : "no run"] || 0) + 1;
        view.append(h("h2", null, "Profile runs"), h("p", null, queue.length + " people in progress. ", h("a", {href: go("curate")}, "Open the queue")),
            table(["Run state", "People"], Object.entries(by).map(([k, v]) => [status(k), v]), "facts"));
    } else view.append(h("h2", null, "Shared workspace"), h("p", {class: "muted"}, "Shown when the site is started with --curator."));
    view.append(h("h2", null, "Needs a shell"), h("p", {class: "muted"}, "The service has no route for these. Run them where the service or the files are."),
        table(["Operation", "How", "Guide"], SHELL.map(([a, b, c]) => [a, h("code", null, b), c])));
};
