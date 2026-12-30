"use strict";

const menuIDs = [];
let panelSource;
let session;
let activePanel;
let stopTagUpdates;
let refreshBatchProgress;

function install() {}
function uninstall() {}

function onMainWindowLoad({ window }) {
    window.MozXULElement.insertFTLIfNeeded("fridica-scholar.ftl");
}

function onMainWindowUnload({ window }) {
    if (activePanel?.ownerGlobal === window) activePanel.close();
    window.document.querySelector('link[href="fridica-scholar.ftl"]')?.remove();
}

function watchPDFTags() {
    const { setInterval, clearInterval } = ChromeUtils.importESModule("resource://gre/modules/Timer.sys.mjs");
    const signal = { aborted: false };
    let pending = false;
    async function poll() {
        if (pending || signal.aborted) return;
        pending = true;
        try {
            await applyPDFTags(signal);
            if (!signal.aborted) await refreshBatchProgress?.();
        }
        catch {
            // The profile or job directory may not be available during startup.
        }
        finally {
            pending = false;
        }
    }
    const timer = setInterval(poll, 5000);
    poll();
    return () => {
        signal.aborted = true;
        clearInterval(timer);
    };
}

async function startup({ id, rootURI }) {
    for (const script of ["pdf-match.js", "scholar.js"]) {
        Services.scriptloader.loadSubScriptWithOptions(rootURI + script, {
            target: this, ignoreCache: true,
        });
    }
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
    stopTagUpdates = watchPDFTags();
}

function shutdown() {
    stopTagUpdates?.();
    refreshBatchProgress = null;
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
    const collections = pane.getSelectedCollections?.() ?? [pane.getSelectedCollection?.()].filter(Boolean);
    const collection = collections.length === 1 && collections[0].libraryID === libraryID
        ? collections[0] : null;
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
    const signal = (ms = 30000) => window.AbortSignal.any([controller.signal, window.AbortSignal.timeout(ms)]);
    const request = (method, path, body) => session.request(method, path, body,
        signal(path === "papers/resolve-doi" ? 165000 : undefined));
    let papers = [];
    let authors = [];
    let labelsByID = new Map();
    let draft;
    let offset = 0;
    let localIDs = [];
    const selected = new Set();

    function showProgress(name, label, count, total) {
        const bar = field(name + "-bar");
        bar.max = total;
        bar.value = count;
        const caption = field(name + "-label");
        const text = label + " " + count + " of " + total;
        if (caption.textContent !== text) caption.textContent = text;
        field(name + "-progress").hidden = false;
    }

    function workProgress(label, total) {
        const update = count => showProgress("work", label + " ·", count, total);
        update(0);
        return update;
    }

    let progressRequest = 0;
    async function refreshIndex() {
        const id = ++progressRequest;
        const progress = await latestBatchProgress(controller.signal).catch(() => null);
        if (controller.signal.aborted || id !== progressRequest) return;
        if (progress) showProgress("index", "Latest batch · Indexed", progress.indexed, progress.total);
        else field("index-progress").hidden = true;
    }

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
            field("work-progress").hidden = true;
            field("controls").disabled = false;
        }
    }

    function button(name, action) {
        field(name).onclick = () => run(action);
    }

    function checkedAuthor() {
        return selected.size === 1 ? authors.find(author => selected.has(author.id)) : null;
    }

    function setAuthors(profiles) {
        authors = profiles;
        labelsByID = authorLabels(profiles);
    }

    function showDetails(view = null) {
        field("detail").replaceChildren();
        field("detail").hidden = field("hide").hidden = !view;
        for (const id of ["review", "timeline", "profile"]) {
            field(id).setAttribute("aria-pressed", String(id === view));
        }
    }

    function updateActions() {
        const personal = !!session?.libraryID;
        field("link").disabled = field("unlink").disabled = personal || !(papers.length && selected.size);
        field("edit").disabled = personal || selected.size !== 1;
        field("results").hidden = true;
        field("other").disabled = !!(field("collection").value || field("tag").value.trim());
        if (field("other").disabled) field("other").checked = false;
        const author = checkedAuthor();
        field("research-actions").hidden = personal || !author;
        field("person").textContent = author
            ? authorIdentity(author)
            : "Check one author for suggestions, a timeline and a profile";
        showDetails();
    }

    function renderAuthors() {
        const list = field("authors");
        const search = field("search").value.trim().toLowerCase();
        list.replaceChildren();
        for (const author of authors) {
            const checked = selected.has(author.id);
            const terms = [author.name, author.orcid, author.openalex_id, author.id, ...(author.aliases ?? [])];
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
            label.title = authorIdentity(author);
            label.append(checkbox, labelsByID.get(author.id).label);
            list.append(label);
        }
        if (!list.childElementCount) list.textContent = "No matching authors";
        updateActions();
    }

    function labelFor(paper) {
        const names = paper.authors.filter(a => a.status === "confirmed")
            .map(a => labelsByID.get(a.id)?.byline ?? authorIdentity(a));
        return [paper.title, paper.year, ...names].filter(Boolean).join(" · ");
    }

    function renderSelection() {
        const labels = papers.length ? papers.map(labelFor) : items.map(i => i.getField("title", false, true));
        field("papers").replaceChildren(...labels.map(title => element("li", title)));
        field("papers").hidden = !items.length;
        field("count").textContent = papers.length ? papers.length + " synced papers and their authors"
            : items.length ? items.length + " selected items" : "Select regular items in Zotero to sync.";
        field("sync").disabled = !items.length || !!session?.readOnly;
        updateActions();
    }

    function syncItems(parents, onSynced, choices) {
        if (libraryName(libraryID) !== library) throw new Error("Library changed. Reopen Scholar.");
        return syncSelection(request, parents, payload => window.confirm(
            payload.title + " (" + payload.external.key + ")\n\n"
            + "Scholar has different collections or tags at the same Zotero version and time. "
            + "Replace Scholar's saved collections and tags with this Zotero copy?"
        ), onSynced, choices, !!session?.libraryID);
    }

    async function sync() {
        papers = [];
        try {
            papers = await syncItems(items);
        }
        finally {
            renderSelection();
        }
    }

    const selectedPDFs = new Set();
    let collectionBatch = false;
    function updateExportActions() {
        field("export").disabled = !session || session.readOnly || !selectedPDFs.size;
        field("export-local").hidden = !!session;
        field("export-local").disabled = !selectedPDFs.size;
    }

    function closeExport() {
        field("pdf-export").hidden = true;
        field("pdfs").replaceChildren();
        field("skipped").hidden = true;
        field("skipped").replaceChildren();
        selectedPDFs.clear();
        collectionBatch = false;
        updateExportActions();
    }

    async function choosePDFs(wholeCollection = false) {
        closeExport();
        field("jobs").hidden = true;
        field("jobs").value = "";
        field("batch-info").hidden = true;
        field("batch").value = "";
        const parents = wholeCollection ? collection.getChildItems().filter(isPaper) : items;
        if (!parents.length) return "No papers in this collection.";
        const skipped = field("skipped");
        let skippedCount = 0;
        const scans = [];
        const choices = await pdfChoices(parents, library, controller.signal, (item, reason) => {
            skippedCount++;
            skipped.append(element("li", (item.getField("title") || item.key) + " — " + reason));
        }, workProgress("Checking PDFs", parents.length), session ? request : null,
        (item, warnings) => scans.push({ item, warnings }));
        if (controller.signal.aborted) return;
        const scan = await savePDFScan(library, scans, controller.signal).catch(() => ({ saved: false }));
        if (controller.signal.aborted) return;
        collectionBatch = wholeCollection;
        skipped.hidden = !skippedCount;
        field("pdfs").hidden = !choices.length;
        for (const pdf of choices) {
            const label = element("label", "");
            const checkbox = element("input", "");
            checkbox.type = "checkbox";
            const indexed = pdf.parent.getTags().some(t => t.tag === "Indexed");
            // A tag on another user's Zotero copy cannot confirm access here.
            checkbox.checked = !(collectionBatch && indexed && !session?.libraryID);
            if (checkbox.checked) selectedPDFs.add(pdf);
            checkbox.onchange = () => {
                if (checkbox.checked) selectedPDFs.add(pdf);
                else selectedPDFs.delete(pdf);
                updateExportActions();
            };
            label.append(checkbox, pdf.label + " · Matched by " + pdf.match
                + " on PDF page " + pdf.matchPage
                + (pdf.pageRange ? " · Only pages " + pdf.pageRange.first + "–"
                    + pdf.pageRange.last + " of " + pdf.pageRange.total : "")
                + (indexed ? " · Indexed" : ""));
            field("pdfs").append(label);
        }
        updateExportActions();
        field("pdf-export").hidden = false;
        const scope = collectionBatch ? collection.name : "Selection";
        return scope + " — " + choices.length + " matched, " + skippedCount + " skipped."
            + (session?.libraryID ? " Scholar checks access to each selected index after sync."
                : collectionBatch ? " Indexed papers start unchecked." : "")
            + (scan.updated ? " Run fridica-scholar review to see the updated warnings." : "")
            + (scan.saved ? "" : " Some PDF review findings could not be saved.");
    }

    async function exportSelection(localOnly = false) {
        if (controller.signal.aborted || !selectedPDFs.size) return;
        if (!localOnly && !session) return "Connect to Scholar to sync parent papers before export.";
        let choices = [...selectedPDFs];
        const personal = !localOnly && !!session?.libraryID;
        const batch = collectionBatch || choices.length > 1;
        let reuseSummary = "";
        const message = localOnly
            ? "Export local copies only? Parent metadata will not sync. Connect and use Sync selection before importing."
            : "Sync parent metadata for the checked PDFs to " + session.server
                + ", including authors, identifiers, collections and tags?";
        const preview = personal
            ? "Check for authorized indexes first. Scholar adds Indexed to matching items already ready. Copy up to "
            : "Copy ";
        if (!window.confirm(message + "\n\n" + preview + choices.length + " PDF(s) and their Zotero keys "
            + "to private jobs in this profile? The PDFs stay local until you run the companion. "
            + "Scholar adds Indexed after the database confirms embedding.")) return;

        const parents = [];
        if (!localOnly) {
            for (const pdf of choices) {
                parents.push(await checkedPDFParent(pdf, controller.signal));
            }
            // Register every checked parent before the companion can see any new jobs.
            // Keep the selection for author linking independent of the checked PDFs.
            try {
                const progress = workProgress("Syncing metadata", parents.length);
                await syncItems(parents, (count, paper) => {
                    choices[count - 1] = bindPDFPaper(choices[count - 1], paper, personal);
                    progress(count);
                }, choices);
                if (personal) {
                    const { pending, reused, untagged } = await planLibraryPDFs(
                        request, choices, controller.signal, workProgress("Checking indexes", choices.length)
                    );
                    choices = pending;
                    if (reused) reuseSummary = "Reused the index for " + reused + " item(s). "
                        + (untagged ? "Could not save Indexed on " + untagged + " item(s). " : "");
                }
            }
            catch (error) {
                throw new Error(error.message + " No PDF jobs created. Earlier metadata changes may have been saved.");
            }
        }
        if (controller.signal.aborted) return;
        if (!choices.length) {
            closeExport();
            return reuseSummary + "No PDF jobs or companion run needed.";
        }
        const folder = pdfJobsFolder();
        await IOUtils.makeDirectory(folder, { ignoreExisting: true, permissions: 0o700 });
        if (Zotero.File.pathToFile(folder).isSymlink()) throw new Error("Invalid Scholar jobs folder.");
        const { jobs, manifest } = await exportPDFs(choices, folder, controller.signal,
            batch, workProgress("Exporting PDFs", choices.length));
        closeExport();
        field("jobs").value = jobs.join("\n");
        field("jobs").hidden = false;
        if (manifest) {
            field("batch-info").hidden = false;
            field("batch").value = manifest;
            await refreshIndex();
        }
        if (localOnly) return "Exported " + jobs.length + " local PDF job(s) without syncing metadata. "
            + "Connect and use Sync selection for the parent papers before importing.";
        return reuseSummary + "Synced " + parents.length + " parent item(s) and exported " + jobs.length
            + " local PDF job(s). If you consent to sharing the PDF "
            + "with your Codex provider, run fridica-scholar import "
            + (manifest ? '--batch "<batch path>" ' : '"<job path>" ') + "--allow-provider.";
    }

    async function editLinks(status) {
        const verb = status === "confirmed" ? "Link" : "Unlink";
        const people = authors.filter(author => selected.has(author.id));
        if (people.length !== selected.size) throw new Error("Refresh authors before changing links.");
        if (!window.confirm(verb + " " + people.length + " author(s) on " + papers.length + " paper(s)?\n\n"
            + people.map(authorIdentity).join("\n"))) return;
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

    function actionButton(label, action) {
        const node = element("button", label);
        node.onclick = () => run(action);
        return node;
    }

    function paperHeading(paper) {
        const row = element("div", "");
        row.className = "row";
        const title = element("strong", paper.title);
        title.className = "grow";
        row.append(title);
        if (paper.external_items.some(copy => copy.manager === "zotero" && copy.library === library)) {
            row.append(actionButton("Select in Zotero", async () => {
                const ids = await localItemIDs(libraryID, paper);
                if (!ids.length) throw new Error("This item is unavailable locally.");
                await select(ids);
            }));
        }
        else {
            const external = element("span", "Outside this library");
            external.className = "muted";
            row.append(external);
        }
        return row;
    }

    function paperMetadata(paper) {
        return element("p", [paper.year, paper.journal, paper.doi || paper.arxiv_id
            || paper.bibcode || paper.openalex_id || paper.id].filter(Boolean).join(" · "));
    }

    async function review(author, openalexID) {
        showDetails();
        const suggestions = await request("GET", "authors/" + encodeURIComponent(author.id) + "/suggestions");
        showDetails("review");
        const detail = field("detail");
        if (openalexID) {
            detail.append(element("p", "OpenAlex returned " + openalexID + ". "
                + (author.openalex_id === openalexID ? "This matches the saved ID."
                    : "Verify this identity before saving it with Edit checked author.")));
        }
        detail.append(element("h3", suggestions.length
            ? "Suggested papers (" + suggestions.length + ")" : "No pending suggestions"));
        for (const suggestion of suggestions) {
            const { paper, score, source, evidence } = suggestion;
            const card = element("section", "");
            const decide = async status => {
                const link = await reviewSuggestion(request, author, suggestion, status, text => window.confirm(text));
                if (!link) return;
                const synced = papers.find(item => item.id === paper.id);
                if (synced) updateLink(synced, link);
                renderSelection();
                await review(author, openalexID);
                return (status === "confirmed" ? "Confirmed " : "Rejected ") + paper.title;
            };
            const actions = element("div", "");
            actions.className = "row";
            const origin = element("span", sourceLabel(source) + (score == null ? "" : " · Score " + score));
            origin.className = "grow";
            actions.append(origin, actionButton("Confirm", () => decide("confirmed")),
                actionButton("Reject", () => decide("rejected")));
            card.append(paperHeading(paper), paperMetadata(paper), element("p", evidence), actions);
            detail.append(card);
        }
    }

    async function discover(provider) {
        const author = checkedAuthor();
        const result = await discoverPapers(request, author, provider, text => window.confirm(text));
        if (!result) return;
        await review(author, result.openalex_id);
        return "Scanned " + result.scanned + " · Suggested " + result.suggested + " · Skipped " + result.skipped;
    }

    async function trajectory() {
        const author = checkedAuthor();
        showDetails();
        const data = await request("GET", "authors/" + encodeURIComponent(author.id) + "/trajectory");
        showDetails("timeline");
        const detail = field("detail");
        detail.append(element("h3", data.papers.length + " confirmed papers · "
            + data.collaborators.length + " confirmed collaborators"));
        if (data.affiliations.length) {
            const history = element("section", "");
            history.append(element("h3", "Documented affiliations"));
            for (const record of data.affiliations) {
                const dates = record.start_year + (record.end_year ? "–" + record.end_year : " (end unknown)");
                history.append(element("p", [dates, record.institution, record.department, record.research_group,
                    record.evidence].filter(Boolean).join(" · ")));
            }
            detail.append(history);
        }
        if (data.collaborators.length) {
            const list = element("details", "");
            list.append(element("summary", "Collaborators and joint papers"));
            const titles = new Map(data.papers.map(paper => [paper.id, paper.title]));
            for (const person of data.collaborators) {
                const row = element("details", "");
                const label = labelsByID.get(person.id)?.label ?? authorIdentity(person);
                const heading = element("summary", label + " · " + person.count);
                heading.title = authorIdentity(person);
                row.append(heading);
                for (const id of person.paper_ids) row.append(element("p", titles.get(id) || id));
                list.append(row);
            }
            detail.append(list);
        }
        const years = new Map(data.years.map(year => [year.year, year]));
        let currentYear;
        for (const paper of data.papers) {
            const section = element("section", "");
            if (currentYear !== paper.year) {
                currentYear = paper.year;
                const topics = years.get(currentYear)?.new_topics || [];
                const label = element("p", (currentYear || "Undated")
                    + (topics.length ? " · First seen in this timeline — " + topics.join(", ") : ""));
                label.className = "year";
                section.append(label);
            }
            section.append(paperHeading(paper), paperMetadata(paper));
            if (paper.topics.length) section.append(element("p", "Topics — " + paper.topics.join(", ")));
            if (paper.reported_affiliations.length) {
                section.append(element("p", "Reported on this paper — " + paper.reported_affiliations.join(", ")));
            }
            detail.append(section);
        }
    }

    async function profile() {
        const author = checkedAuthor();
        showDetails();
        const data = await request("GET", "authors/" + encodeURIComponent(author.id) + "/profile");
        showDetails("profile");
        for (const part of profileOutline(data)) {
            const section = element("section", "");
            section.append(element("h3", part.heading));
            for (const line of part.lines) section.append(element("p", line));
            field("detail").append(section);
        }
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
                row.textContent = [labelFor(paper), paper.doi || paper.arxiv_id || paper.bibcode
                    || paper.openalex_id].filter(Boolean).join(" · ");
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
        const personal = !!session?.libraryID;
        const readOnly = !!session?.readOnly;
        field("doi-info").hidden = !session;
        field("login").hidden = !!session;
        field("session").hidden = !session;
        field("endpoint").textContent = personal
            ? session.server + " · Private library" + (readOnly ? " · Read only" : "")
            : session?.server || "";
        field("workspace").hidden = !session;
        for (const id of ["create", "edit", "link", "unlink", "review", "timeline", "profile", "scan", "discover", "save"]) {
            field(id).hidden = field(id).disabled = personal;
        }
        field("research").hidden = personal;
        field("sync-hint").textContent = personal
            ? "Your collection keys and tags are private. Confirmed authors come from the shared catalogue."
            : "Author links apply to every synced paper here.";
        field("sync").disabled = !items.length || readOnly;
        field("choose-pdfs").disabled = field("collection-pdfs").disabled = readOnly;
        updateExportActions();
        renderAuthors();
    }

    async function refresh() {
        setAuthors(await request("GET", "authors"));
        field("profile").hidden = true;
        for (const id of selected) {
            if (!authors.some(a => a.id === id)) selected.delete(id);
        }
        renderAuthors();
        renderSelection();
    }

    button("connect", async () => {
        const client = connectScholar(field("server").value, field("token").value);
        field("token").value = "";
        const health = await client.request("GET", "health", undefined, signal());
        if (health?.status !== "ok") throw new Error("Scholar is unavailable.");
        if ("library_id" in health) {
            const me = await client.request("GET", "library/me", undefined, signal());
            if (!pdfJobUUID(health.library_id) || health.library_id !== me?.library_id
                || typeof me.write !== "boolean") {
                throw new Error("Scholar could not confirm your private library. Reconnect to continue.");
            }
            client.libraryID = me.library_id;
            client.readOnly = !me.write;
        }
        setAuthors(await client.request("GET", "authors", undefined, signal()));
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
        field("profile-heading").textContent = author ? "Edit " + authorIdentity(author) : "Create author";
        field("name").value = author?.name || "";
        field("orcid").value = author?.orcid || "";
        field("openalex").value = author?.openalex_id || "";
        field("aliases").value = author?.aliases.join("\n") || "";
    }
    button("create", () => editProfile());
    button("edit", () => editProfile(authors.find(author => selected.has(author.id))));
    button("cancel", () => { field("profile").hidden = true; });
    button("save", async () => {
        const author = await saveAuthor(request, draft, field("name").value,
            field("orcid").value, field("aliases").value, field("openalex").value);
        setAuthors([author, ...authors.filter(a => a.id !== author.id)]);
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
    field("choose-pdfs").hidden = !items.length;
    button("choose-pdfs", choosePDFs);
    if (collection) {
        field("collection-pdfs").hidden = false;
        field("collection-pdfs").textContent = "Batch export “" + collection.name + "”…";
        button("collection-pdfs", () => choosePDFs(true));
    }
    button("cancel-export", closeExport);
    button("export", exportSelection);
    button("export-local", () => exportSelection(true));
    button("link", () => editLinks("confirmed"));
    button("unlink", () => editLinks("unlinked"));
    button("review", () => review(checkedAuthor()));
    button("scan", () => discover("local"));
    button("discover", () => discover("openalex"));
    button("timeline", trajectory);
    button("profile", profile);
    button("hide", () => showDetails());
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
        if (activePanel === panel) {
            activePanel = null;
            refreshBatchProgress = null;
        }
    }, { once: true });
    doc.documentElement.append(panel);
    panel.showModal();
    activePanel = panel;
    refreshBatchProgress = refreshIndex;
    refreshIndex();
    if (session) run(refresh);
}
