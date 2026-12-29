"use strict";

const el = id => document.getElementById(id);
const labels = {
    open: "Open", replace: "Needs a better PDF", retry: "Retry requested",
    accept: "Audit requested", confirmed: "Source checked", approve: "Accepted",
};
// The agent's own queues stay out of this page. A paper appears only while it needs a person.
const mine = item => item.group === "human";
let items = [], shown = [], paper, canRetry = false, provider = "Codex";
let region, zoom, saving = false, timer, filter = "", chosen = "";
// Pages (p3) and regions (p3b2) the reviewer leaves out of this paper. Sent only with a decision.
let ignored = new Set();
const pageKey = flag => flag?.page ? "p" + flag.page : "";
const left = flag => !!flag && (ignored.has(pageKey(flag)) || ignored.has(flag.block));
// Text the reviewer transcribed for a flagged region, by region. Sent only with a decision.
let edits = new Map();
const corrected = flag => !!flag && !left(flag) && edits.has(flag.block);
const unread = value => /\[unreadable\]/i.test(value);
// What a decision sends: corrections that say something new about a region that stays.
function corrections() {
    const sent = {};
    for (const flag of paper.flags) {
        if (left(flag)) continue;
        const value = edits.get(flag.block);
        if (value?.trim() && value !== flag.text) sent[flag.block] = value;
        for (const cell of flag.cells || []) {
            if (edits.has(cell.key)) sent[cell.key] = edits.get(cell.key);
        }
    }
    return sent;
}

function text(tag, value, cls = "") {
    const node = document.createElement(tag);
    node.textContent = value;
    node.className = cls;
    return node;
}

function error(message = "") {
    el("error").textContent = message;
    el("error").hidden = !message;
}

function notice(message = "") {
    el("notice").textContent = message;
    el("notice").hidden = !message;
}

async function request(route, data) {
    const response = await fetch("./" + route, data ? {
        method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(data),
    } : {});
    if (!response.ok) throw new Error("Refresh to check for a newer review, then try again.");
    return response.json();
}

// Use only the relative assets published by this local review session.
function local(path) {
    return typeof path === "string" && /^(\.\/)?[a-z0-9_-]+[a-z0-9_./-]*$/i.test(path)
        && !path.includes("..");
}

function link(id, path, valid) {
    const node = el(id);
    node.hidden = !valid;
    if (valid) node.href = path;
    else node.removeAttribute("href");
}

function displayImage() {
    const image = el("image");
    if (!image.naturalWidth || !region?.image || el("evidence").hidden) return;
    const box = region.box;
    const [x, y, right, bottom] = box || [0, 0, 1, 1];
    // Include enough context to inspect neighbouring lines. Keep coordinates in
    // fractions of the physical page, independent of screen size or rendering DPI.
    const left = zoom ? Math.max(0, x - .055) : 0;
    const top = zoom ? Math.max(0, y - .06) : 0;
    const width = zoom ? Math.min(1, right + .055) - left : 1;
    const height = zoom ? Math.min(1, bottom + .06) - top : 1;
    el("frame").style.aspectRatio = image.naturalWidth * width / (image.naturalHeight * height);
    function position(node, x, y, w, h) {
        Object.assign(node.style, {
            left: (x - left) / width * 100 + "%", top: (y - top) / height * 100 + "%",
            width: w / width * 100 + "%", height: h / height * 100 + "%",
        });
    }
    position(image, 0, 0, 1, 1);
    position(el("box"), x, y, right - x, bottom - y);
    el("box").hidden = !box;
    el("outlines").replaceChildren(...(region.outlines || []).map(([x, y, right, bottom]) => {
        const outline = document.createElement("div");
        position(outline, x, y, right - x, bottom - y);
        return outline;
    }));
    el("toggleOutlines").hidden = !el("outlines").childElementCount;
    showOutlines(!el("toggleOutlines").hidden);
    el("frame").hidden = false;
    el("zoom").hidden = !box;
    el("zoom").textContent = zoom ? "Show full page" : "Focus on region";
}

function showOutlines(visible) {
    el("outlines").hidden = !visible;
    el("toggleOutlines").textContent = visible ? "Hide outlines" : "Show outlines";
}

function listRegions() {
    const index = Math.max(0, el("flag").selectedIndex);
    el("flag").replaceChildren(...paper.flags.map((flag, i) => text("option", [
        (i + 1) + "/" + paper.flags.length, flag.page ? "Page " + flag.page : "PDF scan",
        flag.kind === "page" ? "whole page" : flag.kind, flag.block,
        left(flag) ? "ignored" : corrected(flag) ? "corrected" : "",
    ].filter(Boolean).join(" · "))));
    el("flag").selectedIndex = Math.min(index, paper.flags.length - 1);
}

function cellEditors() {
    const panel = el("cells");
    panel.replaceChildren();
    panel.hidden = left(region) || !region?.cells?.length;
    if (panel.hidden) return;
    panel.append(text("strong", "Correct unreadable cells"),
        text("p", "Use the printed values, including signs, exponents and units."));
    for (const cell of region.cells) {
        const label = text("label", `Row ${cell.row} · Column ${cell.column}`);
        const input = document.createElement("input");
        const blank = document.createElement("input");
        blank.type = "checkbox";
        blank.checked = edits.get(cell.key) === "";
        const printed = text("label", "", "blank");
        printed.append(blank, " Blank in the original");
        Object.assign(input, {
            id: cell.key, type: "text", maxLength: 8000, autocomplete: "off", spellcheck: false,
            value: edits.get(cell.key) ?? cell.text ?? "", placeholder: "Enter printed value",
            disabled: blank.checked,
        });
        label.htmlFor = input.id;
        input.oninput = blank.onchange = () => {
            input.disabled = blank.checked;
            if (blank.checked) edits.set(cell.key, "");
            else if (input.value.trim() && input.value !== cell.text) edits.set(cell.key, input.value);
            else edits.delete(cell.key);
            el("status").textContent = "Unsaved changes";
            updateAction();
        };
        panel.append(label, input, printed);
    }
}

function ignoreTools() {
    const page = pageKey(region), whole = ignored.has(page);
    el("ignore").hidden = !paper.ignorable || paper.readonly || !page;
    el("ignoreLabel").textContent = (region?.block ? "Selected region · page " : "Whole page ") + region?.page;
    cellEditors();
    el("ignoreRegion").hidden = !region?.block || whole;
    el("ignoreRegion").setAttribute("aria-pressed", ignored.has(region?.block));
    el("ignoreRegion").textContent = ignored.has(region?.block) ? "Region ignored · undo" : "Ignore this region";
    el("ignorePage").setAttribute("aria-pressed", whole);
    el("ignorePage").textContent = whole ? "Page " + region?.page + " ignored · undo" : "Ignore page " + region?.page;
    const editing = corrected(region);
    el("editRegion").hidden = left(region) || typeof region?.text !== "string";
    el("editRegion").setAttribute("aria-pressed", editing);
    el("editRegion").textContent = editing ? "Text corrected · undo" : "Correct the text";
    el("excerpt").hidden = editing;
    el("editor").hidden = !editing;
    el("excerptLabel").textContent = editing ? "Corrected text" : "Extracted content";
    if (editing && el("editor").value !== edits.get(region.block)) el("editor").value = edits.get(region.block);
    el("badges").replaceChildren(
        ...(region?.issues || []).map(issue => text("span",
            issue === "unreadable" && region.kind === "text" && region.text && !unread(region.text)
                ? "unverified text" : issue, "badge")),
        ...(left(region) ? [text("span", "ignored", "badge off")] : []),
        ...(editing ? [text("span", "corrected", "badge off")] : []));
}

function changed() {
    listRegions();
    ignoreTools();
    el("status").textContent = "Unsaved changes";
    updateAction();
}

function toggle(key) {
    if (!key || saving) return;
    if (!ignored.delete(key)) ignored.add(key);
    // A page covers its regions.
    if (key === pageKey(region)) for (const flag of paper.flags) {
        if (pageKey(flag) === key) ignored.delete(flag.block);
    }
    changed();
}

function correct() {
    if (saving || typeof region?.text !== "string") return;
    if (!edits.delete(region.block)) edits.set(region.block, region.text);
    changed();
    if (edits.has(region.block)) el("editor").focus();
}

function showRegion(index) {
    region = paper.flags[index];
    el("flag").selectedIndex = index;
    el("flags").hidden = !region;
    el("back").disabled = index <= 0;
    el("forward").disabled = index >= paper.flags.length - 1;
    ignoreTools();
    el("guidance").textContent = region?.guidance || paper.reason;
    el("transcription").hidden = !region?.excerpt;
    el("excerpt").textContent = region?.excerpt || "";
    el("excerpt").scrollTop = 0;
    link("pdf", paper.pdf + (region?.page ? "#page=" + region.page : ""), local(paper.pdf));
    el("evidence").hidden = !local(region?.image);
    if (el("evidence").hidden) return;
    link("page", region.image, true);
    el("frame").hidden = el("zoom").hidden = el("toggleOutlines").hidden = el("imageError").hidden = true;
    zoom = false;
    const image = el("image");
    image.alt = "Source page " + region.page + (region.block ? ", region " + region.block : "");
    image.onload = displayImage;
    image.onerror = () => { el("imageError").hidden = false; };
    image.src = region.image;
}

function decisions() {
    const scan = paper.reimport || !paper.pdf || !paper.flags[0]?.page;
    const choices = el("choices");
    choices.replaceChildren();
    function add(value, title, hint) {
        const label = text("label", "", "choice");
        const radio = document.createElement("input");
        Object.assign(radio, { type: "radio", name: "action", value, checked: value === paper.decision });
        const body = text("span", "");
        body.append(text("strong", title), text("small", hint));
        label.append(radio, body);
        choices.append(label);
    }
    if (scan) {
        add("confirmed", "Source checked", paper.reimport ? "Export a new copy from Zotero."
            : "I verified the attachment. Rescan it in Zotero.");
    } else {
        add("retry", "Request another retry", "The extraction is wrong or incomplete. Ask the agent to try again.");
        if (paper.eligible) {
            add("accept", "Source is unclear", "Ask the agent to record the unreadable details as unknown.");
        }
    }
    add("replace", "Needs a better PDF", "Keep this paper on hold while I replace the source in Zotero.");
    add("open", paper.decision === "open" ? "Leave open" : "Reopen review", "Save corrections and notes locally as a draft.");
    chosen = el("decision").elements.action.value;
    el("actions").hidden = !!paper.readonly;
    el("note").value = paper.note || "";
    el("status").textContent = "";
    updateAction();
}

function nothingLeft() {
    // True when every page that holds content is ignored, whole or region by region.
    const pages = Object.entries(paper.content || {});
    const dropped = page => [...ignored].filter(key => key.split("b")[0] === page && key !== page).length;
    return pages.length > 0 && pages.every(([page, blocks]) => ignored.has(page) || dropped(page) >= blocks);
}

// Blocker keys the reviewer has not settled yet: not ignored, and not given a
// readable correction. These are what hold "Accept and next" back.
function openBlockers() {
    const sent = corrections();
    const filled = new Set(paper.flags.filter(flag => flag.cells?.length
        && flag.cells.every(cell => cell.key in sent && !unread(sent[cell.key])))
        .map(flag => flag.block));
    return paper.blockers.filter(key => !ignored.has(key) && !ignored.has(key.split("b")[0])
        && !filled.has(key)
        && (!(key in sent) || unread(sent[key])));
}

// Where the reader starts on a paper: the first region that still blocks
// acceptance, so the ignore and correct controls are in reach right away.
function firstOpen() {
    const open = new Set(openBlockers());
    const index = paper.flags.findIndex(flag => open.has(flag.block));
    return index < 0 ? 0 : index;
}

function updateAction() {
    const scan = paper.reimport || !paper.pdf || !paper.flags[0]?.page;
    const sent = corrections();
    const empty = nothingLeft();
    const open = openBlockers();
    el("accept").disabled = !paper.acceptable || open.length > 0 || empty;
    el("acceptHint").textContent = scan ? "Unavailable for a PDF that needs a new scan or export."
        : !paper.acceptable ? "Unavailable while content is missing or unreadable in the extraction. Request a retry or replace the PDF."
        : open.length ? "Still unresolved on " + open.map(key => key.replace(/^p(\d+)(?:b(\d+))?$/, (_, p, b) =>
            "page " + p + (b ? ", block " + b : ""))).join(" · ") + ". Correct missing content, ignore material outside the article or request a retry."
        : empty ? "Unavailable because nothing would be left to index. Undo an ignore, or replace the PDF if no page belongs to the article."
        : (Object.keys(sent).length ? "Your corrections replace the extracted text of those regions. " : "")
            + (ignored.size ? "Ignored content is left out of the index and the rest is accepted as extracted. "
            : "The extracted content matches the source. This clears the flags and saves the paper for indexing. ")
            + (paper.index_repair ? "Scholar will check the library and index this repair automatically. Notes stay local. " : "")
            + "Nothing is sent to the agent.";
    const choice = el("decision").elements.action.value;
    const request = choice === "retry" || choice === "accept";
    const immediate = canRetry && request;
    el("save").textContent = choice === "open" ? "Save draft" : !immediate ? "Save decision"
        : choice === "accept" ? "Save and request audit" : "Save and request retry";
    // A retry of a paper with every page left out has nothing to check.
    const invalid = Object.entries(sent).some(([key, value]) => key.includes(":") && unread(value));
    el("save").disabled = (request && empty && paper.flags.every(left)) || ((request || choice === "open") && invalid);
    el("policy").textContent = paper.readonly ? paper.note || "No further review needed."
        : immediate && paper.index_repair ? `${provider} will check the paper. Scholar will upload successful repairs for indexing. Notes stay local.`
        : immediate ? `This sends article content to ${provider}. Repairs and notes stay local.`
        : request ? "Saved locally for later processing. This action does not start a retry or index the paper."
        : "Decisions are saved locally. Zotero attachments stay unchanged.";
    if (invalid) {
        el("policy").textContent = "Replace the unreadable marker or clear the cell input to leave it unresolved.";
    } else if (el("save").disabled) {
        el("policy").textContent = "Nothing would be left for the agent to check. Undo an ignore, or choose to replace the PDF.";
    } else if ((ignored.size || Object.keys(sent).length) && !paper.readonly) {
        el("policy").textContent += request ? " Ignored content is left out and corrections are applied before the agent checks the rest."
            : " Ignored regions and corrections apply only when you accept or request a retry.";
    }
}

function dirty() {
    return paper && !paper.readonly && (el("note").value !== (paper.note || "")
        || el("decision").elements.action.value !== chosen
        || [...ignored].sort().join() !== [...(paper.ignore || [])].sort().join()
        || JSON.stringify(Object.entries(corrections()).sort()) !== JSON.stringify(Object.entries(paper.edit || {}).sort()));
}

function leave() {
    return !saving && (!dirty() || confirm("Discard unsaved changes for this paper?"));
}

function emptyQueue(query) {
    el("clear").toggleAttribute("hidden", !!query);
    el("emptyTitle").textContent = query ? "No matching papers" : "Nothing needs your review";
    el("emptyHint").textContent = query ? "Try a shorter title or clear the search."
        : "Papers appear here only when every applicable recovery step and an independent audit leave a question unresolved.";
}

function plural(count, one, many) {
    return count + " " + (count === 1 ? one : many);
}

// Keep the reader's place when the selected paper has left the queue.
function select(id, place = 0) {
    notice();
    filter = el("search").value;
    const query = filter.trim().toLowerCase();
    const queue = items.filter(mine);
    shown = queue.filter(item => (item.title + " " + item.doi).toLowerCase().includes(query));
    paper = shown.find(item => item.id === id) || shown[Math.min(place, shown.length - 1)];
    history.replaceState(null, "", location.pathname + (paper ? "#" + paper.id : ""));
    el("count").textContent = queue.length;
    const rest = items.length - queue.length;
    const waiting = items.filter(item => item.waiting).length;
    const embedding = items.filter(item => item.indexing === "embedding").length;
    const held = items.filter(item => item.indexing === "held").length;
    el("internal").hidden = !rest;
    el("internal").textContent = plural(rest, "other paper is", "other papers are")
        + " outside human review." + (waiting ? " " + waiting + " waiting for another attempt." : "")
        + (embedding ? " " + embedding + " awaiting indexing confirmation." : "")
        + (held ? " " + held + " held locally. Check Scholar and the Zotero attachments." : "");
    const list = el("papers");
    list.replaceChildren(...shown.map(item => {
        const button = document.createElement("button");
        button.setAttribute("aria-current", item === paper);
        const count = item.flags.length;
        button.append(text("span", item.title), text("small", [
            count ? count + (count === 1 ? " flag" : " flags") : "",
            item.decision === "open" ? "" : labels[item.decision],
        ].filter(Boolean).join(" · ")));
        button.onclick = () => {
            if (item !== paper && leave()) {
                select(item.id);
                el("title").focus();
            }
        };
        return button;
    }));
    el("detail").hidden = !paper;
    el("empty").hidden = !!paper;
    if (!paper) return emptyQueue(query);
    const row = list.querySelector('[aria-current="true"]').getBoundingClientRect();
    const bounds = list.getBoundingClientRect();
    if (row.top < bounds.top) list.scrollTop -= bounds.top - row.top;
    else if (row.bottom > bounds.bottom) list.scrollTop += row.bottom - bounds.bottom;
    const index = shown.indexOf(paper);
    el("position").textContent = "Paper " + (index + 1) + " of " + shown.length;
    el("prev").disabled = index === 0;
    el("next").disabled = index === shown.length - 1;
    el("title").textContent = paper.title;
    el("doi").textContent = paper.doi;
    el("reason").textContent = paper.reason;
    link("zotero", paper.zotero, /^zotero:\/\/select\/(library|groups\/\d+)\/items\/[a-z0-9]+$/i.test(paper.zotero));
    ignored = new Set(paper.ignore);
    edits = new Map(Object.entries(paper.edit || {}));
    listRegions();
    showRegion(firstOpen());
    decisions();
}

async function load(refresh = false) {
    clearTimeout(timer);
    timer = null;
    error();
    el("refresh").disabled = true;
    el("refreshing").textContent = "Checking saved papers…";
    try {
        if (refresh) await request("refresh", {});
        const result = await request("items");
        if (result.error) error("Could not refresh all items. Check the local companion and try again.");
        if (result.refreshing) timer = setTimeout(() => load(), 2500);
        el("outage").hidden = !result.outage;
        el("outage").textContent = result.outage
            ? result.outage + ". Recovery is paused and resumes on its own. You can still accept, ignore and correct."
            : "";
        if (saving || dirty()) return;
        if (result.refreshing && (items.length || !result.items.length)) return;
        const index = Math.max(0, shown.indexOf(paper));
        items = result.items;
        canRetry = result.can_retry;
        provider = result.provider || provider;
        select(location.hash.slice(1), index);
    } catch {
        error("Could not load the review. Check that the local companion is running and refresh.");
        if (!paper) el("emptyTitle").textContent = "Review unavailable";
    } finally {
        el("refresh").disabled = !!timer;
        el("refreshing").textContent = timer ? "Checking saved papers…" : "";
    }
}

async function decide(decision) {
    if (saving || !paper || paper.readonly || !decision) return;
    const { id, version, title } = paper;
    const index = shown.indexOf(paper);
    const note = el("note").value;
    error();
    saving = true;
    el("actions").disabled = true;
    el("status").textContent = "Saving…";
    try {
        const data = { id, version, decision, note };
        if (["approve", "retry", "accept", "open"].includes(decision)) {
            if (ignored.size) data.ignore = [...ignored];
            if (Object.keys(corrections()).length) data.edit = corrections();
        }
        const { item } = await request("decision", data);
        items[items.indexOf(paper)] = item;
        if (mine(item)) {
            select(item.id);
            el("status").textContent = "Saved · " + labels[item.decision];
            el("status").scrollIntoView({block: "nearest"});
        } else {
            // The paper is with the agent now. Its place in the queue goes to the next one.
            el("status").textContent = "";
            select(null, index);
            notice(labels[item.decision] + " · " + title);
            if (paper) el("title").focus();
        }
    } catch {
        el("status").textContent = "";
        error("Could not save this decision. Copy your note, refresh, and check for a newer version.");
    } finally {
        saving = false;
        el("actions").disabled = false;
    }
}

el("decision").onsubmit = event => {
    event.preventDefault();
    decide(el("decision").elements.action.value);
};
el("accept").onclick = () => decide("approve");
el("search").oninput = () => {
    if (leave()) select(paper?.id);
    else el("search").value = filter;
};
el("decision").oninput = () => {
    el("status").textContent = "Unsaved changes";
    updateAction();
};
el("refresh").onclick = () => {
    if (!leave()) return;
    if (dirty()) decisions();
    load(true);
};
el("prev").onclick = () => { if (leave()) select(shown[shown.indexOf(paper) - 1]?.id); };
el("next").onclick = () => { if (leave()) select(shown[shown.indexOf(paper) + 1]?.id); };
el("flag").onchange = () => showRegion(el("flag").selectedIndex);
el("back").onclick = () => showRegion(el("flag").selectedIndex - 1);
el("forward").onclick = () => showRegion(el("flag").selectedIndex + 1);
el("zoom").onclick = () => { zoom = !zoom; displayImage(); };
el("toggleOutlines").onclick = () => showOutlines(el("outlines").hidden);
el("ignoreRegion").onclick = () => toggle(region?.block);
el("ignorePage").onclick = () => toggle(pageKey(region));
el("editRegion").onclick = correct;
el("editor").oninput = () => {
    if (!corrected(region)) return;
    edits.set(region.block, el("editor").value);
    el("status").textContent = "Unsaved changes";
    updateAction();
};
window.onbeforeunload = event => {
    if (saving || dirty()) {
        event.preventDefault();
        event.returnValue = "";
    }
};
load();
