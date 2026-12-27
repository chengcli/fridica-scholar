"use strict";

const el = id => document.getElementById(id);
const queues = [...document.querySelectorAll("[data-group]")];
const labels = {
    open: "Open", replace: "Needs a better PDF", retry: "Agent retry",
    accept: "Audit requested", confirmed: "Source checked",
};
let items = [], shown = [], paper, group = "human", canRetry = false, provider = "Codex";
let region, zoom, saving = false, timer, filter = "";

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
    el("frame").hidden = false;
    el("zoom").hidden = !box;
    el("zoom").textContent = zoom ? "Show full page" : "Focus on region";
}

function showRegion(index) {
    region = paper.flags[index];
    el("flag").selectedIndex = index;
    el("flags").hidden = !region;
    el("back").disabled = index <= 0;
    el("forward").disabled = index >= paper.flags.length - 1;
    el("badges").replaceChildren(...(region?.issues || []).map(issue => text("span", issue, "badge")));
    el("guidance").textContent = region?.guidance || paper.reason;
    el("transcription").hidden = !region?.excerpt;
    el("excerpt").textContent = region?.excerpt || "";
    el("excerpt").scrollTop = 0;
    link("pdf", paper.pdf + (region?.page ? "#page=" + region.page : ""), local(paper.pdf));
    el("evidence").hidden = !local(region?.image);
    if (el("evidence").hidden) return;
    link("page", region.image, true);
    el("frame").hidden = el("zoom").hidden = el("imageError").hidden = true;
    zoom = !!region.box;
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
        add("retry", "Readable · request retry", "The source is clear. Ask the agent to check the extraction.");
        if (paper.eligible) {
            add("accept", "Accept uncertainty", "Keep unresolved details marked for independent audit.");
        }
    }
    add("replace", "Needs a better PDF", "Keep this paper on hold while I replace the source in Zotero.");
    add("open", paper.decision === "open" ? "Leave open" : "Reopen review", "Keep a note without a decision.");
    el("actions").hidden = !!paper.readonly;
    el("note").value = paper.note || "";
    el("status").textContent = "";
    updateAction();
}

function updateAction() {
    const choice = el("decision").elements.action.value;
    const request = choice === "retry" || choice === "accept";
    const immediate = canRetry && request;
    el("save").textContent = !immediate ? "Save decision"
        : choice === "accept" ? "Save and request audit" : "Save and request retry";
    el("policy").textContent = paper.readonly ? paper.note || "No further review needed."
        : immediate && paper.index_repair ? `${provider} will check the paper. Scholar will upload successful repairs for indexing. Notes stay local.`
        : immediate ? `This sends article content to ${provider}. Repairs and notes stay local.`
        : request ? "Saved locally for later processing. This action does not start a retry or index the paper."
        : "Decisions are saved locally. Zotero attachments stay unchanged.";
}

function dirty() {
    return paper && !paper.readonly && (el("note").value !== (paper.note || "")
        || el("decision").elements.action.value !== paper.decision);
}

function leave() {
    return !saving && (!dirty() || confirm("Discard unsaved changes for this paper?"));
}

function emptyQueue(query) {
    const clear = group === "human" && !query;
    el("clear").toggleAttribute("hidden", !clear);
    el("emptyTitle").textContent = query ? "No matching papers"
        : clear ? "Nothing needs your review" : "This queue is clear";
    el("emptyHint").textContent = query ? "Try a shorter title or clear the search."
        : clear ? "Papers appear here only when every applicable recovery step and an independent audit leave a question unresolved."
        : "Check another queue or refresh after the next import.";
    const summary = el("summary");
    summary.replaceChildren();
    for (const [key, label] of [["agent", "with the agent"], ["accepted", "with accepted uncertainty"]]) {
        const count = items.filter(item => item.group === key).length;
        if (!count) continue;
        const button = document.createElement("button");
        button.append(text("strong", count), (count === 1 ? "paper " : "papers ") + label + " →");
        button.onclick = () => { group = key; select(); };
        summary.append(button);
    }
    summary.hidden = !clear || !summary.childElementCount;
}

function select(id) {
    filter = el("search").value;
    const query = filter.trim().toLowerCase();
    shown = items.filter(item => item.group === group
        && (item.title + " " + item.doi).toLowerCase().includes(query));
    paper = shown.find(item => item.id === id) || shown[0];
    history.replaceState(null, "", location.pathname + (paper ? "#" + paper.id : ""));
    for (const button of queues) {
        const key = button.dataset.group;
        button.setAttribute("aria-pressed", key === group);
        button.querySelector("span").textContent = items.filter(item => item.group === key).length;
    }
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
    el("flag").replaceChildren(...paper.flags.map((flag, i) => text("option", [
        (i + 1) + "/" + paper.flags.length, flag.page ? "Page " + flag.page : "PDF scan", flag.kind, flag.block,
    ].filter(Boolean).join(" · "))));
    showRegion(0);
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
        if (saving || dirty()) return;
        if (result.refreshing && (items.length || !result.items.length)) return;
        const id = location.hash.slice(1);
        items = result.items;
        canRetry = result.can_retry;
        provider = result.provider || provider;
        group = items.find(item => item.id === id)?.group || group;
        select(id);
    } catch {
        error("Could not load the review. Check that the local companion is running and refresh.");
        if (!paper) el("emptyTitle").textContent = "Review unavailable";
    } finally {
        el("refresh").disabled = !!timer;
        el("refreshing").textContent = timer ? "Checking saved papers…" : "";
    }
}

el("decision").onsubmit = async event => {
    event.preventDefault();
    if (saving || !paper || paper.readonly) return;
    const { id, version } = paper;
    const decision = el("decision").elements.action.value;
    const note = el("note").value;
    error();
    saving = true;
    el("actions").disabled = true;
    el("status").textContent = "Saving…";
    try {
        const { item } = await request("decision", { id, version, decision, note });
        items[items.indexOf(paper)] = item;
        group = item.group;
        select(item.id);
        el("status").textContent = "Saved · " + labels[item.decision];
        el("status").scrollIntoView({block: "nearest"});
    } catch {
        el("status").textContent = "";
        error("Could not save this decision. Copy your note, refresh, and check for a newer version.");
    } finally {
        saving = false;
        el("actions").disabled = false;
    }
};

for (const button of queues) button.onclick = () => {
    if (!leave()) return;
    group = button.dataset.group;
    el("search").value = "";
    select();
};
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
window.onbeforeunload = event => {
    if (saving || dirty()) {
        event.preventDefault();
        event.returnValue = "";
    }
};
load();
