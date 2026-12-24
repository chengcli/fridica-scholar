"use strict";

const menuIDs = [];
let panelSource;
let session;
let activePanel;

function install() {}
function uninstall() {}

function onMainWindowLoad({ window }) {
    window.MozXULElement.insertFTLIfNeeded("fridica-scholar.ftl");
}

function onMainWindowUnload({ window }) {
    if (activePanel?.ownerGlobal === window) activePanel.close();
    window.document.querySelector('link[href="fridica-scholar.ftl"]')?.remove();
}

async function startup({ id, rootURI }) {
    Services.scriptloader.loadSubScriptWithOptions(rootURI + "scholar.js", {
        target: this, ignoreCache: true,
    });
    panelSource = await Zotero.File.getResourceAsync(rootURI + "panel.xhtml");
    for (const window of Zotero.getMainWindows()) onMainWindowLoad({ window });
    for (const [target, l10nID] of [
        ["main/menubar/tools", "fridica-scholar-browse"],
        ["main/library/item", "fridica-scholar-link"],
    ]) {
        const menuID = Zotero.MenuManager.registerMenu({
            menuID: l10nID, pluginID: id, target,
            menus: [{
                menuType: "menuitem", l10nID,
                onShowing(event, context) {
                    if (context.items) context.setVisible(context.items.some(isPaper));
                },
                onCommand(event) {
                    const window = event.target.ownerGlobal;
                    try {
                        openPanel(window);
                    }
                    catch (error) {
                        window.alert(error.message);
                    }
                },
            }],
        });
        if (menuID) menuIDs.push(menuID);
    }
}

function shutdown() {
    for (const id of menuIDs) Zotero.MenuManager.unregisterMenu(id);
    for (const window of Zotero.getMainWindows()) onMainWindowUnload({ window });
    session = null;
}

function openPanel(window) {
    if (activePanel?.open) return activePanel.ownerGlobal.focus();
    const pane = window.ZoteroPane;
    const libraries = pane.getSelectedLibraryIDs?.() ?? [pane.getSelectedLibraryID()];
    if (libraries.length !== 1) throw new Error("Choose a single library in Zotero.");
    const [libraryID] = libraries;
    const library = libraryName(libraryID);
    const items = pane.getSelectedItems().filter(item => item.libraryID === libraryID && isPaper(item));
    const doc = window.document;
    const template = new DOMParser().parseFromString(panelSource, "application/xhtml+xml");
    const panel = doc.importNode(template.documentElement, true);
    const field = name => panel.querySelector("#fs-" + name);
    const element = (tag, text) => {
        const node = doc.createElementNS("http://www.w3.org/1999/xhtml", tag);
        node.textContent = text;
        return node;
    };
    const controller = new window.AbortController();
    const signal = () => window.AbortSignal.any([controller.signal, window.AbortSignal.timeout(30000)]);
    const request = (method, path, body) => session.request(method, path, body, signal());
    let papers = [];
    let authors = [];
    let draft;
    let offset = 0;
    let localIDs = [];
    const selected = new Set();

    async function run(action) {
        field("controls").disabled = true;
        field("status").className = "";
        field("status").textContent = "Working…";
        try {
            field("status").textContent = await action() || "";
        }
        catch (error) {
            field("status").className = "error";
            field("status").textContent = error.message;
        }
        finally {
            field("controls").disabled = false;
        }
    }

    function button(name, action) {
        field(name).onclick = () => run(action);
    }

    function updateActions() {
        field("link").disabled = field("unlink").disabled = !(papers.length && selected.size);
        field("edit").disabled = selected.size !== 1;
        field("results").hidden = true;
        field("other").disabled = !!(field("collection").value || field("tag").value.trim());
        if (field("other").disabled) field("other").checked = false;
    }

    function renderAuthors() {
        const list = field("authors");
        const search = field("search").value.trim().toLowerCase();
        list.replaceChildren();
        for (const author of authors) {
            const checked = selected.has(author.id);
            const terms = [author.name, author.orcid, author.id, ...author.aliases];
            if (!checked && !terms.join(" ").toLowerCase().includes(search)) continue;
            const label = element("label", "");
            const checkbox = element("input", "");
            checkbox.type = "checkbox";
            checkbox.checked = checked;
            checkbox.onchange = () => {
                if (checkbox.checked) selected.add(author.id);
                else selected.delete(author.id);
                updateActions();
            };
            label.title = author.id;
            label.append(checkbox, author.name + " · " + (author.orcid || author.id.slice(0, 8)));
            list.append(label);
        }
        if (!list.childElementCount) list.textContent = "No matching authors";
        updateActions();
    }

    function labelFor(paper) {
        const names = paper.authors.filter(a => a.status === "confirmed").map(a => a.name);
        return [paper.title, paper.year, ...names].filter(Boolean).join(" · ");
    }

    function renderSelection() {
        const labels = papers.length ? papers.map(labelFor) : items.map(i => i.getField("title", false, true));
        field("papers").replaceChildren(...labels.map(title => element("li", title)));
        field("papers").hidden = !items.length;
        field("count").textContent = papers.length ? papers.length + " synced papers and their authors"
            : items.length ? items.length + " selected items" : "Select regular items in Zotero to link authors.";
        field("sync").disabled = !items.length;
        updateActions();
    }

    async function sync() {
        papers = [];
        try {
            if (libraryName(libraryID) !== library) throw new Error("Library changed. Reopen Scholar.");
            papers = await syncSelection(request, items, payload => window.confirm(
                payload.title + " (" + payload.external.key + ")\n\n"
                + "Scholar has different collections or tags at the same Zotero version and time. "
                + "Replace Scholar's saved collections and tags with this Zotero copy?"
            ));
        }
        finally {
            renderSelection();
        }
    }

    async function editLinks(status) {
        const verb = status === "confirmed" ? "Link" : "Unlink";
        if (!window.confirm(verb + " " + selected.size + " author(s) on " + papers.length + " paper(s)?")) return;
        try {
            await changeLinks(request, papers, selected, status);
        }
        catch (error) {
            papers = [];
            throw new Error(error.message + " Earlier changes may have applied. Sync before continuing.");
        }
        finally {
            renderSelection();
        }
    }

    async function select(ids) {
        if (!await pane.selectItems(ids, { inLibraryRoot: true })) {
            throw new Error("Zotero could not select these items. Refresh the results.");
        }
        panel.close();
    }

    async function browse(start) {
        if (field("from").validity.badInput || field("to").validity.badInput) {
            throw new Error("Enter valid years.");
        }
        const filter = paperFilter(libraryID, [...selected], {
            match: field("match").value, collection: field("collection").value,
            tag: field("tag").value.trim(), from: field("from").value, to: field("to").value,
            includeOther: field("other").checked,
        });
        const pageSize = 50;
        const results = await request("POST", "papers/query", {
            ...filter, limit: pageSize + 1, offset: start,
        });
        field("results").hidden = true;
        field("local").replaceChildren();
        field("external").replaceChildren();
        localIDs = [];
        for (const paper of results.slice(0, pageSize)) {
            const ids = await localItemIDs(libraryID, paper, filter);
            const row = element("li", "");
            if (ids.length) {
                const link = element("button", labelFor(paper));
                link.onclick = () => run(() => select(ids));
                localIDs.push(...ids);
                row.append(link);
                field("local").append(row);
            }
            else {
                row.textContent = [labelFor(paper), paper.doi || paper.arxiv_id || paper.bibcode].filter(Boolean).join(" · ");
                field("external").append(row);
            }
        }
        for (const list of [field("local"), field("external")]) {
            if (!list.childElementCount) list.textContent = "No matches on this page";
        }
        offset = start;
        field("previous").disabled = !offset;
        field("next").disabled = results.length <= pageSize;
        field("page").textContent = "Page " + (1 + offset / pageSize);
        field("select").disabled = !localIDs.length;
        field("results").hidden = false;
        field("previous").onclick = () => run(() => browse(offset - pageSize));
        field("next").onclick = () => run(() => browse(offset + pageSize));
    }

    function showSession() {
        field("login").hidden = !!session;
        field("session").hidden = !session;
        field("endpoint").textContent = session?.server || "";
        field("workspace").hidden = !session;
        renderAuthors();
    }

    async function refresh() {
        authors = await request("GET", "authors");
        field("profile").hidden = true;
        for (const id of selected) {
            if (!authors.some(a => a.id === id)) selected.delete(id);
        }
        renderAuthors();
    }

    button("connect", async () => {
        const client = connectScholar(field("server").value, field("token").value);
        field("token").value = "";
        authors = await client.request("GET", "authors", undefined, signal());
        if (controller.signal.aborted) return;
        session = client;
        showSession();
    });
    button("disconnect", () => { session = null; panel.close(); });
    button("refresh", refresh);
    button("clear", () => {
        selected.clear();
        field("search").value = "";
        renderAuthors();
    });
    function editProfile(author) {
        draft = author || { id: crypto.randomUUID() };
        field("profile").hidden = false;
        field("profile-heading").textContent = author ? "Edit " + author.name : "Create author";
        field("name").value = author?.name || "";
        field("orcid").value = author?.orcid || "";
        field("aliases").value = author?.aliases.join("\n") || "";
    }
    button("create", () => editProfile());
    button("edit", () => editProfile(authors.find(author => selected.has(author.id))));
    button("cancel", () => { field("profile").hidden = true; });
    button("save", async () => {
        const author = await saveAuthor(request, draft, field("name").value,
            field("orcid").value, field("aliases").value);
        authors = [author, ...authors.filter(a => a.id !== author.id)];
        selected.add(author.id);
        field("profile").hidden = true;
        for (const paper of papers) {
            const link = paper.authors.find(a => a.id === author.id);
            if (link) link.name = author.name;
        }
        renderSelection();
        renderAuthors();
    });
    button("sync", sync);
    button("link", () => editLinks("confirmed"));
    button("unlink", () => editLinks("unlinked"));
    button("browse", () => browse(0));
    button("select", () => select(localIDs));
    field("close").onclick = () => panel.close();
    field("search").oninput = renderAuthors;
    for (const name of ["match", "collection", "tag", "from", "to", "other"]) {
        field(name).oninput = updateActions;
    }
    field("library").textContent = Zotero.Libraries.get(libraryID).name + " · " + library;
    for (const collection of Zotero.Collections.getByLibrary(libraryID, true)) {
        const option = element("option", "› ".repeat(collection.level) + collection.name);
        option.value = collection.key;
        field("collection").append(option);
    }
    renderSelection();
    showSession();
    panel.addEventListener("close", () => {
        controller.abort();
        panel.remove();
        if (activePanel === panel) activePanel = null;
    }, { once: true });
    doc.documentElement.append(panel);
    panel.showModal();
    activePanel = panel;
    if (session) run(refresh);
}
