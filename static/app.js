// shardc-viz page. Polls /api/state every second and redraws. Colours come from style.css.
// Workers stay on the page after they go offline (laptops drop out a lot). VIZ_KNOWN_WORKERS seeds the list.
let seen = {};
try { seen = JSON.parse(localStorage.getItem("shardc-seen") || "{}"); } catch {}
seen ||= {}; // id -> {cores,last}

const $ = id => document.getElementById(id);
const css = n => getComputedStyle(document.documentElement).getPropertyValue(n).trim();
const esc = s => String(s ?? "").replace(/[&<>"]/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;"})[c]);
const fmtB = b => b>=1e9 ? (b/1e9).toFixed(1)+" GB" : (b/1e6).toFixed(0)+" MB";
const dur = s => s==null ? "–" : s<60 ? s.toFixed(s<10?1:0)+"s" : s<3600 ? Math.floor(s/60)+"m"+String(Math.round(s%60)).padStart(2,"0") : (s/3600).toFixed(1)+"h";
const clock = t => new Date(t*1000).toLocaleTimeString();
const ago = t => dur(Date.now()/1000 - t)+" ago";

const FINISHED_PER_WORKER = 8;
let S = null, sel = null, downSince = 0;
const nowS = () => Date.now()/1000;
const elapsed = j => (j.end ?? nowS()) - j.start;
const isOver = j => j.state==="running" && j.expected && elapsed(j) > j.expected;
// older finished jobs of the build come as compact spans; they get the fields the timeline and drawer read
const spanJobs = () => (S?.spans||[]).map(([crate,worker,start,end,state,slots]) =>
  ({ id:`span:${crate}|${worker}|${start}`, crate, worker, start, end, state, slots, kind:"rust", attempt:1, build:S.build?.id }));
const allJobs = () => [...(S?.jobs||[]), ...spanJobs()];
const buildJobs = () => allJobs().filter(j => S.build && j.build === S.build.id);
const OFFLINE_FOLD = 3600;  // workers offline longer than this fold into one row of chips

// ---------- data shaping ----------
function workerList(){
  const st = S?.status?.workers || [], ov = S?.overview?.workers || [];
  const now = Date.now();
  for (const [id,c] of Object.entries(S?.known_workers||{})) seen[id] ??= { cores:c, last:0 };
  for (const w of st) seen[w.worker_id] = { cores:w.cpu_cores, last: now - Number(w.last_heartbeat_ms_ago||0) };
  try { localStorage.setItem("shardc-seen", JSON.stringify(seen)); } catch {}
  return Object.keys(seen).sort((a,b)=>seen[b].cores-seen[a].cores).map(id => {
    const s = st.find(w=>w.worker_id===id), o = ov.find(w=>w.worker_id===id);
    return { id, s, o, online: !downSince && !!s && Number(s.last_heartbeat_ms_ago) < 30000,
             max: o?.max_concurrent_jobs || s?.max_concurrent_jobs || seen[id].cores,
             running: (S?.jobs||[]).filter(j=>j.worker===id && j.state==="running") };
  });
}

// ---------- rendering ----------
function render(){
  const focused = document.activeElement;
  const focusKey = focused?.dataset.kind ? {kind:focused.dataset.kind,id:focused.dataset.id} : null;
  document.querySelector(".jobs-note").textContent = downSince ? "Connection interrupted. These are the last known jobs; their current state is unknown." : "Elapsed / expected time, not compiler progress. Cache hits are counted in the build above.";
  $("map-status").textContent = downSince ? "Connection interrupted" : S.build && !S.build.end ? "Build running" : "Ready for the next build";
  renderBuild(); renderHistory(); renderStats(); renderNodes(); renderJobs(); renderTimeline(); renderEvents();
  if (sel) renderDetails();
  if (focusKey && !focused.isConnected) {
    const root = sel ? $("details") : document;
    [...root.querySelectorAll("[data-kind]")].find(e=>e.dataset.kind===focusKey.kind && e.dataset.id===focusKey.id)?.focus({preventScroll:true});
  }
}

function renderBuild(){
  const b = S.build, el = $("build");
  if (!b) { el.innerHTML = `<div><h2>Build</h2><span class="dim">Waiting for a build. Jobs and cache lookups will appear here when compilation starts.</span></div>`; return; }
  const units = b.done + b.hits, total = b.expected_units, live = !b.end;
  const bj = buildJobs(), running = bj.filter(j=>j.state==="running").length;
  const pct = n => total ? Math.min(100, 100*n/Math.max(total, units+running)) : 0;
  el.innerHTML = `
    <div><h2 class="oneline" title="${esc(b.command)}">${downSince ? "Last known build" : live ? "Build running" : "Last build"} · ${esc(b.command || "cargo command not seen on this host")}</h2>
      <span class="big">${units}${total ? " / ≈"+total : ""}</span> <span class="dim">units done${total ? "" : " (total unknown until this command has run once)"}</span></div>
    <div class="dim small" style="text-align:right">${live ? "elapsed" : "took"} ${dur((b.end ?? nowS()) - b.start)} · started ${clock(b.start)}<br>
      ${b.done} compiled on workers · ${b.hits} cache hits · ${running} running · ${b.failed} failed · ${b.lost} requeued</div>
    ${total ? `<div class="bar" role="img" aria-label="${units} of about ${total} units done">
      <i style="width:${pct(b.done)}%;background:var(--done)"></i><i style="width:${pct(b.hits)}%;background:var(--hit);opacity:.55"></i>
      <i style="width:${pct(running)}%;background:var(--running)"></i></div>` : ""}`;
  el.dataset.id = "client";
}

// per-build cache hit rate: the coordinator's own counter misses most hits, so it's only in its drawer
const hitRate = b => b && b.hits+b.misses ? Math.round(100*b.hits/(b.hits+b.misses))+"%" : "–";

function renderStats(){
  const st=S.status||{}, ov=S.overview||{}, b=S.build;
  const ws = workerList(), on = ws.filter(w=>w.online);
  const slots = on.reduce((a,w)=>a+w.max,0), used = ov.ready_occupied_slots ?? on.reduce((a,w)=>a+(w.o?.occupied_slots||0),0);
  const cell = (k,v,kind,id,cls="") => `<button class="stat${cls}" data-kind="${kind}" data-id="${esc(id)}"><b>${v}</b><span>${k}</span></button>`;
  const logs = Object.entries(S.logs||{}).map(([n,l]) => cell(`${esc(n)} · last hour`, l.last_hour, "log", n, l.last_hour ? " warn-cell" : ""));
  $("stats").innerHTML = [
    cell("workers online", downSince ? "?" : `${on.length} / ${ws.length}`, "coord", "coord"),
    cell("slots busy", downSince ? "–" : `${used} / ${slots}`, "coord", "coord"),
    cell("queued", downSince ? "–" : ov.wait_queue_depth ?? "–", "coord", "coord", +ov.wait_queue_depth ? " warn-cell" : ""),
    cell(b && !b.end ? "cache hits, this build" : "cache hits, last build", hitRate(b), "client", "client"),
    cell("failed · requeued", b ? `${b.failed} · ${b.lost}` : "–", "client", "client", b?.failed ? " bad-cell" : ""),
    ...logs,
    cell("CAS", st.cas_total_bytes!=null ? fmtB(+st.cas_total_bytes) : "–", "coord", "coord"),
  ].join("");
}

// the last builds as small bars: height is how long it took, green the share that came from the cache
function renderHistory(){
  const hs = (S.recent_builds||[]).slice(-20);
  const max = Math.max(60, ...hs.map(h=>h.end-h.start));
  $("history-bars").innerHTML = hs.map(h => {
    const n = h.done+h.hits, took = h.end-h.start, hp = n ? 100*h.hits/n : 0;
    const label = `${clock(h.start)} · ${dur(took)} · ${n} units, ${hitRate(h)} cache hits${h.failed?" · "+h.failed+" failed":""} · ${h.command||"command not seen"}`;
    return `<button class="hbar${h.failed?" failed":""}${sel?.kind==="build"&&sel.id==String(h.id)?" selected":""}" data-kind="build" data-id="${h.id}" title="${esc(label)}" aria-label="${esc(label)}">
      <i style="height:${Math.max(6, 100*took/max)}%"><u style="height:${hp}%"></u></i></button>`;
  }).join("") || `<span class="dim small">Finished builds show up here.</span>`;
}

function renderNodes(){
  const st=S.status||{}, ov=S.overview||{}, b=S.build, cl=S.clients||[];
  const pick = (kind,id) => sel?.kind===kind && sel.id===id ? " selected" : "";
  const all = workerList();
  const folded = w => !w.online && !downSince && (nowS() - (seen[w.id].last||0)/1000) > OFFLINE_FOLD;
  $("offline").innerHTML = all.some(folded) ? `<span class="dim small">Offline over an hour:</span> ` + all.filter(folded).map(w =>
    `<button class="chip${pick("worker",w.id)}" data-kind="worker" data-id="${esc(w.id)}">${esc(w.id)} <span class="dim">${seen[w.id].last ? "seen "+ago(seen[w.id].last/1000) : "never seen"}</span></button>`).join("") : "";
  $("nodes").innerHTML = all.filter(w => !folded(w)).map(w => {
    const occupied = Number(w.o?.occupied_slots || 0);
    const over = w.running.filter(isOver).reduce((sum,j)=>sum+Number(j.slots),0);
    const dropped = (S.events||[]).some(e=>e.worker_id===w.id && e.category==="worker_disconnect");
    const status = downSince ? "Unknown" : !w.online ? (dropped ? "Dropped" : "Offline") : w.o?.draining ? "Draining" : occupied ? "Compiling" : "Ready";
    const cells = Array.from({length:w.max}, (_,i)=>`<i class="${!w.online?"off":i<over?"over":i<occupied?"on":""}"></i>`).join("");
    return `<article class="machine${w.online?"":" offline"}${occupied && w.online?" busy":""}${pick("worker",w.id)}" data-worker="${esc(w.id)}">
      <button class="machine-summary" data-kind="worker" data-id="${esc(w.id)}" aria-label="${esc(w.id)}: ${status}, ${w.online?occupied+" of "+w.max+" slots busy":"capacity "+w.max+" slots"}">
        <span class="machine-title">${esc(w.id)}<span class="machine-state">${status}</span></span>
        <span class="slots" aria-hidden="true">${cells}</span>
        <span class="capacity"><b>${w.online?occupied:"–"}<span> / ${w.max}</span></b><span>slots busy</span></span>
        <span class="load-track" aria-hidden="true"><i style="width:${w.online?Math.min(100,occupied/w.max*100):0}%"></i></span>
      </button>
      <div class="machine-jobs">${w.online && w.running.length ? w.running.slice(0,2).map(j=>`<button class="mini-job${isOver(j)?" over":""}${pick("job",j.id)}" data-kind="job" data-id="${esc(j.id)}"><span>${esc(j.crate)}</span><small>${dur(elapsed(j))}</small></button>`).join("")+`<button class="more-jobs${w.running.length>2?"":" narrow-only"}" data-kind="worker" data-id="${esc(w.id)}"><span class="wide">+${w.running.length-2} more jobs</span><span class="narrow">${w.running.length} running</span></button>` : `<span class="machine-idle">${downSince?"Waiting for connection":w.online?"Ready for work":seen[w.id].last?"Seen "+ago(seen[w.id].last/1000):"Not connected"}</span>`}</div>
    </article>`;
  }).join("");
  $("routes").innerHTML = `<button class="route-node client${pick("client","client")}" data-kind="client" data-id="client"><span class="route-label">Cargo client</span><span class="dim small oneline" title="${esc(cl.map(c=>c.command).join("\n"))}">${cl.length?esc(cl[0].command):"No local cargo process"}</span>${cl.length>1?`<span class="small">+${cl.length-1} more cargo running</span>`:""}${b?`<span class="small">${b.done+b.hits} units done · ${b.hits} cache hits</span>`:""}</button>
    <span class="route-arrow" aria-hidden="true">→</span>
    <button class="route-node coordinator${pick("coord","coord")}" data-kind="coord" data-id="coord"><span class="route-label">Coordinator <span class="${downSince?"bad":"online"}">${downSince?"Unavailable":"Online"}</span></span><span class="dim small">${downSince?"Waiting for connection":(ov.wait_queue_depth??0)+" queued · "+(ov.ready_occupied_slots??0)+" slots busy"}</span><span class="small">${st.cas_total_bytes!=null?"CAS "+fmtB(+st.cas_total_bytes):"Cache size unavailable"}</span></button>`;
  document.dispatchEvent(new Event("fleet-rendered"));
}

function jobRow(j){
  const e = elapsed(j), over = isOver(j);
  const fill = j.state==="running" ? (j.expected ? Math.min(100, 100*e/j.expected) : 100) : 100;
  const word = j.state==="running" ? (over ? "past expected" : "running") : j.state==="lost" ? "requeued" : j.state;
  return `<button class="job ${j.state}${over?" over":""}${sel?.kind==="job"&&sel.id===j.id?" selected":""}" data-kind="job" data-id="${esc(j.id)}"
      title="${esc(j.crate)} on ${esc(j.worker)}">
    <span class="crate">${esc(j.crate)}${j.attempt>1?` <span class="dim small">try ${j.attempt}</span>`:""}${word?`<span class="state">${word}</span>`:""}</span>
    <span class="where">${j.kind!=="rust"?esc(j.kind)+" · ":""}${j.slots} slot${j.slots>1?"s":""} · cache miss</span>
    <span class="t">${dur(e)}${j.expected?" / "+dur(j.expected):" / unknown"}</span>
    <span class="meter${j.state==='running' && !j.expected ? ' unknown' : ''}"><i style="width:${fill}%"></i></span></button>`;
}

function renderJobs(){
  $("job-count").textContent = (S.jobs||[]).filter(j=>j.state==="running").length + " running";
  const showDone = $("show-done").checked;
  const js = (S.jobs||[]).filter(j => j.state==="running" || (showDone && S.build && j.build===S.build.id));
  const by = {};
  for (const j of js) (by[j.worker] ??= []).push(j);
  const order = j => j.state==="running" ? 0 : j.state==="failed" ? 1 : j.state==="lost" ? 2 : 3;
  let h = "";
  for (const w of Object.keys(by).sort((a,b)=>(seen[b]?.cores||0)-(seen[a]?.cores||0))) {
    const list = by[w].sort((a,b)=>order(a)-order(b) || (order(a)===0 ? a.start-b.start : (b.end||0)-(a.end||0)));
    const run = list.filter(j=>j.state==="running").length;
    // every running or failed job, but only the newest finished ones: 50+ running jobs must stay on one screen
    const keep = list.filter(j=>j.state!=="done"), done = list.filter(j=>j.state==="done"), cut = Math.max(0, done.length-FINISHED_PER_WORKER);
    h += `<div class="group-title">${esc(w)} · ${run} running · ${list.length-run} finished${cut?` (newest ${FINISHED_PER_WORKER} shown, the rest are on the timeline)`:""}</div>`
       + [...keep, ...done.slice(0, FINISHED_PER_WORKER)].map(jobRow).join("");
  }
  $("jobs").innerHTML = h || `<span class="dim">No jobs running.</span>`;
}

// ---------- timeline ----------
let hitboxes = [];
function renderTimeline(){
  const cv=$("timeline"), ctx=cv.getContext("2d"), b=S.build;
  const W = Math.max(600, cv.parentElement.clientWidth), LBL = 110, rowH = parseFloat(css("--tl-row")) || 9;
  const js = buildJobs();
  hitboxes = [];
  // pack each worker's jobs into lanes: a lane is free once its last job ended
  const groups = {};
  for (const j of [...js].sort((a,b)=>a.start-b.start)) {
    const lanes = (groups[j.worker] ??= []);
    let l = lanes.findIndex(end => end !== null && end <= j.start);
    if (l < 0) { l = lanes.length; lanes.push(null); }
    lanes[l] = j.end ?? null; j._lane = l;
  }
  const ws = Object.keys(groups).sort((a,b)=>(seen[b]?.cores||0)-(seen[a]?.cores||0));
  const laneH = w => Math.max(28, groups[w].length*rowH+12);  // room for the worker's two label lines
  const H = Math.max(40, ws.reduce((a,w)=>a+laneH(w), 20));
  const d = devicePixelRatio||1; cv.width=W*d; cv.height=H*d; cv.style.height=H+"px"; cv.style.width=W+"px"; ctx.setTransform(d,0,0,d,0,0);
  ctx.clearRect(0,0,W,H);
  ctx.font = `11px ${css("--font")}`;
  $("timeline-sum").textContent = b && js.length ? `${js.length} remote jobs on ${ws.length} machines · ${dur((b.end ?? nowS())-b.start)}` : "";
  if (!b || !js.length) { ctx.fillStyle=css("--dim"); ctx.fillText("Nothing in this build yet.", 4, 24); return; }
  // leave room for expected finishes, but don't let one bad estimate squash the whole build
  const t0 = b.start, tn = b.end ?? nowS(), t1 = Math.max(tn, ...js.map(j=>Math.min(j.start+(j.expected||0), tn+(tn-t0)*0.25))), span = Math.max(10, t1-t0);
  const x = t => LBL + (W-LBL-8) * (t-t0)/span;
  // time grid
  const step = [5,10,15,30,60,120,300,600,900,1800].find(s => span/s <= 10) || 3600;
  ctx.fillStyle=css("--dim"); ctx.strokeStyle=css("--line"); ctx.lineWidth=1;
  for (let s=0; s<=span; s+=step) { const X=Math.round(x(t0+s))+.5; ctx.beginPath(); ctx.moveTo(X,14); ctx.lineTo(X,H); ctx.stroke(); ctx.fillText(dur(s), X+3, 10); }
  const col = { running:css("--running"), done:css("--done"), failed:css("--failed"), lost:css("--lost"), over:css("--over") };
  let y = 20;
  for (const w of ws) {
    ctx.fillStyle=css("--text"); ctx.fillText(w, 4, y+9);
    ctx.fillStyle=css("--dim"); ctx.fillText(groups[w].length+" lanes", 4, y+21);
    for (const j of js.filter(j=>j.worker===w)) {
      const ly = y + j._lane*rowH, x0 = x(j.start), x1 = Math.max(x0+2, x(j.end ?? nowS()));
      ctx.fillStyle = isOver(j) ? col.over : col[j.state];
      ctx.globalAlpha = j.state==="done" ? .6 : 1;
      ctx.fillRect(x0, ly+1, x1-x0-1, rowH-2);
      ctx.globalAlpha = 1;
      if (j.state==="running" && j.expected) { const xe = x(j.start+j.expected); ctx.fillStyle=css("--text"); ctx.fillRect(xe, ly, 1, rowH); }
      if (sel?.kind==="job" && sel.id===j.id) { ctx.strokeStyle=css("--text"); ctx.strokeRect(x0-.5, ly+.5, x1-x0, rowH-1); }
      if (x1-x0 > 60 && rowH >= 9) { ctx.fillStyle=css("--bg"); ctx.font=`9px ${css("--font")}`; ctx.fillText(j.crate.slice(0, Math.floor((x1-x0)/6)), x0+2, ly+rowH-2); ctx.font=`11px ${css("--font")}`; }
      hitboxes.push({ j, x0, x1: Math.max(x1, x0+6), y0: ly, y1: ly+rowH });
    }
    y += laneH(w);
    ctx.strokeStyle=css("--line"); ctx.beginPath(); ctx.moveTo(0,y-6); ctx.lineTo(W,y-6); ctx.stroke();
  }
}
function boxAt(ev){ const r=$("timeline").getBoundingClientRect(), mx=ev.clientX-r.left, my=ev.clientY-r.top;
  return hitboxes.find(h => mx>=h.x0 && mx<=h.x1 && my>=h.y0 && my<=h.y1); }
$("timeline").addEventListener("mousemove", ev => { const h=boxAt(ev), tip=$("tip");
  if (!h) { tip.style.display="none"; $("timeline").style.cursor=""; return; }
  const j=h.j; $("timeline").style.cursor="pointer";
  tip.innerHTML = `<b>${esc(j.crate)}</b> on ${esc(j.worker)}<br>${j.state}${isOver(j)?" (past expected)":""} · ${dur(elapsed(j))}${j.expected?" of ≈"+dur(j.expected):""}<br>${j.slots} slots · started ${clock(j.start)}`;
  tip.style.display="block"; tip.style.left=Math.min(ev.clientX+14, innerWidth-350)+"px"; tip.style.top=(ev.clientY+14)+"px"; });
$("timeline").addEventListener("mouseleave", () => $("tip").style.display="none");
$("timeline").addEventListener("click", ev => { const h=boxAt(ev); if (h) { open("job", h.j.id); ev.stopPropagation(); } });

// repeats of one message (numbers, ids and keys aside) on one worker collapse into one row with a count
const evKey = e => [e.category, e.worker_id||"", e.crate_name||"", String(e.message).replace(/[0-9a-f]{8,}|\d+(\.\d+)?/gi, "#").slice(0,120)].join("|");
function eventGroups(){
  const g = new Map();
  for (const e of S.events||[]) { const k = evKey(e); const x = g.get(k) || {key:k, list:[]}; x.list.push(e); g.set(k, x); }
  return [...g.values()].sort((a,b)=>b.list.at(-1).unix_secs-a.list.at(-1).unix_secs);
}
function renderEvents(){
  const gs = eventGroups(), logs = Object.entries(S.logs||{});
  $("events-sum").textContent = `${(S.events||[]).length} events in ${gs.length} groups` + logs.map(([n,l])=>` · ${n} ${l.last_hour} in the last hour`).join("");
  const row = (kind,id,cls,when,count,text) => `<button class="ev ${cls}" data-kind="${kind}" data-id="${esc(id)}"><span class="ev-n">${count}</span><span class="oneline">${text}</span><small>${when}</small></button>`;
  $("events").innerHTML = logs.map(([n,l]) => row("log", n, l.last_hour?"warn":"", "last hour", l.last_hour, `<b>${esc(n)}</b> · ${esc(l.lines.at(-1)||"empty")}`)).join("")
    + gs.map(x => { const e = x.list.at(-1);
      return row("events", x.key, e.severity, clock(e.unix_secs), x.list.length+"×", `${e.worker_id?esc(e.worker_id)+" · ":""}${e.crate_name?esc(e.crate_name)+" · ":""}${esc(e.category)}: ${esc(e.message)}`); }).join("")
    || `<div class="dim">No warnings or errors from the coordinator.</div>`;
}

// ---------- details drawer ----------
const dl = rows => `<dl>${rows.filter(r=>r[1]!==undefined && r[1]!==null && r[1]!=="").map(([k,v])=>`<dt>${k}</dt><dd>${v}</dd>`).join("")}</dl>`;
const jobLink = j => `<li><button data-kind="job" data-id="${esc(j.id)}">${esc(j.crate)}</button> <span class="dim">${j.state} · ${dur(elapsed(j))}${j.expected?" / "+dur(j.expected):""}</span></li>`;

function detailsJob(id){
  const j = allJobs().find(j=>j.id===id);
  if (!j) return `<h3>Job gone</h3><p class="dim">It finished more than 15 minutes ago and has been dropped.</p>`;
  const tries = allJobs().filter(p=>p.crate===j.crate && p.build===j.build).sort((a,b)=>a.start-b.start);
  return `<h3>${esc(j.crate)}</h3><span class="dim">${esc(j.kind)} job · ${esc(j.state)}${isOver(j)?", past its expected time":""}</span>` + dl([
    ["machine", `<button data-kind="worker" data-id="${esc(j.worker)}">${esc(j.worker)}</button>`],
    ["cache", "miss: compiled on a worker"],
    ["state", esc(j.state) + (j.why ? ": "+esc(j.why) : "")],
    ["started", clock(j.start)],
    [j.end ? "took" : "elapsed", dur(elapsed(j))],
    ["expected", j.expected ? `${dur(j.expected)} <span class="dim">(${esc(j.expected_from)})</span>` : "no earlier run of this crate yet"],
    ["finished", j.end ? clock(j.end) : null],
    ["slots", j.slots],
    ["attempt", j.attempt + (j.retry_of ? ` <span class="dim">(after: ${esc(j.retry_of)})</span>` : "")],
    ["job id", j.id.startsWith("span:") ? null : `<span class="small">${esc(j.id)}</span>`],
  ]) + (tries.length>1 ? `<h2>All attempts in this build</h2><ul>${tries.map(jobLink).join("")}</ul>` : "")
     + (j.error ? `<h2>Error</h2><pre>${esc(j.error)}</pre>` : "");
}

function detailsWorker(id){
  const w = workerList().find(w=>w.id===id); if (!w) return `<h3>${esc(id)}</h3>`;
  const s=w.s||{}, o=w.o||{}, mine=(S.jobs||[]).filter(j=>j.worker===id);
  const drops=(S.events||[]).filter(e=>e.worker_id===id && e.category==="worker_disconnect").slice(-5).reverse();
  const n = st => mine.filter(j=>j.state===st).length;
  return `<h3>${esc(id)}</h3><span class="dim">${w.online ? (o.draining ? "online, draining" : "online") : (downSince ? "status unknown while disconnected" : "offline")}${o.pool?" · pool "+esc(o.pool):""}</span>` + dl([
    ["cores", s.cpu_cores ?? o.cpu_cores ?? seen[id].cores],
    ["max jobs", w.max],
    ["slots busy", w.online ? `${o.occupied_slots||0} / ${w.max}` : null],
    ["bitcode tasks", o.active_bitcode_tasks || null],
    ["speed score", s.speed_score!=null ? (+s.speed_score).toFixed(2) : null],
    ["rtt", s.rtt_ms!=null ? (+s.rtt_ms).toFixed(1)+" ms" : null],
    ["heartbeat", s.last_heartbeat_ms_ago!=null ? dur(s.last_heartbeat_ms_ago/1000)+" ago" : null],
    ["toolchains", (s.toolchains||[]).join(", ")],
    ["glibc", s.glibc_version ? `${s.glibc_version.major}.${s.glibc_version.minor}` : null],
    ["sandbox", s.sandbox_mode || o.sandbox_mode],
    ["connected", o.connected_at_unix_secs ? `${clock(+o.connected_at_unix_secs)} (up ${dur(nowS()-o.connected_at_unix_secs)})` : null],
    ["idle since", +o.idle_since_unix_secs ? clock(+o.idle_since_unix_secs) : null],
    ["last 15 min", `${n("done")} done · ${n("failed")} failed · ${n("lost")} requeued · ${mine.filter(j=>j.attempt>1).length} retries`],
  ]) + `<h2>Running now (${w.running.length})</h2><ul>${w.running.map(jobLink).join("") || "<li class='dim'>nothing</li>"}</ul>`
     + `<h2>Recent drops</h2><ul>${drops.map(e=>`<li>${clock(e.unix_secs)} <span class="dim">${esc(e.message)}</span></li>`).join("") || "<li class='dim'>none in the event log</li>"}</ul>`;
}

function detailsCoord(){
  const st=S.status||{}, ov=S.overview||{}, u=S.usage||{};
  const hits=+st.action_cache_hits||0, miss=+st.action_cache_misses||0;
  return `<h3>coordinator</h3><span class="dim">${esc(S.coordinator || "")}</span>` + dl([
    ["up since", ov.coordinator_started_at_unix_secs ? `${clock(+ov.coordinator_started_at_unix_secs)} (${dur(nowS()-ov.coordinator_started_at_unix_secs)})` : null],
    ["queue", `${ov.wait_queue_depth ?? 0} waiting · ${ov.dispatchable_wait_queue_depth ?? 0} dispatchable`],
    ["slots busy", `${ov.ready_occupied_slots ?? 0} of ${ov.cluster_cores ?? "–"} cores`],
    ["action cache", `${st.action_cache_entries ?? "–"} entries · ${hits} hits · ${miss} misses${hits+miss?` (${(100*hits/(hits+miss)).toFixed(1)}% hits)`:""} <span class="dim">(the coordinator's counter; most hits are served before they reach it, so the build's own rate is the real one)</span>`],
    ["CAS", st.cas_total_bytes!=null ? `${fmtB(+st.cas_total_bytes)} in ${st.cas_blob_count} blobs${st.cas_max_bytes?" of "+fmtB(+st.cas_max_bytes):""}` : null],
    ["S3 CAS", +ov.s3_cas_bytes ? fmtB(+ov.s3_cas_bytes) : null],
    ["isolation", st.isolation_mode],
    ["jobs run", u.jobs_executed!=null ? `${u.jobs_executed} · ${u.jobs_failed} failed` : null],
    ["remote CPU · wall", u.remote_cpu_ms ? `${(u.remote_cpu_ms/36e5).toFixed(1)} h · ${(u.remote_wall_ms/36e5).toFixed(1)} h` : null],
    ["CAS traffic", u.cas_upload_bytes ? `${fmtB(+u.cas_upload_bytes)} up · ${fmtB(+u.cas_download_bytes)} down` : null],
    ["prewarm", (+ov.prewarm_pending || +ov.prewarm_completed) ? `${ov.prewarm_pending} pending · ${ov.prewarm_completed} done · ${ov.prewarm_failed} failed` : null],
    ["tenants", (ov.tenants||[]).map(t=>`${esc(t.tenant_id)}: ${t.active_jobs} running, ${t.queued_jobs} queued`).join("<br>")],
  ]);
}

function detailsClient(){
  const b=S.build, cl=S.clients||[];
  const per = {}; for (const j of buildJobs()) per[j.worker] = (per[j.worker]||0)+1;
  return `<h3>cargo client</h3><span class="dim">builds started with shardc cargo on the visualizer's host</span>` +
    (cl.map(c => dl([["command", esc(c.command)], ["folder", esc(c.cwd)], ["pid", c.pid], ["running for", dur(nowS()-c.start)]])).join("") || "<p class='dim'>No shardc cargo running on this host right now.</p>") +
    (b ? `<h2>${b.end ? "Last build" : "This build"}</h2>` + dl([
      ["command", esc(b.command)],
      ["units done", `${b.done+b.hits}${b.expected_units ? " of ≈"+b.expected_units+" (from the last run of this command)" : ""}`],
      ["compiled remotely", b.done], ["cache hits", b.hits], ["running", b.running], ["failed", b.failed], ["requeued", b.lost],
      ["started", clock(b.start)], [b.end ? "took" : "elapsed", dur((b.end ?? nowS()) - b.start)],
      ["jobs by machine", Object.entries(per).map(([w,n])=>`${esc(w)} ${n}`).join(" · ")],
    ]) : "") +
    ((S.builds||[]).length ? `<h2>Reported builds</h2><ul>${S.builds.map(r=>`<li>${esc(r.command)} <span class="dim">${dur(r.wall_ms/1000)} · ${r.cache_hits}/${r.total_crates} hits</span></li>`).join("")}</ul>` : "");
}

function detailsLog(name){
  const l = (S.logs||{})[name] || {lines:[]};
  return `<h3>${esc(name)}</h3><span class="dim">${l.last_hour} lines in the last hour · newest first</span><pre class="log">${esc([...l.lines].reverse().join("\n")) || "empty"}</pre>`;
}
function detailsEvents(key){
  const g = eventGroups().find(x=>x.key===key);
  if (!g) return `<h3>Event gone</h3><p class="dim">It dropped out of the coordinator's last 60 events.</p>`;
  const e = g.list.at(-1);
  return `<h3>${esc(e.category)}</h3><span class="dim">${g.list.length} times${e.worker_id?" · "+esc(e.worker_id):""} · newest first</span>`
    + `<ul>${[...g.list].reverse().map(x=>`<li class="${esc(x.severity)}">${clock(x.unix_secs)} <span class="dim">${esc(x.message)}</span></li>`).join("")}</ul>`;
}
function detailsBuild(id){
  const h = (S.recent_builds||[]).find(h=>String(h.id)===String(id));
  if (!h) return `<h3>Build gone</h3>`;
  return `<h3>Build at ${clock(h.start)}</h3><span class="dim">${new Date(h.start*1000).toLocaleDateString()}</span>` + dl([
    ["command", esc(h.command) || "not seen on this host"], ["took", dur(h.end-h.start)],
    ["units done", h.done+h.hits], ["compiled remotely", h.done], ["cache hits", `${h.hits} (${hitRate(h)} of lookups)`],
    ["failed", h.failed], ["requeued", h.lost],
  ]);
}

function renderDetails(){
  const f = { job:()=>detailsJob(sel.id), worker:()=>detailsWorker(sel.id), coord:detailsCoord, client:detailsClient,
              log:()=>detailsLog(sel.id), events:()=>detailsEvents(sel.id), build:()=>detailsBuild(sel.id) }[sel.kind];
  $("details-body").innerHTML = f();
}
let returnFocus = null;
function open(kind, id){ if (!sel) returnFocus = document.activeElement; document.body.classList.add("details-open"); $("scrim").hidden=false; $("details").inert=false; sel = {kind, id}; $("details").classList.add("open"); $("details").setAttribute("aria-hidden","false"); if (S) render(); $("details").querySelector(".close").focus(); }
function close(){ document.body.classList.remove("details-open"); $("scrim").hidden=true; $("details").inert=true; sel = null; $("details").classList.remove("open"); $("details").setAttribute("aria-hidden","true"); if (S) render(); if(returnFocus?.isConnected) returnFocus.focus({preventScroll:true}); else $("build").focus({preventScroll:true}); }

document.addEventListener("click", ev => {
  const t = ev.target.closest("[data-kind]");
  if (t) { open(t.dataset.kind, t.dataset.id); return; }
  if (sel && !ev.target.closest("#details") && ev.target.id !== "show-done") close();
});
$("details").querySelector(".close").addEventListener("click", ev => { ev.stopPropagation(); close(); });
document.addEventListener("keydown", ev => {
  if (ev.key === "Escape" && sel) close();
  if (!sel && ev.target === $("build") && (ev.key === "Enter" || ev.key === " ")) { ev.preventDefault(); open("client","client"); }
  if (sel && ev.key === "Tab") {
    const items = [...$("details").querySelectorAll("button,[tabindex='0']")];
    const first=items[0], last=items.at(-1);
    if (ev.shiftKey && document.activeElement===first) { ev.preventDefault(); last.focus(); }
    else if (!ev.shiftKey && document.activeElement===last) { ev.preventDefault(); first.focus(); }
  }
});
$("show-done").addEventListener("change", () => S && renderJobs());
addEventListener("resize", () => S && renderTimeline());

if (matchMedia("(max-width: 700px)").matches) for (const d of document.querySelectorAll("details.fold")) d.open = false;
$("build-timeline").addEventListener("toggle", () => S && renderTimeline());

// ---------- polling ----------
async function poll(){
  const el=$("conn");
  try {
    const response = await fetch("/api/state",{cache:"no-store",signal:AbortSignal.timeout(5000)});
    if (!response.ok) throw new Error("Visualizer returned HTTP " + response.status);
    const s = await response.json();
    if (!s.ok) throw Object.assign(new Error(s.error||"coordinator unreachable"), {detail:s.detail, data:s});
    S = s; downSince = 0; el.className=""; el.title="";
    el.textContent = "live · coordinator "+s.coordinator+" · updated "+dur(Math.max(0, nowS()-s.at))+" ago";
    render();
  } catch(e) {
    downSince ||= Date.now();
    const msg = e instanceof TypeError ? "Can't reach the visualizer server. Retrying every second." : e.message;
    el.className="bad"; el.title=e.detail||""; el.textContent = msg+" (down "+dur((Date.now()-downSince)/1000)+")";
    S = {...(S||{}), ...(e.data||{}), ok:false}; render();
  } finally { setTimeout(poll, document.hidden ? 5000 : 1000); }
}
poll();
