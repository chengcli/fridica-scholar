"use strict";
const $ = id => document.getElementById(id);
function node(tag, text, cls) {
    const n = document.createElement(tag);
    if (text != null) n.textContent = text;
    if (cls) n.className = cls;
    return n;
}
async function api(path, data, signal) {
    const response = await fetch("./" + path, data ? {
        signal, method: "POST", headers: {"Content-Type":"application/json"}, body: JSON.stringify(data)
    } : {});
    if (!response.ok) {
        throw Error(({403:"Access is unavailable for this collection.",409:"This article changed. Search again to see the new revision.",
            429:"Search is busy. Try again shortly.",404:"The source is no longer available."})[response.status] ||
            "Scholar could not complete that request. Check the connection and retry.");
    }
    return path === "figure" ? response.blob() : response.json();
}
let state, ranking, question, offset=0, serial=0, timer, dash, stage="", start=0;
const size=10;
function change() {
    const dashboard = location.hash === "#dashboard" && state.dashboard;
    const results = (location.hash === "#results" || location.hash.startsWith("#results/")) && question;
    document.body.className = dashboard ? "work" : results ? "reading" : "home";
    $("dashboard").hidden = !dashboard;
    $("results").hidden = !results || !ranking;
    $("message").hidden = !results;
    document.title = dashboard ? "Scholar · Processing" : "Scholar · Search";
    document.querySelector("nav").hidden = !state.dashboard;
    const link=document.querySelector("nav a");
    link.href=dashboard ? (question ? "#results"+(facet?"/"+facet.id:"") : "#home") : "#dashboard";
    link.textContent=dashboard ? "Search ↗" : "Dashboard ↗";
    clearTimeout(timer);
    if (dashboard) update();
    if (results && ranking) focusResults(location.hash.slice("#results/".length));
    if (!dashboard && !results) $("q").focus();
}
function highlight(container, text) {
    const words = new Set(question.toLowerCase().match(/[\p{L}\d]{4,}/gu) || []);
    let cursor=0;
    for (const m of text.matchAll(/[\p{L}\d]+/gu)) {
        if (!words.has(m[0].toLowerCase())) continue;
        container.append(text.slice(cursor,m.index),node("mark",m[0]));
        cursor=m.index+m[0].length;
    }
    container.append(text.slice(cursor));
}
function table(data) {
    const grid=node("table");
    const cells=[...data.cells].sort((a,b)=>a.row-b.row || a.column-b.column);
    let row, last;
    for (const c of cells) {
        if (c.row!==last) {row=node("tr");grid.append(row);last=c.row;}
        const td=node(c.role==="header" ? "th" : "td",c.text ?? "Unreadable");
        if (c.text==null) td.className="unknown";
        td.rowSpan=c.row_span || 1;
        td.colSpan=c.column_span || 1;
        row.append(td);
    }
    const wrap=node("div",null,"gridScroll");
    wrap.tabIndex=0;
    wrap.append(grid);
    return wrap;
}

let reading, activity, studyRequest, facet=null, visible=[], facets=new Map();
function stopReading() {
    activity?.abort();
    reading=null;
    $("passage").replaceChildren();
}
function doiURL(doi) {
    return "https://doi.org/"+doi.split("/").map(encodeURIComponent).join("/");
}
function external(text,url) {
    const a=node("a",text);
    a.href=url;
    a.target="_blank";
    a.rel="noopener noreferrer";
    return a;
}
function shorten(slot,text,limit,cls) {
    const p=node("p",null,cls);
    slot.append(p);
    if (text.length<=limit) return highlight(p,text);
    const words=question.toLowerCase().match(/[\p{L}\d]{4,}/gu)||[];
    const lower=text.toLowerCase();
    const start=words.map(w=>lower.indexOf(w)).filter(i=>i>=0).sort((a,b)=>a-b)[0]||0;
    let from=Math.max(0,Math.min(start-100,text.length-limit));
    let to=from+limit;
    if (from) from=1+text.lastIndexOf(" ",from) || from;
    if (to<text.length && text.lastIndexOf(" ",to)>from+limit/2) to=text.lastIndexOf(" ",to);
    const excerpt=(from?"…":"")+text.slice(from,to).trim()+(to<text.length?"…":"");
    highlight(p,excerpt);
    const label=cls==="caption" ? "Show full caption" : "Show full text";
    const more=node("button",label,"expand");
    more.setAttribute("aria-expanded","false");
    more.onclick=()=>{
        const expand=more.getAttribute("aria-expanded")==="false";
        p.replaceChildren();
        highlight(p,expand ? text : excerpt);
        more.textContent=expand ? "Show less" : label;
        more.setAttribute("aria-expanded",String(expand));
    };
    slot.append(more);
}
function renderBlock(slot,block,key,signal) {
    const kind=block.kind;
    const label=kind[0].toUpperCase()+kind.slice(1);
    slot.replaceChildren(node("div",label+" · p. "+block.page,"sourceLine"));
    if (block.uncertainty?.length) {
        slot.append(node("p",block.uncertainty.join(" · "),"uncertainty"));
    }
    if (block.text) shorten(slot,block.text,460,"transcript");
    if (kind==="figure") {
        const canvas=node("div","Loading figure…","figure");
        slot.append(canvas);
        if (block.show_figure) {
            api("figure",key,signal).then(blob=>{
                if (signal.aborted) return;
                const img=node("img");
                img.alt=block.caption || "Figure on page "+block.page;
                const src=URL.createObjectURL(blob);
                img.onload=img.onerror=()=>URL.revokeObjectURL(src);
                img.src=src;
                canvas.replaceChildren(img);
            }).catch(e=>{if (!signal.aborted) canvas.textContent=e.message;});
        } else canvas.textContent="Figure image unavailable.";
    }
    if (block.caption) shorten(slot,block.caption,260,"caption");
    if (block.cells) slot.append(table(block));
}
async function loadBlock(slot,region,signal) {
    const key=region.ticket ? {ticket:region.ticket} :
        {item:reading.hit.id,parse:region.parse,unit:region.unit,page:region.page};
    try {
        const block=await api("evidence",key,signal);
        if (!signal.aborted) renderBlock(slot,block,key,signal);
    } catch(e) {
        if (!signal.aborted) slot.replaceChildren(node("p",e.message,"hint"));
    }
}
function selectResult(hit,rank,card) {
    for (const el of $("hits").children) {
        el.classList.toggle("chosen",el===card);
        el.querySelector("button").setAttribute("aria-pressed",String(el===card));
    }
    stopReading();
    activity=new AbortController();
    reading={hit,rank};
    const reader=$("reader");
    reader.hidden=false;
    reader.scrollTop=0;
    $("rank").textContent="Evidence · Result "+rank;
    $("paper").textContent=hit.title;
    $("doi").hidden=!hit.doi;
    if (hit.doi) {
        $("doi").textContent=hit.doi+" ↗";
        $("doi").href=doiURL(hit.doi);
    }
    const controls=$("views"), passage=$("passage");
    controls.replaceChildren();
    controls.hidden=!hit.regions.length;
    if (!hit.regions.length) {
        passage.append(node("p",hit.stale ? "A new parse is awaiting indexing." :
            "No matching text, figure or table for this result.","hint"));
    }
    for (const region of hit.regions) {
        const slot=node("section","Loading excerpt…","excerpt");
        const link=node("button",region.kind[0].toUpperCase()+region.kind.slice(1)+" · "+region.page);
        link.dataset.view=region.kind;
        link.onclick=()=>{
            if (innerWidth<=760) slot.scrollIntoView({block:"start"});
            else reader.scrollTop+=slot.getBoundingClientRect().top-controls.getBoundingClientRect().bottom;
        };
        controls.append(link);
        passage.append(slot);
        loadBlock(slot,region,activity.signal);
    }
}

function buildIndex(hits) {
    facets=new Map();
    const groups={author:new Map(),byline:new Map(),journal:new Map()};
    function add(kind,key,name,entry,profile) {
        const group=groups[kind];
        if (!group.has(key)) {
            const id=kind+"/"+(profile?.id||group.size);
            const item={kind,id,name,profile,entries:[]};
            group.set(key,item);
            facets.set(id,item);
        }
        const item=group.get(key);
        if (item.entries.at(-1)!==entry) item.entries.push(entry);
        return item;
    }
    const entries=hits.map((hit,i)=>{
        const entry={hit,rank:i+1};
        entry.profiles=hit.profiles.map(p=>add("author",p.id,p.name,entry,p));
        entry.names=hit.authors.map(name=>add("byline",name,name,entry));
        if (hit.journal) entry.journal=add("journal",hit.journal_id||hit.journal,hit.journal,entry);
        return entry;
    });
    function list(parent,kind,label) {
        const items=[...groups[kind].values()].sort((a,b)=>b.entries.length-a.entries.length ||
            a.entries[0].rank-b.entries[0].rank);
        if (!items.length) return;
        const section=node("section");
        const labels=new Set(), duplicates=new Set();
        for (const item of items) {
            if (labels.has(item.name)) duplicates.add(item.name);
            labels.add(item.name);
        }
        section.append(node("h2",label));
        const more=node("details");
        more.append(node("summary","Show "+(items.length-6)+" more"));
        items.forEach((item,i)=>{
            const link=facetLink(item);
            if (duplicates.has(item.name)) {
                const extra=item.profile?.orcid || (item.kind==="author" ? item.profile.id.slice(0,8) :
                    item.entries[0].hit.journal_id?.slice(0,8) || "Title only");
                link.replaceChildren(node("span",item.name));
                link.firstChild.append(node("small",extra));
            }
            link.append(node("span",item.entries.length,"tally"));
            (i<6 ? section : more).append(link);
        });
        if (items.length>6) section.append(more);
        parent.append(section);
    }
    $("people").replaceChildren();
    $("journals").replaceChildren();
    list($("people"),"author","Indexed authors");
    if (!groups.author.size) list($("people"),"byline","Byline names");
    list($("journals"),"journal","Journals");
    return entries;
}
function facetLink(item) {
    const link=node("a",item.name);
    link.href="#results/"+item.id;
    if (item.profile?.orcid) link.title="ORCID "+item.profile.orcid;
    if (item.kind==="byline") link.title="Filter by printed name, including possible namesakes";
    return link;
}
async function study(item,offset,signal) {
    const panel=$("study");
    const status=node("p","Loading publications…","hint");
    panel.append(status);
    try {
        const page=await api("study",{author:item.profile.id,offset},signal);
        if (signal.aborted) return;
        status.remove();
        for (const paper of page.papers) {
            const work=node("div",null,"workLink");
            work.append(node("small",[paper.year||"Undated",paper.journal].filter(Boolean).join(" · ")));
            const match=visible.findIndex(e=>e.hit.id===paper.id);
            if (match>=0) {
                const button=node("button",paper.title,"pick");
                button.onclick=()=>{
                    offsetTo(match);
                    const card=$("hits").children[match%size];
                    card.querySelector(".pick").click();
                    if (innerWidth>760) card.scrollIntoView({block:"nearest"});
                };
                work.append(button);
            } else work.append(paper.doi ? external(paper.title+" ↗",doiURL(paper.doi)) : node("span",paper.title));
            panel.append(work);
        }
        if (!page.papers.length) panel.append(node("p","No confirmed publications available.","hint"));
        if (page.next!=null) {
            const more=node("button","More publications");
            more.onclick=()=>{more.remove();study(item,page.next,signal);};
            panel.append(more);
        }
    } catch(e) {if (!signal.aborted) status.textContent=e.message;}
}
const ROLES={undergraduate:"Undergraduate",masters:"Master's",doctoral:"PhD",postdoctoral:"Postdoc",
    faculty:"Faculty",research_staff:"Research staff",visiting:"Visiting",emeritus:"Emeritus",industry:"Industry"};
function years(p) {
    const from=p.start_year, to=p.end_year;
    if (from && to) return from===to ? String(from) : from+"–"+to;
    if (from) return p.current_as_of ? from+"–" : String(from);
    return to ? "–"+to : p.current_as_of ? "Current" : "Undated";
}
function role(p) {
    return [p.title || ROLES[p.kind], p.institution].filter(Boolean).join(" · ");
}
const MENTORING={doctoral_advisor:"PhD",doctoral_coadvisor:"PhD, co-advisor",masters_advisor:"master's",
    undergraduate_advisor:"undergraduate",postdoctoral_mentor:"postdoc"};
function trained(slot,label,links) {
    if (!links.length) return;
    const row=node("div",null,"post"), people=node("span");
    links.slice(0,4).forEach((link,i)=>{
        if (i) people.append(" · ");
        // A person in the current results can be selected. Others are a name.
        const listed=link.id && facets.get("author/"+link.id);
        const name=listed ? facetLink(listed) : node("span",link.name);
        const stage=[MENTORING[link.kind],link.year].filter(Boolean).join(" ");
        people.append(name," ("+stage+")");
        name.title=[link.institution,link.status==="accepted" ? "Accepted by a curator" :
            "Independent sources agree, awaiting review"].filter(Boolean).join(" · ");
    });
    if (links.length>4) people.append(" · "+(links.length-4)+" more");
    const reviewed=links.every(link=>link.status==="accepted");
    row.append(node("small",label),people,node("span",reviewed ? "✓" : "◦","mark"));
    slot.append(row);
}
async function career(item,slot,signal) {
    let card;
    try {card=await api("profile",{author:item.profile.id},signal);}
    catch(e) {return;}
    if (signal.aborted || !card) return;
    if (card.current) slot.append(node("p",role(card.current),"headline"));
    const parts=card.sections||[];
    const checked=parts.map(s=>s.checked_at).filter(Boolean).sort().pop();
    if (checked) slot.append(node("p","Checked "+checked.slice(0,7)+" · "+parts.filter(s=>s.state==="current").length+" of "+parts.length+" sections current","checked"));
    const others=card.identifiers.filter(i=>i.scheme!=="orcid" && i.status==="accepted");
    if (others.length) slot.append(node("p",others.map(i=>i.scheme.replace("_"," ")+" "+i.value).join(" · "),"hint"));
    if (card.positions.length) {
        slot.append(node("h4","Career"));
        for (const p of [...card.positions].reverse()) {
            const row=node("div",null,"post");
            const accepted=p.status==="accepted";
            const mark=node("span",accepted ? "✓" : "◦","mark");
            mark.title=accepted ? "Accepted by a curator" : "Independent sources agree, awaiting review";
            const what=node("span",role(p));
            what.title=[p.department,p.research_group].filter(Boolean).join(" · ");
            row.append(node("small",years(p)),what,mark);
            slot.append(row);
        }
    }
    const lineage=card.lineage||{mentors:[],trainees:[]};
    if (lineage.mentors.length || lineage.trainees.length) {
        slot.append(node("h4","Lineage"));
        trained(slot,"Mentors",lineage.mentors);
        trained(slot,"Students",lineage.trainees);
    }
    if (card.reported_institutions.length) {
        slot.append(node("h4","Printed on papers"));
        for (const r of card.reported_institutions.slice(0,5)) {
            const row=node("div",null,"post");
            const span=r.first_year ? (r.first_year===r.last_year ? r.first_year : r.first_year+"–"+r.last_year) : "Undated";
            row.append(node("small",String(span)),node("span",r.name),node("span",r.papers,"mark"));
            slot.append(row);
        }
        slot.append(node("p","Institutions on bylines. These are not employment dates.","hint"));
    }
}
function offsetTo(index) {
    const next=Math.floor(index/size)*size;
    if (next!==offset) {offset=next;render();}
}
function focusResults(key) {
    const next=facets.get(key)||null;
    if (next===facet && visible.length && $("hits").children.length) return;
    facet=next;
    studyRequest?.abort();
    const panel=$("study"), banner=$("selection");
    panel.replaceChildren();banner.replaceChildren();
    panel.hidden=!facet?.profile;
    banner.hidden=!facet;
    visible=facet ? facet.entries : ranking.entries;
    offset=0;
    if (facet) {
        const clear=node("a","All results ×");
        clear.href="#results";
        banner.append(node("b",facet.name),clear);
        if (facet.kind==="byline") banner.append(node("small","Printed name only · May include namesakes"));
        if (facet.profile) {
            panel.append(node("h2","Research history"),node("h3",facet.name));
            if (facet.profile.orcid) panel.append(external("ORCID "+facet.profile.orcid+" ↗","https://orcid.org/"+encodeURIComponent(facet.profile.orcid)));
            if (state.private) {
                const profile=node("div",null,"career");
                panel.append(profile,node("p","Confirmed papers in this library","hint"));
                studyRequest=new AbortController();
                career(facet,profile,studyRequest.signal);
                study(facet,0,studyRequest.signal);
            } else {
                for (const {hit} of [...visible].sort((a,b)=>(b.hit.year||0)-(a.hit.year||0)))
                    panel.append(node("p",(hit.year||"Undated")+" · "+hit.title));
            }
        }
    }
    for (const link of $("index").querySelectorAll("a[href^='#results/']")) {
        link.setAttribute("aria-current",String(link.hash==="#results/"+facet?.id));
    }
    $("index").scrollTop=0;
    render();
}
function links(parent,items) {
    items.forEach((item,i)=>{if(i) parent.append(", ");parent.append(facetLink(item));});
}
function render() {
    const {seconds,fallback,limit}=ranking;
    stopReading();
    $("hits").replaceChildren();
    $("reader").hidden=true;
    $("summary").textContent=(!facet && visible.length===limit ? "Top " : "")+visible.length+" results · "+seconds.toFixed(2)+" s";
    $("mode").textContent=fallback ? "Lexical fallback" : "Hybrid search";
    if (!visible.length) $("hits").append(node("p","No matching papers. Try a DOI or fewer terms."));
    visible.slice(offset,offset+size).forEach(({hit,rank,names,profiles,journal},i)=>{
        const card=node("article"),body=node("div"),title=node("h2");
        card.append(node("span",String(rank).padStart(2,"0"),"number"),body);
        const choose=node("button",hit.title,"pick");
        choose.setAttribute("aria-controls","reader");
        choose.setAttribute("aria-pressed","false");
        title.append(choose);
        const meta=node("p",null,"sub");
        if (profiles.length) {
            const verified=node("span",null,"confirmed");
            verified.title="Confirmed authors in the index";
            links(verified,profiles.slice(0,3));
            if (profiles.length>3) verified.append(" +"+(profiles.length-3));
            meta.append(verified);
        } else {
            links(meta,names.slice(0,3));
            if (names.length>3) meta.append(" et al.");
        }
        if (journal || hit.year) {
            if (names.length || profiles.length) meta.append(node("br"));
            if (journal) meta.append(facetLink(journal));
            if (hit.year) meta.append((journal?" · ":"")+hit.year);
        }
        body.append(title,meta);
        const details=node("details");
        details.append(node("summary",names.length ? "Byline & ranking" : "Ranking details"));
        if (names.length) {
            const all=node("p","Printed names · ");
            links(all,names);
            details.append(all);
        }
        if (profiles.length>3) {
            const all=node("p","Indexed authors · ");
            links(all,profiles);
            details.append(all);
        }
        details.append(node("small","Rank "+rank+" · "+hit.match_type+" · Fusion score "+hit.score.toFixed(5)));
        body.append(details);
        card.onclick=ev=>{
            if (ev.target.closest("details,a")) return;
            selectResult(hit,rank,card);
            if (window.matchMedia("(max-width:760px)").matches) $("reader").scrollIntoView({block:"start"});
        };
        $("hits").append(card);
        if (i===0) selectResult(hit,rank,card);
    });
    $("prev").disabled=!offset;
    $("next").disabled=offset+size>=visible.length;
    $("position").textContent=visible.length ? (offset+1)+"–"+Math.min(offset+size,visible.length)+" of "+visible.length : "";
    $("hits").scrollTop=0;
}

$("search").onsubmit=async ev=>{
    ev.preventDefault();
    const query=$("q").value.trim();
    if (!query || !state) return;
    const n=++serial;
    stopReading();
    studyRequest?.abort();
    question=query;ranking=null;offset=0;facet=null;visible=[];
    location.hash="results";
    change();
    $("message").textContent="Searching the library…";
    try {
        const response=await api("search",{query});
        if (n!==serial) return;
        ranking=response;
        ranking.entries=buildIndex(response.hits);
        focusResults(location.hash.slice("#results/".length));
        $("message").textContent="";
        $("results").hidden=location.hash!=="#results";
    } catch(e) {if (n===serial) $("message").textContent=e.message;}
};
for (const [id,delta] of [["prev",-size],["next",size]]) $(id).onclick=()=>{
    offset+=delta;render();window.scrollTo(0,0);
};

const stages={queued:"Queued",parsing:"Parsing",audit:"Audit & repair",uploading:"Uploading",indexing:"Indexing",
    human:"Needs review",failed:"Held / failed",indexed:"Indexed"};
function batchStage(item) {
    return ({parsed:"uploading",pending:"indexing",review:"audit",skipped:"failed",interrupted:"failed"})[item.status]||item.status;
}
function reviewStage(item) {
    if (item.status) return batchStage(item);
    if (item.group==="human") return "human";
    if (item.indexing==="held") return "failed";
    if (item.indexing || item.group==="accepted" || item.reason.includes("Awaiting indexing")) return "indexing";
    if (item.waiting || item.decision==="replace") return "queued";
    return "audit";
}
function options(select, pairs) {
    const previous=select.value;
    if (JSON.stringify(pairs)===select.dataset.key) return;
    select.dataset.key=JSON.stringify(pairs);
    select.replaceChildren(...pairs.map(([id,label])=>new Option(label,id)));
    if (pairs.some(([id])=>id===previous)) select.value=previous;
}
function draw() {
    const batch=dash.batches.find(b=>b.id===$("batch").value);
    const rows=batch ? batch.items.map(i=>({
        ...i,stage:batchStage(i),
        title:i.title || i.doi || "Paper "+i.position, reason:[i.status,i.pages && i.pages+" pages",i.flagged && i.flagged+" flagged"].filter(Boolean).join(" · ")
    })) : dash.items.map(i=>({...i,stage:reviewStage(i)}));
    const collections=[...new Set(rows.flatMap(r=>r.collections||[]))].sort();
    options($("collection"),[["","All collections"],...collections.map(c=>[c,c])]);
    const collection=$("collection").value;
    const subset=rows.filter(r=>!collection || r.collections?.includes(collection));
    const counts=Object.fromEntries(Object.keys(stages).map(k=>[k,subset.filter(r=>r.stage===k).length]));
    $("totals").replaceChildren();
    for (const [k,label] of Object.entries(stages)) {
        const button=node("button",label,k);
        button.append(node("b",counts[k]));
        button.setAttribute("aria-pressed",String(stage===k));
        button.onclick=()=>{stage=stage===k?"":k;start=0;draw();};
        $("totals").append(button);
    }
    const lib=dash.library;
    $("coverage").textContent=batch ? counts.indexed+" of "+subset.length+" jobs indexed · "+batch.state :
        [lib.papers!=null && lib.papers+" papers",lib.with_doi!=null && lib.with_doi+" with DOI",
         lib.indexed!=null ? lib.indexed+" indexed in database" : counts.indexed+" local indexing receipts in view",
         subset.filter(i=>i.group).length+" review and recovery tasks in view"].filter(Boolean).join(" · ");
    const running=dash.batches.filter(b=>b.state==="running");
    const active=running.flatMap(b=>b.items);
    const processed=active.filter(i=>["indexed","skipped","review","failed","pending"].includes(i.status)).length;
    if (!batch && active.length) $("coverage").textContent+=" · "+processed+" of "+active.length+" active batch jobs processed";
    $("progress").hidden=!batch && lib.indexed==null && !active.length;
    $("progress").max=(batch?subset.length:lib.with_doi)||1;
    $("progress").value=batch?counts.indexed:lib.indexed||0;
    if (!batch && lib.indexed==null && active.length) {
        $("progress").max=active.length;
        $("progress").value=processed;
    }
    $("progress").setAttribute("aria-label",!batch && lib.indexed==null ? "Processed batch jobs" : "Indexed papers");
    $("last").textContent=batch ? "Snapshot · "+new Date(batch.updated).toLocaleString() : "Checked "+new Date().toLocaleTimeString();
    $("notice").textContent=[
        batch && "Historical batch counts include the original jobs. Use current work for later repairs.",
        batch?.state==="running" && Date.now()-Date.parse(batch.updated)>300000 && "No recent update. Check the companion.",
        !batch && dash.batches.some(b=>b.stale) && "Some running batches have no update in the last five minutes. Counts reflect the last report.",
        !dash.online && "Database offline. Showing local work.",
        !dash.companion && "Review offline. Start the review companion for this profile.",
        dash.paused && "Automatic recovery paused.",dash.refreshing && "Refreshing papers…",
        dash.error && "The companion could not refresh all items."
    ].filter(Boolean).join(" ");
    const query=$("filter").value.trim().toLowerCase();
    const filtered=subset.filter(i=>(!stage||i.stage===stage)&&[i.title,i.doi,i.reason].join(" ").toLowerCase().includes(query));
    const priority=["human","failed","parsing","uploading","indexing","queued","audit","indexed"];
    filtered.sort((a,b)=>priority.indexOf(a.stage)-priority.indexOf(b.stage));
    if (start>=filtered.length) start=0;
    $("tasks").replaceChildren();
    if (!filtered.length) $("tasks").append(node("p","No matching tasks.","task"));
    for (const item of filtered.slice(start,start+15)) {
        const row=node("div",null,"task");
        const name=node("div"), action=node("div");
        name.append(node("b",item.title || item.doi || "Batch job "+item.position),node("small",item.doi));
        action.append(node("small",item.reason));
        if (item.decision && item.decision!=="open") action.append(node("small","Last decision · "+item.decision+" · "+item.version.slice(0,8)));
        if (item.stage==="human") {
            const open=node("button","Inspect and correct →");
            open.onclick=()=>openReview(item.id);
            action.append(open);
        }
        row.append(node("strong",stages[item.stage],item.stage),name,action);
        $("tasks").append(row);
    }
    $("range").textContent=(start+1)+"–"+Math.min(start+15,filtered.length)+" of "+filtered.length;
    $("pager").hidden=filtered.length<=15;
    $("back").disabled=start===0;
    $("more").disabled=start+15>=filtered.length;
    $("reviewButton").disabled=!dash.companion;
}
function openReview(id) {
    $("decisions").open=false;
    $("reviewPanel").hidden=false;
    $("pager").hidden=$("tasks").hidden=true;
    const frame=$("review");
    if (id && frame.contentWindow?.select) {
        const child=frame.contentWindow;
        if (child.location.hash!=="#"+id && child.leave()) {
            child.document.getElementById("search").value="";
            child.select(id);
        }
    } else if (!frame.hasAttribute("src") || id) {
        frame.src="./review/"+(id ? "#"+id : "");
    }
    $("reviewPanel").scrollIntoView();
}
$("reviewButton").onclick=()=>openReview();
$("closeReview").onclick=()=>{
    $("reviewPanel").hidden=true;
    $("tasks").hidden=false;
    draw();window.scrollTo(0,0);
};
function refreshList(){
    if (!dash) return;
    start=0;
    $("reviewPanel").hidden=true;
    $("tasks").hidden=false;
    draw();
}
$("batch").onchange=$("all").onclick=()=>{stage="";refreshList();};
$("collection").onchange=$("filter").oninput=refreshList;
$("back").onclick=()=>{start-=15;draw();};
$("more").onclick=()=>{start+=15;draw();};
let updating=false;
async function update() {
    if (updating) return;
    updating=true;
    try {
        dash=await api("dashboard");
        $("decisions").hidden=!dash.decisions?.length;
        $("activity").replaceChildren();
        for (const d of dash.decisions||[]) {
            const row=node("div",null,"task");
            row.append(node("strong",d.decision),node("span",(d.title||"Revision "+d.id.slice(0,12))+" · "+d.edits+" corrections · "+d.ignored+" ignored"),
                node("small","Local reviewer · "+new Date(d.time*1000).toLocaleString()+" · "+d.version.slice(0,8)));
            $("activity").append(row);
        }
        $("profiles").hidden=!dash.profiles;
        if (dash.profiles) {
            const count=p=>p.waiting.corroborated+p.waiting.reported+p.waiting.conflicting+p.waiting.identifiers;
            $("profilesSummary").textContent="Research profiles · "+dash.profiles.length+" in progress · "+dash.profiles.reduce((n,p)=>n+count(p),0)+" facts awaiting review";
            $("profileRows").replaceChildren();
            for (const p of dash.profiles) {
                const row=node("div",null,"task"), who=node("div"), parts=node("div");
                who.append(node("b",p.name),node("small",p.orcid||"No ORCID"));
                for (const [name,state] of p.sections) {
                    const chip=node("i",name,"part "+state);
                    chip.title=name+": "+state;
                    parts.append(chip);
                }
                const next=p.waiting.conflicting ? p.waiting.conflicting+" conflicts to decide"
                    : p.waiting.corroborated ? p.waiting.corroborated+" corroborated facts to accept"
                    : count(p) ? count(p)+" reported facts to check"
                    : p.run && ["ready","paused"].includes(p.run.state) ? "Run "+p.run.state+(p.run.reason ? " · "+p.run.reason : "")
                    : "Nothing waiting";
                row.append(who,parts,node("span",next));
                $("profileRows").append(row);
            }
        }
        $("health").textContent=[dash.library.library_id && "Library "+dash.library.library_id.slice(0,8),dash.online?"Database online":"Database offline",dash.companion?"Review connected":"Review offline"].filter(Boolean).join(" · ");
        options($("batch"),[["","Current work"],...dash.batches.map(b=>[b.id,"Batch "+b.id.slice(0,6)+" · "+new Date(b.updated).toLocaleDateString()+" · "+b.items.length+" jobs"])]);
        draw();
        if (!$("reviewPanel").hidden) $("pager").hidden=true;
    } catch(e) {$("health").textContent=e.message;}
    finally {
        updating=false;
        if (!$("dashboard").hidden) timer=setTimeout(update,5000);
    }
}
api("session").then(info=>{
    state=info;
    window.addEventListener("hashchange",change);
    change();
}).catch(e=>{$("message").textContent=e.message;});
