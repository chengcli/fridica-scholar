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
    const results = location.hash === "#results" && question;
    document.body.className = dashboard ? "work" : results ? "reading" : "home";
    $("dashboard").hidden = !dashboard;
    $("results").hidden = !results || !ranking;
    $("message").hidden = !results;
    document.title = dashboard ? "Scholar · Processing" : "Scholar · Search";
    document.querySelector("nav").hidden = !state.dashboard;
    const link=document.querySelector("nav a");
    link.href=dashboard ? (question ? "#results" : "#home") : "#dashboard";
    link.textContent=dashboard ? "Search ↗" : "Dashboard ↗";
    clearTimeout(timer);
    if (dashboard) update();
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

let reading, activity;
function stopReading() {
    activity?.abort();
    reading=null;
    $("passage").replaceChildren();
}
function renderBlock(slot,block,key,signal) {
    if (block.role==="title" && !block.page_match && !block.uncertainty?.length &&
        block.text.trim()===reading.hit.title.trim()) {
        $("rank").textContent="Result "+reading.rank+" · Title match, p. "+block.page;
        $("paper").replaceChildren();
        highlight($("paper"),block.text);
        slot.remove();
        return;
    }
    const label=block.role || block.kind;
    const source=(block.page_match ? "From matching page · " : "")+
        label.charAt(0).toUpperCase()+label.slice(1)+" · p. "+block.page;
    slot.replaceChildren(node("div",source,"sourceLine"));
    if (block.kind==="page") {
        slot.append(node("p","No parsed excerpt is available for this page.","hint"));
    }
    if (block.text) {
        const p=node("p",null,"transcript");
        highlight(p,block.text);
        slot.append(p);
    }
    if (block.kind==="equation" && !block.text) {
        slot.append(node("p",block.latex || "Unreadable equation","transcript"));
    }
    if (block.kind==="figure") {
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
    if (block.caption) slot.append(node("p",block.caption,"caption"));
    if (block.cells) slot.append(table(block));
    if (block.uncertainty?.length) {
        slot.append(node("p",block.uncertainty.join(" · "),"uncertainty"));
    }
}
async function loadBlock(slot,region,browse,signal) {
    const key=region.ticket ? {ticket:region.ticket} :
        {item:reading.hit.id,parse:region.parse,unit:region.unit,page:region.page};
    try {
        const block=await api("evidence",{...key,browse},signal);
        if (signal.aborted) return;
        if (block.visuals) {
            for (const kind of ["figure","table"]) {
                reading[kind]=block.visuals.filter(b=>b.kind===kind).map(b=>({...b,parse:region.parse}));
            }
            tabs();
        }
        renderBlock(slot,block,key,signal);
    } catch(e) {
        if (!signal.aborted) slot.replaceChildren(node("p",e.message,"hint"));
    }
}
function tabs() {
    const controls=$("views");
    controls.replaceChildren();
    for (const [key,label] of [["matches","Matches"],["figure","Figures"],["table","Tables"]]) {
        const count=reading[key].length;
        if (!count) continue;
        const button=node("button",label+" ("+count+")");
        button.setAttribute("aria-pressed",String(key===reading.active));
        button.dataset.view=key;
        button.onclick=()=>show(key,0);
        controls.append(button);
    }
}
function show(active,index) {
    activity?.abort();
    activity=new AbortController();
    reading.active=active;
    tabs();
    $("reader").scrollTop=0;
    const passage=$("passage");
    passage.replaceChildren();
    const items=reading[active];
    if (!items.length) {
        passage.append(node("p",reading.hit.stale ? "A new parse is awaiting indexing." :
            "Metadata match · No source excerpt available.","hint"));
        return;
    }
    if (active!=="matches" && items.length>1) {
        const pager=node("div",null,"row visualPager");
        const prev=node("button","← Previous");
        const next=node("button","Next →");
        prev.disabled=index===0;
        next.disabled=index+1===items.length;
        prev.onclick=()=>show(active,index-1);
        next.onclick=()=>show(active,index+1);
        pager.append(prev,node("span",(index+1)+" of "+items.length),next);
        passage.append(pager);
    }
    const regions=active==="matches" ? items : [items[index]];
    regions.forEach((region,i)=>{
        const slot=node("section","Loading excerpt…","excerpt");
        passage.append(slot);
        loadBlock(slot,region,state.private && active==="matches" && i===0,activity.signal);
    });
}
function selectResult(hit,rank,card) {
    for (const el of $("hits").children) {
        el.classList.toggle("chosen",el===card);
        el.querySelector("button").setAttribute("aria-pressed",String(el===card));
    }
    const reader=$("reader");
    reader.hidden=false;
    $("rank").textContent="Result "+rank;
    $("paper").textContent=hit.title;
    $("doi").hidden=!hit.doi;
    if (hit.doi) {
        $("doi").textContent=hit.doi+" ↗";
        $("doi").href="https://doi.org/"+hit.doi.split("/").map(encodeURIComponent).join("/");
    }
    reading={hit,rank,matches:hit.regions,figure:[],table:[]};
    show("matches",0);
}
function render() {
    const {hits,seconds,fallback,limit}=ranking;
    stopReading();
    $("hits").replaceChildren();
    $("reader").hidden=true;
    $("summary").textContent=(hits.length===limit ? "Top " : "")+hits.length+" results · "+seconds.toFixed(2)+" s";
    $("mode").textContent=fallback ? "Lexical fallback" : "Hybrid search";
    if (!hits.length) $("hits").append(node("p","No matching papers. Try a DOI or fewer terms."));
    hits.slice(offset,offset+size).forEach((hit,i)=>{
        const rank=i+offset+1;
        const card=node("article"),body=node("div"),title=node("h2");
        card.append(node("span",String(rank).padStart(2,"0"),"number"),body);
        const choose=node("button",hit.title,"pick");
        choose.setAttribute("aria-controls","reader");
        choose.setAttribute("aria-pressed","false");
        title.append(choose);
        const authors=hit.authors.slice(0,3).join(", ")+(hit.authors.length>3?" et al.":"");
        body.append(title,node("p",[authors,hit.journal,hit.year].filter(Boolean).join(" · "),"sub"));
        const details=node("details");
        details.append(node("summary","Ranking details"),node("small","Rank "+rank+" · "+hit.match_type+" · Fusion score "+hit.score.toFixed(5)));
        body.append(details);
        card.onclick=ev=>{
            if (ev.target.closest("details")) return;
            selectResult(hit,rank,card);
            if (window.matchMedia("(max-width:760px)").matches) $("reader").scrollIntoView({block:"start"});
        };
        $("hits").append(card);
        if (i===0) selectResult(hit,rank,card);
    });
    $("prev").disabled=!offset;
    $("next").disabled=offset+size>=hits.length;
    $("position").textContent=hits.length ? (offset+1)+"–"+Math.min(offset+size,hits.length)+" of "+hits.length : "";
    $("hits").scrollTop=0;
}

$("search").onsubmit=async ev=>{
    ev.preventDefault();
    const query=$("q").value.trim();
    if (!query || !state) return;
    const n=++serial;
    stopReading();
    question=query;ranking=null;offset=0;
    location.hash="results";
    change();
    $("message").textContent="Searching the library…";
    try {
        const response=await api("search",{query});
        if (n!==serial) return;
        ranking=response;
        render();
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
