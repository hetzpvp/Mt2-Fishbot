"use strict";
// Fishbot test viewer: one page, no build step. State in S, DOM by id.

const $ = (id) => document.getElementById(id);
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const KINDS = ["action", "status", "game", "assert", "line", "fixture", "detail", "result", "phase", "session"];
const KIND_LABEL = { action: "inputs", status: "bot status", game: "game", assert: "checks", line: "test lines",
  fixture: "fixtures", detail: "detail log", result: "result", phase: "phases", session: "session" };
const ROW = 22;

const S = {
  runs: [], stamp: null, run: null, catalog: null, tests: {}, files: [], reviews: {}, audit: null,
  sel: null, selFile: null, selFileTests: null, watchRunning: true, test: null, cursor: 0, follow: true, playing: false, playT: 0,
  kinds: new Set(KINDS), view: [], sources: {}, dtab: "timeline", sideTab: "tests",
};

// ------------------------------------------------------------------ fetch
async function api(path, body) {
  const opt = body === undefined ? {} : { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) };
  const r = await fetch(path, opt);
  const data = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(data.error || r.statusText);
  return data;
}
function toast(msg) {
  const d = document.createElement("div");
  d.className = "toast"; d.textContent = msg;
  document.body.appendChild(d);
  setTimeout(() => d.remove(), 6000);
}
const baseId = (id) => id.split("[")[0];
const shortName = (id) => id.split("::").slice(1).join(" › ") || id;

// ------------------------------------------------------------------ init
async function init() {
  bindUi();
  await loadCatalog();
  await loadRuns();
  // #run=<stamp>&test=<nodeid>&tab=<detail tab>: a link to one test of one run
  const h = new URLSearchParams(location.hash.slice(1));
  if (h.get("tab")) { S.dtab = h.get("tab"); markTab(); }
  if (h.get("test")) S.sel = h.get("test");
  const run = S.runs.find((r) => r.stamp === h.get("run")) || S.runs[0];
  if (run) await selectRun(run.stamp);
  if (h.get("side")) { const b = document.querySelector(`#sideTabs [data-tab="${CSS.escape(h.get("side"))}"]`); if (b) b.click(); }
  setInterval(pollRun, 1000);
  setInterval(pollTest, 500);
  setInterval(pollThumbs, 2000);
}

async function loadCatalog() {
  const c = await api("/api/catalog");
  S.catalog = c; S.reviews = c.reviews || {}; S.files = c.files; S.tests = {};
  for (const f of c.files) for (const t of f.tests) S.tests[t.nodeid] = t;
  buildTree();
}

async function loadRuns() {
  S.runs = await api("/api/runs");
  const sel = $("runSel");
  sel.innerHTML = S.runs.length ? "" : "<option>no recorded runs yet</option>";
  for (const r of S.runs) {
    const o = document.createElement("option");
    o.value = r.stamp;
    o.textContent = `${r.stamp.replace(/^(\d{4})(\d\d)(\d\d)_(\d\d)(\d\d)(\d\d).*/, "$3.$2. $4:$5:$6")}  ${r.label || ""}`;
    sel.appendChild(o);
  }
  if (S.stamp) sel.value = S.stamp;
}

async function selectRun(stamp) {
  S.stamp = stamp; $("runSel").value = stamp;
  S.run = null;
  await pollRun(true);
  // Pick a test to show: a live one, else the first failure, else keep the selection
  const r = S.run;
  if (!r) return;
  const live = r.live.find((l) => l.test);
  const failed = r.order.find((id) => ["failed", "error"].includes(r.tests[id].outcome));
  const keep = S.sel && r.tests[S.sel];
  const pick = live ? live.test : keep ? S.sel : failed || r.order[0];
  if (pick) { S.test = null; S.sel = null; selectTest(pick, true); }
}

// ------------------------------------------------------------------ run polling
async function pollRun(force) {
  if (!S.stamp) return;
  if (!force && S.run && !S.run.running) return;
  let r;
  try { r = await api(`/api/run?stamp=${S.stamp}`); } catch (e) { return; }
  const wasRunning = S.run && S.run.running;
  S.run = r;
  renderRunInfo(); updateTreeStatus(); renderLive(); renderStepbar();
  $("runLog").textContent = r.log || "(no output captured: started outside the dashboard)";
  // Follow the test that is running (a step run always)
  const lives = r.live.filter((l) => l.test);
  if (r.running && lives.length && (S.watchRunning || r.run.step) && !lives.some((l) => l.test === S.sel)) {
    selectTest(lives[0].test, true);
  } else if (S.test && !S.test.summary) renderScreens();
  if (wasRunning && !r.running) { loadRuns(); S.audit = null; renderScreens(); }
}

function renderRunInfo() {
  const r = S.run;
  if (!r) { $("runInfo").textContent = ""; return; }
  const c = r.counts;
  const total = r.order.length;
  const done = (c.passed || 0) + (c.failed || 0) + (c.error || 0) + (c.skipped || 0);
  const bad = (c.failed || 0) + (c.error || 0);
  const pct = total ? Math.round(100 * done / total) : 0;
  const parts = [];
  for (const k of ["passed", "failed", "error", "skipped"]) if (c[k]) parts.push(`${c[k]} ${k}`);
  const mode = r.run && r.run.mode === "parallel" ? "parallel" : "one at a time";
  $("runInfo").innerHTML = (r.running ? `<span class="outcome running">● ${esc(r.step_label || "running")}</span> ` : r.exit != null ? `exit ${r.exit} · ` : "") +
    `<span class="progress" title="${pct}%"><div class="${bad ? "bad" : ""}" style="width:${pct}%"></div></span> ` +
    `${done}/${total} · ${esc(parts.join(" · "))} <span class="faint">(${mode})</span>`;
  $("btnStop").disabled = !r.running;
}

// ------------------------------------------------------------------ tree
function testRun(nodeid) {
  if (!S.run) return null;
  if (S.run.tests[nodeid]) return S.run.tests[nodeid];
  // parametrized: the first recorded variant
  const b = baseId(nodeid);
  for (const id of S.run.order) if (baseId(id) === b) return S.run.tests[id];
  return null;
}
function statusOf(nodeid) {
  const t = testRun(nodeid);
  if (!t) return "";
  return t.outcome || t.state || "";
}

const CAT_ORDER = () => (S.catalog.categories || []).map((c) => c.id);

function testRow(t, showFile) {
  const n = document.createElement("div");
  n.className = "tnode"; n.dataset.id = t.nodeid;
  n.title = t.doc || t.name;
  const real = t.category === "real-client";
  n.innerHTML = `<span class="dot"></span><span class="nm">${esc(t.name.replace(/^test_/, "").replace(/_/g, " "))}</span>` +
    `<span class="fl"></span><span class="fcount"></span>` +
    `<button class="run" title="Run this test">▶</button>` + (real ? "" : `<button class="stp" title="Step through this test">⏯</button>`);
  n.onclick = (e) => {
    if (e.target.classList.contains("run")) return runTargets([t.nodeid], shortName(t.nodeid));
    if (e.target.classList.contains("stp")) return launch("step", [t.nodeid]);
    selectTest(t.nodeid);
  };
  return n;
}

function fileBlock(file, tests, label) {
  const div = document.createElement("div");
  div.className = "file closed"; div.dataset.file = file;
  const head = document.createElement("div");
  head.className = "fname";
  head.innerHTML = `<span class="tw">▸</span><span>${esc(label)}</span><span class="count"></span><button class="run" title="Run these ${tests.length} tests, one at a time">▶</button>`;
  const all = S.files.find((f) => f.file === file);
  const whole = all && all.tests.length === tests.length;
  head.onclick = (e) => {
    if (e.target.classList.contains("run")) return runTargets(whole ? [file] : tests.map((t) => t.nodeid), label);
    toggleOpen(div); selectFile(file, tests);
  };
  div.appendChild(head);
  const box = document.createElement("div");
  box.className = "tests";
  let lastCls = null;
  for (const t of tests) {
    if (t.cls !== lastCls && t.cls) {
      const c = document.createElement("div");
      c.className = "cls"; c.textContent = t.cls;
      box.appendChild(c);
    }
    lastCls = t.cls;
    box.appendChild(testRow(t));
  }
  div.appendChild(box);
  return div;
}

function toggleOpen(el, open) {
  const closed = open === undefined ? !el.classList.contains("closed") : !open;
  el.classList.toggle("closed", closed);
  const tw = el.querySelector(".tw");
  if (tw) tw.textContent = closed ? "▸" : "▾";
}

function buildTree() {
  // Tests tab: by category (what the test runs against), then file
  const tree = $("tree");
  tree.innerHTML = "";
  for (const cat of S.catalog.categories || []) {
    if (cat.id === "real-client") continue;           // its own tab
    const files = [];
    for (const f of S.files) {
      const ts = f.tests.filter((t) => t.category === cat.id);
      if (ts.length) files.push([f, ts]);
    }
    if (!files.length) continue;
    const ids = files.flatMap(([, ts]) => ts.map((t) => t.nodeid));
    const div = document.createElement("div");
    div.className = "cat closed"; div.dataset.cat = cat.id;
    const head = document.createElement("div");
    head.className = "chead";
    head.innerHTML = `<span class="tw">▸</span><span class="cl">${esc(cat.label)}</span><span class="count"></span>` +
      `<button class="run" title="Run the ${ids.length} tests of this category, one at a time">▶</button>`;
    head.onclick = (e) => {
      if (e.target.classList.contains("run")) return runTargets(cat.id === "os" ? ["tests/os_layer"] : ids, cat.label);
      toggleOpen(div);
    };
    div.appendChild(head);
    const body = document.createElement("div");
    body.className = "cbody";
    body.innerHTML = `<div class="cabout">${esc(cat.about)}</div>`;
    for (const [f, ts] of files) body.appendChild(fileBlock(f.file, ts, f.file.replace(/^tests\//, "")));
    div.appendChild(body);
    tree.appendChild(div);
  }
  buildRealTree();
  updateTreeStatus(); applyFilter();
}

function buildRealTree() {
  // Real clients tab: by server instance, then module (one rig session each)
  const files = S.files.filter((f) => f.file.startsWith("tests/realclient/") && f.tests.length);
  const n = files.reduce((a, f) => a + f.tests.length, 0);
  $("realHead").innerHTML = `<div>The bots against real Metin2 clients of the local test rig, on hidden displays
    (safe while you play). One module is one session: up to 4 clients, each a different case, run together;
    each test checks one client's outcome. About 15 minutes for all; skipped when the rig is not there.</div>
    <button id="btnReal" class="accent">▶ Run all ${n} real-client tests</button>`;
  $("btnReal").onclick = () => launch("real");
  const box = $("realTree");
  box.innerHTML = "";
  const byInst = {};
  for (const f of files) (byInst[f.instance || "?"] = byInst[f.instance || "?"] || []).push(f);
  for (const [inst, fs] of Object.entries(byInst).sort()) {
    const div = document.createElement("div");
    div.className = "rinst";
    div.innerHTML = `<div class="ih"><span>${esc(inst)} server</span><span class="muted">${fs.length} sessions</span>` +
      `<span style="flex:1"></span><button class="run" style="visibility:visible">▶ run</button></div>`;
    div.querySelector(".run").onclick = () => runTargets(fs.map((f) => f.file), `real clients: ${inst} server`);
    for (const f of fs) {
      const m = document.createElement("div");
      m.className = "rmod file"; m.dataset.file = f.file;
      m.innerHTML = `<div class="mh"><span class="mn">${esc(f.file.replace(/^tests\/realclient\/test_/, "").replace(/\.py$/, "").replace(/_/g, " "))}</span>` +
        `<span class="count"></span><button class="run" title="Run this session">▶</button></div>` +
        `<div class="md">${esc(f.doc || "")}</div>`;
      const md = m.querySelector(".md");
      md.title = "click to show it all";
      md.onclick = () => md.classList.toggle("open");
      m.querySelector(".mh").onclick = (e) => {
        if (e.target.classList.contains("run")) return runTargets([f.file], f.file.replace(/^tests\//, ""));
        selectFile(f.file, f.tests);
      };
      const tl = document.createElement("div");
      tl.className = "tests";
      for (const t of f.tests) tl.appendChild(testRow(t));
      m.appendChild(tl);
      div.appendChild(m);
    }
    box.appendChild(div);
  }
}

function findingsOf(nodeid) {
  const t = S.tests[baseId(nodeid)];
  const out = t ? t.findings.slice() : [];
  if (S.audit) for (const f of S.audit.findings) if (f.nodeid === nodeid && f.source === "runtime") out.push(f);
  return out;
}

function updateTreeStatus() {
  for (const n of document.querySelectorAll(".tnode")) {
    const id = n.dataset.id;
    n.querySelector(".dot").className = "dot " + statusOf(id);
    const rv = S.reviews[id];
    const fl = n.querySelector(".fl");
    fl.className = "fl flag " + (rv ? rv.flag : "");
    fl.textContent = rv && rv.flag ? rv.flag : rv ? "note" : "";
    const fs = findingsOf(id).filter((f) => f.sev === "high" || f.sev === "medium");
    n.querySelector(".fcount").textContent = fs.length ? "⚑" + fs.length : "";
    n.classList.toggle("sel", id === S.sel);
  }
  for (const d of document.querySelectorAll(".file, .cat")) {
    const ids = [...d.querySelectorAll(".tnode")].map((n) => n.dataset.id);
    const st = ids.map(statusOf);
    const fail = st.filter((s) => s === "failed" || s === "error").length;
    const done = st.filter((s) => s && s !== "queued" && s !== "running").length;
    const run = st.filter((s) => s === "running").length;
    const c = d.querySelector(".count");
    if (c) c.innerHTML = `${run ? '<span class="outcome running">●</span> ' : ""}${fail ? `<span class="outcome failed">${fail}✗</span> ` : ""}${done ? done + "/" : ""}${ids.length}`;
    if (d.classList.contains("file")) d.classList.toggle("sel", d.dataset.file === S.selFile && !S.sel);
  }
}

function applyFilter() {
  const q = $("filter").value.trim().toLowerCase();
  const words = q.split(/\s+/).filter(Boolean);
  let shown = 0;
  for (const n of document.querySelectorAll("#tree .tnode, #realTree .tnode")) {
    const ok = words.every((w) => matchWord(S.tests[n.dataset.id], w));
    n.hidden = !ok;
    if (ok && n.closest("#tree")) shown++;
  }
  for (const d of document.querySelectorAll("#tree .file, #tree .cat")) {
    const any = [...d.querySelectorAll(".tnode")].some((n) => !n.hidden);
    d.hidden = !any;
    if (words.length && any) toggleOpen(d, true);
  }
  for (const c of document.querySelectorAll("#tree .cls")) c.hidden = !!words.length;
  $("treeInfo").textContent = `${shown} tests` + (words.length ? " match" : "") + " · real-client tests are in their own tab";
}
function matchWord(t, w) {
  const [k, v] = w.includes(":") ? w.split(/:(.*)/) : [null, w];
  if (k === "kind") return t.kinds.some((x) => x.includes(v));
  if (k === "status") return statusOf(t.nodeid).includes(v);
  if (k === "flag") return ((S.reviews[t.nodeid] || {}).flag || "").includes(v);
  if (k === "has" && v.startsWith("find")) return findingsOf(t.nodeid).some((f) => f.sev !== "info");
  if (k === "sev") return findingsOf(t.nodeid).some((f) => f.sev === v);
  return (t.nodeid + " " + (t.doc || "")).toLowerCase().includes(v);
}

function selectFile(file, tests) {
  S.selFile = file;
  S.selFileTests = tests ? tests.map((t) => t.nodeid) : null;
  updateTreeStatus();
}

function revealInTree(nodeid) {
  const n = document.querySelector(`.tnode[data-id="${CSS.escape(nodeid)}"]`);
  if (!n) return;
  const inReal = !!n.closest("#realTree");
  const want = inReal ? "real" : "tests";
  if (S.sideTab !== "audit" && S.sideTab !== want) document.querySelector(`#sideTabs [data-tab="${want}"]`).click();
  for (let el = n.parentElement; el && el.id !== "tree" && el.id !== "realTree"; el = el.parentElement)
    if (el.classList.contains("closed")) toggleOpen(el, true);
  n.scrollIntoView({ block: "nearest" });
}

// ------------------------------------------------------------------ test selection / loading
function selectTest(nodeid, quiet) {
  if (!quiet && S.run && S.run.running && S.watchRunning && !S.run.live.some((l) => l.test === nodeid)) {
    S.watchRunning = false; $("watchRunning").checked = false;     // looking at another test
  }
  if (S.sel === nodeid && S.test) return;
  S.sel = nodeid;
  history.replaceState(null, "", `#run=${S.stamp || ""}&test=${encodeURIComponent(nodeid)}`);
  const t = S.tests[baseId(nodeid)];
  S.selFile = t ? t.file : nodeid.split("::")[0];
  S.test = null; S.cursor = 0; S.playing = false; $("bPlay").textContent = "▶";
  updateTreeStatus(); revealInTree(baseId(nodeid));
  renderHead(); renderScreens(); renderTimeline(); renderDetailTab();
  loadTest();
}

async function loadTest() {
  const tr = testRun(S.sel);
  if (!tr || !S.stamp) { renderHead(); return; }
  const want = S.sel;
  const d = await api(`/api/test?stamp=${S.stamp}&dir=${encodeURIComponent(tr.dir)}`).catch(() => null);
  if (!d || S.sel !== want) return;
  S.test = { dir: tr.dir, events: d.events, frames: [], eo: d.eo, fo: 0, meta: d.meta, summary: d.summary, byScreen: {}, screens: [], label: {} };
  addFrames(d.frames); S.test.fo = d.fo;
  S.cursor = S.test.summary || !S.follow ? firstInterestingEvent() : Math.max(0, d.events.length - 1);
  renderAllForTest();
}
function firstInterestingEvent() {
  const ev = S.test.events;
  const i = ev.findIndex((e) => e.k === "result" && e.outcome === "failed");
  return i >= 0 ? i : 0;
}

async function pollTest() {
  if (!S.test || !S.stamp) {
    if (S.sel && !S.test && testRun(S.sel)) loadTest();
    return;
  }
  if (S.test.summary && !(S.run && S.run.running && testRun(S.sel)?.state === "running")) return;
  const want = S.sel, T = S.test;
  const d = await api(`/api/test?stamp=${S.stamp}&dir=${encodeURIComponent(T.dir)}&eo=${T.eo}&fo=${T.fo}`).catch(() => null);
  if (!d || S.sel !== want || S.test !== T) return;
  const atEnd = S.cursor >= T.events.length - 1;
  T.events.push(...d.events); T.eo = d.eo;
  addFrames(d.frames); T.fo = d.fo;
  T.meta = d.meta || T.meta;
  const finished = !T.summary && d.summary;
  T.summary = d.summary || T.summary;
  if (!d.events.length && !d.frames.length && !finished) { renderStepbar(); return; }
  if (S.follow && atEnd) S.cursor = Math.max(0, T.events.length - 1);
  if (finished) renderHead();
  rebuildView(); renderScreens(); renderTransport(); renderTimelineRows(true);
  if (S.dtab === "source" || S.dtab === "checks") renderDetailTab(true);
}

function addFrames(frames) {
  const T = S.test;
  // A screen is one picture source (sid); its tag can change once (S1 -> W1
  // when a bot claims it): frames are grouped by sid, shown under the newest tag.
  for (const f of frames) {
    const key = f.sid != null ? "#" + f.sid : f.s;
    let arr = T.byScreen[key];
    if (!arr) { arr = T.byScreen[key] = []; T.screens.push(key); }
    if (!arr.length || f.t >= arr[arr.length - 1].t) T.label[key] = f.s;
    let i = arr.length;
    while (i > 0 && arr[i - 1].t > f.t) i--;
    arr.splice(i, 0, f);
  }
  T.screens.sort((a, b) => screenOrder(T.label[a]) - screenOrder(T.label[b]) || T.label[a].localeCompare(T.label[b]));
}
const screenOrder = (tag) => tag === "fixture" ? 0 : /^W\d+$/.test(tag) ? 1 : 2;

function renderAllForTest() {
  renderHead(); rebuildView(); renderScreens(); renderTransport(); renderTimeline(); renderDetailTab(); renderStepbar();
}

// ------------------------------------------------------------------ header
function renderHead() {
  const id = S.sel;
  if (!id) { $("thead").innerHTML = '<div class="empty">No test selected.</div>'; return; }
  const t = S.tests[baseId(id)] || {};
  const tr = testRun(id);
  const sum = S.test && S.test.summary;
  const outcome = (tr && (tr.outcome || tr.state)) || (sum && sum.outcome) || "not in this run";
  const dur = (tr && tr.dur) ?? (sum && sum.duration);
  const kinds = (t.kinds || []).map((k) => `<span class="kind ${k}">${k}</span>`).join(" ");
  const rv = S.reviews[id] || {};
  const flags = ["", "ok", "questionable", "weak", "broken"].map((f) => `<option value="${f}" ${rv.flag === f ? "selected" : ""}>${f || "— review —"}</option>`).join("");
  const fs = findingsOf(id);
  const counts = sum ? sum.counts || {} : {};
  const stats = sum ? `${counts.action || 0} inputs · ${sumVals(sum.asserts)} checks run · ${sum.frames} frames` +
    (sum.stepped ? ' · <span class="outcome running">stepped (timing differs: the verdict is not comparable)</span>' : "") : "";
  const shared = S.test && S.test.meta && S.test.meta.shared_session;
  $("thead").innerHTML = `
    <h2>${esc(t.name || shortName(id))}</h2>
    <div class="where"><span class="mono">${esc(id.split("::")[0])}${t.line ? ":" + t.line : ""}</span>
      ${t.cls ? `<span>${esc(t.cls)}</span>` : ""} ${kinds}
      <span class="outcome ${outcome}">${esc(outcome)}</span>${dur != null ? `<span>${Number(dur).toFixed(2)} s</span>` : ""}
      <span class="muted">${stats}</span></div>
    ${shared ? `<div class="muted small">real-client session: recorded with the first test of this module (<a href="#" id="goShared">open it</a>); this test checks its outcome.</div>` : ""}
    ${t.doc ? `<div class="doc">${esc(t.doc)}</div>` : '<div class="doc faint">(no docstring)</div>'}
    ${t.class_doc ? `<div class="doc cdoc">${esc(t.class_doc)}</div>` : ""}
    ${fs.length ? `<div class="findings">${fs.map((f) => `<div class="finding"><span class="sev ${f.sev}">${f.sev}</span>${esc(f.text)}</div>`).join("")}</div>` : ""}
    <div class="review"><select id="rvFlag">${flags}</select>
      <textarea id="rvNote" placeholder="your note: what is wrong or missing in this test">${esc(rv.note || "")}</textarea>
      <button id="rvSave">Save</button></div>`;
  $("rvSave").onclick = saveReview;
  if (shared) $("goShared").onclick = (e) => { e.preventDefault(); openSharedSession(shared.dir); };
}
const sumVals = (o) => Object.values(o || {}).reduce((a, b) => a + b, 0);

function openSharedSession(dir) {
  if (!S.run) return;
  const id = S.run.order.find((i) => S.run.tests[i].dir === dir);
  if (id) selectTest(id);
}

async function saveReview() {
  try {
    S.reviews = await api("/api/review", { nodeid: S.sel, flag: $("rvFlag").value, note: $("rvNote").value });
    updateTreeStatus(); S.audit = null;
    toast("Saved to tests/test_reviews.json");
  } catch (e) { toast(e.message); }
}

// ------------------------------------------------------------------ screens
function frameAt(key, t) {
  const arr = S.test.byScreen[key];
  if (!arr || !arr.length) return null;
  let lo = 0, hi = arr.length - 1, best = null;
  while (lo <= hi) {
    const mid = (lo + hi) >> 1;
    if (arr[mid].t <= t + 1e-4) { best = arr[mid]; lo = mid + 1; } else hi = mid - 1;
  }
  return best || (S.test.label[key] === "fixture" ? null : arr[0]);
}

function isLive() {
  // the selected test is running and the view follows its newest moment
  const tr = S.sel && testRun(S.sel);
  return !!(S.run && S.run.running && tr && tr.state === "running" && S.follow && !S.run.run.step);
}

function renderScreens() {
  const box = $("screens");
  const T = S.test;
  if (T && isLive()) {
    // One smooth picture of all the test's windows, streamed (MJPEG) while it runs
    const key = `${S.stamp}/${T.dir}`;
    if (box.dataset.live !== key) {
      box.dataset.live = key;
      box.innerHTML = `<div class="livebox"><div class="sh"><span class="rec">● LIVE</span><span class="ti"></span></div>` +
        `<img alt="live picture of the running test" src="/api/stream?stamp=${S.stamp}&dir=${encodeURIComponent(T.dir)}&_=${Date.now()}"></div>`;
    }
    const ev = T.events[T.events.length - 1];
    box.querySelector(".ti").textContent = ev ? `${ev.tag ? ev.tag + " " : ""}${ev.x}` : "starting…";
    return;
  }
  if (box.dataset.live) { box.dataset.live = ""; box.innerHTML = ""; }
  if (!T) {
    box.innerHTML = `<div class="empty">${S.sel ? (testRun(S.sel) ? "Loading…" : "This test is not in the selected run. Run it, or pick another run.") : "Select a test on the left."}</div>`;
    return;
  }
  if (!T.screens.length) {
    box.innerHTML = '<div class="empty">No screens recorded: this test does not draw a game window or load a fixture picture (pure logic, or its own fake capture).</div>';
    return;
  }
  const ev = T.events[S.cursor];
  const t = ev ? ev.t : 0;
  for (const key of T.screens) {
    const tag = T.label[key];
    let el = box.querySelector(`.screen[data-key="${CSS.escape(key)}"]`);
    if (!el) {
      if (box.querySelector(".empty")) box.innerHTML = "";
      el = document.createElement("div");
      el.className = "screen"; el.dataset.key = key;
      el.innerHTML = `<div class="sh"><span class="tag"></span><span class="ti"></span><span class="when"></span></div>
        <div class="box"><img alt=""><canvas></canvas></div><div class="cap"></div>`;
      el.querySelector("img").onload = () => drawOverlay(el, key);
      box.appendChild(el);
    }
    const fr = frameAt(key, t);
    el.querySelector(".tag").textContent = tag;
    el.querySelector(".ti").textContent = fr ? fr.ti : "";
    el.querySelector(".when").textContent = fr ? `frame at ${fr.t.toFixed(2)} s` : "not yet";
    const img = el.querySelector("img");
    const src = fr ? `/runs/${S.stamp}/t/${encodeURIComponent(T.dir)}/${fr.f}` : "";
    if (fr && img.getAttribute("src") !== src) img.setAttribute("src", src);
    else drawOverlay(el, key);
    el.classList.toggle("active", !!ev && ev.tag === tag);
    const cap = el.querySelector(".cap");
    const last = lastActionOn(tag, S.cursor);
    cap.textContent = last ? `${last.x}${last.win && last.a !== "move_to" ? `  at (${last.win[0]}, ${last.win[1]})` : ""}` : "";
    cap.classList.toggle("outside", !!(last && last.outside));
  }
}

function lastActionOn(tag, upto) {
  const ev = S.test.events;
  for (let i = Math.min(upto, ev.length - 1); i >= 0 && upto - i < 4000; i--) {
    if (ev[i].k === "action" && ev[i].tag === tag) return ev[i];
    if (ev[i].k === "fixture" && tag === "fixture") return ev[i];
  }
  return null;
}

function drawOverlay(el, key) {
  const T = S.test;
  if (!T) return;
  const tag = T.label[key];
  const img = el.querySelector("img"), cv = el.querySelector("canvas");
  const w = img.clientWidth, h = img.clientHeight;
  if (!w || !h) return;
  cv.width = w * devicePixelRatio; cv.height = h * devicePixelRatio;
  const g = cv.getContext("2d");
  g.scale(devicePixelRatio, devicePixelRatio);
  const cur = T.events[S.cursor];
  if (!cur) return;
  const fr = frameAt(key, cur.t);
  if (!fr) return;
  const sx = w / fr.w, sy = h / fr.h;
  // the rectangle the bot read last
  const grab = (cur.tag === tag && cur.grab) || fr.g;
  if (grab) {
    g.setLineDash([4, 3]); g.strokeStyle = "rgba(240,180,90,.8)"; g.lineWidth = 1;
    g.strokeRect(grab[0] * sx, grab[1] * sy, grab[2] * sx, grab[3] * sy);
    g.setLineDash([]);
  }
  // the last few inputs on this screen, newest brightest
  const recent = [];
  for (let i = S.cursor; i >= 0 && recent.length < 8 && cur.t - T.events[i].t < 3; i--) {
    const e = T.events[i];
    if (e.k === "action" && e.tag === tag && e.win) recent.push(e);
  }
  recent.reverse().forEach((e, n) => {
    const x = e.win[0] * sx, y = e.win[1] * sy, newest = n === recent.length - 1;
    const alpha = newest ? 1 : 0.25 + 0.5 * (n / recent.length);
    g.strokeStyle = e.outside ? `rgba(255,107,107,${alpha})` : `rgba(106,167,255,${alpha})`;
    g.fillStyle = g.strokeStyle; g.lineWidth = newest ? 2 : 1;
    if (e.a === "move_to") {
      g.beginPath(); g.moveTo(x - 6, y); g.lineTo(x + 6, y); g.moveTo(x, y - 6); g.lineTo(x, y + 6); g.stroke();
    } else {
      g.beginPath(); g.arc(x, y, newest ? 11 : 7, 0, Math.PI * 2); g.stroke();
      g.beginPath(); g.arc(x, y, 2.5, 0, Math.PI * 2); g.fill();
    }
    if (newest && cur === e) {
      g.font = "12px ui-monospace, monospace";
      const label = e.x;
      const tw = g.measureText(label).width + 8;
      const lx = Math.min(Math.max(2, x + 12), w - tw - 2), ly = Math.max(14, y - 10);
      g.fillStyle = "rgba(20,23,28,.85)"; g.fillRect(lx, ly - 13, tw, 17);
      g.fillStyle = "#fff"; g.fillText(label, lx + 4, ly);
    }
  });
}
window.addEventListener("resize", () => { if (S.test) for (const el of document.querySelectorAll(".screen")) drawOverlay(el, el.dataset.key); });

// ------------------------------------------------------------------ transport
function renderTransport() {
  const T = S.test;
  const n = T ? T.events.length : 0;
  const sl = $("slider");
  sl.max = Math.max(0, n - 1); sl.value = S.cursor;
  const ev = T && T.events[S.cursor];
  $("tpos").textContent = ev ? `#${S.cursor + 1}/${n} · ${ev.t.toFixed(2)} s` : "";
}

function setCursor(i, fromList) {
  const T = S.test;
  if (!T || !T.events.length) return;
  S.cursor = Math.max(0, Math.min(T.events.length - 1, i));
  S.playT = T.events[S.cursor].t;
  renderScreens(); renderTransport(); renderTimelineRows(!fromList);
  if (S.dtab === "source") renderSourceCursor();
}
function stepVisible(dir) {
  const v = S.view;
  if (!v.length) return;
  let j = v.findIndex((i) => i >= S.cursor);
  if (j < 0) j = v.length - 1;
  if (dir > 0) j = v[j] > S.cursor ? j : j + 1;
  else j = j - 1;
  j = Math.max(0, Math.min(v.length - 1, j));
  setCursor(v[j]);
}
function nextOfKind(kind) {
  const ev = S.test ? S.test.events : [];
  for (let i = S.cursor + 1; i < ev.length; i++) if (ev[i].k === kind) return setCursor(i);
}

function tickPlay() {
  if (!S.playing || !S.test) return;
  const ev = S.test.events;
  S.playT += 0.05 * Number($("speed").value);
  let i = S.cursor;
  while (i + 1 < ev.length && ev[i + 1].t <= S.playT) i++;
  if (i !== S.cursor) setCursor(i);
  if (i >= ev.length - 1) { S.playing = false; $("bPlay").textContent = "▶"; }
}
setInterval(tickPlay, 50);

// ------------------------------------------------------------------ timeline
function rebuildView() {
  const ev = S.test ? S.test.events : [];
  S.view = [];
  for (let i = 0; i < ev.length; i++) if (S.kinds.has(ev[i].k)) S.view.push(i);
}

function renderTimeline() {
  const f = $("evFilters");
  const counts = {};
  if (S.test) for (const e of S.test.events) counts[e.k] = (counts[e.k] || 0) + 1;
  f.innerHTML = KINDS.filter((k) => counts[k] || ["action", "assert", "status"].includes(k)).map((k) =>
    `<span class="chip ${S.kinds.has(k) ? "on" : ""}" data-k="${k}">${KIND_LABEL[k]} ${counts[k] || 0}</span>`).join("");
  for (const c of f.querySelectorAll(".chip")) c.onclick = () => {
    const k = c.dataset.k;
    S.kinds.has(k) ? S.kinds.delete(k) : S.kinds.add(k);
    rebuildView(); renderTimeline();
  };
  renderTimelineRows(true);
}

function renderTimelineRows(scrollToCursor) {
  const list = $("evList"), space = list.firstChild;
  const v = S.view;
  space.style.height = v.length * ROW + "px";
  if (scrollToCursor && v.length) {
    let j = v.findIndex((i) => i >= S.cursor);
    if (j < 0) j = v.length - 1;
    const y = j * ROW;
    if (y < list.scrollTop || y > list.scrollTop + list.clientHeight - ROW * 2) list.scrollTop = Math.max(0, y - list.clientHeight / 2);
  }
  const first = Math.max(0, Math.floor(list.scrollTop / ROW) - 10);
  const last = Math.min(v.length, first + Math.ceil(list.clientHeight / ROW) + 20);
  const ev = S.test ? S.test.events : [];
  let html = "";
  for (let j = first; j < last; j++) {
    const e = ev[v[j]];
    let cls = `vrow k-${e.k}`;
    if (e.k === "assert") cls += e.ok === false ? " fail" : e.ok === "ran" ? " ran" : "";
    if (e.k === "result" && e.outcome === "failed") cls += " failed";
    if (e.outside) cls += " outside";
    if (v[j] === S.cursor) cls += " cur";
    const mark = e.k === "assert" ? (e.ok === false ? "✗ " : e.ok === "ctx" ? "⟳ " : "✓ ") : e.k === "line" ? "▸ " : "";
    let text = e.k === "assert" && e.code && e.fn !== "assert" ? `${e.code}   → ${e.x}` : e.x;
    if (e.k === "result" && e.msg) text += ` — ${e.msg}`;
    if (e.k === "detail" && e.cat) text = `${e.cat} ${text}`;
    if (e.k === "status" && e.tag) text = text.replace(`[${e.tag}] `, "");
    const src = e.src ? e.src.replace(/^tests\//, "") : "";
    html += `<div class="${cls}" style="top:${j * ROW}px" data-i="${v[j]}" title="${esc(text + (e.err ? "\n" + e.err : ""))}">` +
      `<span class="t">${e.t.toFixed(3)}</span><span class="g">${esc(e.tag || "")}</span>` +
      `<span class="x">${mark}${esc(text)}</span><span class="s">${esc(src)}</span></div>`;
  }
  space.innerHTML = html;
}

// ------------------------------------------------------------------ detail tabs
function renderDetailTab(soft) {
  const tab = S.dtab;
  for (const [k, id] of Object.entries({ timeline: "dTimeline", source: "dSource", checks: "dChecks", failure: "dFailure", files: "dFiles", log: "dLog" }))
    $(id).hidden = k !== tab;
  if (tab === "source") renderSource(soft);
  else if (tab === "checks") renderChecks();
  else if (tab === "failure") renderFailure();
  else if (tab === "files") renderFiles();
  else if (tab === "timeline") renderTimelineRows(true);
}

async function getSource(file) {
  if (!S.sources[file]) {
    const r = await fetch(`/api/source?file=${encodeURIComponent(file)}`);
    S.sources[file] = r.ok ? (await r.text()).split("\n") : ["(source not available)"];
  }
  return S.sources[file];
}

function assertStatus() {
  // {"file:line": {pass, fail, ran}} from the recorded checks
  const out = {};
  if (!S.test) return out;
  for (const e of S.test.events) {
    if (e.k !== "assert" || !e.src) continue;
    const o = out[e.src] || (out[e.src] = { pass: 0, fail: 0, ran: 0 });
    if (e.ok === false) o.fail++; else if (e.ok === "ran") o.ran++; else o.pass++;
  }
  return out;
}

async function renderSource(soft) {
  const t = S.tests[baseId(S.sel || "")];
  const pane = $("dSource");
  if (!t) { pane.innerHTML = '<div class="empty">No source.</div>'; return; }
  const lines = await getSource(t.file);
  if (soft && pane.dataset.file === t.file && pane.dataset.n === String(S.test ? S.test.events.length : 0)) return renderSourceCursor();
  const hit = new Set(((S.test && S.test.summary && S.test.summary.lines) || {})[t.file] || []);
  if (S.test) for (const e of S.test.events) if (e.src && e.src.startsWith(t.file + ":")) hit.add(Number(e.src.split(":").pop()));
  const st = assertStatus();
  const asserts = new Set(t.asserts.map((a) => a.line));
  const ran = S.test && (S.test.summary || S.test.events.length);
  let html = '<div class="src">';
  lines.forEach((text, i) => {
    const no = i + 1, key = `${t.file}:${no}`, s = st[key];
    let mk = "", mc = "";
    if (s) { mk = s.fail ? "✗" : "✓"; mc = s.fail ? "fail" : "pass"; }
    else if (asserts.has(no) && ran && S.test.summary) { mk = "∅"; mc = "never"; }
    const cls = `ln${no >= t.line && no <= t.end ? " intest" : ""}${hit.has(no) ? " hit" : ""}`;
    html += `<div class="${cls}" data-no="${no}"><span class="no">${no}</span><span class="mk ${mc}" title="${s ? `${s.pass} passed, ${s.fail} failed, ${s.ran} ran` : mc === "never" ? "this check never ran" : ""}">${mk}</span>${esc(text) || " "}</div>`;
  });
  pane.innerHTML = html + "</div>";
  pane.dataset.file = t.file; pane.dataset.n = String(S.test ? S.test.events.length : 0);
  renderSourceCursor(true);
}

function renderSourceCursor(scroll) {
  const pane = $("dSource"), t = S.tests[baseId(S.sel || "")];
  if (!t || !S.test) return;
  let line = null;
  for (let i = S.cursor; i >= 0; i--) {
    const e = S.test.events[i];
    if (e.src && e.src.startsWith(t.file + ":") && (e.k === "line" || e.k === "assert" || e.k === "result")) { line = Number(e.src.split(":").pop()); break; }
  }
  for (const el of pane.querySelectorAll(".ln.cur")) el.classList.remove("cur");
  const target = pane.querySelector(`.ln[data-no="${line || t.line}"]`);
  if (target) {
    if (line) target.classList.add("cur");
    if (scroll !== false) target.scrollIntoView({ block: "center" });
  }
}

function renderChecks() {
  const t = S.tests[baseId(S.sel || "")];
  const pane = $("dChecks");
  if (!t) { pane.innerHTML = ""; return; }
  const st = assertStatus();
  const done = S.test && S.test.summary;
  let html = `<div class="section"><h3>Checks written in the test (${t.asserts.length})</h3>`;
  if (!t.asserts.length) html += '<div class="muted">none directly in the test body</div>';
  else {
    html += '<table class="checks"><tr><th>line</th><th>check</th><th>this run</th></tr>';
    for (const a of t.asserts) {
      const s = st[`${t.file}:${a.line}`];
      const res = s ? (s.fail ? `<span class="outcome failed">✗ failed</span>` : `<span class="outcome passed">✓ ${s.pass + s.ran}×</span>`) :
        done ? '<span class="outcome" style="color:var(--amber)">never ran</span>' : '<span class="muted">—</span>';
      html += `<tr class="click" data-line="${a.line}"><td class="mono">${a.line}</td><td class="mono">${esc(a.code)}${a.loop ? ' <span class="kind">in loop</span>' : ""}${a.truthy ? ' <span class="kind">truthy</span>' : ""}</td><td>${res}</td></tr>`;
    }
    html += "</table>";
  }
  if (t.helpers.length) {
    html += `<h3>Checks in helpers it calls</h3><table class="checks"><tr><th>helper</th><th>line</th><th>checks</th></tr>`;
    for (const h of t.helpers) html += `<tr class="click" data-line="${h.line}"><td class="mono">${esc(h.name)}</td><td class="mono">${h.line}</td><td>${h.n}${h.truthy ? ' <span class="kind">truthy only</span>' : ""}</td></tr>`;
    html += "</table>";
  }
  const fs = findingsOf(S.sel);
  html += `<h3>Findings</h3>${fs.length ? fs.map((f) => `<div class="finding"><span class="sev ${f.sev}">${f.sev}</span>${esc(f.text)}</div>`).join("") : '<div class="muted">none</div>'}`;
  if (S.test) {
    const ev = S.test.events.map((e, i) => [e, i]).filter(([e]) => e.k === "assert");
    html += `<h3>Checks that ran, in order (${ev.length})</h3><table class="checks"><tr><th>t</th><th>check</th><th>values</th></tr>`;
    for (const [e, i] of ev.slice(0, 1500))
      html += `<tr class="click" data-i="${i}"><td class="mono">${e.t.toFixed(2)}</td><td class="mono">${e.ok === false ? "✗" : "✓"} ${esc(e.code || e.x)}</td><td class="mono muted">${esc(e.fn === "assert" ? "" : e.x)}${e.err ? `<div class="outcome failed">${esc(e.err)}</div>` : ""}</td></tr>`;
    html += "</table>";
  }
  pane.innerHTML = html + "</div>";
  for (const r of pane.querySelectorAll("tr.click")) r.onclick = () => {
    if (r.dataset.i) { setCursor(Number(r.dataset.i)); return; }
    S.dtab = "source"; markTab(); renderDetailTab();
    setTimeout(() => { const el = $("dSource").querySelector(`.ln[data-no="${r.dataset.line}"]`); if (el) el.scrollIntoView({ block: "center" }); }, 50);
  };
}

function renderFailure() {
  const tr = testRun(S.sel);
  const err = (S.test && S.test.summary && S.test.summary.error) || (tr && tr.err) || (tr && tr.msg);
  $("dFailure").innerHTML = err ? `<pre class="err">${esc(err)}</pre>` : '<div class="empty">No failure in this run.</div>';
}

async function renderFiles() {
  const pane = $("dFiles");
  const m = S.test && S.test.meta;
  const folder = (S.test && S.test.summary && S.test.summary.session) || (m && (m.session || (m.shared_session && m.shared_session.folder)));
  if (!folder) { pane.innerHTML = '<div class="empty">Only real-client tests have a session folder (start / end screenshots, bot log, diagnostic log, final DB state).</div>'; return; }
  const files = await api(`/api/session?path=${encodeURIComponent(folder)}`).catch(() => []);
  const url = (n) => `/api/session?path=${encodeURIComponent(folder)}&name=${encodeURIComponent(n)}`;
  let html = `<div class="section files"><div class="muted mono small">${esc(folder)}</div>`;
  for (const f of files) {
    if (/\.png$|\.jpg$/.test(f.name) && !f.name.includes("/diagnostics/")) html += `<h3>${esc(f.name)}</h3><img src="${url(f.name)}" loading="lazy">`;
  }
  html += "<h3>Files</h3>" + files.map((f) => `<div><a href="${url(f.name)}" target="_blank">${esc(f.name)}</a> <span class="muted small">${(f.size / 1024).toFixed(1)} KB</span></div>`).join("");
  pane.innerHTML = html + "</div>";
}

function markTab() {
  for (const b of document.querySelectorAll("#detailTabs button")) b.classList.toggle("on", b.dataset.dtab === S.dtab);
}

// ------------------------------------------------------------------ live strip
function renderLive() {
  const strip = $("liveStrip");
  let live = S.run && S.run.running ? S.run.live.filter((l) => l.test) : [];
  if (live.length < 2) live = [];          // one test at a time: the main view shows it
  const keep = new Set(live.map((l) => l.worker + l.pid));
  for (const c of [...strip.children]) if (!keep.has(c.dataset.k)) c.remove();
  for (const l of live) {
    const k = l.worker + l.pid;
    let c = strip.querySelector(`[data-k="${CSS.escape(k)}"]`);
    if (!c) {
      c = document.createElement("div");
      c.className = "lcard"; c.dataset.k = k;
      c.innerHTML = '<img alt=""><div class="lt"></div><div class="le"></div>';
      strip.appendChild(c);
    }
    c.onclick = () => selectTest(l.test);
    c.dataset.dir = l.dir;
    c.classList.toggle("sel", l.test === S.sel);
    c.querySelector(".lt").textContent = `${l.phase ? l.phase + " " : ""}${l.worker}: ${shortName(l.test)}`;
    c.querySelector(".le").textContent = l.last ? `${l.last.tag ? l.last.tag + " " : ""}${l.last.x}` : "";
  }
}
async function pollThumbs() {
  if (!S.run || !S.run.running) return;
  for (const c of $("liveStrip").children) {
    const fr = await api(`/api/latest?stamp=${S.stamp}&dir=${encodeURIComponent(c.dataset.dir)}`).catch(() => ({}));
    const any = Object.values(fr).sort((a, b) => b.t - a.t)[0];
    if (any) c.querySelector("img").src = `/runs/${S.stamp}/t/${encodeURIComponent(c.dataset.dir)}/${any.f}`;
  }
}

// ------------------------------------------------------------------ step bar
function renderStepbar() {
  const bar = $("stepbar");
  const step = S.run && S.run.run && S.run.run.step;
  bar.hidden = !step;
  if (!step) return;
  const l = S.run.live.find((x) => x.step);
  const st = l && l.step;
  const held = $("held");
  if (!S.run.running) { held.textContent = "finished"; held.className = "held"; }
  else if (!st) { held.textContent = "starting…"; held.className = "held"; }
  else if (st.held.length) {
    const h = st.held[0];
    held.textContent = `holding ${h.tag ? h.tag + " " : ""}${h.kind === "line" ? "before line: " : "before "}${h.text || ""}` + (st.held.length > 1 ? `  (+${st.held.length - 1} more waiting)` : "");
    held.className = "held waiting";
    // jump to the held event
    if (S.test && h.i != null && h.i < S.test.events.length && S.follow && S.cursor !== h.i) setCursor(h.i);
  } else { held.textContent = st.free ? "running freely" : st.until ? "running to the next check" : "running to the next step"; held.className = "held"; }
  for (const b of bar.querySelectorAll("[data-break]")) if (st && st.breaks && document.activeElement !== b) b.checked = !!st.breaks[b.dataset.break];
  for (const b of bar.querySelectorAll("button")) b.disabled = !S.run.running;
  const tags = S.test ? S.test.screens.map((k) => S.test.label[k]).filter((s) => /^W\d+$/.test(s)) : [];
  const wins = $("sWins");
  if (tags.length > 1 && wins.dataset.tags !== tags.join()) {
    wins.dataset.tags = tags.join();
    wins.innerHTML = '<span class="muted">windows:</span> ' + tags.map((t) => `<label><input type="checkbox" data-win="${t}" checked> ${t}</label>`).join(" ");
    for (const c of wins.querySelectorAll("input")) c.onchange = () => sendControl(null);
  }
}

async function sendControl(cmd) {
  const breaks = {};
  for (const b of document.querySelectorAll("[data-break]")) breaks[b.dataset.break] = b.checked;
  const wins = [...document.querySelectorAll("[data-win]")];
  const body = { stamp: S.stamp, cmd, breaks };
  if (wins.length) body.windows = wins.every((w) => w.checked) ? null : wins.filter((w) => w.checked).map((w) => w.dataset.win);
  try { await api("/api/control", body); setTimeout(() => pollRun(true), 150); } catch (e) { toast(e.message); }
}

// ------------------------------------------------------------------ audit
async function renderAudit() {
  const list = $("auditList");
  if (!S.audit) {
    list.innerHTML = '<div class="empty">Reading the tests and every recorded run…</div>';
    S.audit = await api("/api/audit");
    updateTreeStatus();
  }
  const a = S.audit;
  const sevs = S.auditSev || (S.auditSev = new Set(["high", "medium", "low"]));
  const counts = {};
  for (const f of a.findings) counts[f.sev] = (counts[f.sev] || 0) + 1;
  $("auditHead").innerHTML = ["high", "medium", "low", "info"].map((s) =>
    `<span class="chip ${sevs.has(s) ? "on" : ""}" data-sev="${s}"><span class="sev ${s}">${s}</span>${counts[s] || 0}</span>`).join("") +
    `<span class="muted small">${a.tests} tests · ${Object.keys(a.recorded).length} recorded</span>`;
  for (const c of $("auditHead").querySelectorAll(".chip")) c.onclick = () => {
    const s = c.dataset.sev; sevs.has(s) ? sevs.delete(s) : sevs.add(s); renderAudit();
  };
  const rows = a.findings.filter((f) => sevs.has(f.sev)).slice(0, 1500);
  list.innerHTML = rows.map((f) => `<div class="arow" data-id="${esc(f.nodeid)}"><div><span class="sev ${f.sev}">${f.sev}</span>${esc(f.text)}</div>` +
    `<div class="an">${esc(shortName(f.nodeid))} · ${esc(f.nodeid.split("::")[0].replace(/^tests\//, ""))} · ${f.source}</div></div>`).join("") ||
    '<div class="empty">Nothing at these levels.</div>';
  for (const r of list.querySelectorAll(".arow")) r.onclick = () => selectTest(r.dataset.id);
}

// ------------------------------------------------------------------ launching
function runTargets(targets, label) { return launch("tests", targets, label); }

async function launch(kind, targets, label) {
  if (!targets && (kind === "tests" || kind === "step")) {
    if (S.sel) targets = [S.sel];
    else if (S.selFile && kind === "tests") targets = S.selFileTests || [S.selFile];
    else return toast(kind === "step" ? "Select a test to step through." : "Select a test, a file or a category.");
  }
  if (kind === "step" && targets[0].startsWith("tests/realclient/"))
    return toast("Real-client tests can't be stepped live (the game server keeps running). Run them, then step through the recording.");
  const options = { detail: $("optDetail").checked, mode: $("optMode").value, label };
  try {
    const r = await api("/api/launch", { kind, targets: targets || [], options });
    await loadRuns();
    S.test = null; S.sel = null;
    S.watchRunning = true; $("watchRunning").checked = true;
    S.follow = true; $("follow").checked = true;
    await selectRun(r.stamp);
  } catch (e) { toast(e.message); }
}

// ------------------------------------------------------------------ UI bindings
function bindUi() {
  $("runSel").onchange = (e) => selectRun(e.target.value);
  $("filter").oninput = applyFilter;
  $("btnUnit").onclick = () => launch("unit");
  $("btnRunSel").onclick = () => launch("tests");
  $("btnStep").onclick = () => launch("step");
  $("watchRunning").onchange = (e) => { S.watchRunning = e.target.checked; if (S.watchRunning) pollRun(true); };
  $("btnStop").onclick = async () => { try { await api("/api/stop", { stamp: S.stamp }); } catch (e) { toast(e.message); } };
  for (const b of document.querySelectorAll("#sideTabs button")) b.onclick = () => {
    S.sideTab = b.dataset.tab;
    for (const x of document.querySelectorAll("#sideTabs button")) x.classList.toggle("on", x === b);
    $("tabTests").hidden = S.sideTab !== "tests"; $("tabAudit").hidden = S.sideTab !== "audit";
    $("tabReal").hidden = S.sideTab !== "real";
    if (S.sideTab === "audit") renderAudit();
  };
  for (const b of document.querySelectorAll("#detailTabs button")) b.onclick = () => { S.dtab = b.dataset.dtab; markTab(); renderDetailTab(); };
  $("slider").oninput = (e) => { S.follow = false; $("follow").checked = false; setCursor(Number(e.target.value)); };
  $("bFirst").onclick = () => setCursor(0);
  $("bPrev").onclick = () => stepVisible(-1);
  $("bNext").onclick = () => stepVisible(1);
  $("bNextAct").onclick = () => nextOfKind("action");
  $("bNextCheck").onclick = () => nextOfKind("assert");
  $("bPlay").onclick = togglePlay;
  $("follow").onchange = (e) => { S.follow = e.target.checked; if (S.follow && S.test) setCursor(S.test.events.length - 1); };
  $("evList").addEventListener("scroll", () => renderTimelineRows(false));
  $("evList").addEventListener("click", (e) => {
    const row = e.target.closest(".vrow");
    if (row) { S.follow = false; $("follow").checked = false; setCursor(Number(row.dataset.i), true); }
  });
  $("sNext").onclick = () => sendControl("next");
  $("sAssert").onclick = () => sendControl("to_assert");
  $("sCont").onclick = () => sendControl("continue");
  $("sPause").onclick = () => sendControl("pause");
  for (const b of document.querySelectorAll("[data-break]")) b.onchange = () => sendControl(null);
  document.addEventListener("keydown", (e) => {
    if (["INPUT", "TEXTAREA", "SELECT"].includes(e.target.tagName)) return;
    if (e.key === "ArrowRight") { e.preventDefault(); stepVisible(1); }
    else if (e.key === "ArrowLeft") { e.preventDefault(); stepVisible(-1); }
    else if (e.key === " ") { e.preventDefault(); togglePlay(); }
    else if (e.key === "n" && !$("stepbar").hidden) sendControl("next");
  });
}
function togglePlay() {
  if (!S.test) return;
  S.playing = !S.playing;
  if (S.playing) {
    S.follow = false; $("follow").checked = false;
    if (S.cursor >= S.test.events.length - 1) setCursor(0);
    S.playT = S.test.events[S.cursor] ? S.test.events[S.cursor].t : 0;
  }
  $("bPlay").textContent = S.playing ? "❚❚" : "▶";
}

init().catch((e) => { toast("Could not start: " + e.message); console.error(e.stack); });
