"use strict";

/* Call analysis dashboard. Talks to the FastAPI app in app/main.py:
   polls the run list (5 s), the selected run (2 s) and service health (20 s).
   Visual rules come from DESIGN.md (Precision Light). */

const $ = (sel, root = document) => root.querySelector(sel);
const $$ = (sel, root = document) => [...root.querySelectorAll(sel)];
const SVGNS = "http://www.w3.org/2000/svg";

const STEP_ORDER = ["call_logs", "diarization", "analysis", "post_call"];
const STEP_META = {
  call_logs: { title: "Call logs" },
  diarization: { title: "Diarization" },
  analysis: { title: "LLM post call analysis" },
  post_call: { title: "Post Call Analysis file" },
};
const FILE_LABEL = {
  call_logs: "File 1, call logs",
  diarization: "File 2, diarized calls",
  analysis: "File 3, LLM analysis",
  post_call: "File 4, Post Call Analysis",
};
// Status is always icon + word + colour.
const STEP_STATUS = {
  pending: { label: "Not started", tone: "neutral", icon: "pending" },
  running: { label: "Running", tone: "info", icon: "running" },
  waiting: { label: "Needs you", tone: "accent", icon: "user" },
  done: { label: "Done", tone: "success", icon: "check-circle" },
  failed: { label: "Failed", tone: "danger", icon: "x-circle" },
  cancelled: { label: "Cancelled", tone: "neutral", icon: "minus-circle" },
  skipped: { label: "Skipped", tone: "neutral", icon: "minus" },
};
const RUN_STATUS = {
  running: { label: "Running", tone: "info", icon: "running" },
  awaiting_analysis: { label: "Needs you", tone: "accent", icon: "user" },
  completed: { label: "Completed", tone: "success", icon: "check-circle" },
  failed: { label: "Failed", tone: "danger", icon: "x-circle" },
  cancelled: { label: "Cancelled", tone: "neutral", icon: "minus-circle" },
};
const isPowerApps = (run) => !!(run && run.params && run.params.analysis_mode === "powerapps");
const isManual = (run, key) => key === "analysis" && !isPowerApps(run);
// A run made from the user's own PowerApps input file: only step 3 runs.
const isOwnFile = (run) => !!(run && run.params && run.params.source === "powerapps_file");
const activeSteps = (steps) => STEP_ORDER.filter((k) => (steps[k] && (steps[k].status || steps[k])) !== "skipped");
const statusOf = (map, s) => map[s] || { label: s, tone: "neutral", icon: "pending" };
const railState = (s) => ({ done: "done", running: "running", waiting: "needs", failed: "failed" })[s] || "pending";
const MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];

let selectedId = null;
let current = null;   // last fetched run
let runIds = [];      // run list order, for J / K
let svcPorts = {};    // service key -> port, from /api/health
let lastOk = 0;       // when the selected run last loaded
let stepEls = {};     // step key -> <li>
let extraSig = {};    // step key -> signature of the rendered files / drop zone
let statSig = {};     // step key -> signature of the rendered key-value list
let metaSig = "";
let verdictSig = "";
let railSig = "";
let logSig = "";
let runsSig = "";

// ------------------------------------------------------------------ helpers

async function api(path, opts = {}) {
  const res = await fetch(path, { cache: "no-store", ...opts });
  let body = null;
  try { body = await res.json(); } catch { /* non-JSON */ }
  if (!res.ok) throw new Error((body && body.detail) || `${res.status} ${res.statusText}`);
  return body;
}

function el(tag, attrs = {}, ...children) {
  const e = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs)) {
    if (v == null || v === false) continue;
    if (k === "class") e.className = v;
    else if (k.startsWith("on") && typeof v === "function") e.addEventListener(k.slice(2), v);
    else e.setAttribute(k, v === true ? "" : v);
  }
  for (const c of children) if (c != null && c !== false) e.append(c);
  return e;
}

function icon(name, cls = "") {
  const svg = document.createElementNS(SVGNS, "svg");
  svg.setAttribute("class", `ic ${cls}`.trim());
  svg.setAttribute("aria-hidden", "true");
  const use = document.createElementNS(SVGNS, "use");
  use.setAttribute("href", `#i-${name}`);
  svg.append(use);
  return svg;
}

const fmtNum = (n) => (n == null || n === "" ? "—" : Number(n).toLocaleString("en-US"));

function fmtSize(n) {
  if (n == null) return "";
  if (n < 1024) return `${n} B`;
  if (n < 1048576) return `${(n / 1024).toFixed(1)} KB`;
  return `${(n / 1048576).toFixed(1)} MB`;
}

function localInput(d) {
  const pad = (x) => String(x).padStart(2, "0");
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}T${pad(d.getHours())}:${pad(d.getMinutes())}`;
}

// Dates are shown exactly as written ("YYYY-MM-DDTHH:MM", the dialer's IST clock): no timezone maths.
function fmtStamp(s) {
  const m = /^(\d{4})-(\d{2})-(\d{2})(?:[T ](\d{2}):(\d{2}))?/.exec(s || "");
  if (!m) return s || "";
  const year = +m[1] !== new Date().getFullYear() ? ` ${m[1]}` : "";
  return `${+m[3]} ${MONTHS[+m[2] - 1]}${year}${m[4] ? `, ${m[4]}:${m[5]}` : ""}`;
}
const fmtRange = (from, to) => `${fmtStamp(from)} → ${to ? fmtStamp(to) : "now"}`;
const clock = (ms) => new Date(ms).toLocaleTimeString("en-GB", { hour12: false });

function ago(iso) {
  const s = (Date.now() - new Date(iso).getTime()) / 1000;
  if (!Number.isFinite(s)) return "";
  if (s < 45) return "just now";
  if (s < 3600) return `${Math.max(1, Math.round(s / 60))} min ago`;
  if (s < 86400) return `${Math.round(s / 3600)} h ago`;
  if (s < 7 * 86400) return `${Math.round(s / 86400)} d ago`;
  return fmtStamp(iso);
}

const portOf = (url) => { try { return new URL(url).port; } catch { return ""; } };
const hasFiles = (e) => [...((e.dataTransfer && e.dataTransfer.types) || [])].includes("Files");

function tag(st, cls = "") {
  return el("span", { class: `tag ${cls}`.trim(), "data-tone": st.tone }, icon(st.icon), st.label);
}
function setTag(node, st) {
  const sig = `${st.tone}|${st.label}`;
  if (node.dataset.sig === sig) return;
  node.dataset.sig = sig;
  node.dataset.tone = st.tone;
  node.replaceChildren(icon(st.icon), st.label);
}

const TOAST_ICON = { success: "check-circle", danger: "x-circle", info: "info", neutral: "minus-circle" };
function toast(message, tone = "info", ms = 5000) {
  const t = el("div", { class: "toast", "data-tone": tone, role: tone === "danger" ? "alert" : "status" },
    icon(TOAST_ICON[tone] || "info"), el("span", {}, message));
  $("#toasts").append(t);
  setTimeout(() => t.remove(), ms);
}

function confirmDialog() {
  const d = $("#confirm-dialog");
  d.returnValue = "";
  d.showModal();
  return new Promise((resolve) => d.addEventListener("close", () => resolve(d.returnValue === "yes"), { once: true }));
}

function dropTarget(node, onFiles) {
  let depth = 0;
  node.addEventListener("dragenter", (e) => { if (!hasFiles(e)) return; e.preventDefault(); depth++; node.classList.add("over"); });
  node.addEventListener("dragover", (e) => { if (hasFiles(e)) e.preventDefault(); });
  node.addEventListener("dragleave", () => { if (--depth <= 0) { depth = 0; node.classList.remove("over"); } });
  node.addEventListener("drop", (e) => {
    e.preventDefault();
    depth = 0;
    node.classList.remove("over");
    if (e.dataTransfer.files.length) onFiles(e.dataTransfer.files);
  });
}

// ------------------------------------------------------------------ shell: theme, drawer, views

function initTheme() {
  const btn = $("#theme-btn");
  const sync = () => {
    const dark = document.documentElement.dataset.theme === "dark";
    btn.setAttribute("aria-pressed", String(dark));
    $("use", btn).setAttribute("href", dark ? "#i-sun" : "#i-moon");
    $("span", btn).textContent = dark ? "Light theme" : "Dark theme";
  };
  sync();
  btn.addEventListener("click", () => {
    const next = document.documentElement.dataset.theme === "dark" ? "light" : "dark";
    document.documentElement.dataset.theme = next;
    try { localStorage.setItem("cam-theme", next); } catch { /* storage blocked */ }
    sync();
  });
}

function setNav(open) {
  $("#shell").classList.toggle("nav-open", open);
  $("#scrim").hidden = !open;
  $("#menu-btn").setAttribute("aria-expanded", String(open));
}

function showView(name) {
  $("#new-view").hidden = name !== "new";
  $("#run-view").hidden = name !== "run";
  $("#top-rail").hidden = name !== "run";
  const nav = $("#nav-new");
  if (name === "new") {
    nav.setAttribute("aria-current", "page");
    $("#crumb-page").textContent = "New run";
    document.title = "New run · Call analysis";
  } else {
    nav.removeAttribute("aria-current");
  }
}

function showNew() {
  selectedId = null;
  current = null;
  showView("new");
  $$("#run-list .run-item").forEach((b) => b.removeAttribute("aria-current"));
}

// ------------------------------------------------------------------ health & config

async function loadHealth() {
  let rows;
  const problems = [];
  try {
    const h = await api("/api/health");
    const svc = h.services || {};
    const prep = h.post_call_prep || {};
    const dp = svc.data_portal || {}, di = svc.diarization || {}, rm = h.rms;
    svcPorts = { data_portal: portOf(dp.url), diarization: portOf(di.url), rms: rm ? portOf(rm.url) : "" };
    const tip = (s) => `${s.ok ? "Reachable" : "Not reachable"} at ${s.url || "?"}${s.error ? `: ${s.error}` : ""}`;
    rows = [
      ["Data Portal", dp.ok, dp.ok ? "Online" : "Offline", tip(dp)],
      ["Diarization", di.ok, di.ok ? "Online" : "Offline", tip(di)],
      ...(rm ? [["RMS PowerApps", rm.ok, rm.ok ? "Online" : "Offline", tip(rm)]] : []),
      ["Post-call prep", prep.ok, prep.ok ? "Found" : "Missing", prep.dir || ""],
      ["Credentials", h.portal_credentials_configured, h.portal_credentials_configured ? "Set" : "Missing",
        h.portal_credentials_configured ? "Data Portal login and export credentials are set" : "Set the DATA_PORTAL_* values in .env"],
    ];
    const port = (k) => (svcPorts[k] ? ` (:${svcPorts[k]})` : "");
    if (!dp.ok) problems.push(`The Data Portal${port("data_portal")} is not responding. Step 1 needs it unless you upload the call logs yourself.`);
    if (!di.ok) problems.push(`The diarization module${port("diarization")} is not responding. Step 2 will fail until it is back.`);
    if (rm && !rm.ok) problems.push(`RMS PowerApps${port("rms")} is not responding. Step 3 on PowerApps will fail until it is back; manual upload still works.`);
    if (!prep.ok) problems.push(`post_call_file_prep was not found${prep.dir ? ` at ${prep.dir}` : ""}. Step 4 will fail.`);
    if (!h.portal_credentials_configured) problems.push("Data Portal credentials are not set in .env, so step 1 cannot export call logs.");
  } catch {
    rows = [["Module API", false, "Offline", "The dashboard cannot reach its own API"]];
    problems.push("The dashboard cannot reach its own API. Check that the module is running on this server.");
  }
  $("#health").replaceChildren(...rows.map(([label, ok, state, title]) =>
    el("li", { class: "svc", "data-ok": String(!!ok), title },
      icon(ok ? "check-circle" : "x-circle"), el("span", {}, label), el("span", { class: "svc-state" }, state))));

  const strip = $("#svc-strip");
  strip.hidden = !problems.length;
  if (problems.length) {
    strip.replaceChildren(
      tag({ label: problems.length === 1 ? "1 problem" : `${problems.length} problems`, tone: "danger", icon: "alert" }),
      el("div", { class: "strip-text" }, ...problems.map((p) => el("div", {}, p))));
  }
}

async function loadConfig() {
  const cfg = await api("/api/config");
  initAnalysis(cfg.rms || { configured: false, teams: [], defaults: {} });
  $("#campaign").replaceChildren(...cfg.campaigns.map((c) => el("option", { value: c }, c)));
  const from = new Date();
  from.setDate(from.getDate() - 7);
  from.setHours(0, 0, 0, 0);
  $("#date_from").value = localInput(from);
}

// ------------------------------------------------------------------ campaign context templates
// The list comes from the diarization module (GET /api/campaign-templates, passed
// through by our backend), so a template added there shows up here too.

const CTX_NOTE = "Templates come from the diarization module, so both apps offer the same list.";
let ctxTemplates = [];

async function loadTemplates() {
  let res;
  try { res = await api("/api/campaign-templates"); }
  catch (e) { res = { templates: [], error: e.message }; }
  ctxTemplates = res.templates || [];

  const sel = $("#ctx-template");
  const keep = sel.value;
  sel.replaceChildren(
    el("option", { value: "none" }, "None (default prompt)"),
    ...ctxTemplates.map((t) => el("option", { value: t.id }, t.label)),
    el("option", { value: "custom" }, "Custom"));
  sel.value = [...sel.options].some((o) => o.value === keep) ? keep : "none";

  const note = $("#ctx-note");
  note.classList.toggle("is-warning", !!res.error);
  note.textContent = res.error
    ? `Templates didn't load: ${res.error.replace(/[.\s]+$/, "")}. Custom still works.`
    : CTX_NOTE;
  syncContext();
}

/** Show the text box for a template or Custom; a picked template fills it. */
function syncContext(picked = false) {
  const mode = $("#ctx-template").value;
  const box = $("#campaign-context");
  box.hidden = mode === "none";
  if (mode === "none") box.value = "";
  const t = ctxTemplates.find((x) => x.id === mode);
  if (picked && t) box.value = t.text;
  if (picked && mode === "custom") { if (ctxTemplates.some((x) => x.text === box.value.trim())) box.value = ""; box.focus(); }
}

/** Editing the text keeps the picker honest: it names the template only while the text still matches it. */
function onContextInput() {
  const text = $("#campaign-context").value.trim();
  const t = ctxTemplates.find((x) => x.text.trim() === text);
  $("#ctx-template").value = t ? t.id : "custom";
}

// ------------------------------------------------------------------ step 3: PowerApps or manual
// Defaults come from .env (/api/config); the last values used are remembered in this browser.

const RMS_KEY = "cam-analysis";
const RMS_FIELDS = { team: "#rms-team", project_id: "#rms-project",
  prefix: "#rms-prefix", postfix: "#rms-postfix", responsible_person: "#rms-person" };
let rmsCfg = { configured: false, teams: [], defaults: {} };

function savedAnalysis() {
  try { return JSON.parse(localStorage.getItem(RMS_KEY) || "{}") || {}; } catch { return {}; }
}

function initAnalysis(cfg) {
  rmsCfg = cfg;
  const saved = savedAnalysis();
  const ready = (cfg.teams || []).filter((t) => t.ready);
  $("#rms-team").replaceChildren(...(cfg.teams || []).map((t) =>
    el("option", { value: t.id, disabled: !t.ready }, t.ready ? t.id : `${t.id} (no login set)`)));
  const team = ready.find((t) => t.id === saved.team) || ready[0];
  if (team) $("#rms-team").value = team.id;
  for (const [k, sel] of Object.entries(RMS_FIELDS)) {
    if (k === "team") continue;
    const v = saved[k] != null && saved[k] !== "" ? saved[k] : (cfg.defaults || {})[k];
    if (v != null && $(sel).value === "") $(sel).value = v;
  }
  const mode = saved.mode || (cfg.configured && ready.length ? "powerapps" : "manual");
  const radio = $(`input[name=analysis_mode][value="${mode}"]`);
  if (radio) radio.checked = true;
  syncAnalysis();
}

// True when PowerApps should get the user's own file: then steps 1, 2 and 4 don't run.
function ownFileChosen() {
  const fd = new FormData($("#run-form"));
  return fd.get("analysis_mode") === "powerapps" && fd.get("rms_input") === "upload";
}

function syncAnalysis() {
  const auto = new FormData($("#run-form")).get("analysis_mode") === "powerapps";
  const own = ownFileChosen();
  $("#rms-fields").hidden = !auto;
  ["#rms-project", "#rms-prefix", "#rms-postfix"].forEach((s) => { $(s).required = auto; });
  $("#rms-input-well").hidden = !own;
  $("input[name=rms_input_file]").required = own;
  $("#analysis-section").classList.toggle("is-first", own); // the source fields above are hidden
  // How a run works: steps 1, 2 and 4 don't run when PowerApps gets the user's own file.
  $$(".how li").forEach((li) => {
    if (li.id === "how-analysis") return;
    const tg = $(".tag", li);
    tg.textContent = own ? "Skipped" : "Automatic";
    li.classList.toggle("is-skipped", own);
  });
  syncSource();
  const ready = (rmsCfg.teams || []).filter((t) => t.ready);
  const note = $("#rms-note");
  let text, warn = false;
  if (!rmsCfg.configured) {
    text = "RMS PowerApps is not set up on this server (RMS_API_URL in .env). Use manual upload for now.";
    warn = true;
  } else if (!ready.length) {
    text = `No RMS login is set yet for ${(rmsCfg.teams || []).map((t) => t.id).join(", ")}. `
      + "Add RMS_<TEAM>_USERNAME and RMS_<TEAM>_PASSWORD to .env and restart the module.";
    warn = true;
  } else if (own) {
    text = "Only tbl_voice_call_logs_id, rec_link and diarization_text are sent, with diarization_text renamed to "
      + `${rmsCfg.input_column || "input_column_1"}; every other column is left out. Steps 1, 2 and 4 are skipped: `
      + `the result is file 3. Priority is fixed at ${rmsCfg.defaults?.priority || "the RMS default"}.`;
  } else {
    text = `Sends tbl_voice_call_logs_id, rec_link and the diarized text (as ${rmsCfg.input_column || "input_column_1"}) from file 2 to PowerApps, `
      + `then downloads the result and starts step 4. Priority is fixed at ${rmsCfg.defaults?.priority || "the RMS default"}. `
      + "These settings are remembered in this browser.";
  }
  note.classList.toggle("is-warning", warn);
  $("use", note).setAttribute("href", warn ? "#i-alert" : "#i-info");
  $("#rms-note-text").textContent = text;

  const how = $("#how-analysis");
  $(".how-text", how).textContent = own
    ? "PowerApps analyses the file you upload here, and the result comes back by itself. The other steps are skipped."
    : auto
    ? "PowerApps analyses file 2 and the result comes back by itself. You can still upload a file instead."
    : "You run the analysis on file 2 and upload the result. The run waits for you here.";
  const t = $(".tag", how);
  t.dataset.tone = auto ? "neutral" : "accent";
  t.textContent = auto ? "Automatic" : "Manual";
}

function rememberAnalysis(fd) {
  const out = { mode: fd.get("analysis_mode") };
  for (const k of Object.keys(RMS_FIELDS)) out[k] = fd.get(`rms_${k}`) ?? "";
  try { localStorage.setItem(RMS_KEY, JSON.stringify(out)); } catch { /* storage blocked */ }
}

// ------------------------------------------------------------------ new run form

function syncSource() {
  const src = new FormData($("#run-form")).get("source");
  const own = ownFileChosen(); // the call logs and diarization settings don't apply
  $("#source-field").hidden = own;
  $("details.advanced").hidden = own;
  $("#portal-fields").hidden = own || src !== "portal";
  $("#upload-fields").hidden = own || src !== "upload";
  $("#date_from").required = !own && src === "portal";
}

function fileWell(well, emptyTitle, emptySub) {
  const input = $("input", well);
  const show = () => {
    const f = input.files[0];
    well.classList.toggle("has-file", !!f);
    $(".drop-title", well).textContent = f ? f.name : emptyTitle;
    $(".drop-sub", well).textContent = f ? `${fmtSize(f.size)}. Click to choose a different file.` : emptySub;
  };
  input.addEventListener("change", show);
  dropTarget(well, (files) => { input.files = files; show(); });
}

function initForm() {
  $$("input[name=source]").forEach((r) => r.addEventListener("change", syncSource));
  $$("input[name=analysis_mode], input[name=rms_input]").forEach((r) => r.addEventListener("change", syncAnalysis));

  fileWell($("#logs-well"), "Choose the call logs file", "XLSX. Click to choose, or drop it here.");
  fileWell($("#rms-input-well"), "Choose the file to send to PowerApps",
    "XLSX or CSV with a diarization_text column, such as a diarized file. Click to choose, or drop it here.");

  $("#ctx-template").addEventListener("change", () => syncContext(true));
  $("#campaign-context").addEventListener("input", onContextInput);
  // Re-read the list each time the options are opened, so a template added meanwhile appears.
  $("details.advanced").addEventListener("toggle", (e) => { if (e.target.open) loadTemplates(); });

  $("#run-form").addEventListener("submit", submitRun);
  syncSource();
}

async function submitRun(ev) {
  ev.preventDefault();
  const form = ev.target;
  const err = $("#form-error");
  err.hidden = true;
  const fd = new FormData(form);
  const own = ownFileChosen();
  if (fd.get("source") === "portal" || own) fd.delete("call_logs_file");
  if (!own) { fd.delete("rms_input_file"); fd.set("rms_input", "run"); }
  if (!fd.get("use_full_name_hint")) fd.set("use_full_name_hint", "false");
  if (fd.get("analysis_mode") !== "powerapps") {
    for (const k of Object.keys(RMS_FIELDS)) fd.delete(`rms_${k}`);
    fd.delete("rms_input");
  }
  const btn = $("#start-btn");
  btn.disabled = true;
  $(".btn-label", btn).textContent = "Starting…";
  try {
    const run = await api("/api/runs", { method: "POST", body: fd });
    rememberAnalysis(fd);
    toast("Run started.", "success");
    await loadRuns();
    selectRun(run.id);
  } catch (e) {
    err.textContent = e.message;
    err.hidden = false;
  } finally {
    btn.disabled = false;
    $(".btn-label", btn).textContent = "Start run";
  }
}

// ------------------------------------------------------------------ run list (rail)

// Per-step progress (0-100) and the run's overall percentage, from the run list entry.
function runProgress(r) {
  const steps = r.steps || {}, prog = r.progress || {};
  const per = STEP_ORDER.map((k) => (steps[k] === "done" ? 100 : Math.max(0, Math.min(100, Math.round(prog[k] || 0)))));
  const counted = per.filter((_, i) => steps[STEP_ORDER[i]] !== "skipped"); // skipped steps don't count
  return { per, total: Math.round(counted.reduce((a, b) => a + b, 0) / (counted.length || 1)) };
}

// Where the run is, in words: "Running · step 2 of 4", "Failed at step 1".
function runWhere(r) {
  const steps = r.steps || {};
  const n = (pred) => STEP_ORDER.findIndex((k) => pred(steps[k] || "pending")) + 1;
  if (r.status === "completed") return "";
  if (r.status === "failed") { const i = n((s) => s === "failed"); return i ? `at step ${i}` : ""; }
  if (r.status === "cancelled") { const i = n((s) => s === "cancelled" || s === "failed"); return i ? `at step ${i}` : ""; }
  const i = n((s) => s === "running" || s === "waiting");
  return i ? `step ${i} of ${STEP_ORDER.length}` : "";
}

function progressBar(r, per) {
  const steps = r.steps || {};
  return el("span", { class: "ri-bar", "aria-hidden": "true" },
    ...STEP_ORDER.map((k, i) => {
      const state = steps[k] === "cancelled" ? "cancelled" : railState(steps[k] || "pending");
      const seg = el("span", { class: "bseg", "data-state": state }, el("span", { class: "bfill" }));
      seg.style.setProperty("--p", String(per[i]));
      return seg;
    }));
}

async function loadRuns() {
  const runs = await api("/api/runs");
  runIds = runs.map((r) => r.id);
  const list = $("#run-list");
  $("#run-count").textContent = runs.length ? String(runs.length) : "";
  const needs = runs.filter((r) => r.status === "awaiting_analysis" || r.needs_decision).length;
  const badge = $("#needs-badge");
  badge.hidden = !needs;
  badge.textContent = `${needs} needs you`;
  // Re-render only on a real change (or once a minute for the "x min ago" labels),
  // so hover and keyboard focus are not reset every 5 seconds.
  const sig = JSON.stringify([runs.map((r) => [r.id, r.status, r.steps, r.needs_decision, runProgress(r).per]), selectedId, Math.floor(Date.now() / 60000)]);
  if (sig === runsSig) return;
  runsSig = sig;
  if (!runs.length) {
    list.replaceChildren(el("li", { class: "list-note" }, "No runs yet. Runs appear here once you start one."));
    return;
  }
  const focused = document.activeElement && document.activeElement.closest && document.activeElement.closest(".run-item");
  list.replaceChildren(...runs.map(runItem));
  if (focused) {
    const again = $$(".run-item", list).find((b) => b.dataset.id === focused.dataset.id);
    if (again) again.focus({ preventScroll: true });
  }
}

function runItem(r) {
  const p = r.params || {};
  const portal = p.source === "portal";
  const own = p.source === "powerapps_file";
  const st = statusOf(RUN_STATUS, r.needs_decision ? "awaiting_analysis" : r.status);
  const { per, total } = runProgress(r);
  const where = runWhere(r);
  return el("li", {},
    el("button", {
      type: "button", class: "run-item", "data-id": r.id, title: `Run ${r.id}`,
      "aria-current": r.id === selectedId ? "true" : null,
      onclick: () => { setNav(false); selectRun(r.id); },
    },
    el("span", { class: "ri-top" },
      el("span", { class: "ri-name" }, portal ? p.campaign : own ? "PowerApps only" : "Uploaded call logs"),
      el("span", { class: "ri-age" }, ago(r.created_at))),
    el("span", { class: "ri-range" }, portal ? fmtRange(p.date_from, p.date_to)
      : own ? (p.powerapps_filename || "Your file") : "File uploaded by hand"),
    el("span", { class: "ri-foot" },
      el("span", { class: "ri-status", "data-tone": st.tone }, icon(st.icon), st.label,
        where ? el("span", { class: "ri-where" }, ` · ${where}`) : null),
      el("span", { class: "ri-pct", "data-tone": st.tone, title: `${total}% of the whole run (all ${STEP_ORDER.length} steps)` }, `${total}%`)),
    progressBar(r, per)));
}

function selectRun(id) {
  if (selectedId !== id) {
    selectedId = id;
    current = null;
    stepEls = {};
    extraSig = {};
    statSig = {};
    metaSig = verdictSig = railSig = logSig = "";
    lastOk = 0;
    // Skeletons in the final layout until the run loads.
    $("#run-title").replaceChildren(el("span", { class: "skel w40", style: "height:20px;width:240px" }));
    $("#meta-main").replaceChildren(el("span", { class: "skel", style: "display:inline-block;width:320px" }));
    $("#run-asof").textContent = "";
    $("#verdict").replaceChildren(el("span", { class: "skel w60" }));
    $("#big-rail").replaceChildren();
    $("#top-rail").replaceChildren();
    $("#steps").replaceChildren(...STEP_ORDER.map(() => el("li", { class: "step" },
      el("div", {}, el("span", { class: "skel", style: "width:180px;height:12px" }),
        el("span", { class: "skel", style: "width:60%;margin-top:10px" })))));
    $("#log").replaceChildren();
    $("#retry-btn").hidden = $("#cancel-btn").hidden = true;
    $("#crumb-page").textContent = `Run ${id}`;
    history.replaceState(null, "", `#run=${id}`);
  }
  showView("run");
  $$("#run-list .run-item").forEach((b) => {
    if (b.dataset.id === id) b.setAttribute("aria-current", "true");
    else b.removeAttribute("aria-current");
  });
  refreshRun();
}

// ------------------------------------------------------------------ run view

async function refreshRun() {
  if (!selectedId) return;
  const id = selectedId;
  try {
    const run = await api(`/api/runs/${encodeURIComponent(id)}`);
    if (id !== selectedId) return; // another run was picked meanwhile
    current = run;
    lastOk = Date.now();
    renderRun(run);
  } catch (e) {
    if (id === selectedId && /not found/i.test(e.message)) {
      toast(`Run ${id} was not found. It may have been deleted from the runs folder.`, "danger");
      history.replaceState(null, "", location.pathname);
      showNew();
      return;
    }
    console.error("refreshRun failed:", e); // keep polling; next tick retries
    updateAsOf();
  }
}

function updateAsOf() {
  const node = $("#run-asof");
  if (!selectedId || !lastOk) return;
  const stale = Date.now() - lastOk > 15000;
  node.classList.toggle("stale", stale);
  node.replaceChildren(...(stale
    ? [icon("alert"), `Not updating. Last update ${clock(lastOk)}`]
    : [`As of ${clock(lastOk)}`]));
}

function renderRun(run) {
  if (!Object.keys(stepEls).length) $("#steps").replaceChildren(); // drop the skeletons
  const p = run.params || {};
  const title = p.source === "portal" ? p.campaign : isOwnFile(run) ? "PowerApps only" : "Uploaded call logs";
  const t = $("#run-title");
  if (t.textContent !== title || t.firstElementChild) t.textContent = title;
  document.title = `${title} · Call analysis`;
  renderMeta(run);
  updateAsOf();

  const anyFailed = Object.values(run.steps).some((s) => s.status === "failed" || s.status === "cancelled");
  $("#retry-btn").hidden = run.active || !anyFailed;
  $("#cancel-btn").hidden = ["completed", "cancelled"].includes(run.status) || (!run.active && run.status !== "awaiting_analysis");

  renderVerdict(run);
  renderRails(run);
  STEP_ORDER.forEach((key, i) => renderStep(run, key, i));
  const counted = activeSteps(run.steps);
  const done = counted.filter((k) => run.steps[k].status === "done").length;
  $("#pipe-summary").textContent = `${done} of ${counted.length} ${counted.length === 1 ? "step" : "steps"} done`
    + (counted.length < STEP_ORDER.length ? ` (${STEP_ORDER.length - counted.length} skipped)` : "");
  renderLog(run.log || []);
}

function renderMeta(run) {
  const p = run.params || {};
  const sig = JSON.stringify([p, run.id, run.created_at, Math.floor(Date.now() / 60000)]);
  if (sig === metaSig) return;
  metaSig = sig;
  const parts = [el("span", { class: "mono" }, run.id)];
  if (p.source === "portal") parts.push("Data Portal", `${fmtRange(p.date_from, p.date_to)} IST`);
  else if (isOwnFile(run)) parts.push(`Sent to PowerApps: ${p.powerapps_filename || "your file"}`);
  else parts.push(`Uploaded file${p.call_logs_filename ? `: ${p.call_logs_filename}` : ""}`);
  parts.push(`Started ${fmtStamp(run.created_at)} (${ago(run.created_at)})`);
  const out = [];
  parts.forEach((x, i) => {
    if (i) out.push(el("span", { class: "sep", "aria-hidden": "true" }, "·"));
    out.push(typeof x === "string" ? el("span", {}, x) : x);
  });
  $("#meta-main").replaceChildren(...out);
}

function renderVerdict(run) {
  const steps = run.steps;
  const idx = (k) => STEP_ORDER.indexOf(k) + 1;
  // Sentence case mid-sentence, but an acronym ("LLM ...") keeps its capitals.
  const lower = (t) => (/^[A-Z]{2}/.test(t) ? t : t.charAt(0).toLowerCase() + t.slice(1));
  const name = (k) => `Step ${idx(k)}, ${lower(STEP_META[k].title)}`;
  const failedKey = STEP_ORDER.find((k) => steps[k].status === "failed");
  const runningKey = STEP_ORDER.find((k) => steps[k].status === "running");
  const retryShown = !$("#retry-btn").hidden;

  const sig = JSON.stringify([run.status, failedKey, runningKey, runningKey && steps[runningKey].message,
    failedKey && steps[failedKey].message, steps.diarization.file && steps.diarization.file.name,
    steps.post_call.file && steps.post_call.file.name, retryShown, missedRows(run), rerunJustAsked(run),
    steps.analysis.file && steps.analysis.file.name, needsDecision(run)]);
  if (sig === verdictSig) return;
  verdictSig = sig;

  const deciding = needsDecision(run);
  const st = statusOf(RUN_STATUS, deciding ? "awaiting_analysis" : run.status);
  const text = [];
  const actions = [];
  const fileHref = (k) => `/api/runs/${encodeURIComponent(run.id)}/files/${k}`;

  if (deciding) {
    const lc = linkCounts(run) || { missed: 0, total: 0 };
    text.push(el("b", {}, "Step 3 needs you. "),
      `PowerApps has finished ${fmtNum(lc.total)} ${lc.total === 1 ? "link" : "links"} with ${fmtNum(lc.missed)} missed. `
      + "Rerun the missed links, or finish with them missed: the task is then set to completed in RMS and the result downloaded.");
    if (canRerun(run)) actions.push(rerunButton(run, true));
    actions.push(finishButton(run));
  } else if (run.status === "awaiting_analysis") {
    text.push(el("b", {}, "Step 3 needs you. "),
      "Download file 2, run the LLM post call analysis on it, then upload the result. Step 4 starts as soon as the upload finishes.");
    const f2 = steps.diarization.file;
    if (f2) actions.push(el("a", { class: "btn secondary", href: fileHref("diarization"), download: f2.name }, icon("download"), "Download file 2"));
    actions.push(el("button", { type: "button", class: "btn primary", onclick: uploadAnalysis }, icon("upload"), "Upload analysis file"));
  } else if (run.status === "completed") {
    const missed = missedRows(run);
    if (isOwnFile(run)) {
      const f3 = steps.analysis.file;
      text.push(el("b", {}, "The PowerApps result is ready. "), f3 ? `${f3.name}, ${fmtSize(f3.size)}.` : "");
      if (missed) text.push(` ${fmtNum(missed)} ${missed === 1 ? "link was" : "links were"} missed.`);
      if (missed) actions.push(rerunButton(run));
      if (f3) actions.push(el("a", { class: "btn primary", href: fileHref("analysis"), download: f3.name }, icon("download"), "Download result (file 3)"));
    } else {
      const f4 = steps.post_call.file;
      text.push(el("b", {}, "The Post Call Analysis file is ready. "), f4 ? `${f4.name}, ${fmtSize(f4.size)}.` : "");
      if (missed) text.push(` PowerApps missed ${fmtNum(missed)} ${missed === 1 ? "link" : "links"}.`);
      if (missed) actions.push(rerunButton(run));
      if (f4) actions.push(el("a", { class: "btn primary", href: fileHref("post_call"), download: f4.name }, icon("download"), "Download Post Call Analysis file"));
    }
  } else if (run.status === "failed" || failedKey) {
    const k = failedKey || STEP_ORDER.find((x) => steps[x].status !== "done") || "call_logs";
    text.push(el("b", {}, `${name(k)}, failed. `), steps[k].message || "",
      retryShown ? " Retry starts again from this step." : "");
    if (k === "analysis" && canRerun(run)) actions.push(rerunButton(run));
  } else if (run.status === "cancelled") {
    text.push(el("b", {}, "This run was cancelled. "), retryShown ? "Retry runs it again from the step that stopped." : "");
  } else if (runningKey) {
    text.push(el("b", {}, `${name(runningKey)}, is running. `), steps[runningKey].message || "");
  } else {
    text.push(el("b", {}, "Starting the next step."));
  }
  $("#verdict").replaceChildren(tag(st), el("div", { class: "strip-text" }, ...text),
    ...(actions.length ? [el("div", { class: "strip-actions" }, ...actions)] : []));
}

// The PowerApps task's links, from the last progress check: { done, missed, total } or null.
function linkCounts(run, key = "analysis") {
  if (key !== "analysis" || !isPowerApps(run)) return null;
  const d = run.steps.analysis.details || {};
  const c = d.counts;
  const total = c ? d.total || c.TOTAL : 0;
  return total ? { done: c.COMPLETED || 0, missed: c.MISSED || 0, total } : null;
}

// Every link has finished but some were missed: step 3 waits for the user (rerun, or finish).
const needsDecision = (run) => isPowerApps(run) && run.steps.analysis.status === "running"
  && !!(run.steps.analysis.details || {}).needs_decision;

function finishButton(run) {
  const n = missedRows(run);
  const label = `Finish with ${fmtNum(n)} missed`;
  const btn = el("button", { type: "button", class: "btn secondary" }, icon("check"), el("span", { class: "btn-label" }, label));
  btn.addEventListener("click", async () => {
    btn.disabled = true;
    $(".btn-label", btn).textContent = "Finishing…";
    try {
      await api(`/api/runs/${encodeURIComponent(run.id)}/powerapps/finish`, { method: "POST" });
      toast("Finishing: the task is set to completed in RMS and the result downloaded.", "success");
    } catch (e) {
      toast(`Couldn't finish: ${e.message}`, "danger", 8000);
      btn.disabled = false;
      $(".btn-label", btn).textContent = label;
    }
    extraSig = {};
    verdictSig = "";
    refreshRun();
    loadRuns().catch(() => {});
  });
  return btn;
}

// Missed links of the run's PowerApps task, from the last progress check (0 when none or not PowerApps).
function missedRows(run) {
  const d = (run.steps.analysis || {}).details || {};
  return isPowerApps(run) && d.task_id && d.counts ? d.counts.MISSED || 0 : 0;
}

// RMS's "rerun": the missed rows go back in the queue, then the result is downloaded again
// (and file 4 rebuilt when the run has a step 4). Offered whenever the task has missed rows
// and nothing else is in the way.
const rerunJustAsked = (run) => Date.now() / 1000 - ((run.steps.analysis.details || {}).rerun_at || 0) < 60;

function canRerun(run) {
  const a = run.steps.analysis;
  if (!missedRows(run) || run.status === "cancelled" || run.steps.post_call.status === "running") return false;
  if (rerunJustAsked(run)) return false; // until RMS has re-queued the rows
  return a.status === "running" ? true : !run.active && ["done", "failed"].includes(a.status);
}

function rerunButton(run, primary = false) {
  const n = missedRows(run);
  const label = `Rerun ${fmtNum(n)} missed ${n === 1 ? "link" : "links"}`;
  const btn = el("button", { type: "button", class: `btn ${primary ? "primary" : "secondary"}` }, icon("retry"), el("span", { class: "btn-label" }, label));
  btn.addEventListener("click", async () => {
    btn.disabled = true;
    $(".btn-label", btn).textContent = "Requesting rerun…";
    try {
      await api(`/api/runs/${encodeURIComponent(run.id)}/powerapps/rerun`, { method: "POST" });
      toast(run.steps.analysis.status === "running"
        ? "Rerun requested. The missed links are back in the queue."
        : "Rerun requested. The result is downloaded again when PowerApps finishes.", "success");
    } catch (e) {
      toast(`Rerun failed: ${e.message}`, "danger", 8000);
      btn.disabled = false;
      $(".btn-label", btn).textContent = label;
    }
    extraSig = {};
    verdictSig = "";
    refreshRun();
    loadRuns().catch(() => {});
  });
  return btn;
}

function uploadAnalysis() {
  const input = $("#step-analysis input[type=file]");
  if (input) input.click(); // opens the picker; the drop zone handles the upload
  goToStep("analysis");
}

function goToStep(key) {
  const node = stepEls[key];
  if (!node) return;
  node.scrollIntoView({ block: "center" });
  node.classList.add("flash");
  clearTimeout(node._flash);
  node._flash = setTimeout(() => node.classList.remove("flash"), 1200);
}

function renderRails(run) {
  const shown = (k) => (k === "analysis" && needsDecision(run) ? "waiting" : run.steps[k].status);
  const sig = JSON.stringify(STEP_ORDER.map(shown));
  if (sig === railSig) return;
  railSig = sig;
  const parts = STEP_ORDER.map((k, i) => {
    const s = shown(k);
    return { k, i, state: railState(s), st: statusOf(STEP_STATUS, s), title: STEP_META[k].title };
  });
  // Top bar: compact, focusable, tooltip with the step name and state.
  $("#top-rail").replaceChildren(...parts.map(({ i, state, st, title }) =>
    el("span", {
      class: "seg", "data-state": state, tabindex: "0", role: "img",
      "aria-label": `Step ${i + 1}, ${title}: ${st.label}`, "data-tip": `${title}: ${st.label}`,
    })));
  // Pipeline panel: large, labelled, each segment jumps to its step.
  $("#big-rail").replaceChildren(...parts.map(({ k, state, st, title }) =>
    el("button", { type: "button", class: "seg-btn", "data-state": state, onclick: () => goToStep(k) },
      el("span", { class: "seg", "data-state": state }),
      el("span", { class: "seg-label" }, title),
      el("span", { class: "seg-state" }, st.label))));
}

function sourceFor(run, key) {
  const port = (k) => (svcPorts[k] ? ` :${svcPorts[k]}` : "");
  if (isOwnFile(run) && key !== "analysis") return "Not used";
  if (key === "call_logs") return run.params && run.params.source === "portal" ? `Data Portal${port("data_portal")}` : "Uploaded file";
  if (key === "diarization") return `Diarization module${port("diarization")}`;
  if (key === "analysis") {
    if (!isPowerApps(run)) return "Your upload";
    const r = run.params.rms || {};
    return `RMS PowerApps${port("rms")} · ${r.team || "?"} · project ${r.project_id ?? "?"}`;
  }
  return "post_call_file_prep";
}

function renderStep(run, key, idx) {
  const s = run.steps[key];
  const meta = STEP_META[key];
  let node = stepEls[key];
  if (!node) {
    node = $("#step-tpl").content.firstElementChild.cloneNode(true);
    node.id = `step-${key}`;
    node.dataset.key = key;
    node.tabIndex = -1;
    $(".step-title", node).textContent = meta.title;
    $(".bar", node).setAttribute("aria-label", `${meta.title} progress`);
    $("#steps").append(node);
    stepEls[key] = node;
  }
  node.dataset.status = s.status;
  // Step 3 waiting for a decision on missed links reads "Needs you", although its worker keeps polling.
  setTag($(".step-tag", node), statusOf(STEP_STATUS, key === "analysis" && needsDecision(run) ? "waiting" : s.status));

  const sub = s.status === "skipped"
    ? `Step ${idx + 1} of ${STEP_ORDER.length} · Skipped`
    : `Step ${idx + 1} of ${STEP_ORDER.length} · ${isManual(run, key) ? "Manual" : "Automatic"} · Source: ${sourceFor(run, key)}`;
  const subEl = $(".step-sub", node);
  if (subEl.textContent !== sub) subEl.textContent = sub;

  // Progress: a real percentage, "—" when it does not apply yet, words for the manual wait.
  const done = s.status === "done";
  const pct = done ? 100 : Math.max(0, Math.min(100, Math.round(s.progress || 0)));
  const waiting = s.status === "waiting" && pct === 0;
  const prog = $(".step-progress", node);
  const bar = $(".bar", node);
  prog.classList.toggle("manual", waiting);
  $(".bar-fill", node).style.setProperty("--p", String(pct));
  bar.setAttribute("aria-valuenow", String(pct));
  // PowerApps: missed links show as a red part of the bar, after the links done.
  const lc = linkCounts(run, key);
  let miss = $(".bar-miss", bar);
  if (lc && lc.missed) {
    if (!miss) { miss = el("span", { class: "bar-miss" }); bar.append(miss); }
    const done = s.status === "done" ? 100 - (100 * lc.missed) / lc.total : pct;
    $(".bar-fill", node).style.setProperty("--p", String(Math.max(0, done)));
    miss.style.setProperty("--m", String((100 * lc.missed) / lc.total));
    bar.setAttribute("aria-valuetext", `${lc.done} of ${lc.total} links done, ${lc.missed} missed`);
  } else if (miss) {
    miss.remove();
    bar.removeAttribute("aria-valuetext");
  }
  const pctText = waiting ? "Waiting for your upload" : ["pending", "skipped"].includes(s.status) ? "—" : `${pct}%`;
  const pctEl = $(".pct", node);
  if (pctEl.textContent !== pctText) pctEl.textContent = pctText;

  const msg = s.message || "";
  const msgEl = $(".step-msg", node);
  if (msgEl.textContent !== msg) msgEl.textContent = msg;

  const stats = statsFor(key, s);
  const ssig = JSON.stringify(stats);
  if (statSig[key] !== ssig) {
    statSig[key] = ssig;
    $(".kv", node).replaceChildren(...stats.map(([label, value, tone, mono]) =>
      el("div", {}, el("dt", {}, label),
        el("dd", { "data-tone": tone || null }, mono ? el("span", { class: "mono" }, value) : value))));
  }

  const sig = JSON.stringify([s.status, s.file && s.file.name, run.status,
    key === "analysis" && run.steps.diarization.status, key === "analysis" && run.steps.post_call.status,
    key === "analysis" && [missedRows(run), run.active, rerunJustAsked(run), needsDecision(run)]]);
  if (extraSig[key] !== sig) {
    extraSig[key] = sig;
    $(".extra", node).replaceChildren(...renderExtra(run, key));
  }
}

function statsFor(key, s) {
  // [label, value, tone, mono]. Counts are exact; a sample is shown as "x of y".
  const d = s.details || {};
  const out = [];
  if (key === "call_logs" && d.rows != null) {
    out.push(["Calls", fmtNum(d.rows)]);
    if (d.with_recording != null) out.push(["With a recording", `${fmtNum(d.with_recording)} of ${fmtNum(d.rows)}`]);
  } else if (key === "diarization") {
    const pipe = d.pipeline || {};
    const failed = (pipe.download_failed || 0) + (pipe.diarization_failed || 0);
    if (s.status === "done" && d.result) {
      out.push(["Diarized", d.total_files ? `${fmtNum(d.result.success)} of ${fmtNum(d.total_files)}` : fmtNum(d.result.success)]);
      out.push(["Errors", fmtNum(d.result.error || 0), d.result.error ? "danger" : null]);
    } else if (d.total_files) {
      out.push(["Diarized", `${fmtNum(pipe.diarized || 0)} of ${fmtNum(d.total_files)}`]);
      out.push(["In progress", fmtNum((pipe.downloading || 0) + (pipe.downloaded || 0) + (pipe.diarizing || 0))]);
      out.push(["Queued", fmtNum(pipe.pending || 0)]);
      out.push(["Failed", fmtNum(failed), failed ? "danger" : null]);
    }
    if (d.job_id) out.push(["Job ID", String(d.job_id), null, true]);
  } else if (key === "analysis" && d.mode === "powerapps") {
    // Counts as RMS shows them: links (one link can hold many rows).
    const c = d.counts;
    const total = c ? d.total || c.TOTAL : 0;
    if (c) {
      out.push(["Links done", `${fmtNum(c.COMPLETED)} of ${fmtNum(total)}`]);
      out.push(["Missed", fmtNum(c.MISSED), c.MISSED ? "danger" : null]);
    }
    if (s.status === "done" && d.result) {
      out.push(["Rows analysed", `${fmtNum(d.result.answered)} of ${fmtNum(d.result.rows)}`]);
    } else if (c) {
      out.push(["Running", fmtNum(c.RUNNING)]);
      out.push(["Queued", fmtNum(c["IN-QUEUE"])]);
      if (c["ON-HOLD"]) out.push(["On hold", fmtNum(c["ON-HOLD"]), "warning"]);
    }
    if (d.input_rows != null) out.push(["Rows sent", fmtNum(d.input_rows)]);
    if (d.rms_status) out.push(["RMS status", d.rms_status.charAt(0).toUpperCase() + d.rms_status.slice(1)]);
    if (d.skipped_rows) out.push(["Skipped", `${fmtNum(d.skipped_rows)} with no diarized text`]);
    if (d.reruns) out.push(["Reruns", fmtNum(d.reruns)]);
    if (d.task_id) out.push(["Task ID", String(d.task_id), null, true]);
  } else if (key === "post_call" && d.rows != null) {
    out.push(["Rows", fmtNum(d.rows)]);
    out.push(["Orange rows", fmtNum(d.orange_rows || 0)]);
    out.push(["Red rows", fmtNum(d.red_rows || 0)]);
    if (d.new_contact_ids != null) out.push(["New contact IDs", fmtNum(d.new_contact_ids)]);
  }
  return out;
}

function renderExtra(run, key) {
  const out = [];
  if (key === "analysis") {
    const s = run.steps.analysis;
    if (s.status !== "done" && run.steps.diarization.status === "done") {
      const diar = fileRow(run, "diarization", "File 2, diarized calls: the input for the LLM analysis");
      if (diar) out.push(diar);
    }
    // While PowerApps is working the upload waits; once it stops, a file can always replace it.
    const canUpload = run.steps.diarization.status === "done" && run.steps.post_call.status !== "running"
      && run.status !== "cancelled" && s.status !== "running" && !(isPowerApps(run) && s.status === "pending");
    if (canUpload) out.push(dropZone(run, s.status === "done", isPowerApps(run) && s.status !== "done"));
    // Missed links: rerun them, or (once every link has finished) finish with them missed.
    // The verdict strip offers the same actions.
    const deciding = needsDecision(run);
    if (canRerun(run) || deciding) {
      const n = missedRows(run);
      const text = deciding
        ? `Every link has finished; ${fmtNum(n)} ${n === 1 ? "was" : "were"} missed. Rerun them, or finish: the task is set to completed in RMS and the result downloaded.`
        : s.status === "running"
        ? `${fmtNum(n)} ${n === 1 ? "link was" : "links were"} missed so far. Rerun puts them back in the queue now.`
        : `PowerApps missed ${fmtNum(n)} ${n === 1 ? "link" : "links"}. Rerun, and the result is downloaded again`
          + (isOwnFile(run) ? "." : " and file 4 rebuilt.");
      out.push(el("div", { class: "rerun-row" }, el("span", { class: "meta" }, text),
        el("span", { class: "rerun-actions" }, ...(canRerun(run) ? [rerunButton(run)] : []), ...(deciding ? [finishButton(run)] : []))));
    }
  }
  const row = fileRow(run, key, FILE_LABEL[key]);
  if (row) out.push(row);
  return out;
}

function fileRow(run, key, label) {
  const f = run.steps[key].file;
  if (!f) return null;
  return el("a", {
    class: "file", href: `/api/runs/${encodeURIComponent(run.id)}/files/${key}`,
    download: f.name, title: `Download ${f.name}`,
  },
  icon("doc"),
  el("span", { class: "file-text" }, el("span", { class: "file-label" }, label), el("span", { class: "file-name" }, f.name)),
  el("span", { class: "file-size" }, fmtSize(f.size)),
  el("span", { class: "file-dl" }, icon("download"), "Download"));
}

function dropZone(run, replacing, instead = false) {
  const input = el("input", { type: "file", accept: ".csv,.xlsx", class: "vh" });
  const title = el("span", { class: "drop-title" },
    replacing ? "Upload a different analysis file" : instead ? "Or upload the analysis file yourself" : "Upload the LLM analysis file");
  const sub = el("span", { class: "drop-sub" },
    replacing ? "CSV or XLSX. Step 4 runs again with the new file." : "CSV or XLSX. Click to choose, or drop it here.");
  const zone = el("label", { class: "drop" }, input, icon("upload"), el("span", { class: "drop-text" }, title, sub));
  const send = async (file) => {
    if (!file) return;
    zone.classList.add("busy");
    title.textContent = `Uploading ${file.name}…`;
    sub.textContent = "Step 4 starts as soon as the upload finishes.";
    const fd = new FormData();
    fd.append("file", file);
    try {
      await api(`/api/runs/${encodeURIComponent(run.id)}/analysis`, { method: "POST", body: fd });
      toast("Analysis file received. Step 4 is running.", "success");
    } catch (e) {
      toast(`Upload failed: ${e.message}`, "danger", 8000);
      extraSig.analysis = null; // rebuild the drop zone on the next render
    }
    refreshRun();
    loadRuns().catch(() => {});
  };
  input.addEventListener("change", () => send(input.files[0]));
  dropTarget(zone, (files) => send(files[0]));
  return zone;
}

const LOG_ICON = { bad: "x-circle", ok: "check-circle", warn: "alert", muted: "minus-circle" };
function renderLog(lines) {
  const last = lines[lines.length - 1];
  const sig = `${lines.length}|${last ? last.ts + last.msg : ""}`;
  if (sig === logSig) return;
  logSig = sig;
  const box = $("#log");
  const atBottom = box.scrollTop + box.clientHeight >= box.scrollHeight - 12;
  box.replaceChildren(...(lines.length
    ? lines.map((l) => {
      const kind = logKind(l.msg);
      return el("div", { class: "ll", "data-kind": kind },
        el("time", {}, (l.ts || "").slice(11)),
        LOG_ICON[kind] ? icon(LOG_ICON[kind]) : el("i", { "aria-hidden": "true" }),
        el("span", {}, l.msg));
    })
    : [el("div", { class: "log-empty" }, "No activity yet. Lines appear here as the run works.")]));
  if (atBottom) box.scrollTop = box.scrollHeight;
  $("#log-count").textContent = `${fmtNum(lines.length)} ${lines.length === 1 ? "line" : "lines"}`;
}

function logKind(msg) {
  // Matches the messages app/pipeline.py writes; "0 errors" or "(2 failed)" counts are not failures.
  if (/^\s+prep:/.test(msg)) return /\[(error|critical)\]|traceback/i.test(msg) ? "bad" : /\[warn/i.test(msg) ? "warn" : "dim";
  if (/\bfailed:|lost contact|interrupted|traceback/i.test(msg)) return "bad";
  if (/^couldn't cancel|^step \d warning/i.test(msg)) return "warn";
  if (/^(run cancelled|requested stop|cancelled powerapps)/i.test(msg)) return "muted";
  if (/^(run completed|step \d done\b)/i.test(msg)) return "ok";
  if (/^server restarted|no longer running/i.test(msg)) return "warn";
  if (/^(step \d|retrying)/i.test(msg)) return "step";
  return null;
}

async function runAction(action) {
  if (!selectedId) return;
  if (action === "cancel" && !(await confirmDialog())) return;
  try {
    await api(`/api/runs/${encodeURIComponent(selectedId)}/${action}`, { method: "POST" });
    toast(action === "retry" ? "Retrying from the failed step." : "Run cancelled.", action === "retry" ? "info" : "neutral");
  } catch (e) {
    toast(e.message, "danger", 8000);
  }
  extraSig = {};
  verdictSig = "";
  refreshRun();
  loadRuns().catch(() => {});
}

// J / K move through the run list, as in the guide's tables.
function onKey(e) {
  if (e.metaKey || e.ctrlKey || e.altKey || e.defaultPrevented) return;
  if (e.key === "Escape" && $("#shell").classList.contains("nav-open")) { setNav(false); return; }
  if (e.key !== "j" && e.key !== "k") return;
  if (e.target.closest && e.target.closest("input, textarea, select, [contenteditable], dialog")) return;
  if (!runIds.length) return;
  const i = runIds.indexOf(selectedId);
  const next = e.key === "j" ? (i < 0 ? 0 : Math.min(runIds.length - 1, i + 1)) : (i < 0 ? 0 : Math.max(0, i - 1));
  if (runIds[next] && runIds[next] !== selectedId) {
    selectRun(runIds[next]);
    const item = $(`#run-list .run-item[data-id="${CSS.escape(runIds[next])}"]`);
    if (item) item.scrollIntoView({ block: "nearest" });
  }
}

// ------------------------------------------------------------------ boot

document.addEventListener("DOMContentLoaded", async () => {
  initTheme();
  initForm();
  $("#retry-btn").addEventListener("click", () => runAction("retry"));
  $("#cancel-btn").addEventListener("click", () => runAction("cancel"));
  $("#menu-btn").addEventListener("click", () => setNav(!$("#shell").classList.contains("nav-open")));
  $("#scrim").addEventListener("click", () => setNav(false));
  $("#nav-new").addEventListener("click", () => setNav(false));
  document.addEventListener("keydown", onKey);
  // A file dropped outside a drop zone must not navigate away from the dashboard.
  window.addEventListener("dragover", (e) => { if (hasFiles(e)) e.preventDefault(); });
  window.addEventListener("drop", (e) => { if (hasFiles(e)) e.preventDefault(); });

  const safe = (fn) => () => fn().catch((e) => console.error(`${fn.name} failed:`, e));
  const every = (ms, fn) => setInterval(() => { if (!document.hidden) fn(); }, ms);
  // Start polling no matter what, so a failed first load can't leave the page frozen.
  every(20000, safe(loadHealth));
  every(5000, safe(loadRuns));
  every(5000, updateAsOf);
  every(2000, refreshRun);
  document.addEventListener("visibilitychange", () => {
    if (document.hidden) return;
    refreshRun();
    safe(loadRuns)();
    safe(loadHealth)();
  });

  await Promise.allSettled([loadConfig(), loadHealth(), loadRuns(), loadTemplates()]);
  const route = () => {
    const m = location.hash.match(/run=([\w-]+)/);
    if (m) { if (m[1] !== selectedId) selectRun(m[1]); } else showNew();
  };
  route();
  window.addEventListener("hashchange", route); // pasted links, back / forward, "New run"
});
