"use strict";

/* ================================================================ helpers */

const $ = (s, el = document) => el.querySelector(s);
const $$ = (s, el = document) => [...el.querySelectorAll(s)];
const params = new URLSearchParams(location.search);
const EMBED = params.get("embed") === "1";
if (["light", "dark"].includes(params.get("theme"))) document.documentElement.dataset.theme = params.get("theme");

const plural = (n, word) => `${n} ${word}${n === 1 ? "" : "s"}`;
const sleep = (ms) => new Promise(r => setTimeout(r, ms));
const composing = (e) => e.isComposing || e.keyCode === 229; // an input method is still picking characters

class ApiError extends Error {
  constructor(message, status = 0, data = null) {
    super(message);
    this.status = status;
    this.data = data || {};
    this.code = status ? this.data.code || "" : "offline";
  }
}

async function api(path, body, extra = {}) {
  const opts = body === undefined ? extra : {
    method: "POST",
    headers: { "Content-Type": "application/json", "X-AnkiScribe": "1" },
    body: JSON.stringify(body),
    ...extra,
  };
  let r, data = null;
  try { r = await fetch(path, opts); }
  catch { setOffline(true); throw new ApiError("AnkiScribe isn't running"); }
  setOffline(false);
  try { data = await r.json(); } catch { /* not JSON */ }
  if (!r.ok) {
    if (data?.detail && data.error) details.set(data.error, data.detail);
    const missing = r.status === 404 && isOld() && (!data || data.error === "not found");
    throw new ApiError(missing ? "Restart AnkiScribe to use this" : (data && data.error) || `HTTP ${r.status}`, r.status, data);
  }
  return data;
}

const details = new Map(); // an error message -> what happened underneath, shown on hover
let toastTimer;
function toast(msg, bad = false, action = null) {
  const t = $("#toast");
  t.replaceChildren(el("span", { text: msg }));
  t.title = details.get(msg) || "";
  if (action) t.append(el("button", { type: "button", class: "btn small", text: action.label, onclick: () => { t.hidden = true; action.fn(); } }));
  t.classList.toggle("bad", bad);
  t.hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => (t.hidden = true), action ? 9000 : bad ? 7000 : 3200);
}

const store = {
  get(k, d) { try { const v = localStorage.getItem("ankiscribe." + k); return v === null ? d : JSON.parse(v); } catch { return d; } },
  set(k, v) { try { localStorage.setItem("ankiscribe." + k, JSON.stringify(v)); } catch { /* private mode */ } },
};

function el(tag, attrs = {}, ...kids) {
  const e = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs)) {
    if (v === undefined || v === null || v === false) continue;
    if (k === "class") e.className = v;
    else if (k === "text") e.textContent = v;
    else if (k === "html") e.innerHTML = v;
    else if (k.startsWith("on")) e.addEventListener(k.slice(2), v);
    else e.setAttribute(k, v === true ? "" : v);
  }
  for (const kid of kids.flat()) if (kid != null && kid !== false && kid !== "") e.append(kid);
  return e;
}

function fillSelect(sel, values, current, { blank, missing } = {}) {
  sel.replaceChildren();
  const opts = values.map(v => (Array.isArray(v) ? v : [v, v]));
  const has = current !== undefined && current !== null && opts.some(([v]) => String(v) === String(current));
  if (missing && !has) sel.append(el("option", { value: "", text: missing }));
  else if (blank !== undefined) sel.append(el("option", { value: "", text: blank }));
  for (const [value, label] of opts) sel.append(el("option", { value, text: label }));
  if (has) sel.value = String(current);
  else if (missing) sel.value = "";
}

async function copy(s) {
  try { await navigator.clipboard.writeText(s); }
  catch {
    const t = el("textarea");
    t.value = s;
    document.body.append(t);
    t.select();
    document.execCommand("copy");
    t.remove();
  }
  toast(`Copied: ${s}`);
}

/* `commands` (and the AnkiConnect add-on code) in a message get a Copy button */
const ADDON = "2055492159";
function withCopy(message, inlineAddon = true) {
  return String(message || "").split(inlineAddon ? /(`[^`]+`|\b2055492159\b)/ : /(`[^`]+`)/).filter(Boolean).flatMap(part => {
    const code = part.startsWith("`") ? part.slice(1, -1) : part === ADDON ? part : null;
    return code ? [el("code", { text: code }), el("button", { type: "button", class: "copy", text: "Copy", "aria-label": `Copy ${code}`, onclick: () => copy(code) })] : [part];
  });
}

/* AI-written HTML is shown in the page through the same allowlist as the server's sanitize.py.
   Classes become data-c (so they can't borrow the app's styles) and media points at the server;
   fieldHtml() turns both back before an edit is saved. */
const KEEP = new Set("b i u s strong em br div span p ul ol li ruby rt rp small sub sup mark hr table thead tbody tfoot tr td th caption colgroup col a font code pre blockquote h1 h2 h3 h4 h5 h6 dl dt dd img".split(" "));
const DROP = new Set("script style iframe frame frameset object embed applet svg math template noscript input button textarea select option link meta base title head audio video source track canvas".split(" "));
const ATTRS = {
  a: ["href"], img: ["src", "alt", "width", "height"], td: ["colspan", "rowspan"], th: ["colspan", "rowspan"], col: ["span"],
  ol: ["start", "reversed", "type"], li: ["value"], font: ["color", "size", "face"], table: ["border", "cellpadding", "cellspacing"],
};
const ANY_ATTR = ["class", "style", "title", "lang", "dir"];
const MEDIA_FILE = /^ankiscribe_[0-9a-f]{16}\.[a-z0-9]{2,4}$/;
const MEDIA_NAME = /ankiscribe_[0-9a-f]{16}\.[a-z0-9]{2,4}/;
const MEDIA_TAG = /\[sound:|<(img|video|audio|source|iframe|object|embed|svg|math)\b/i;

function safeNodes(html) {
  const t = document.createElement("template"); // inert: nothing in it runs or loads
  t.innerHTML = html || "";
  return cleanChildren(t.content);
}
function cleanChildren(node) {
  const out = [];
  for (const c of node.childNodes) {
    if (c.nodeType === Node.TEXT_NODE) { out.push(document.createTextNode(c.data)); continue; }
    if (c.nodeType !== Node.ELEMENT_NODE || DROP.has(c.localName)) continue;
    const tag = c.localName;
    if (!KEEP.has(tag)) { out.push(...cleanChildren(c)); continue; }
    const e = document.createElement(tag);
    for (const { name, value } of c.attributes) {
      if (!ANY_ATTR.includes(name) && !(ATTRS[tag] || []).includes(name)) continue;
      if (name === "style" && /url\(|expression|@|\\/i.test(value)) continue;
      if (name === "href" && !/^\s*(https?:|mailto:)/i.test(value)) continue;
      if (name === "src" && /[/\\:]/.test(value)) continue;
      if (name === "class") e.setAttribute("data-c", value);
      else if (name === "src") e.setAttribute(MEDIA_FILE.test(value) ? "src" : "data-src", MEDIA_FILE.test(value) ? "/api/media/" + value : value);
      else e.setAttribute(name, value);
    }
    if (tag === "a") { e.target = "_blank"; e.rel = "noopener noreferrer"; }
    e.append(...cleanChildren(c));
    out.push(e);
  }
  return out;
}
function fieldHtml(box) {
  const t = document.createElement("template"); // inert, so restored file names aren't fetched
  t.innerHTML = box.innerHTML;
  for (const e of t.content.querySelectorAll("[data-c]")) { e.setAttribute("class", e.getAttribute("data-c")); e.removeAttribute("data-c"); }
  for (const img of t.content.querySelectorAll("img")) {
    const src = img.getAttribute("data-src") ?? (img.getAttribute("src") || "").replace(/^\/api\/media\//, "");
    img.removeAttribute("data-src");
    if (src) img.setAttribute("src", src);
  }
  for (const a of t.content.querySelectorAll("a")) { a.removeAttribute("target"); a.removeAttribute("rel"); }
  return t.content.textContent.trim() || t.content.querySelector("img, hr, table") ? t.innerHTML : "";
}
function plain(html) {
  const t = document.createElement("template");
  t.innerHTML = (html || "").replace(/<(br|\/div|\/p|\/li|\/tr)\b[^>]*>/gi, "$& ");
  for (const x of t.content.querySelectorAll("rt, rp, script, style")) x.remove();
  return t.content.textContent.replace(/\[sound:[^\]]*\]/g, "").replace(/\s+/g, " ").trim();
}
const hasContent = (v) => !!v && (MEDIA_TAG.test(v) || plain(v) !== "");

const svg = (body, size = 14, extra = "") => `<svg width="${size}" height="${size}" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true" ${extra}>${body}</svg>`;
const ICON_PLAY = '<svg width="12" height="12" viewBox="0 0 24 24" fill="currentColor" aria-hidden="true"><path d="M8 5v14l11-7z"/></svg>';
const ICON_STOP = '<svg width="12" height="12" viewBox="0 0 24 24" fill="currentColor" aria-hidden="true"><rect x="6" y="6" width="12" height="12" rx="1"/></svg>';
const ICON_MORE = '<svg width="16" height="16" viewBox="0 0 24 24" fill="currentColor" aria-hidden="true"><circle cx="5" cy="12" r="2"/><circle cx="12" cy="12" r="2"/><circle cx="19" cy="12" r="2"/></svg>';
const ICON_X = svg('<path d="M18 6 6 18M6 6l12 12"/>');
const ICON_UP = svg('<path d="m6 15 6-6 6 6"/>');

/* arrow keys move inside a group of tabs, radio buttons or menu items (one tab stop) */
function arrows(container, selector, activate = true) {
  if (container.dataset.arrows) return;
  container.dataset.arrows = "1";
  container.addEventListener("keydown", e => {
    const step = { ArrowRight: 1, ArrowDown: 1, ArrowLeft: -1, ArrowUp: -1, Home: 0, End: 0 }[e.key];
    if (step === undefined) return;
    const items = $$(selector, container).filter(x => !x.disabled && x.getClientRects().length);
    const i = items.indexOf(document.activeElement);
    if (i < 0) return;
    e.preventDefault();
    const next = e.key === "Home" ? items[0] : e.key === "End" ? items.at(-1) : items[(i + step + items.length) % items.length];
    next.focus();
    if (activate) next.click();
  });
}
/* one of a group is selected (aria-selected or aria-checked), and it alone takes the Tab key */
function select(buttons, chosen, attr) {
  for (const b of buttons) b.setAttribute(attr, String(b === chosen));
  for (const b of buttons) b.tabIndex = b === (chosen || buttons[0]) ? 0 : -1;
}

/* radio-like segmented controls */
function seg(container, value, onChange) {
  const buttons = $$("button", container);
  for (const b of buttons) {
    b.setAttribute("role", "radio");
    b.onclick = () => { select(buttons, b, "aria-checked"); onChange && onChange(b.dataset.v); };
  }
  select(buttons, buttons.find(b => b.dataset.v === value), "aria-checked");
  arrows(container, "button");
}
const segValue = (container) => ($("button[aria-checked=true]", container) || {}).dataset?.v;

/* a button that opens a panel; Escape or a click outside closes it */
function popover(btn, pop, onOpen) {
  const close = (refocus = false) => {
    if (pop.hidden) return;
    pop.hidden = true;
    btn.setAttribute("aria-expanded", "false");
    if (refocus) btn.focus();
  };
  btn.addEventListener("click", () => {
    if (!pop.hidden) return close();
    pop.hidden = false;
    btn.setAttribute("aria-expanded", "true");
    onOpen && onOpen();
  });
  document.addEventListener("click", e => {
    const path = e.composedPath();
    if (!pop.hidden && !path.includes(pop) && !path.includes(btn)) close();
  });
  for (const x of [btn, pop]) x.addEventListener("keydown", e => {
    if (e.key === "Escape" && !pop.hidden) { e.preventDefault(); e.stopPropagation(); close(true); }
  });
  return close;
}

/* one shared audio player */
const player = new Audio();
let playingBtn = null, playingSrc = "";
function setPlaying(btn, on) {
  if (!btn) return;
  btn.classList.toggle("playing", on);
  const icon = btn.querySelector("svg");
  if (icon) icon.outerHTML = on ? ICON_STOP : ICON_PLAY;
}
function play(src, btn) {
  if (btn && playingSrc === src && !player.paused) { player.pause(); return; }
  setPlaying(playingBtn, false);
  player.src = src;
  playingSrc = src;
  player.play().catch(e => toast("Can't play audio here: " + e.message, true));
  playingBtn = btn;
  setPlaying(btn, true);
}
player.addEventListener("ended", () => { setPlaying(playingBtn, false); playingBtn = null; playingSrc = ""; });
player.addEventListener("pause", () => setPlaying(playingBtn, false));

function autosize(t) { t.style.height = "auto"; t.style.height = Math.min(t.scrollHeight + 2, 200) + "px"; }

/* ================================================================ state */

const state = {
  settings: null,
  status: null,
  catalog: null,
  offline: false,
  ai: { provider: "", model: "", effort: "" },
  want: { deck: "", model: "" }, // the chosen destination, even when this Anki profile lacks it
  own: null, // your deck, note type, tags and duplicates switch while a review shows its own
  decks: [],
  models: [],
  job: null, // the open run
  jobId: null,
  since: null,
  pollTimer: 0,
  pollSeq: 0,
  ops: 0, // note requests in flight
  adopt: false,
  rendered: {},
  more: new Set(), // cards showing their secondary fields
  rows: new Set(), // list rows opened into cards
  filter: "all",
  density: store.get("density", "cards"),
  focus: null,
  starting: false,
  acting: "", // what the main button is busy doing
  noteType: null,
  ntDirty: false,
  settingsDirty: false,
  chat: store.get("chat", []),
  chatBusy: false,
};

if (EMBED) document.body.classList.add("embed");

/* ================================================================ tabs */

const scrolled = {}; // each page remembers where you were
function show(view) {
  if (!$("#view-" + view)) view = "editor";
  const tabs = $$(".tabs button");
  select(tabs, tabs.find(b => b.dataset.view === view), "aria-selected");
  const was = $$(".view").find(s => !s.hidden)?.id;
  if (was && was !== "view-" + view) {
    scrolled[was] = scrollY;
    const settings = was === "view-settings" && state.settingsDirty, types = was === "view-notetypes" && state.ntDirty;
    if (settings || types) toast("Not saved yet: the editor still uses the saved setup.", false,
      { label: "Save now", fn: () => (settings ? $("#settings-form").requestSubmit() : $("#nt-save").click()) });
  }
  for (const s of $$(".view")) s.hidden = s.id !== "view-" + view;
  if (was !== "view-" + view) scrollTo(0, scrolled["view-" + view] || 0);
  store.set("view", view);
  if (view === "notetypes") visitNoteTypes();
  if (view === "settings") renderSettings();
}
$$(".tabs button").forEach(b => b.addEventListener("click", () => show(b.dataset.view)));
/* unsaved settings or note type setup: marked on their tab, and asked about before the page goes */
function markDirty() {
  for (const [view, dirty] of [["settings", state.settingsDirty], ["notetypes", state.ntDirty]]) {
    const tab = $(`.tabs [data-view="${view}"]`);
    tab.classList.toggle("dirty", !!dirty);
    tab.title = dirty ? "Unsaved changes" : "";
  }
}
addEventListener("beforeunload", e => { if (state.settingsDirty || state.ntDirty) e.preventDefault(); });
arrows($(".tabs"), "button");

/* ================================================================ connection and readiness */

const ENGINE_NAMES = { aivis: "AivisSpeech", voicevox: "VOICEVOX", edge: "Microsoft" };

function older(version, than) {
  const a = String(version || "0").split("."), b = than.split(".");
  for (let i = 0; i < 3; i++) if ((+a[i] || 0) !== (+b[i] || 0)) return (+a[i] || 0) < (+b[i] || 0);
  return false;
}
// the web files are served live, so this page can meet a server that hasn't been restarted yet
const isOld = () => !!state.status && older(state.status.version, "0.2.0");

let statusTimer, statusSeq = 0;
async function refreshStatus(force = false) {
  const seq = ++statusSeq;
  let s = null;
  try { s = await api(force === true ? "/api/status?refresh=1" : "/api/status"); }
  catch { /* the banner says so */ }
  if (seq !== statusSeq) return state.status; // a newer check is on its way
  if (s) {
    const prev = state.status;
    state.status = s;
    if (s.anki.ok && (!prev?.anki.ok || prev.anki.profile !== s.anki.profile || !state.decks.length)) loadLists();
    else if (!s.anki.ok && !state.decks.length) applyDestination();
    if (s.anki.ok && prev && !prev.anki.ok && $("#mined").open) loadMined(); // it failed while Anki was closed
  }
  renderConnection();
  clearTimeout(statusTimer);
  statusTimer = setTimeout(refreshStatus, s && s.anki.ok ? 20000 : 4000);
  return s;
}

function setOffline(off) {
  if (state.offline === off) return;
  state.offline = off;
  renderConnection();
  if (!off) refreshStatus();
}

function renderConnection() {
  renderBanner();
  renderReadiness();
  updateAILabel();
  updateVoiceLine();
  updateEngineStates();
  updateBar();
}

function aiInfo(p = state.ai.provider) {
  const s = state.status?.providers?.[p] || {}, c = state.catalog?.providers?.[p] || {};
  return {
    p, label: s.label || c.label || p, available: s.available ?? c.available ?? true,
    signedIn: s.signed_in ?? c.signed_in ?? null, reason: s.reason || c.reason || "", fix: s.fix || c.fix || "",
  };
}
const usable = (i) => i.available !== false && i.signedIn !== false;
const aiProblem = (i) => (i.available === false ? `${i.label} isn't available${i.reason ? `: ${i.reason}` : ""}` : `${i.label} isn't signed in`);
function otherAI() {
  const names = Object.keys(state.status?.providers || {}).filter(p => p !== state.ai.provider && usable(aiInfo(p)));
  return names.find(p => aiInfo(p).signedIn === true) || names[0];
}

function readiness() {
  const s = state.status;
  if (!s) return [["anki", "Anki"], ["ai", "AI"], ["voice", "Voice"], ["audio", "Local audio"]]
    .map(([key, label]) => ({ key, label, level: "wait", text: "Checking…" }));
  const a = s.anki, i = aiInfo(), t = s.tts || {}, l = s.local_audio || {};
  const engine = ENGINE_NAMES[t.engine] || "Voice";
  const rows = [
    { key: "anki", label: "Anki", level: a.ok ? "ok" : "bad", detail: a.ok ? "" : a.detail || "",
      text: a.ok ? (a.profile ? `Open · profile “${a.profile}”` : "Open") : a.error || "Not reachable",
      fix: a.ok ? "" : a.fix || "Open Anki with AnkiConnect (add-on 2055492159)" },
    { key: "ai", label: "AI", level: usable(i) ? "ok" : "bad",
      text: usable(i) ? `${i.label} · ${modelLabel(i.p, state.ai.model)}${i.signedIn ? " · signed in" : ""}` : aiProblem(i),
      fix: usable(i) ? "" : i.fix },
    { key: "voice", label: "Voice", level: t.ok ? "ok" : "warn",
      text: t.ok ? (t.state === "unknown" ? `${engine}: not checked yet` : `${engine} ready`)
        : t.state === "fallback" && t.engine !== "edge" ? `${t.error}; Microsoft voices are used instead` : t.error || `${engine} isn't running; Microsoft voices are used instead`,
      fix: t.ok ? "" : t.fix || "" },
    l.used === false
      ? { key: "audio", label: "Local audio", level: "idle", text: "Not used: word audio comes from the voice" }
      : { key: "audio", label: "Local audio", level: l.ok ? "ok" : "warn",
          text: l.ok ? "Recordings available" : "Not reachable: word audio falls back to the voice", fix: l.ok ? "" : l.fix || "" },
  ];
  return rows;
}
const warnings = () => {
  const dismissed = store.get("dismissed", {});
  return (state.status?.warnings || []).filter(w => dismissed[w.id] !== w.message);
};

let readySig = "";
function renderReadiness() {
  const rows = readiness(), warns = warnings();
  for (const r of rows) $(`#dot-${r.key}`).className = state.offline ? "wait" : r.level; // offline: nothing is known
  const n = rows.filter(r => r.level === "bad" || r.level === "warn").length + warns.length;
  const label = state.offline ? "Offline" : !state.status ? "Checking…" : n ? `${n} to fix` : "Ready";
  $("#ready-label").textContent = label;
  $("#ready-btn").setAttribute("aria-label", `Connections: ${label}`);
  $("#ready-btn").title = rows.map(r => `${r.label}: ${r.text}`).join("\n");
  const pop = $("#ready-pop");
  if (pop.hidden) return;
  const other = state.status && !usable(aiInfo()) ? otherAI() : null;
  const sig = JSON.stringify([rows, warns, other, state.status?.version]);
  if (sig === readySig && pop.children.length) return;
  readySig = sig;
  const had = pop.contains(document.activeElement) ? document.activeElement.textContent : null;
  const fix = (f) => (f ? el("div", { class: "ready-fix" }, "Fix: ", withCopy(f)) : null);
  pop.replaceChildren(
    ...rows.map(r => el("div", { class: "ready-row" }, el("i", { class: r.level, "aria-hidden": "true" }), el("div", {},
      el("div", { class: "ready-name", text: r.label }), el("div", { class: "ready-text", title: r.detail || null }, withCopy(r.text)), fix(r.fix),
      r.key === "ai" && other ? el("button", { type: "button", class: "btn small", text: `Switch to ${aiInfo(other).label}`, onclick: () => pickAI(other) }) : null))),
    ...warns.map(w => el("div", { class: "ready-row warning" }, el("i", { class: "warn", "aria-hidden": "true" }), el("div", {},
      el("div", { class: "ready-text" }, withCopy(w.message)), fix(w.fix),
      el("button", { type: "button", class: "linkish", text: "Dismiss", onclick: () => { store.set("dismissed", { ...store.get("dismissed", {}), [w.id]: w.message }); renderReadiness(); } })))),
    el("div", { class: "pop-foot" },
      el("button", { type: "button", class: "btn small", text: "Check again", onclick: checkAgain }),
      el("span", { class: "small faint", text: state.status?.version ? `AnkiScribe ${state.status.version}` : "" })),
  );
  if (had !== null) ($$("button", pop).find(b => b.textContent === had) || $("button", pop))?.focus();
}
async function checkAgain() {
  toast("Checking…");
  await refreshStatus(true);
  await loadCatalog(true);
  renderConnection();
  $("#toast").hidden = true;
}
popover($("#ready-btn"), $("#ready-pop"), () => { readySig = ""; renderReadiness(); $("#ready-pop button")?.focus(); });

let bannerSig = "";
function renderBanner() {
  let msg = "", acts = [];
  const s = state.status;
  const again = ["Check again", checkAgain];
  if (state.offline) msg = "AnkiScribe isn't running. Start it (`./run.sh` or the AnkiScribe launcher); this page reconnects by itself.";
  else if (isOld()) msg = "Restart AnkiScribe to finish updating: `systemctl --user restart ankiscribe`";
  else if (s && !s.anki.ok) {
    if (/\bkey\b/i.test(`${s.anki.error} ${s.anki.fix}`)) { msg = s.anki.fix || s.anki.error; acts = [["Open Settings", () => show("settings")], again]; }
    else { msg = "Anki isn't open. Open it (AnkiConnect 2055492159)."; acts = [["Copy add-on code", () => copy(ADDON)], again]; }
  } else if (s && state.ai.provider && !usable(aiInfo())) {
    const i = aiInfo(), other = otherAI();
    msg = `${aiProblem(i).replace(/[.\s]+$/, "")}.${i.fix ? " " + i.fix[0].toUpperCase() + i.fix.slice(1) : ""}`;
    if (other) acts.push([`Switch to ${aiInfo(other).label}`, () => pickAI(other)]);
    acts.push(["Open Settings", () => show("settings")], again);
  }
  const sig = msg + acts.map(a => a[0]).join();
  if (sig === bannerSig) return;
  bannerSig = sig;
  const b = $("#banner");
  b.hidden = !msg;
  b.replaceChildren(el("span", { class: "banner-text" }, withCopy(msg, false)), ...acts.map(([label, fn]) => el("button", { type: "button", class: "btn small", text: label, onclick: fn })));
}

/* ================================================================ destination */

let listsLoading = null;
function loadLists() {
  return (listsLoading ||= (async () => {
    try {
      const [decks, models] = await Promise.all([api("/api/anki/decks"), api("/api/anki/models")]);
      state.decks = decks;
      state.models = models;
      const unset = ["deck", "model"].filter(k => !state.want[k]);
      applyDestination();
      if (unset.length) firstDestination(unset);
      if (!$("#view-notetypes").hidden) visitNoteTypes();
      if ($("#mined").open && !$("#mined-model").value) openMined();
    } catch { /* the readiness panel says why; the next status check retries */ }
    finally { listsLoading = null; }
  })());
}

/* a first use starts where you added cards last (from Anki: on its current deck), not on the first
   deck and note type in the list ("Default" and "Basic") */
const chosenHere = new Set(); // destinations you have picked on this page
async function firstDestination(unset) {
  let recent = {};
  try { recent = await api("/api/anki/recent"); } catch { /* the first of each list */ }
  const found = { deck: [params.get("default_deck"), recent.deck].find(d => d && state.decks.includes(d)),
    model: state.models.includes(recent.model) ? recent.model : "" };
  if (state.jobId) return; // a review is open: it shows its own
  for (const key of unset) if (found[key] && !chosenHere.has(key)) state.want[key] = found[key];
  applyDestination();
}

function applyDestination() {
  const down = state.status && !state.status.anki.ok;
  for (const [key, list, what] of [["deck", state.decks, "deck"], ["model", state.models, "note type"]]) {
    const sel = $("#" + key), want = state.want[key];
    if (!list.length) fillSelect(sel, want ? [want] : [], want, { blank: want ? undefined : down ? "— Anki isn't open —" : "…" });
    else {
      fillSelect(sel, list, want, { missing: want ? `— pick a ${what} (“${want}” isn't in this profile) —` : undefined });
      if (!want) state.want[key] = sel.value;
    }
  }
  summarizeModel();
  updateBar();
}

function destinationChanged(key) {
  const value = $("#" + key).value;
  if (value) {
    chosenHere.add(key);
    state.want[key] = value;
    if (state.own) state.own[key] = value; // picked while a review is open: it's your choice now
    patchSettings({ bulk: { [key]: value } }).catch(() => {});
    if (params.has(key)) { // a reload must not bring the old destination back
      params.set(key, value);
      history.replaceState(null, "", `${location.pathname}?${params}${location.hash}`);
    }
    if (key === "deck") pushRunOptions();
  }
  summarizeModel();
  updateBar();
}
$("#deck").addEventListener("change", () => destinationChanged("deck"));
$("#model").addEventListener("change", () => destinationChanged("model"));

let summarySeq = 0;
async function summarizeModel() {
  const seq = ++summarySeq;
  const name = $("#model").value, box = $("#model-summary");
  if (!name || !state.models.length) { box.replaceChildren(); return; }
  try {
    const nt = await api(`/api/anki/notetype?name=${encodeURIComponent(name)}&deck=${encodeURIComponent($("#deck").value)}`);
    if (seq !== summarySeq) return;
    const by = {};
    for (const [f, c] of Object.entries(nt.config.fields)) (by[c.role] ??= []).push(f);
    const chip = (role, label, cls = "") => (by[role] ? el("span", { class: `chip ${cls}`, title: by[role].join(", "), text: label }) : null);
    box.replaceChildren(...[
      chip("text", by.text && `AI writes ${plural(by.text.length, "field")}`, "ai"), chip("word_audio", "word audio"),
      chip("sentence_audio", "sentence audio"), chip("image", "picture"),
      el("button", { class: "linkish", type: "button", text: nt.saved ? "fields…" : "check fields…", onclick: () => show("notetypes") }),
    ].filter(Boolean));
  } catch (e) { if (seq === summarySeq) box.textContent = e.message; }
}

/* ================================================================ run options */

const SWITCHES = { word_audio: "#word-audio", sentence_audio: "#sentence-audio", review_before_add: "#review", allow_duplicates: "#dupes" };

function currentOptions() {
  return {
    deck: $("#deck").value,
    model: $("#model").value,
    instructions: instructions.value,
    image_mode: segValue($("#image-mode")) || "auto",
    word_audio: $("#word-audio").checked,
    sentence_audio: $("#sentence-audio").checked,
    review_before_add: $("#review").checked,
    allow_duplicates: $("#dupes").checked,
    tags: $("#tags").value.trim(),
  };
}
const getOption = (key) => currentOptions()[key];

function setOption(key, value) {
  if (SWITCHES[key]) $(SWITCHES[key]).checked = !!value;
  else if (key === "image_mode") {
    if (!["auto", "always", "never"].includes(value)) throw new Error(`no picture mode called “${value}”`);
    seg($("#image-mode"), value, () => optionChanged("image_mode"));
  } else if (key === "tags") $("#tags").value = Array.isArray(value) ? value.join(" ") : String(value);
  else if (key === "deck" || key === "model") {
    const sel = $("#" + key);
    if (![...sel.options].some(o => o.value === value)) throw new Error(`no ${key === "model" ? "note type" : "deck"} called “${value}”`);
    sel.value = value;
  } else return;
  optionChanged(key);
}

const saveTimers = {};
function optionChanged(key) {
  if (key === "deck" || key === "model") return destinationChanged(key);
  if (state.own && key === "tags") state.own.tags = $("#tags").value;
  if (state.own && key === "allow_duplicates") state.own.dupes = $("#dupes").checked;
  if (key === "allow_duplicates" && $("#dupes").checked) offerDupes();
  clearTimeout(saveTimers[key]); // saved so the Anki add-on fills with the same options
  saveTimers[key] = setTimeout(() => patchSettings({ bulk: { [key]: getOption(key) } }).catch(() => {}), key === "tags" ? 600 : 0);
  if (key === "tags" || key === "allow_duplicates") pushRunOptions();
  updateBar();
}
for (const [key, sel] of Object.entries(SWITCHES)) $(sel).addEventListener("change", () => optionChanged(key));
$("#tags").addEventListener("input", () => optionChanged("tags"));

/* what you see is what gets added: the open review follows the deck, tags and duplicates switch */
let optionsTimer;
function pushRunOptions() {
  clearTimeout(optionsTimer);
  const job = state.job;
  if (!job || job.status === "adding" || isOld() || !job.notes.some(n => n.status !== "added")) return;
  optionsTimer = setTimeout(async () => {
    if (state.job?.id !== job.id) return;
    const o = currentOptions();
    const body = job.kind === "fill" ? { tags: o.tags } : { deck: o.deck || undefined, tags: o.tags, allow_duplicates: o.allow_duplicates };
    try {
      await api(`/api/jobs/${job.id}/options`, body);
      if (state.job?.id !== job.id) return;
      state.job.opts = { ...state.job.opts, ...body };
      poll(job.id);
    } catch (e) { if (e.status !== 409 && e.status !== 404) toast(e.message, true); }
  }, 400);
}

/* an open review shows the deck, tags and duplicates switch its notes will be added with; yours come
   back when it closes, and a new list is written with yours */
function adoptOptions(job) {
  const o = job.opts || {};
  if (job.kind === "fill" || (!job.notes.some(n => n.status !== "added") && !isRunning(job))) return;
  state.own ||= { deck: state.want.deck, model: state.want.model, tags: $("#tags").value, dupes: $("#dupes").checked };
  if (o.deck) state.want.deck = o.deck;
  if (o.model) state.want.model = o.model;
  if (typeof o.tags === "string") $("#tags").value = o.tags;
  if (typeof o.allow_duplicates === "boolean") $("#dupes").checked = o.allow_duplicates;
  applyDestination();
}
function restoreOptions() {
  const own = state.own;
  if (!own) return;
  state.own = null;
  Object.assign(state.want, { deck: own.deck, model: own.model });
  $("#tags").value = own.tags;
  $("#dupes").checked = own.dupes;
  applyDestination();
}

/* ================================================================ settings shared with the server */

let settingsChain = Promise.resolve();
function patchSettings(patch) {
  const p = settingsChain.then(async () => (state.settings = await api("/api/settings", patch)));
  settingsChain = p.catch(() => {});
  return p;
}
function adoptSettings(s) {
  state.settings = s;
  const p = s.provider;
  state.ai = { provider: p, model: s.providers?.[p]?.model || "", effort: s.providers?.[p]?.effort || "" };
  renderAI();
  renderConnection();
}
/* 0.1 kept the picked AI in this browser only; save it where the add-on sees it too */
async function migrateAI() {
  const old = store.get("ai", null);
  if (!old?.provider || !state.settings.providers[old.provider]) return;
  try { await patchSettings({ provider: old.provider, providers: { [old.provider]: { model: old.model || "", effort: old.effort || "" } } }); }
  catch (e) { if (e.code === "offline") return; }
  localStorage.removeItem("ankiscribe.ai");
}

/* ================================================================ AI picker */

async function loadCatalog(force = false) {
  try { state.catalog = await api(force ? "/api/ai/catalog?refresh=1" : "/api/ai/catalog"); }
  catch (e) { if (e.code !== "offline") toast("Couldn't list AI models: " + e.message, true); return; }
  renderAI();
  renderConnection();
  if (!$("#view-settings").hidden) renderSettings();
}

function modelLabel(p, id) {
  const info = state.catalog?.providers?.[p];
  if (!id) return "Default model";
  const m = info?.models?.find(x => x.id === id);
  return m ? m.label : id;
}

function updateAILabel() {
  const { provider, model, effort } = state.ai;
  if (!provider) return;
  const i = aiInfo();
  $("#ai-label").textContent = modelLabel(provider, model);
  $("#ai-sub").textContent = i.label + (i.available === false ? " · unavailable" : i.signedIn === false ? " · not signed in" : "");
  $("#chat-sub").textContent = `${modelLabel(provider, model)} · ${i.label}${effort ? " · " + effort : ""}`;
}

function renderAI() {
  const { provider, effort } = state.ai;
  updateAILabel();
  const efforts = state.catalog?.providers?.[provider]?.efforts || [];
  const box = $("#effort");
  if (box.dataset.sig !== efforts.join()) {
    const short = { minimal: "Min", medium: "Med", xhigh: "XHigh" };
    box.dataset.sig = efforts.join();
    box.replaceChildren(el("button", { type: "button", "data-v": "", title: "the provider's default", text: "Auto" }),
      ...efforts.map(e => el("button", { type: "button", "data-v": e, title: e, text: short[e] || e[0].toUpperCase() + e.slice(1) })));
  }
  seg(box, effort || "", v => { state.ai.effort = v; saveAI(); });
}

function pickAI(provider, model) {
  const cfg = state.settings?.providers?.[provider] || {};
  const switched = provider !== state.ai.provider;
  state.ai = { provider, model: model ?? cfg.model ?? "", effort: switched ? cfg.effort || "" : state.ai.effort };
  const info = state.catalog?.providers?.[provider];
  if (state.ai.effort && info && !info.efforts.includes(state.ai.effort)) state.ai.effort = "";
  saveAI();
}
function saveAI() {
  renderAI();
  renderConnection();
  renderJob(); // "Try again with …"
  const { provider, model, effort } = state.ai;
  patchSettings({ provider, providers: { [provider]: { model, effort } } }).catch(e => toast(e.message, true));
}
const aiBody = () => ({ provider: state.ai.provider, provider_model: state.ai.model, effort: state.ai.effort });

/* the model list opens where there is room: upward when the button is low (on a phone) */
function placePicker() {
  const r = $("#ai-btn").getBoundingClientRect();
  const below = innerHeight - r.bottom - 16, above = r.top - $(".top").offsetHeight - 16;
  const up = below < 340 && above > below;
  $("#ai-pop").classList.toggle("up", up);
  $("#ai-list").style.maxHeight = `${Math.max(140, Math.min(340, (up ? above : below) - 60))}px`;
}
const closePicker = popover($("#ai-btn"), $("#ai-pop"), () => {
  // asked on every open (cached by the server): a model list that was slow the first time shows up
  loadCatalog().then(() => renderPickerList($("#ai-search").value));
  $("#ai-search").value = "";
  renderPickerList("");
  placePicker();
  $("#ai-search").focus({ preventScroll: true });
});
$("#ai-search").addEventListener("input", e => renderPickerList(e.target.value));
$("#ai-search").addEventListener("keydown", e => {
  if (composing(e)) return;
  const items = $$(".pop-item:not(:disabled)", $("#ai-pop"));
  let i = items.findIndex(x => x.classList.contains("active"));
  if (e.key === "ArrowDown" || e.key === "ArrowUp") {
    e.preventDefault();
    i = e.key === "ArrowDown" ? Math.min(items.length - 1, i + 1) : Math.max(0, i - 1);
    items.forEach((x, j) => x.classList.toggle("active", j === i));
    items[i]?.scrollIntoView({ block: "nearest" });
  } else if (e.key === "Enter") { e.preventDefault(); (items[i] || items[0])?.click(); }
});
arrows($("#ai-list"), ".pop-item", false);

function renderPickerList(q) {
  const list = $("#ai-list");
  list.replaceChildren();
  q = q.trim().toLowerCase();
  for (const [p, info] of Object.entries(state.catalog?.providers || {})) {
    const models = [{ id: "", label: "Default model" }, ...info.models];
    const shown = models.filter(m => !q || `${m.label} ${m.id} ${info.label}`.toLowerCase().includes(q));
    if (!shown.length) continue;
    const i = aiInfo(p);
    list.append(el("div", { class: "pop-group" }, info.label,
      i.available === false ? el("em", { text: i.reason || "unavailable" }) : i.signedIn === false ? el("em", { text: "not signed in" }) : null));
    for (const m of shown.slice(0, 60)) {
      list.append(el("button", {
        type: "button", class: "pop-item", role: "option", "aria-selected": String(state.ai.provider === p && state.ai.model === m.id),
        disabled: i.available === false,
        onclick: () => { pickAI(p, m.id); closePicker(true); },
      }, el("span", { text: m.label }), m.id && m.label !== m.id ? el("small", { text: m.id }) : null));
    }
    if (shown.length > 60) list.append(el("div", { class: "pop-group", text: `${shown.length - 60} more: type to search` }));
  }
  if (!list.children.length) list.append(el("div", { class: "pop-group", text: state.catalog ? "No model matches" : "Listing models…" }));
}

/* ================================================================ voice */

function updateVoiceLine() {
  if (!state.settings) return;
  const engine = state.settings.audio.tts_engine;
  const t = state.status?.tts;
  const off = t && t.engine === engine && !t.ok;
  $("#voice-name").textContent = off ? `${ENGINE_NAMES[engine]} ${t.state === "fallback" ? "failed" : "is off"}: Microsoft voice` : `Voice: ${ENGINE_NAMES[engine] || engine}`;
  $("#voice-name").title = off ? t.error || "" : "";
}
const fellBack = (r) => r.fallback ?? /isn't running|failed/.test(r.source || "");
$("#voice-test").addEventListener("click", async e => {
  const btn = e.currentTarget;
  btn.disabled = true;
  try {
    const n = state.job && state.job.notes.find(x => x.tts_sentence);
    const r = await api("/api/tts/preview", { text: n ? n.tts_sentence : "今日はいい天気ですね。散歩に行きましょう。" });
    play(`/api/media/${r.file}`, null);
    toast(fellBack(r) ? `Played a Microsoft voice: ${r.source}` : r.source, fellBack(r));
    refreshStatus();
  } catch (err) { toast(err.message, true); }
  finally { btn.disabled = false; }
});

/* ================================================================ composer and shared draft */

/* The draft lives on the server, so the browser, the Anki window and `ankiscribe add` share it.
   localStorage keeps a copy for when AnkiScribe is down. */
const text = $("#text");
const instructions = $("#instructions");
const draft = { rev: 0, base: "", dirty: false, off: false, ready: false, stuck: false, sending: false, composing: false, timer: 0, pollTimer: 0 };

function loadLocal() {
  const d = store.get("draft", "");
  if (d && typeof d === "object") {
    Object.assign(draft, { rev: d.rev || 0, base: d.base || "", dirty: !!d.dirty });
    text.value = d.text || "";
    instructions.value = d.instructions || "";
  } else { // 0.1 kept two plain strings
    text.value = d || "";
    instructions.value = store.get("instructions", "");
    draft.dirty = !!(text.value || instructions.value);
  }
}
const saveLocal = () => store.set("draft", { text: text.value, instructions: instructions.value, rev: draft.rev, base: draft.base, dirty: draft.dirty });
const setSync = (msg) => { $("#sync").textContent = msg ? ` · ${msg}` : ""; };
const SYNCED = `saved · shared with ${EMBED ? "the browser" : "the Anki window"}`;
// lines that become notes: not headings ("Gyaru:") and not citation marks pasted along ("[1, 2]")
const wordLines = () => text.value.split("\n").map(l => l.trim()).filter(l => l && !/[:：]$|^\[\d+(\s*,\s*\d+)*\]$/.test(l)).length;
function updateCount() {
  $("#count").textContent = plural(text.value.split("\n").filter(l => l.trim()).length, "line");
}

function merge(base, local, remote) {
  if (local === base) return remote;
  if (remote === base || local === remote || local.startsWith(remote)) return local;
  if (remote.startsWith(base)) {
    const tail = remote.slice(base.length);
    const gap = local && !local.endsWith("\n") && !tail.startsWith("\n") && (!base || base.endsWith("\n"));
    return local + (gap ? "\n" : "") + tail;
  }
  const had = new Set([...base.split("\n"), ...local.split("\n")]);
  const extra = remote.split("\n").filter(l => l.trim() && !had.has(l));
  return extra.length ? local.replace(/\n*$/, local ? "\n" : "") + extra.join("\n") : local;
}

function setText(v) {
  if (v === text.value) return;
  const { selectionStart: a, selectionEnd: b } = text;
  const appended = v.startsWith(text.value);
  text.value = v;
  if (appended) text.setSelectionRange(a, b);
}

function mergeRemote(d) {
  const dirty = draft.dirty;
  setText(dirty ? merge(draft.base, text.value, d.text) : d.text);
  if (!dirty) { instructions.value = d.instructions || ""; autosize(instructions); }
  draft.rev = d.rev;
  draft.base = d.text;
  draft.dirty = text.value !== d.text || instructions.value !== (d.instructions || "");
  saveLocal();
  updateCount();
  updateBar();
  updateRemoveButton();
}

function receiveDraft(d) {
  if (!d.rev && (text.value || instructions.value)) { Object.assign(draft, { rev: 0, base: "", dirty: true }); return; } // nothing there yet: send ours
  const clean = !draft.dirty, before = text.value;
  mergeRemote(d);
  const added = text.value.slice(before.length).trim().split("\n")[0];
  if (clean && added && text.value.startsWith(before) && d.source && d.source !== "web")
    toast(`Added from ${d.source === "anki" ? "Anki" : "the command line"}: ${added.slice(0, 40)}`);
}

function edited() { // typing, files, paste or the assistant changed the composer
  draft.dirty = true;
  draft.stuck = false;
  setSync(""); // no "saved" while the change is still on its way
  saveLocal();
  updateCount();
  updateBar();
  updateRemoveButton();
  schedulePush(600);
}
function schedulePush(ms) {
  clearTimeout(draft.timer);
  if (!draft.off && draft.ready) draft.timer = setTimeout(pushDraft, ms);
}
async function pushDraft(extra) {
  clearTimeout(draft.timer);
  if (draft.off || !draft.ready || !draft.dirty) return;
  if (draft.sending) return schedulePush(300);
  const sent = { text: text.value.replaceAll("\0", ""), instructions: instructions.value };
  draft.sending = true;
  setSync("saving…");
  try {
    const r = await api("/api/draft", { base_rev: draft.rev, ...sent, source: "web" }, extra);
    draft.rev = r.rev;
    draft.base = r.text;
    draft.dirty = text.value !== sent.text || instructions.value !== sent.instructions;
    setSync(SYNCED);
    if (draft.dirty) schedulePush(600);
  } catch (e) {
    if (e.status === 409 && e.data.draft) { mergeRemote(e.data.draft); schedulePush(0); }
    else if (e.status === 404) { draft.off = true; setSync(""); }
    else {
      draft.stuck = e.code !== "offline";
      setSync(e.code === "offline" ? "kept on this computer" : e.message);
    }
  } finally {
    draft.sending = false;
    saveLocal();
  }
}
async function startDraft() {
  clearTimeout(draft.pollTimer);
  try {
    const d = await api("/api/draft");
    draft.ready = true;
    receiveDraft(d);
    if (draft.dirty) pushDraft();
    else setSync(SYNCED);
  } catch (e) {
    if (e.status === 404) { draft.off = true; return; }
  }
  draft.pollTimer = setTimeout(pollDraft, 2000);
}
async function pollDraft() {
  clearTimeout(draft.pollTimer);
  if (draft.off) return;
  if (!draft.ready) return startDraft();
  if (!document.hidden && !draft.sending && !draft.composing) {
    try {
      const d = await api(`/api/draft?since=${draft.rev}`);
      if (d.changed !== false && !draft.sending && !draft.composing) receiveDraft(d);
      if (draft.dirty && !draft.stuck && !draft.sending) schedulePush(0);
    } catch (e) { if (e.status === 404) draft.off = true; }
  }
  draft.pollTimer = setTimeout(pollDraft, 2000);
}
function flushDraft() {
  const small = text.value.length + instructions.value.length < 20000; // the browser's keepalive limit
  if (draft.dirty && !draft.sending) pushDraft(small ? { keepalive: true } : undefined);
}

text.addEventListener("input", edited);
text.addEventListener("compositionstart", () => (draft.composing = true));
text.addEventListener("compositionend", () => (draft.composing = false));
instructions.addEventListener("input", () => { autosize(instructions); edited(); });
$("#clear").addEventListener("click", () => {
  if (text.value && !confirm("Clear the editor?")) return;
  text.value = "";
  edited();
  text.focus();
});

function append(t, gap) {
  if (t.includes("\0")) return false;
  t = t.replace(/\r\n?/g, "\n");
  text.value = text.value.trim() ? text.value.replace(/\s*$/, gap) + t : t;
  edited();
  return true;
}
function decodeText(buffer) {
  const b = new Uint8Array(buffer);
  if (b[0] === 0xff && b[1] === 0xfe) return new TextDecoder("utf-16le").decode(b);
  if (b[0] === 0xfe && b[1] === 0xff) return new TextDecoder("utf-16be").decode(b);
  try { return new TextDecoder("utf-8", { fatal: true }).decode(b); }
  catch { return new TextDecoder("shift_jis").decode(b); }
}
async function readFiles(files) {
  for (const f of files) {
    if (f.size > 2_000_000) { toast(`${f.name} is too big`, true); continue; }
    if (!append(decodeText(await f.arrayBuffer()), "\n\n")) toast(`${f.name} isn't a text file`, true);
  }
}
$("#open-file").addEventListener("click", () => $("#file").click());
$("#file").addEventListener("change", e => { readFiles([...e.target.files]); e.target.value = ""; });
$("#paste").addEventListener("click", async () => {
  try {
    const t = await Promise.race([navigator.clipboard.readText(), sleep(3000).then(() => { throw new Error("timeout"); })]);
    if (!t.trim()) toast("The clipboard is empty.");
    else if (!append(t, "\n")) toast("That isn't text.", true);
  } catch {
    text.focus();
    toast("Press Ctrl+V to paste.");
  }
});

/* dropping files anywhere adds them; nothing dropped ever navigates away */
const composer = $("#composer");
const hasFiles = (e) => [...(e.dataTransfer?.types || [])].includes("Files");
const takesText = (t) => !!t.closest?.("textarea, input:not([type=checkbox]):not([type=radio]), [contenteditable=true]");
window.addEventListener("dragover", e => {
  if (hasFiles(e)) { e.preventDefault(); composer.classList.add("dragging"); }
  else if (!takesText(e.target)) e.preventDefault();
});
window.addEventListener("dragleave", e => { if (!e.relatedTarget) composer.classList.remove("dragging"); });
window.addEventListener("drop", e => {
  composer.classList.remove("dragging");
  if (hasFiles(e)) {
    e.preventDefault();
    if (e.dataTransfer.files.length) { show("editor"); readFiles([...e.dataTransfer.files]); }
  } else if (!takesText(e.target)) e.preventDefault();
});

/* ================================================================ runs */

const RUNNING = ["starting", "splitting", "filling", "adding"];
const isRunning = (job = state.job) => !!job && (RUNNING.includes(job.status) || !!job.stopping);
const addable = (n) => ["ready", "failed"].includes(n.status);
const chosenNotes = (job) => (job ? job.notes.filter(n => n.include && addable(n)) : []);
const noteAt = (job, idx) => job?.notes.find(n => n.idx === idx);
const roleOf = (job, f) => (job.roles || {})[f];

function writeBlocker() {
  if (state.offline) return "AnkiScribe isn't running";
  if (!state.settings) return "Connecting…";
  if (!wordLines()) return "Paste words first";
  if (state.status && !state.status.anki.ok) return "Anki isn't open";
  if (!$("#deck").value) return "Pick a deck";
  if (!$("#model").value) return "Pick a note type";
  if (state.status && !usable(aiInfo())) return aiProblem(aiInfo());
  return "";
}

async function writeRun() {
  if (state.starting) return;
  if (isRunning()) { toast("A run is still going: stop it first."); return; }
  restoreOptions(); // a new list uses your deck and options, not the open review's
  const why = writeBlocker();
  if (why) { toast(why, true); if (state.job) adoptOptions(state.job); return; }
  state.starting = true;
  updateBar();
  try {
    await flushSaves();
    const o = currentOptions();
    const { id } = await api("/api/jobs", { text: text.value, options: { ...o, ...aiBody() } });
    const { instructions: _, ...bulk } = o; // the add-on's fills use the same options
    patchSettings({ bulk }).catch(() => {});
    openRun(id, { scroll: true, fresh: true });
  } catch (e) {
    toast(e.message, true);
    if (e.code === "ai") refreshStatus(true);
    if (state.job) adoptOptions(state.job);
  } finally {
    state.starting = false;
    updateBar();
  }
}

/* a review is scrolled into view again once it has notes (the page was too short before), unless you
   have scrolled or typed since */
let follow = false;
for (const ev of ["wheel", "touchstart", "mousedown", "keydown"]) addEventListener(ev, () => (follow = false), { capture: true, passive: true });
const showResults = () => $("#results").scrollIntoView({ behavior: "smooth", block: "start" });

function openRun(id, { scroll = false, fresh = false } = {}) {
  commitAll();
  restoreOptions();
  if (fresh) $("#toast").hidden = true; // what it said was about the run before
  clearTimeout(state.pollTimer);
  closeMenu();
  state.jobId = id;
  state.job = fresh ? { id, status: "starting", message: "Reading your notes…", error: "", notes: [], opts: {}, fields: [], roles: {} } : null;
  state.since = null;
  state.adopt = !fresh;
  state.rendered = {};
  state.more = new Set();
  state.rows = new Set();
  setFilter("all");
  $("#notes").replaceChildren();
  $("#results").hidden = false;
  $("#unfinished").hidden = true;
  for (const b of ["#retry", "#show-anki", "#remove-added", "#dead"]) $(b).hidden = true;
  $("#run-title").textContent = "Review";
  $("#run-sub").textContent = "";
  runMessage(fresh ? "" : "Loading…");
  for (const x of [".toolbar", ".keys"]) $(x).hidden = true;
  history.replaceState(null, "", location.pathname + location.search + "#run=" + id);
  store.set("lastRun", id);
  focusNote(null);
  renderChat();
  follow = scroll;
  if (scroll) setTimeout(showResults, 50);
  poll(id);
}

function closeReview() {
  commitAll();
  restoreOptions();
  clearTimeout(state.pollTimer);
  closeMenu();
  Object.assign(state, { jobId: null, job: null, since: null, rendered: {} });
  $("#results").hidden = true;
  $("#notes").replaceChildren();
  history.replaceState(null, "", location.pathname + location.search);
  store.set("lastRun", null);
  focusNote(null);
  renderChat();
}
$("#close-run").addEventListener("click", () => { closeReview(); text.focus(); });

/* only the parts of a big run that changed come back after the first fetch */
/* "saved to Anki" shows for a moment on an added note after an edit reached Anki */
const flashed = new Map(); // "job:idx" -> until when
function noteSynced(jobId, before, after) {
  if (!before || (after.synced || 0) <= (before.synced || 0)) return;
  flashed.set(`${jobId}:${after.idx}`, Date.now() + 2500);
  setTimeout(renderJob, 2600);
}
const flashing = (job, n) => (flashed.get(`${job?.id}:${n.idx}`) || 0) > Date.now();

function mergeRun(r) {
  for (const n of r.notes) noteSynced(r.id, state.job?.id === r.id ? noteAt(state.job, n.idx) : null, n);
  if (!r.partial || !state.job || state.job.id !== r.id) state.job = r;
  else {
    const notes = state.job.notes;
    for (const n of r.notes) {
      const i = notes.findIndex(x => x.idx === n.idx);
      if (i < 0) notes.push(n); else notes[i] = n;
    }
    const { notes: _, ...head } = r;
    Object.assign(state.job, head);
  }
  for (const n of state.job.notes) holdPending(state.job.id, n);
  if (r.version !== undefined) state.since = r.version;
}

const needsPolling = () => !!state.job && (isRunning() || state.ops > 0 || state.job.notes.some(n => n.busy));

async function poll(id) {
  clearTimeout(state.pollTimer);
  if (state.jobId !== id) return;
  const seq = ++state.pollSeq;
  let r;
  try { r = await api(`/api/jobs/${id}` + (state.since === null ? "" : `?since=${state.since}`)); }
  catch (e) {
    if (seq !== state.pollSeq || state.jobId !== id) return;
    if (e.status === 404) return runGone();
    runMessage(e.message, true);
    state.pollTimer = setTimeout(() => poll(id), 3000);
    return;
  }
  if (seq !== state.pollSeq || state.jobId !== id) return; // something newer is coming
  const was = state.job && { status: state.job.status, added: state.job.added || 0, notes: state.job.notes.length };
  mergeRun(r);
  const job = state.job;
  if (state.adopt) { state.adopt = false; adoptOptions(job); }
  renderJob();
  if (follow && job.notes.length && (!was?.notes || !RUNNING.includes(job.status))) {
    showResults();
    if (!RUNNING.includes(job.status)) follow = false;
  }
  // written and you haven't typed more: the keys (j, k, Space, Ctrl+Enter to add) go to the notes
  if (["starting", "splitting", "filling"].includes(was?.status) && !RUNNING.includes(job.status)
      && document.activeElement === text && !draft.composing && job.notes.length && !textDiffers(job))
    $("#notes > .note")?.focus({ preventScroll: true });
  if (was && was.status !== job.status && !RUNNING.includes(job.status)) {
    const some = job.added > was.added; // a failure is announced too: it replaces an older "Added …"
    if (some || (was.status === "adding" && job.notes.some(n => n.status === "failed"))) announceAdded(job, some);
  }
  if (was && was.status !== job.status) {
    renderChat(); // the assistant's offers follow the run
    // a finished run may have met a dead AI login or voice engine: show that now, not at the next check
    if (job.error_code === "ai" || (RUNNING.includes(was.status) && !RUNNING.includes(job.status))) refreshStatus();
  }
  if (needsPolling()) state.pollTimer = setTimeout(() => poll(id), 900);
}
const refreshJob = () => (state.job ? poll(state.job.id) : Promise.resolve());

function runGone() {
  closeReview();
  toast("That review isn't on this computer any more.");
}

function announceAdded(job, some) {
  const failed = job.notes.some(n => n.status === "failed");
  toast(job.message || "Added to Anki.", failed, !some || isOld() ? null : { label: "Show in Anki", fn: () => browse({ job: job.id }) });
}

async function browse(body) {
  try {
    const r = await api("/api/anki/browse", body);
    toast(`Opened ${plural(r.count, "note")} in Anki's browser.`);
  } catch (e) { toast(e.message, true); }
}

/* on load: the review in the address, or the last one; a different destination only gets a reminder */
async function restoreRun() {
  const m = location.hash.match(/^#run=(\w+)$/);
  const id = m ? m[1] : store.get("lastRun", null);
  if (!id) return offerUnfinished();
  if (m) show("editor");
  if (!params.get("deck") && !params.get("model")) {
    openRun(id);
    return offerUnfinished(id);
  }
  let job;
  try { job = await api(`/api/jobs/${id}`); } catch { return offerUnfinished(); }
  if (state.jobId) return;
  const other = ["deck", "model"].some(k => params.get(k) && params.get(k) !== job.opts?.[k]);
  if (!other) return openRun(id);
  const left = chosenNotes(job).length;
  if (!left && !isRunning(job)) return offerUnfinished(id);
  unfinished(id, job.title, left, job.updated);
}

/* a review with notes still to add, made in another window (or before this one was closed) */
async function offerUnfinished(opened = null) {
  let runs;
  try { runs = await api("/api/runs"); } catch { return; }
  const last = runs.find(r => r.id === opened);
  const since = Math.max(store.get("dismissedAt", 0), Date.now() / 1000 - 7 * 86400, last?.updated || 0);
  const r = runs.find(x => x.id !== opened && (x.to_add || RUNNING.includes(x.status)) && x.updated > since);
  if (r && r.id !== state.jobId) unfinished(r.id, r.title, r.to_add, r.updated);
}

/* dismissing it also dismisses older ones: one reminder, not a queue of them */
function unfinished(id, title, left, updated) {
  const box = $("#unfinished");
  const what = left ? `${plural(left, "note")} not added` : "still writing";
  box.replaceChildren(el("span", { text: `Unfinished review: ${title || "your last run"} · ${what}` }),
    el("button", { type: "button", class: "btn small", text: "Open", onclick: () => openRun(id, { scroll: true }) }),
    el("button", { type: "button", class: "icon-btn", "aria-label": "Dismiss", html: ICON_X, onclick: () => { store.set("dismissedAt", updated); box.hidden = true; } }));
  box.hidden = false;
}

addEventListener("hashchange", () => { // an address typed or followed in an open page
  const m = location.hash.match(/^#run=(\w+)$/);
  if (m && m[1] !== state.jobId) { show("editor"); openRun(m[1]); }
});

/* ================================================================ action bar */

function progressText(job) {
  if (!job) return "Starting…";
  if (job.status === "filling" && job.total) {
    const known = job.notes.filter(n => n.status === "dupe").length; // words Anki has aren't written
    return `${job.notes.filter(n => !["pending", "filling", "dupe"].includes(n.status)).length} of ${job.total - known} written`;
  }
  return job.message || "Reading your notes…";
}

function textDiffers(job) {
  if (!wordLines()) return false;
  if (job.kind === "fill") return true;
  const same = (t) => (t || "").split("\n").map(l => l.trimEnd()).join("\n").trim();
  const model = $("#model").value, asked = job.opts?.instructions; // new instructions want a new write too
  return job.text === undefined || same(text.value) !== same(job.text) || (!!model && !!job.opts?.model && model !== job.opts.model)
    || (asked !== undefined && same(instructions.value) !== same(asked));
}

/* what Ctrl+Enter does from where you are: write the list (only if it's new), add the review, or
   press the main button */
function ctrlEnter() {
  const a = document.activeElement, job = state.job;
  const writing = a?.closest?.(".composer, .panel") && (job?.kind !== "fill" || a.matches("textarea, input:not([type=checkbox])"));
  if (writing && (!job || (textDiffers(job) && newLines(job)))) return "write";
  if (a?.closest?.("#results")) return "add";
  return "primary";
}

/* how many lines of the list a new run would write: not the words this review already has in Anki */
function newLines(job) {
  const dupes = state.own?.dupes ?? $("#dupes").checked;
  const known = job && job.kind !== "fill" && !dupes && (state.own?.model ?? $("#model").value) === job.opts?.model
    ? linesInAnki(job).length : 0;
  return Math.max(0, wordLines() - known);
}

function barState() {
  const job = state.job;
  const deck = $("#deck").value, mine = state.own?.deck || deck; // where a new list goes
  const n = newLines(job), known = wordLines() - n;
  const blocker = writeBlocker();
  const aiDown = state.status && !usable(aiInfo());
  const write = {
    role: "write", act: writeRun, why: blocker,
    label: !n || aiDown ? "Write notes" : !$("#review").checked ? `Write and add to ${mine || "…"}`
      : known ? `Write ${plural(n, "new note")}` : `Write ${plural(n, "note")}`,
  };
  const retry = {
    role: "retry", act: retryRun, why: aiDown ? aiProblem(aiInfo()) : "",
    label: `Try again with ${modelLabel(state.ai.provider, state.ai.model)}`,
  };
  const fill = job?.kind === "fill";
  if (state.acting) return { primary: { label: state.acting }, note: "", dest: !fill };
  if (state.starting || isRunning()) {
    const label = job?.stopping ? "Stopping…" : job?.status === "adding" ? "Adding…" : "Writing…";
    return { primary: { label }, stop: !state.starting && !!job, note: progressText(job), dest: !fill };
  }
  if (state.status && !state.status.anki.ok)
    return { primary: { label: "Anki isn't open", why: "Open Anki to write and add notes" }, note: "Open Anki to write and add notes", warn: true };
  if (!job?.notes.length) {
    const dead = job && ["error", "stopped"].includes(job.status) && (fill || !textDiffers(job));
    return dead ? { primary: retry, note: "" }
      : { primary: write, note: blocker, warn: !!blocker && blocker !== "Paste words first" };
  }
  const chosen = chosenNotes(job).length;
  const differs = textDiffers(job) && n > 0;
  const added = job.notes.filter(x => x.status === "added").length;
  const dupes = job.notes.filter(x => x.status === "dupe").length;
  const done = fill ? "updated" : "added";
  const note = fill && chosen ? `${plural(chosen, `${job.opts?.model || ""} note`)} to update`
    : differs && known ? [chosen ? `${chosen} selected` : "", `${known} already in Anki`].filter(Boolean).join(" · ")
    : added && added + dupes === job.notes.length ? `All ${added} ${done}` + (dupes ? ` · ${dupes} already in Anki` : "")
    : [chosen || !added ? `${chosen} selected` : "", added ? `${added} ${done}` : ""].filter(Boolean).join(" · ");
  const add = fill
    ? { role: "add", label: chosen ? `Update ${plural(chosen, "note")} in Anki` : "Update notes in Anki", act: addRun, why: chosen ? "" : "Nothing ticked" }
    : { role: "add", label: `Add${chosen ? ` ${chosen}` : ""} to ${deck || "…"}`, act: addRun, why: !chosen ? "Nothing ticked" : !deck ? "Pick a deck" : "" };
  const dest = !fill || differs; // a fill run's notes are in their decks already
  if (state.offline) return { primary: { ...add, why: "AnkiScribe isn't running" }, note: "AnkiScribe isn't running", warn: true, dest };
  if (chosen) return { primary: add, secondary: differs ? write : null, note: !deck && !fill ? "Pick a deck" : note, warn: !deck && !fill, dest };
  if (differs) return { primary: write, note: blocker || note, warn: !!blocker, dest };
  // nothing left to add
  if (job.notes.some(addable)) return { primary: add, note, dest };
  if (added) return { primary: isOld() ? null : { label: "Show in Anki", act: () => browse({ job: job.id }) }, note, dest };
  if (retryable(job)) return { primary: retry, note, dest };
  return { primary: null, note: job.notes.some(x => x.status === "dupe") ? "Nothing new to add" : note, dest };
}

function updateBar() {
  const b = barState(), key = ctrlEnter();
  const marked = [b.primary, b.secondary].find(s => s?.role === key) || (key === "primary" ? b.primary : null);
  const set = (btn, spec) => {
    btn.hidden = !spec;
    if (!spec) { btn.onclick = null; return; }
    const sig = spec.label + (spec === marked ? " k" : "");
    if (btn.dataset.sig !== sig) {
      btn.dataset.sig = sig;
      btn.replaceChildren(el("span", { class: "btn-label", text: spec.label }), ...(spec === marked ? [el("kbd", { text: "Ctrl ↵" })] : []));
    }
    btn.disabled = !spec.act || !!spec.why;
    btn.title = spec.why || spec.label;
    btn.onclick = spec.act ? () => spec.act() : null;
  };
  set($("#primary"), b.primary);
  set($("#secondary"), b.secondary);
  $("#stop").hidden = !b.stop;
  $("#stop").disabled = !!state.job?.stopping;
  $("#ab-status").textContent = b.note || "";
  $("#ab-status").classList.toggle("why", !!b.warn);
  $(".ab-dest").hidden = b.dest === false;
  $("#for-new").hidden = !(state.job?.kind === "fill" && b.dest !== false);
}
document.addEventListener("focusin", () => updateBar());
document.addEventListener("focusout", () => setTimeout(updateBar, 0));

$("#stop").addEventListener("click", async () => {
  const job = state.job;
  if (!job) return;
  job.stopping = true;
  updateBar();
  try { await api(`/api/jobs/${job.id}/cancel`, {}); }
  catch (e) { toast(e.message, true); }
  poll(job.id);
});

/* a small question in the middle of the page: resolves to the chosen value ("" for Cancel or Esc) */
function ask(title, body, choices) {
  const d = el("dialog", { class: "ask", "aria-label": title }, el("h2", { text: title }), el("p", { class: "muted small", text: body }),
    el("form", { method: "dialog", class: "row wrap dialog-foot" },
      choices.map(([value, label, cls = ""]) => el("button", { class: `btn ${cls}`, value, text: label }))));
  document.body.append(d);
  return new Promise(res => {
    d.addEventListener("close", () => { d.remove(); res(d.returnValue); });
    d.showModal();
  });
}

/* add the ticked notes, or just the ones in `only` */
async function addRun(only) {
  const job = state.job;
  if (!job || state.acting || state.starting || isRunning()) return;
  state.acting = "Adding…";
  updateBar();
  try {
    await flushSaves(); // what you typed goes in before the notes go to Anki
    if (state.job?.id !== job.id) return;
    const picked = () => only ? state.job.notes.filter(n => only.includes(n.idx) && addable(n)) : chosenNotes(state.job);
    if (!picked().length) { toast("No notes are selected."); return; }
    // fields still showing the old word or sentence are caught before they reach Anki
    const outdated = picked().filter(n => n.stale?.length);
    if (outdated.length) {
      const terms = outdated.slice(0, 5).map(n => n.term).join(", ") + (outdated.length > 5 ? "…" : "");
      state.acting = "Add…"; // nothing is being added until you answer
      updateBar();
      const choice = await ask(outdated.length === 1 ? "1 note has out-of-date fields" : `${outdated.length} notes have out-of-date fields`,
        `${terms}: written before you changed the word or sentence.`,
        [["update", "Update and add", "primary"], ["keep", "Add as is"], ["", "Cancel", "ghost"]]);
      if (!choice || state.job?.id !== job.id) return;
      if (choice === "update") {
        state.acting = "Updating…";
        updateBar();
        for (const n of outdated) {
          await regen(n.idx, n.word_changed ? "text" : "stale");
          if (state.job?.id !== job.id) return;
        }
        if (picked().some(n => n.stale?.length)) { toast("Some fields couldn't be updated, so nothing was added.", true); return; }
      }
      state.acting = "Adding…";
    }
    const indexes = picked().map(n => n.idx);
    if (!indexes.length) { toast("No notes are selected."); return; }
    const o = currentOptions();
    if (job.kind !== "fill" && !o.deck) { toast("Pick a deck.", true); return; }
    clearTimeout(optionsTimer);
    await api(`/api/jobs/${job.id}/add`, { indexes, deck: o.deck || undefined, tags: o.tags, allow_duplicates: o.allow_duplicates, edits: {} });
    if (state.job?.id !== job.id) return;
    state.job.status = "adding";
    state.acting = "";
    renderJob();
    poll(job.id);
  } catch (e) { toast(e.message, true); }
  finally { state.acting = ""; updateBar(); }
}

async function retryRun() {
  const job = state.job;
  if (!job || isRunning()) return;
  commitAll();
  try {
    await api(`/api/jobs/${job.id}/retry`, aiBody());
    if (state.job?.id !== job.id) return;
    state.job.status = job.notes.length ? "filling" : "splitting";
    state.job.error = "";
    renderJob();
    poll(job.id);
  } catch (e) {
    toast(e.message, true);
    if (e.code === "ai") refreshStatus(true);
  }
}
$("#retry").addEventListener("click", retryRun);
$("#try-again").addEventListener("click", retryRun);
for (const b of ["#retry-other", "#try-other"]) $(b).addEventListener("click", () => {
  const other = otherAI();
  if (!other) return;
  pickAI(other);
  retryRun();
});
$("#change-ai").addEventListener("click", e => {
  e.stopPropagation(); // the picker closes on outside clicks
  $(".panel").scrollIntoView({ behavior: "smooth", block: "nearest" });
  $("#ai-btn").click();
});

/* ---------------- edits: saved while you type, and awaited before anything uses them */

const unsaved = new Map(); // key -> commit(), for edits typed but not sent yet
const saving = new Set();
const queues = new Map(); // saves of one note go out in order

/* changes on their way to the server: a poll answered before they arrive must not undo them on screen */
const pending = new Map(); // "job:idx" -> [patch]
function hold(jobId, idx, patch) {
  const key = `${jobId}:${idx}`;
  pending.set(key, [...(pending.get(key) || []), patch]);
  return () => {
    const rest = (pending.get(key) || []).filter(p => p !== patch);
    rest.length ? pending.set(key, rest) : pending.delete(key);
  };
}
function holdPending(jobId, note) {
  for (const p of pending.get(`${jobId}:${note.idx}`) || []) {
    if (p.fields) Object.assign(note.fields, p.fields);
    for (const k of ["include", "tags", "term", "busy"]) if (k in p) note[k] = p[k];
  }
}

function track(promise) {
  saving.add(promise);
  promise.finally(() => saving.delete(promise));
  return promise;
}
function queued(jobId, idx, fn) {
  const k = `${jobId}:${idx}`;
  const p = (queues.get(k) || Promise.resolve()).then(fn);
  queues.set(k, p.catch(() => {}));
  return track(p);
}
function commitAll() { for (const commit of [...unsaved.values()]) commit(); }
async function flushSaves() {
  const a = document.activeElement;
  if (a && $("#notes").contains(a)) a.blur(); // tags inputs save on change
  commitAll();
  while (saving.size) await Promise.allSettled([...saving]);
}
function autosave(box, key, read, save, wait) {
  box.saved = read();
  let timer = 0, held = false;
  const commit = () => {
    clearTimeout(timer);
    unsaved.delete(key);
    const v = read();
    if (v === box.saved) return;
    box.saved = v;
    save(v);
  };
  const later = () => {
    clearTimeout(timer);
    unsaved.set(key, commit);
    if (wait && !held) timer = setTimeout(commit, wait);
  };
  box.addEventListener("input", later);
  box.addEventListener("compositionstart", () => { held = true; clearTimeout(timer); });
  box.addEventListener("compositionend", () => { held = false; later(); });
  box.addEventListener("blur", commit);
}
function plainPaste(box, oneLine = false) {
  const insert = (s) => document.execCommand("insertText", false, oneLine ? s.replace(/\s*\n\s*/g, " ") : s);
  box.addEventListener("paste", e => { e.preventDefault(); insert(e.clipboardData.getData("text/plain")); });
  box.addEventListener("drop", e => {
    if (!e.dataTransfer.types.includes("text/html")) return;
    e.preventDefault();
    box.focus();
    insert(e.dataTransfer.getData("text/plain"));
  });
}

function replaceNote(note) {
  const i = state.job.notes.findIndex(n => n.idx === note.idx);
  if (i < 0) return;
  noteSynced(state.job.id, state.job.notes[i], note);
  holdPending(state.job.id, note);
  state.job.notes[i] = note;
}
/* every change to one note goes through here: the answer is shown at once, then the run is re-read */
async function postNote(jobId, idx, sub, body, extra, release = () => {}) {
  state.ops++;
  try {
    let r;
    for (let attempt = 0; ; attempt++) {
      try { r = await api(`/api/jobs/${jobId}/notes/${idx}${sub}`, body, extra); break; }
      catch (e) {
        if (sub || e.status !== 409 || attempt >= 8) throw e; // the note is busy: an edit waits its turn
        await sleep(1000);
      }
    }
    release();
    const note = r?.note || (r?.idx !== undefined ? r : null);
    if (note && state.job?.id === jobId) replaceNote(note);
    if (r?.errors?.length) toast(r.errors.join("; "), true);
    else if (r?.kept?.length) toast(`Kept what you typed: ${r.kept.join(", ")}.`);
    return r;
  } catch (e) {
    toast(e.message, true);
    return null;
  } finally {
    release();
    state.ops--;
    if (state.job?.id === jobId) {
      delete state.rendered[idx];
      renderJob();
      poll(jobId);
    }
  }
}
function saveNote(jobId, idx, body) {
  const small = JSON.stringify(body).length < 20000;
  const release = hold(jobId, idx, body);
  return queued(jobId, idx, () => postNote(jobId, idx, "", body, small ? { keepalive: true } : undefined, release));
}
function setInclude(idx, value) {
  const job = state.job, n = noteAt(job, idx);
  if (!n) return;
  n.include = value;
  renderJob();
  return saveNote(job.id, idx, { include: value });
}
async function noteWork(idx, busy, sub, body) {
  const job = state.job, n = noteAt(job, idx);
  if (!n) return null;
  await flushSaves();
  if (state.job?.id !== job.id) return null;
  noteAt(state.job, idx).busy = busy;
  const release = hold(job.id, idx, { busy });
  renderJob();
  return queued(job.id, idx, () => postNote(job.id, idx, sub, body, undefined, release));
}
const regen = (idx, what) => noteWork(idx, what === "stale" ? "text" : what, "/regen", { what, ...aiBody() });
function keepStale(idx) {
  const job = state.job, n = noteAt(job, idx);
  if (!n) return;
  Object.assign(n, { stale: [], word_changed: false });
  renderJob();
  return saveNote(job.id, idx, { keep: true });
}
const imageAction = (idx, body) => noteWork(idx, "image", "/image", body);
/* a word Anki has: write it, then put only what its note there is missing into it */
async function fillDupe(idx) {
  const job = state.job;
  await regen(idx, "text");
  const n = state.job?.id === job?.id && noteAt(state.job, idx);
  if (n && n.status === "ready" && n.duplicate) await fillExisting(idx);
}
/* words Anki has weren't written: allowing duplicates afterwards offers to write them in one go */
function offerDupes() {
  const job = state.job, left = job && !isRunning(job) && !isOld() ? job.notes.filter(n => n.status === "dupe") : [];
  if (!left.length) return;
  toast(`${plural(left.length, "word")} already in Anki ${left.length === 1 ? "wasn't" : "weren't"} written.`, false, {
    label: left.length === 1 ? "Write it" : "Write them",
    fn: async () => {
      for (const n of left) {
        if (state.job?.id !== job.id) return;
        await regen(n.idx, "text");
      }
    },
  });
}
async function fillExisting(idx) {
  const r = await noteWork(idx, "anki", "/fill-existing", {});
  if (!r?.ok) return;
  toast(`Filled ${r.filled.join(", ")} on the note already in Anki.`, false,
    r.note?.note_id ? { label: "Show in Anki", fn: () => browse({ note_ids: [r.note.note_id] }) } : null);
}

/* ================================================================ review */

// a mined card that had nothing left to fill isn't a failure, and writing it again would end the same way
const nothingToFill = (n) => n.status === "error" && n.error === "nothing to fill";
const FILTERS = {
  all: () => true,
  ready: n => n.status === "ready" && !n.duplicate && !n.cant_add,
  dup: n => !!n.duplicate,
  bad: n => !nothingToFill(n) && (["error", "failed", "stopped"].includes(n.status) || !!n.error || !!n.cant_add),
  added: n => n.status === "added",
};
function setFilter(f) {
  state.filter = f;
  select($$(".filters button"), $(`.filters button[data-f="${f}"]`), "aria-selected");
}
$$(".filters button").forEach(b => b.addEventListener("click", () => { commitAll(); setFilter(b.dataset.f); renderJob(); }));
arrows($(".filters"), "button");
seg($("#density"), state.density, v => {
  commitAll();
  state.density = v;
  store.set("density", v);
  state.rendered = {};
  state.rows = new Set();
  $("#notes").replaceChildren();
  renderJob();
});

const retryable = (job) => job.notes.filter(n => (["error", "stopped"].includes(n.status) && !nothingToFill(n)) || (n.status === "ready" && n.error)).length + (job.failed_parts || 0);
const AI_ERRORS = ["usage_limit", "rate_limit", "signed_out", "not_installed"]; // another AI would help

/* composer lines whose words are all in Anki now (added, or there already) */
const inAnki = (n) => n.status === "added" || n.status === "dupe" || (!!n.duplicate && !(n.include && addable(n)));
function linesInAnki(job) {
  const done = new Map();
  for (const n of job?.notes || []) {
    const s = (n.source || "").trim();
    if (s) done.set(s, (done.get(s) ?? true) && inAnki(n));
  }
  return text.value.split("\n").filter(l => done.get(l.trim()));
}
/* the list without those lines, and without the headings that would then head nothing */
function withoutLines(lines, gone) {
  const heading = (t) => /[:：]$/.test(t), mark = (t) => /^\[\d+(\s*,\s*\d+)*\]$/.test(t);
  const word = (t) => !!t && !heading(t) && !mark(t);
  const drop = new Set();
  let head = -1, removed = 0, left = 0;
  const close = () => { if (head >= 0 && removed && !left) drop.add(head); head = -1; removed = left = 0; };
  lines.forEach((line, i) => {
    const t = line.trim();
    if (heading(t)) { close(); head = i; }
    else if (!t) { if (removed || left) close(); }
    else if (gone.has(t)) { removed++; drop.add(i); }
    else if (!mark(t)) left++;
  });
  close();
  if (!lines.some((l, i) => !drop.has(i) && word(l.trim()))) // citation marks alone are just leftovers
    lines.forEach((l, i) => { if (mark(l.trim())) drop.add(i); });
  const dropped = lines.filter((_, i) => drop.has(i));
  return { kept: lines.filter((_, i) => !drop.has(i)), dropped, words: dropped.filter(l => word(l.trim())).length };
}
function updateRemoveButton() {
  const job = state.job;
  $("#remove-added").hidden = !job || isRunning(job) || !linesInAnki(job).length;
}
$("#remove-added").addEventListener("click", () => {
  const before = text.value;
  const { kept, dropped, words } = withoutLines(before.split("\n"), new Set(linesInAnki(state.job).map(l => l.trim())));
  text.value = kept.join("\n").replace(/\n{3,}/g, "\n\n").replace(/^\n+/, "");
  const after = text.value;
  edited();
  toast(`Removed ${plural(words, "line")} whose words are in Anki.`, false, {
    label: "Undo",
    fn: () => {
      text.value = text.value === after ? before : [text.value.replace(/\s+$/, ""), ...dropped].filter(Boolean).join("\n");
      edited();
    },
  });
});
$("#show-anki").addEventListener("click", () => state.job && browse({ job: state.job.id }));

function runMessage(message, bad = false) {
  const box = $("#job-message");
  if (box.dataset.msg !== message) { // don't replace a Copy button that has the focus
    box.dataset.msg = message;
    box.replaceChildren(...withCopy(message));
  }
  box.classList.toggle("error", bad);
}

function renderRunHead(job) {
  $("#run-title").textContent = job.title || "Review";
  $("#run-sub").textContent = job.kind !== "fill" && job.opts?.model ? `written as ${job.opts.model}` : ""; // a fill run's title names its type
  const parts = job.failed_parts ? ` ${plural(job.failed_parts, "part")} of your list couldn't be read.` : "";
  // after you pick another AI, the old one's failure is history
  const switched = !!job.error && AI_ERRORS.includes(job.error_code) && !!job.ai?.provider && job.ai.provider !== state.ai.provider;
  runMessage((job.error || job.message || "") + parts + (switched ? ` Now using ${aiInfo().label}.` : ""), !!job.error && !switched);
  $(".filters [data-f=added]").firstChild.textContent = job.kind === "fill" ? "Updated " : "Added ";
  for (const x of [".toolbar", ".keys"]) $(x).hidden = !job.notes.length;
  const running = isRunning(job);
  const retry = running || isOld() || !job.notes.length ? 0 : retryable(job);
  $("#retry").hidden = !retry;
  // only unwritten (stopped) notes left, e.g. after adding the written ones of a stopped run
  const broken = job.failed_parts || job.notes.some(n => (n.status === "error" && !nothingToFill(n)) || (n.status === "ready" && n.error));
  const using = switched ? ` with ${modelLabel(state.ai.provider, state.ai.model)}` : "";
  $("#retry").textContent = (job.stopped || !broken ? "Retry the rest" : `Retry failed (${retry})`) + using;
  const other = AI_ERRORS.includes(job.error_code) && !switched && !running ? otherAI() : null;
  $("#retry-other").hidden = !other || !retry;
  $("#try-other").hidden = !other;
  if (other) for (const b of ["#retry-other", "#try-other"]) $(b).textContent = `Try with ${aiInfo(other).label}`;
  $("#try-again").textContent = `Try again with ${modelLabel(state.ai.provider, state.ai.model)}`;
  $("#show-anki").hidden = isOld() || !job.notes.some(n => n.status === "added");
  updateRemoveButton();
  $("#dead").hidden = running || !!job.notes.length || !["error", "stopped"].includes(job.status);
  const done = job.notes.filter(n => !["pending", "filling", "media"].includes(n.status)).length;
  let pct = 100;
  if (["starting", "splitting"].includes(job.status)) pct = 4;
  else if (job.status === "filling") pct = 4 + 92 * done / Math.max(1, job.total || job.notes.length);
  else if (job.status === "adding") pct = 100 * job.added / Math.max(1, job.notes.filter(n => n.include && (addable(n) || n.status === "added")).length);
  $("#progress-bar").style.width = pct + "%";
  $("#progress-bar").parentElement.hidden = !running;
}

/* a re-render must not swallow the click that caused it */
let pointerHeld = false, renderWaiting = false;
document.addEventListener("pointerdown", () => (pointerHeld = true), true);
const releasePointer = () => setTimeout(() => {
  pointerHeld = false;
  if (renderWaiting) { renderWaiting = false; renderJob(); }
}, 0);
for (const ev of ["pointerup", "pointercancel"]) document.addEventListener(ev, releasePointer, true);
document.addEventListener("pointermove", e => { if (pointerHeld && !e.buttons) releasePointer(); }, true);

const skeleton = () => el("div", { class: "skeleton" });

function renderJob() {
  const job = state.job;
  updateBar();
  if (!job) return;
  if (pointerHeld) { renderWaiting = true; return; }
  renderRunHead(job);
  for (const [k, f] of Object.entries(FILTERS)) $("#f-" + k).textContent = job.notes.filter(f).length;
  const box = $("#notes");
  box.classList.toggle("list", state.density === "list");
  if (!job.notes.length) {
    if (!RUNNING.includes(job.status)) box.replaceChildren();
    else if (!box.querySelector(".skeleton"))
      box.replaceChildren(...[0, 1, 2].map(() => el("div", { class: "note placeholder" }, skeleton(), skeleton(), skeleton())));
    return;
  }
  $$(":scope > :not(.note[data-idx])", box).forEach(x => x.remove());
  // words Anki has weren't written: they go last
  const visible = job.notes.filter(FILTERS[state.filter]).sort((a, b) => (a.status === "dupe") - (b.status === "dupe"));
  const keep = new Set(visible.map(n => String(n.idx)));
  for (const c of $$(":scope > .note", box)) if (!keep.has(c.dataset.idx)) { c.remove(); delete state.rendered[c.dataset.idx]; }
  if (!visible.length) { box.append(el("p", { class: "empty muted", text: "Nothing in this view." })); return; }
  let prev = null;
  for (const n of visible) {
    const sig = JSON.stringify([n, state.focus === n.idx, state.more.has(n.idx), state.rows.has(n.idx), job.status === "adding", flashing(job, n), job.fields, job.roles]);
    const build = () => (state.density === "list" ? renderRow(n, job) : renderCard(n, job));
    let card = box.querySelector(`:scope > .note[data-idx="${n.idx}"]`);
    if (!card) { card = build(); state.rendered[n.idx] = sig; }
    else if (state.rendered[n.idx] !== sig) {
      if (typingIn(card)) patchCard(card, n, job);
      else { card = swapCard(card, build()); state.rendered[n.idx] = sig; }
    }
    if (prev ? prev.nextElementSibling !== card : box.firstElementChild !== card) {
      if (prev) prev.after(card); else box.prepend(card);
    }
    prev = card;
  }
}
$("#notes").addEventListener("focusout", e => {
  const card = e.target.closest(".note");
  if (card && !card.contains(e.relatedTarget)) setTimeout(renderJob, 0);
});

function typingIn(card) {
  const a = document.activeElement;
  return card.contains(a) && (a.isContentEditable || (a.tagName === "INPUT" && a.type !== "checkbox"));
}
function swapCard(old, fresh) {
  const a = document.activeElement;
  const key = old.contains(a) ? (a === old ? "" : a.closest("[data-k]")?.dataset.k || "") : null;
  old.replaceWith(fresh);
  if (key !== null) ((key && fresh.querySelector(`[data-k="${CSS.escape(key)}"]`)) || fresh).focus({ preventScroll: true });
  return fresh;
}
/* while you type in a card, only what you aren't touching is updated */
function patchCard(card, n, job) {
  $(".badge", card)?.replaceWith(badge(n, job));
  card.classList.toggle("off", faded(n));
  const banner = wordBox(n, job), shown = $(".box.word", card);
  if (shown && banner) shown.replaceWith(banner);
  else if (shown) shown.remove();
  else if (banner) card.insertBefore(banner, $(".note-head", card).nextSibling);
  const more = $(".more-fields", card);
  if (more) moreLabel(more, n, job);
  for (const box of $$(".f-val[data-f]", card)) {
    const f = box.dataset.f, value = n.fields[f] || "";
    if (box === document.activeElement || unsaved.has(`${job.id}:${n.idx}:${f}`) || box.server === value) continue;
    showHtml(box, value);
    if (box.isContentEditable) box.saved = fieldHtml(box);
  }
  for (const row of $$(".f[data-f]", card)) {
    const name = $(".f-name", row);
    name.replaceWith(fieldName(n, job, row.dataset.f, !$("[contenteditable]", row)));
  }
}

function badge(n, job) {
  const busy = { text: n.status === "dupe" ? "writing…" : "rewriting…", word_audio: "new word audio…", sentence_audio: "new sentence audio…", image: "new picture…", anki: "saving to Anki…" };
  if (n.busy) return el("span", { class: "badge busy" }, el("span", { class: "spinner" }), busy[n.busy] || "working…");
  if (n.status === "added") return el("span", { class: "badge added", text: flashing(job, n) ? "saved to Anki" : n.filled_existing ? "updated" : "added" });
  if (n.gone && n.status === "failed") return el("span", { class: "badge failed", text: "deleted in Anki" });
  if (n.duplicate && ["ready", "stopped", "dupe"].includes(n.status)) return el("span", { class: "badge dup", text: "already in Anki" });
  if (nothingToFill(n)) return el("span", { class: "badge", text: "nothing to fill" });
  const label = { pending: "waiting", filling: "writing…", media: "audio & picture…", ready: "ready", stopped: "stopped", error: "error", failed: "not added" }[n.status] || n.status;
  const cls = ["pending", "filling", "media"].includes(n.status) ? "busy" : n.status;
  return el("span", { class: `badge ${cls}`, text: label });
}

const canEdit = (n, job) => !["pending", "filling", "media", "dupe"].includes(n.status) && job.status !== "adding";
const faded = (n) => addable(n) && !n.include && !n.gone; // a deleted note offers "Add again": keep it bright
const cardClass = (n) => ["note", n.status === "dupe" ? "dupe-note" : "", faded(n) ? "off" : "", state.focus === n.idx ? "focus" : "", state.more.has(n.idx) ? "expanded" : ""].filter(Boolean).join(" ");
const isSecondary = (job, f) => f === job.term_field || /furigana|reading|kana|ふりがな|読み/i.test(f);
const linkBtn = (label, key, fn) => el("button", { type: "button", class: "linkish", "data-k": key, text: label, onclick: fn });

function noteSelect(n, job) {
  return el("input", {
    type: "checkbox", "data-k": "check", checked: addable(n) && n.include, disabled: !addable(n) || job.status === "adding",
    "aria-label": `include ${n.term}`, onchange: e => setInclude(n.idx, e.target.checked),
  });
}

function titleBlock(n, job) {
  const edit = canEdit(n, job) && !isOld();
  const term = el("div", { class: "term", "data-k": "title", contenteditable: edit ? "true" : null, role: edit ? "textbox" : null, "aria-label": edit ? "Word" : null, spellcheck: "false", text: n.term });
  if (edit) {
    plainPaste(term, true);
    term.addEventListener("keydown", e => {
      if (composing(e)) return;
      if (e.key === "Enter" && !e.ctrlKey && !e.metaKey) { e.preventDefault(); term.blur(); }
      if (e.key === "Escape") { e.stopPropagation(); term.textContent = n.term; term.blur(); }
    });
    autosave(term, `${job.id}:${n.idx}:term`, () => term.textContent.trim(), v => {
      const note = noteAt(state.job, n.idx);
      if (!v) { term.textContent = n.term; return; }
      if (note) note.term = v;
      saveNote(job.id, n.idx, { term: v });
    }, 0);
  }
  const sub = [n.context, n.hint].filter(Boolean).join(" · ");
  return el("div", { class: "term-wrap" }, term, sub ? el("div", { class: "hint", text: sub }) : null);
}

function menuButton(n, job) {
  if (["pending", "filling", "media"].includes(n.status) || job.status === "adding") return el("span", { class: "more" });
  const b = el("button", { type: "button", class: "icon-btn more", "data-k": "menu", title: "More", "aria-label": `More actions for ${n.term}`, "aria-haspopup": "menu", "aria-expanded": "false", html: ICON_MORE });
  b.addEventListener("click", e => { e.stopPropagation(); openMenu(n.idx, b); });
  return b;
}

function duplicateBox(n, job) {
  if (!n.duplicate || !["ready", "failed", "stopped"].includes(n.status)) return null;
  return el("div", { class: "box dup" },
    el("span", { text: n.include && addable(n) && !isOld() ? "Already in Anki: it will be added again." : "Already in Anki." }),
    isOld() ? null : linkBtn("Show in Anki", "dup:show", () => browse({ job: job.id, idx: n.idx })),
    n.status === "ready" && !isOld() ? linkBtn("Fill its empty fields", "dup:fill", () => fillExisting(n.idx)) : null,
    addable(n) ? linkBtn(n.include ? "Don't add" : "Add anyway", "dup:add", () => setInclude(n.idx, !noteAt(state.job, n.idx).include)) : null);
}

/* after you change the word, the text written for the old one is one click from being redone */
function wordBox(n, job) {
  if (!n.word_changed || !n.stale?.length || !canEdit(n, job) || isOld() || n.busy) return null;
  return el("div", { class: "box word" }, el("span", { text: "Word changed:" }),
    linkBtn(`Rewrite for ${n.term}`, "word:rewrite", () => regen(n.idx, "text")),
    linkBtn("Keep as is", "word:keep", () => keepStale(n.idx)));
}

/* "3 more fields", saying when one of them is out of date */
function moreLabel(b, n, job) {
  const secondary = (job.fields || []).filter(f => isSecondary(job, f) && roleOf(job, f) === "text" && (n.fields[f] || canEdit(n, job)));
  const stale = (n.stale || []).some(f => isSecondary(job, f));
  b.textContent = state.more.has(n.idx) ? "Fewer fields" : plural(secondary.length, "more field") + (stale ? " · may be out of date" : "");
  b.classList.toggle("has-stale", stale);
}

function audioRow(n, job) {
  const row = el("div", { class: "audio-row" });
  for (const f of job.fields || []) {
    const role = roleOf(job, f);
    if (role !== "word_audio" && role !== "sentence_audio") continue;
    const value = n.fields[f] || "";
    const file = (value.match(MEDIA_NAME) || [])[0];
    const there = !file && hasContent(value);
    const src = n.media?.[f]?.source || "";
    const b = el("button", {
      type: "button", class: "play" + (file ? "" : " none"), "data-k": "play:" + role, "aria-disabled": file ? null : "true",
      title: file ? `${f} · ${src}` : there ? `${f}: already in Anki` : `no ${f} yet`,
      html: n.busy === role ? '<span class="spinner"></span>' : ICON_PLAY,
    });
    b.append((role === "word_audio" ? "Word" : "Sentence") + (there ? " (in Anki)" : ""));
    if (file) {
      const url = `/api/media/${file}`;
      b.addEventListener("click", () => play(url, b));
      if (playingSrc === url && !player.paused) { playingBtn = b; setPlaying(b, true); }
    }
    row.append(b);
  }
  return row.children.length ? row : null;
}

function showHtml(box, value) {
  box.replaceChildren(...safeNodes(value));
  box.server = value;
}
function fieldName(n, job, f, locked) {
  const name = el("div", { class: "f-name" }, f, job.kind === "fill" && hasContent(n.before?.[f]) ? " · already in Anki" : null);
  if ((n.stale || []).includes(f) && !locked)
    name.append(el("span", { class: "stale" }, " · may be out of date · ", linkBtn("Update", "stale:" + f, () => regen(n.idx, "stale"))));
  return name;
}
function textField(n, job, f) {
  const value = n.fields[f] || "";
  const locked = !canEdit(n, job) || (job.kind === "fill" && hasContent(n.before?.[f]));
  const box = el("div", {
    class: "f-val", "data-k": "f:" + f, "data-f": f, "aria-label": f, contenteditable: locked ? null : "true",
    role: locked ? null : "textbox", "aria-multiline": locked ? null : "true", spellcheck: "false",
  });
  showHtml(box, value);
  if (!locked) {
    plainPaste(box);
    box.addEventListener("click", e => {
      const a = e.target.closest("a[href]");
      if (a) { e.preventDefault(); window.open(a.href, "_blank", "noopener"); }
    });
    autosave(box, `${job.id}:${n.idx}:${f}`, () => fieldHtml(box), v => {
      const note = noteAt(state.job, n.idx);
      if (note) note.fields[f] = v;
      box.server = v;
      saveNote(job.id, n.idx, { fields: { [f]: v } });
    }, f === job.sentence_field ? 1500 : 600); // a new sentence means new audio, so wait a bit longer
  }
  return el("div", { class: "f" + (isSecondary(job, f) ? " secondary" : ""), "data-f": f }, fieldName(n, job, f, locked), box);
}

function picture(n, job) {
  const f = (job.fields || []).find(x => roleOf(job, x) === "image");
  if (!f) return null;
  const value = n.fields[f] || "";
  const file = (value.match(MEDIA_NAME) || [])[0];
  const edit = canEdit(n, job) && !(job.kind === "fill" && hasContent(n.before?.[f]));
  if (!file && !edit) return hasContent(value) ? el("div", { class: "src", text: "Picture already in Anki" }) : null;
  const wrap = el("div", { class: "pic" });
  if (file) wrap.append(el("img", { src: `/api/media/${file}`, alt: n.image_query || n.term, loading: "lazy" }));
  if (!edit) return wrap;
  const src = n.media?.[f]?.source || "";
  wrap.append(el("div", { class: "pic-meta" }, n.busy === "image" ? el("span", { class: "spinner" }) : null,
    el("span", { class: "src", text: file ? src + (n.image_query ? ` · “${n.image_query}”` : "") : "no picture" }),
    linkBtn(file ? "Other" : "Find one", "img:other", () => imageAction(n.idx, {})),
    linkBtn("Search…", "img:search", () => {
      const q = prompt("Search for a picture of:", n.image_query || n.term);
      if (q) imageAction(n.idx, { query: q });
    }),
    file ? linkBtn("Remove", "img:remove", () => imageAction(n.idx, { clear: true })) : null));
  return wrap;
}

function renderCard(n, job) {
  const card = el("article", { class: cardClass(n), "data-idx": n.idx, tabindex: "-1", "aria-label": n.term });
  card.append(el("div", { class: "note-head" }, noteSelect(n, job), titleBlock(n, job), badge(n, job), menuButton(n, job)));
  if (n.status === "dupe") { // not written: Anki has the word
    const idle = !n.busy && job.status !== "adding";
    if (!isOld()) card.append(el("div", { class: "note-actions" },
      linkBtn("Show in Anki", "dup:show", () => browse({ job: job.id, idx: n.idx })),
      idle && n.gaps ? linkBtn("Fill its empty fields", "dup:fill", () => fillDupe(n.idx)) : null,
      idle ? linkBtn("Write anyway", "write", () => regen(n.idx, "text")) : null));
    return card;
  }
  if (["pending", "filling"].includes(n.status)) {
    card.append(skeleton(), skeleton());
    return card;
  }
  const add = (x) => x && card.append(x);
  // stopped or failed before anything was written: no empty fields, just the way out
  if (["error", "stopped"].includes(n.status) && !Object.values(n.fields).some(hasContent)) {
    add(n.error ? el("div", { class: "note-err" + (n.status === "error" ? " bad" : ""), text: n.error }) : null);
    add(canEdit(n, job) && !n.busy ? el("div", { class: "note-actions" }, linkBtn("Write it now", "write", () => regen(n.idx, "text"))) : null);
    return card;
  }
  add(wordBox(n, job));
  add(duplicateBox(n, job));
  add(n.cant_add ? el("div", { class: "box bad", text: `Anki won't take this: ${n.cant_add}` }) : null);
  add(audioRow(n, job));
  let secondary = 0;
  for (const f of job.fields || []) {
    if (roleOf(job, f) !== "text" || (!n.fields[f] && !canEdit(n, job))) continue;
    if (isSecondary(job, f)) secondary++;
    card.append(textField(n, job, f));
  }
  if (secondary) {
    const b = el("button", { type: "button", class: "more-fields", "data-k": "more", "aria-expanded": String(state.more.has(n.idx)) });
    moreLabel(b, n, job);
    b.addEventListener("click", () => {
      state.more.has(n.idx) ? state.more.delete(n.idx) : state.more.add(n.idx);
      card.classList.toggle("expanded", state.more.has(n.idx));
      moreLabel(b, noteAt(state.job, n.idx) || n, state.job);
      b.setAttribute("aria-expanded", String(state.more.has(n.idx)));
    });
    card.append(b);
  }
  add(picture(n, job));
  if (canEdit(n, job)) {
    card.append(el("div", { class: "tags-line" }, el("input", {
      value: (n.tags || []).join(" "), placeholder: "tags", "aria-label": `tags for ${n.term}`, "data-k": "tags",
      onchange: e => {
        const tags = e.target.value.split(/\s+/).filter(Boolean);
        const note = noteAt(state.job, n.idx);
        if (note) note.tags = tags;
        saveNote(job.id, n.idx, { tags });
      },
    })));
  }
  add(n.error && !nothingToFill(n) ? el("div", { class: "note-err" + (["error", "failed"].includes(n.status) ? " bad" : ""), text: n.error }) : null);
  if (n.gone && n.status === "failed") add(el("div", { class: "note-actions" }, linkBtn("Add again", "again", () => addRun([n.idx]))));
  return card;
}

function renderRow(n, job) {
  if (state.rows.has(n.idx)) {
    const card = renderCard(n, job);
    card.classList.add("open-row");
    $(".note-head", card).append(el("button", { type: "button", class: "icon-btn", "data-k": "collapse", title: "Close", "aria-label": `Close ${n.term}`, html: ICON_UP, onclick: () => toggleRow(n.idx) }));
    $(".note-head", card).addEventListener("click", e => { if (!e.target.closest("button, input, [contenteditable]")) toggleRow(n.idx); });
    return card;
  }
  const row = el("article", { class: cardClass(n) + " row-note", "data-idx": n.idx, tabindex: "0", "aria-label": `${n.term}: press Enter to open` });
  const first = (job.fields || []).find(f => roleOf(job, f) === "text" && !isSecondary(job, f) && n.fields[f]);
  const imgF = (job.fields || []).find(f => roleOf(job, f) === "image" && MEDIA_NAME.test(n.fields[f] || ""));
  const snippet = n.status === "dupe" ? "Already in Anki: not written" : n.word_changed && n.stale?.length ? "Word changed: open it to rewrite or keep the old fields"
    : first ? plain(n.fields[first]) : n.error || "";
  row.append(el("div", { class: "note-head" }, noteSelect(n, job), el("div", { class: "term", text: n.term })),
    el("div", { class: "snippet", title: snippet, text: snippet }),
    audioRow(n, job) || el("span", { class: "audio-row" }),
    imgF ? el("img", { class: "thumb", src: `/api/media/${n.fields[imgF].match(MEDIA_NAME)[0]}`, alt: "", loading: "lazy" }) : el("span", { class: "thumb" }),
    badge(n, job), menuButton(n, job));
  row.addEventListener("click", e => { if (!e.target.closest("button, input, a")) toggleRow(n.idx); });
  return row;
}
function toggleRow(idx) {
  commitAll();
  state.rows.has(idx) ? state.rows.delete(idx) : state.rows.add(idx);
  pointerHeld = false;
  renderJob();
  $(`#notes .note[data-idx="${idx}"]`)?.focus({ preventScroll: true });
}

/* ---------------- card menu */

let menuEl = null, menuOpener = null;
function closeMenu(refocus = false) {
  if (!menuEl) return;
  const idx = menuEl.dataset.idx;
  menuEl.remove();
  menuEl = null;
  menuOpener?.setAttribute("aria-expanded", "false");
  if (refocus) (menuOpener?.isConnected ? menuOpener : $(`#notes .note[data-idx="${idx}"] .more`))?.focus();
  menuOpener = null;
}
function menuItems(n, job) {
  const items = [["Ask the assistant about this", () => focusNote(n.idx)]];
  const show = ["Show in Anki", () => browse({ job: job.id, idx: n.idx })];
  if (n.status === "added") return isOld() ? items : [...items, show];
  if (n.status === "dupe") return [...items, show, ...(n.gaps ? [["Fill its empty fields", () => fillDupe(n.idx)]] : []),
    ["Write anyway", () => regen(n.idx, "text")]];
  if (n.duplicate && !isOld()) items.push(show);
  items.push(["Write this note again", () => regen(n.idx, "text")]);
  const roles = Object.values(job.roles || {});
  if (roles.includes("sentence_audio")) items.push(["New sentence audio", () => regen(n.idx, "sentence_audio")]);
  if (roles.includes("word_audio")) items.push(["New word audio (voice)", () => regen(n.idx, "word_audio")]);
  if (addable(n)) items.push([n.include ? "Don't add this note" : "Add this note", () => setInclude(n.idx, !noteAt(state.job, n.idx).include)]);
  return items;
}
function openMenu(idx, opener) {
  const wasOpen = menuOpener === opener;
  closeMenu();
  const n = noteAt(state.job, idx);
  if (wasOpen || !n) return;
  menuEl = el("div", { class: "menu", role: "menu", "data-idx": idx, "aria-label": `Actions for ${n.term}` },
    menuItems(n, state.job).map(([label, fn]) => el("button", { type: "button", role: "menuitem", text: label, onclick: () => { closeMenu(true); fn(); } })));
  menuOpener = opener;
  opener.setAttribute("aria-expanded", "true");
  document.body.append(menuEl);
  placeMenu();
  arrows(menuEl, "button", false);
  menuEl.addEventListener("keydown", e => { if (e.key === "Tab") closeMenu(true); });
  $("button", menuEl).focus({ preventScroll: true });
}
/* the menu is fixed to the window (cards clip their contents), so it follows its button */
function placeMenu() {
  if (!menuEl) return;
  const opener = menuOpener?.isConnected ? menuOpener : $(`#notes .note[data-idx="${menuEl.dataset.idx}"] .more`);
  const r = opener?.getBoundingClientRect();
  if (!r || !r.width || r.bottom < 0 || r.top > innerHeight) return closeMenu();
  const below = r.bottom + 4 + menuEl.offsetHeight <= innerHeight;
  menuEl.style.top = `${below ? r.bottom + 4 : Math.max(8, r.top - menuEl.offsetHeight - 4)}px`;
  menuEl.style.left = `${Math.max(8, Math.min(r.right - menuEl.offsetWidth, innerWidth - menuEl.offsetWidth - 8))}px`;
}
document.addEventListener("click", e => { if (menuEl && !menuEl.contains(e.target)) closeMenu(); });
addEventListener("resize", placeMenu);
addEventListener("scroll", placeMenu, { passive: true });

async function setAll(v) {
  const job = state.job;
  if (!job) return;
  const dupOk = $("#dupes").checked || state.filter === "dup";
  const todo = job.notes.filter(n => FILTERS[state.filter](n) && addable(n) && n.include !== v && (!v || (!n.cant_add && (!n.duplicate || dupOk))));
  for (const n of todo) n.include = v;
  renderJob();
  await Promise.all(todo.map(n => {
    const release = hold(job.id, n.idx, { include: v });
    return queued(job.id, n.idx, () => api(`/api/jobs/${job.id}/notes/${n.idx}`, { include: v }).catch(e => toast(e.message, true)).finally(release));
  }));
  if (state.job?.id === job.id) poll(job.id);
}
$("#sel-all").addEventListener("click", () => setAll(true));
$("#sel-none").addEventListener("click", () => setAll(false));

/* ================================================================ recent runs */

function ago(t) {
  const s = Math.max(0, Date.now() / 1000 - t);
  if (s < 60) return "just now";
  if (s < 3600) return `${Math.floor(s / 60)} min ago`;
  if (s < 86400) return `${Math.floor(s / 3600)} h ago`;
  return s < 172800 ? "yesterday" : `${Math.floor(s / 86400)} days ago`;
}
function runState(r) {
  if (RUNNING.includes(r.status)) return ["busy", r.status === "adding" ? "adding…" : "writing…"];
  if (r.status === "error") return ["error", "failed"];
  const todo = r.to_add ?? r.ready; // ticked notes only: not duplicates you left
  if (todo) return ["ready", `${todo} to ${r.kind === "fill" ? "update" : "add"}`];
  if (r.problems) return ["error", plural(r.problems, "problem")];
  if (r.added) return ["added", r.kind === "fill" ? "updated" : "added"];
  if (r.dupes) return ["", `${r.dupes} already in Anki`];
  return ["", r.stopped ? "stopped" : r.ready ? "none ticked" : r.status];
}
function recentItem(r) {
  const [cls, label] = runState(r);
  const meta = [plural(r.total, "note"), r.added ? `${r.added} ${r.kind === "fill" ? "updated" : "added"}` : "", r.deck, ago(r.updated)].filter(Boolean).join(" · ");
  return el("div", { class: "recent-item" + (r.id === state.jobId ? " current" : "") },
    el("button", { type: "button", class: "recent-open", onclick: () => { closeRecent(); show("editor"); openRun(r.id, { scroll: true }); } },
      el("span", { class: "recent-title", text: r.title || "Untitled" }), el("span", { class: "recent-meta", text: meta })),
    el("span", { class: `badge ${cls}`, text: label }),
    el("button", { type: "button", class: "icon-btn", title: "Delete", "aria-label": `Delete ${r.title}`, html: ICON_X, onclick: () => deleteRun(r) }));
}
async function loadRecent() {
  const pop = $("#recent-pop");
  const note = (t) => pop.replaceChildren(el("div", { class: "pop-empty", text: t }));
  if (!pop.children.length) note("Loading…");
  let runs;
  try { runs = await api("/api/runs"); }
  catch (e) { note(e.status === 404 ? "Restart AnkiScribe to see recent runs." : e.message); return; }
  if (!runs.length) return note("Nothing yet. Every review you write is kept here.");
  const had = pop.contains(document.activeElement) || document.activeElement === $("#recent-btn");
  pop.replaceChildren(...runs.map(recentItem));
  if (had) $(".recent-open", pop)?.focus();
}
async function deleteRun(r) {
  const waiting = r.unadded ?? r.ready; // written or failed, not in Anki: deleting loses them
  if (waiting && !confirm(`Delete “${r.title}”? ${plural(waiting, "note")} ${waiting === 1 ? "hasn't" : "haven't"} been added to Anki.`)) return;
  try { await api(`/api/runs/${r.id}/delete`, {}); }
  catch (e) { if (e.status !== 404) { toast(e.message, true); return; } }
  if (state.jobId === r.id) closeReview();
  else if (store.get("lastRun", null) === r.id) store.set("lastRun", null);
  loadRecent();
}
const closeRecent = popover($("#recent-btn"), $("#recent-pop"), loadRecent);
arrows($("#recent-pop"), ".recent-open", false);

/* ================================================================ mined cards */

const mined = $("#mined");
let minedPicked = false; // until you pick a note type, it opens on one that has cards to fill
function openMined() {
  if (!mined.open) mined.showModal();
  $("#mined-error").textContent = "";
  if (!state.models.length) loadLists(); // reopens this once they arrive
  minedPicked = false;
  fillSelect($("#mined-model"), state.models, $("#model").value, { blank: state.models.length ? undefined : "— Anki isn't open —" });
  loadMined();
}
let minedSeq = 0;
async function loadMined() {
  const seq = ++minedSeq;
  const model = $("#mined-model").value;
  const days = Math.max(1, Math.min(365, Number($("#mined-days").value) || 1));
  const list = $("#mined-list");
  const note = (t) => { list.replaceChildren(el("p", { class: "muted", text: t })); minedCount(); };
  if (!model) return note("Open Anki to see your notes.");
  note("Looking…");
  try {
    const r = await api(`/api/mined?model=${encodeURIComponent(model)}&days=${days}${minedPicked ? "" : "&auto=1"}`);
    if (seq !== minedSeq) return;
    if (!minedPicked && r.model && r.notes.length) $("#mined-model").value = r.model;
    if (!r.notes.length) return note(`Nothing to fill in “${$("#mined-model").value}” from the last ${days === 1 ? "day" : plural(days, "day")}.`);
    list.replaceChildren(...r.notes.map(n => el("label", { class: "mined-item" },
      el("input", { type: "checkbox", value: n.id, checked: true, onchange: minedCount }),
      el("span", { class: "mined-main" }, el("span", { class: "mined-term", text: n.term }),
        el("span", { class: "mined-missing", title: n.missing.join(", "), text: `${n.missing.length} empty: ${n.missing.join(", ")}` })))),
      ...(r.more ? [el("p", { class: "muted small", text: "Only the first 200 are listed." })] : []));
    minedCount();
  } catch (e) {
    if (seq !== minedSeq) return;
    note(e.message);
    if (e.status === 502) refreshStatus(true); // so it loads by itself once Anki is back
  }
}
function minedCount() {
  const n = $$("#mined-list input:checked").length;
  $("#mined-fill").textContent = `Fill ${plural(n, "card")}`;
  $("#mined-fill").disabled = !n;
}
async function fillMined() {
  const note_ids = $$("#mined-list input:checked").map(x => Number(x.value));
  if (!note_ids.length || $("#mined-fill").disabled) return;
  $("#mined-fill").disabled = true;
  try {
    const { id } = await api("/api/mined", { model: $("#mined-model").value, note_ids, deck: $("#deck").value || undefined, ...aiBody() });
    mined.close();
    show("editor");
    openRun(id, { scroll: true });
  } catch (e) {
    $("#mined-error").textContent = e.message;
    minedCount();
  }
}
$("#mined-btn").addEventListener("click", openMined);
$("#mined-model").addEventListener("change", () => { minedPicked = true; loadMined(); });
$("#mined-days").addEventListener("change", () => loadMined());
$("#mined-fill").addEventListener("click", fillMined);
$("#mined-all").addEventListener("click", () => { $$("#mined-list input").forEach(x => (x.checked = true)); minedCount(); });
$("#mined-none").addEventListener("click", () => { $$("#mined-list input").forEach(x => (x.checked = false)); minedCount(); });

/* ================================================================ assistant */

const chatEl = $("#chat");
function setChat(open) {
  chatEl.hidden = !open;
  document.body.classList.toggle("chat-open", open);
  $("#chat-toggle").setAttribute("aria-expanded", String(open));
  if (!EMBED) store.set("chatOpen", open);
  if (open) { renderChat(); setTimeout(() => $("#chat-text").focus(), 30); }
}
$("#chat-toggle").addEventListener("click", () => setChat(chatEl.hidden));
$("#chat-close").addEventListener("click", () => { setChat(false); $("#chat-toggle").focus(); });
$("#chat-new").addEventListener("click", () => { state.chat = []; store.set("chat", []); focusNote(null); renderChat(); });

function focusNote(idx) {
  state.focus = idx;
  const f = $("#chat-focus");
  const n = idx === null ? null : noteAt(state.job, idx);
  f.hidden = !n;
  if (n) {
    f.replaceChildren(el("span", { text: `About: ${n.term}` }), el("button", { type: "button", text: "✕", "aria-label": "Stop pointing at this note", onclick: () => focusNote(null) }));
    setChat(true);
  }
  renderJob();
}

const SUGGESTIONS = [
  "Make every definition shorter: one line each",
  "Remove the dialect words from the editor",
  "Make the example sentences more casual",
  "Untick the notes that are names or titles, not words",
];
const OFFERS = ["bulk_add", "add_to_anki"];

/* a small, safe Markdown: built as DOM nodes, never as HTML */
function inline(s) {
  const out = [];
  const re = /`([^`]+)`|\*\*([^*]+)\*\*|\*([^*\s](?:[^*]*[^*\s])?)\*|\[([^\]]+)\]\((https?:\/\/[^\s)]+)\)/g;
  let last = 0, m;
  while ((m = re.exec(s))) {
    if (m.index > last) out.push(s.slice(last, m.index));
    if (m[1] !== undefined) out.push(el("code", { text: m[1] }));
    else if (m[2] !== undefined) out.push(el("strong", {}, inline(m[2])));
    else if (m[3] !== undefined) out.push(el("em", {}, inline(m[3])));
    else out.push(el("a", { href: m[5], target: "_blank", rel: "noopener noreferrer", text: m[4] }));
    last = re.lastIndex;
  }
  if (last < s.length) out.push(s.slice(last));
  return out;
}
function markdown(src) {
  const out = [];
  const lines = String(src || "").replace(/\r/g, "").split("\n");
  let para = [], list = null;
  const flush = () => {
    if (para.length) out.push(el("p", {}, para.flatMap((l, k) => [k ? el("br") : null, ...inline(l)])));
    para = [];
    list = null;
  };
  for (let i = 0; i < lines.length; i++) {
    const line = lines[i];
    if (/^\s*```/.test(line)) {
      flush();
      const code = [];
      while (++i < lines.length && !/^\s*```/.test(lines[i])) code.push(lines[i]);
      out.push(el("pre", {}, el("code", { text: code.join("\n") })));
      continue;
    }
    const item = line.match(/^\s*(?:[-*•]|(\d+)[.)])\s+(.*)$/);
    const head = line.match(/^#{1,6}\s+(.*)$/);
    if (item) {
      if (para.length) flush();
      const tag = item[1] ? "ol" : "ul";
      if (!list || list.localName !== tag) { list = el(tag, item[1] && item[1] !== "1" ? { start: item[1] } : {}); out.push(list); }
      list.append(el("li", {}, inline(item[2])));
    } else if (head) { flush(); out.push(el("p", {}, el("strong", {}, inline(head[1])))); }
    else if (!line.trim()) flush();
    else { list = null; para.push(line); }
  }
  flush();
  return out;
}

function renderChat() {
  if (chatEl.hidden) return;
  const log = $("#chat-log");
  log.replaceChildren();
  if (!state.chat.length) {
    log.append(el("div", { class: "chat-empty" },
      el("p", { text: "Ask about a word, or tell me what to change: the text in the editor, the options, or the notes below it. I can't add to Anki myself; I'll give you a button." }),
      el("div", { class: "suggest" }, SUGGESTIONS.map(s => el("button", { type: "button", text: s, onclick: () => sendChat(s) })))));
  }
  for (const m of state.chat) log.append(renderMsg(m));
  if (state.chatBusy) log.append(el("div", { class: "msg ai", "aria-label": "thinking" }, el("span", { class: "typing" }, el("i"), el("i"), el("i"))));
  log.scrollTop = log.scrollHeight;
  const nNotes = state.job ? state.job.notes.length : 0;
  $("#chat-context").textContent = `Sees the editor${nNotes ? ` and ${plural(nNotes, "note")}` : ""}`;
  $("#chat-send").disabled = state.chatBusy;
}

function renderMsg(m) {
  if (m.role === "user") return el("div", { class: "msg user", text: m.content });
  const box = el("div", { class: "msg ai" }, markdown(m.content || "Done."));
  const c = m.changed || {};
  const what = [c.editor ? "the editor" : "", c.instructions ? "the instructions" : "", Object.keys(c.options || {}).length ? "options" : ""].filter(Boolean);
  const terms = [...new Set((m.applied || []).map(a => a.term))];
  if (terms.length) what.push(terms.length > 3 ? plural(terms.length, "note") : terms.join(", "));
  if (what.length) {
    const elsewhere = !!m.undo?.length && m.job_id !== state.jobId; // never undo into another review
    box.append(el("div", { class: "changes" }, el("div", {}, "Changed ", el("b", { text: what.join(" · ") })),
      el("div", { class: "row" },
        el("button", { type: "button", class: "btn ghost small", text: m.undone ? "Undone" : "Undo", disabled: !!m.undone || elsewhere, title: elsewhere ? "Open that review to undo" : "", onclick: () => undoMsg(m) }),
        elsewhere && !m.undone ? el("span", { text: "made in another review" }) : null)));
  }
  const stale = (m.at ?? null) !== state.jobId || isRunning() || state.starting;
  const offers = (m.offers || []).map(o => el("button", {
    type: "button", class: "btn primary small", disabled: stale, text: o === "bulk_add" ? "Write notes" : "Add selected notes to Anki",
    onclick: () => (o === "bulk_add" ? writeRun() : addRun()),
  }));
  if (offers.length) box.append(el("div", { class: "offer" }, offers));
  if (m.errors?.length) box.append(el("div", { class: "err", text: m.errors.join("; ") }));
  return box;
}

/* a rewrite of the whole list was made from what it said when you asked: lines you added since stay */
function rewritten(sent, reply) {
  const now = text.value;
  if (now === sent) return reply;
  const tail = now.slice(sent.length);
  if (now.startsWith(sent) && (!sent || sent.endsWith("\n") || tail.startsWith("\n")))
    return reply.replace(/\n*$/, reply ? "\n" : "") + tail.replace(/^\n+/, "");
  throw new Error("you changed the list while I was working, so I didn't replace it");
}

function applyClient(actions, sent) {
  const before = { text: text.value, instructions: instructions.value };
  const changed = { editor: null, instructions: null, options: {} }, errors = [];
  for (const a of actions) {
    try {
      if (a.type === "editor_set") setText(rewritten(sent.text, String(a.text ?? "")));
      else if (a.type === "editor_replace") {
        if (!a.find || !text.value.includes(a.find)) throw new Error(`“${a.find}” isn't in the editor`);
        setText(text.value.split(a.find).join(String(a.replace ?? "")));
      } else if (a.type === "editor_append") setText(text.value.replace(/\s*$/, "\n") + String(a.text ?? ""));
      else if (a.type === "instructions_set") {
        if (instructions.value !== sent.instructions) throw new Error("you changed the instructions while I was working, so I didn't replace them");
        instructions.value = String(a.text ?? "");
        autosize(instructions);
      }
      else if (a.type === "option_set" && !["allow_duplicates", "review_before_add"].includes(a.key)) { // those stay yours
        const was = getOption(a.key);
        setOption(a.key, a.value);
        const now = getOption(a.key);
        if (was !== now) changed.options[a.key] = [changed.options[a.key]?.[0] ?? was, now];
      }
    } catch (e) { errors.push(e.message); }
  }
  if (text.value !== before.text) changed.editor = [before.text, text.value];
  if (instructions.value !== before.instructions) changed.instructions = [before.instructions, instructions.value];
  if (changed.editor || changed.instructions) edited();
  return { changed, errors };
}

/* undo only what the assistant changed, and ask first if you have changed it since */
async function undoMsg(m) {
  const c = m.changed || {};
  const moved = (c.editor && !text.value.startsWith(c.editor[1])) || (c.instructions && instructions.value !== c.instructions[1])
    || Object.entries(c.options || {}).some(([k, [, now]]) => getOption(k) !== now);
  if (moved && !confirm("You've changed it since. Undo the assistant's change anyway?")) return;
  try {
    if (m.undo?.length) {
      await flushSaves();
      const r = await api(`/api/jobs/${m.job_id}/undo`, { snapshots: m.undo });
      if (r.errors?.length) toast(r.errors.join("; "), true);
      else if (r.kept?.length) toast(`Undone. Kept what you changed since: ${r.kept.join(", ")}.`);
      else if (r.skipped) toast(`${plural(r.skipped, "note")} left as it is: it changed since.`);
      if (state.jobId === m.job_id) { state.rendered = {}; await refreshJob(); }
    }
    if (c.editor) {
      const [was, now] = c.editor;
      setText(text.value !== now && text.value.startsWith(now) ? was + text.value.slice(now.length) : was);
    }
    if (c.instructions) { instructions.value = c.instructions[0]; autosize(instructions); }
    for (const [k, [was]] of Object.entries(c.options || {})) { try { setOption(k, was); } catch { /* that deck is gone */ } }
    if (c.editor || c.instructions) edited();
    m.undone = true;
    store.set("chat", state.chat);
    renderChat();
  } catch (e) { toast(e.message, true); }
}

async function sendChat(msg) {
  msg = (msg || "").trim();
  if (!msg || state.chatBusy) return;
  state.chat.push({ role: "user", content: msg });
  state.chatBusy = true;
  $("#chat-text").value = "";
  autosize($("#chat-text"));
  renderChat();
  try {
    await flushSaves(); // the assistant reads your latest edits
    const at = state.jobId;
    const sent = { text: text.value, instructions: instructions.value };
    const r = await api("/api/chat", {
      ...aiBody(),
      messages: state.chat.map(m => ({ role: m.role, content: m.content })),
      context: { editor: sent.text, instructions: sent.instructions, options: currentOptions(), job_id: at, focus: state.focus },
    });
    const actions = r.actions || [];
    const offers = actions.filter(a => OFFERS.includes(a.type)).map(a => a.type);
    const { changed, errors } = applyClient(actions.filter(a => !OFFERS.includes(a.type)), sent);
    const jobId = r.job_id ?? at;
    state.chat.push({ role: "assistant", content: r.reply, changed, applied: r.applied, undo: r.undo, offers, job_id: jobId, at, errors: [...(r.errors || []), ...errors] });
    if (r.applied?.length && jobId === state.jobId) { state.rendered = {}; await refreshJob(); }
  } catch (e) {
    state.chat.push({ role: "assistant", content: "Something went wrong: " + e.message });
  } finally {
    state.chatBusy = false;
    store.set("chat", state.chat.slice(-40));
    renderChat();
  }
}
$("#chat-form").addEventListener("submit", e => { e.preventDefault(); sendChat($("#chat-text").value); });
$("#chat-text").addEventListener("keydown", e => {
  if (e.key === "Enter" && !e.shiftKey && !composing(e)) { e.preventDefault(); sendChat($("#chat-text").value); }
});
$("#chat-text").addEventListener("input", e => autosize(e.target));

/* ================================================================ note types */

const ROLE_LABELS = {
  text: "AI writes it", word_audio: "Word audio", sentence_audio: "Sentence audio",
  image: "Picture", pitch: "Pitch (from NHK audio)", fixed: "Always this value", skip: "Leave empty",
};

async function visitNoteTypes() {
  const sel = $("#nt-model");
  if (!sel.options.length || (state.models.length && sel.options.length !== state.models.length)) {
    if (state.models.length) fillSelect(sel, state.models, sel.value);
    else {
      try { fillSelect(sel, await api("/api/anki/models")); }
      catch (e) { noteTypeError(e); return; }
    }
  }
  const editor = $("#model").value;
  if (!state.ntDirty && [...sel.options].some(o => o.value === editor)) sel.value = editor;
  if (state.ntDirty && state.noteType?.name === sel.value) return; // don't draw over unsaved edits
  loadNoteType();
}
async function loadNoteType() {
  const name = $("#nt-model").value;
  if (!name) return;
  $("#nt-state").textContent = "Loading…";
  try {
    const nt = await api(`/api/anki/notetype?name=${encodeURIComponent(name)}`);
    if (name !== $("#nt-model").value) return;
    state.noteType = nt;
    state.ntDirty = false;
    renderNoteType(nt);
  } catch (e) {
    if (state.noteType?.name !== name) $("#nt-body").hidden = true;
    noteTypeError(e);
  }
}
const noteTypeError = (e) => {
  $("#nt-state").textContent = e.code === "anki" ? "Open Anki to see your note types: they load by themselves." : e.message;
};
$("#nt-model").addEventListener("change", () => {
  if (state.ntDirty && !confirm(`Discard your unsaved changes to ${state.noteType.name}?`)) {
    $("#nt-model").value = state.noteType.name;
    return;
  }
  state.ntDirty = false;
  markDirty();
  loadNoteType();
});
function ntDirty(e) {
  if (e.target.id === "nt-model" || !state.noteType) return;
  state.ntDirty = true;
  markDirty();
  $("#nt-state").textContent = "Unsaved changes";
}
$("#view-notetypes").addEventListener("input", ntDirty);
$("#view-notetypes").addEventListener("change", ntDirty);

function renderNoteType(nt) {
  $("#nt-state").textContent = nt.saved ? "Saved setup" : "Guessed: check and save";
  $("#nt-body").hidden = false;
  const body = $("#nt-fields");
  body.replaceChildren();
  const sample = nt.samples[0] || {};
  for (const f of nt.fields) {
    const c = nt.config.fields[f];
    const role = el("select", { "data-field": f, "aria-label": `${f}: filled by` });
    fillSelect(role, nt.roles.map(r => [r, ROLE_LABELS[r] || r]), c.role);
    const instr = el("input", { "aria-label": `${f}: instructions` });
    const sync = () => {
      const fixed = role.value === "fixed";
      instr.value = fixed ? c.value || "" : c.prompt || "";
      instr.disabled = !["text", "fixed"].includes(role.value);
      instr.placeholder = fixed ? "value" : role.value === "text" ? "optional: how to write this field" : "";
    };
    role.addEventListener("change", sync);
    instr.addEventListener("input", () => { if (role.value === "fixed") c.value = instr.value; else c.prompt = instr.value; });
    sync();
    const sampleText = plain(sample[f] || "");
    body.append(el("tr", {}, el("td", { text: f }), el("td", { "data-label": "Filled by" }, role), el("td", { "data-label": "Instructions / value" }, instr),
      el("td", { class: "sample", "data-label": "Your newest note", title: sampleText, text: sampleText })));
  }
  fillSelect($("#nt-term"), nt.fields, nt.config.term_field);
  fillSelect($("#nt-reading"), nt.fields, nt.config.reading_field, { blank: "— none —" });
  fillSelect($("#nt-sentence"), nt.fields, nt.config.sentence_field, { blank: "— none —" });
  $("#nt-instructions").value = nt.config.instructions || "";
}

$("#nt-save").addEventListener("click", async () => {
  const nt = state.noteType;
  if (!nt) return;
  const fields = {};
  for (const f of nt.fields) {
    const c = nt.config.fields[f];
    fields[f] = { role: $(`select[data-field="${CSS.escape(f)}"]`).value, prompt: c.prompt || "", value: c.value || "" };
  }
  const cfg = {
    fields, term_field: $("#nt-term").value, reading_field: $("#nt-reading").value,
    sentence_field: $("#nt-sentence").value, instructions: $("#nt-instructions").value,
  };
  try {
    await patchSettings({ note_types: { [nt.name]: cfg } });
    state.ntDirty = false;
    markDirty();
    toast(`Saved the setup for ${nt.name}.`);
    loadNoteType();
    if ($("#model").value === nt.name) summarizeModel();
  } catch (e) { toast(e.message, true); }
});
$("#nt-reset").addEventListener("click", async () => {
  const nt = state.noteType;
  if (!nt || !confirm(`Forget your setup for ${nt.name} and guess again?`)) return;
  try {
    await patchSettings({ note_types: { [nt.name]: null } });
    state.ntDirty = false;
    markDirty();
    loadNoteType();
  } catch (e) { toast(e.message, true); }
});

/* ================================================================ settings */

const getPath = (o, p) => p.split(".").reduce((a, k) => (a == null ? a : a[k]), o);
function setPath(o, p, v) {
  const ks = p.split(".");
  let cur = o;
  for (const k of ks.slice(0, -1)) cur = cur[k] ??= {};
  cur[ks.at(-1)] = v;
}

let edgeVoices = null;
async function renderSettings() {
  const s = state.settings;
  if (!s || state.settingsDirty) return; // never draw over unsaved input
  const box = $("#providers");
  box.replaceChildren();
  for (const [name, p] of Object.entries(state.catalog?.providers || {})) {
    const i = aiInfo(name);
    const model = el("input", { "data-path": `providers.${name}.model`, value: s.providers[name].model || "", placeholder: "default model", list: `ml-${name}`, "aria-label": `${p.label} default model` });
    const dl = el("datalist", { id: `ml-${name}` }, p.models.map(m => el("option", { value: m.id, label: m.label })));
    const eff = el("select", { "data-path": `providers.${name}.effort`, "aria-label": `${p.label} default effort` });
    fillSelect(eff, [["", "Auto effort"], ...p.efforts.map(e => [e, e])], s.providers[name].effort || "");
    const test = el("button", { class: "btn ghost small", type: "button", text: "Save and test" });
    test.addEventListener("click", () => testProvider(name, p.label, test));
    box.append(el("div", { class: "prov" },
      el("input", { type: "radio", name: "default-provider", value: name, checked: s.provider === name, "aria-label": `use ${p.label} by default` }),
      el("div", {}, el("div", { text: p.label }), el("div", { class: "why" }, usable(i) ? "ready"
        : withCopy([i.available === false ? i.reason || "unavailable" : "not signed in", i.fix].filter(Boolean).join(": ")))),
      el("div", {}, model, dl), eff, test));
  }
  if (!state.catalog) box.append(el("p", { class: "muted small", text: "Listing AI providers…" }));
  for (const inp of $$("#settings-form [data-path]")) {
    if (inp.closest("#providers") || inp.type === "radio" || inp.id.startsWith("s-voice-")) continue;
    inp.value = getPath(s, inp.dataset.path) ?? "";
  }
  for (const r of $$("input[name=engine]")) r.checked = r.value === s.audio.tts_engine;
  $("#s-speed-v").textContent = `${Number(s.audio.speed || 1).toFixed(2)}×`;
  $("#anki-key-note").hidden = true;
  loadVoiceList();
  updateEngineStates();
  if (!edgeVoices) { try { edgeVoices = await api("/api/tts/voices?engine=edge"); } catch { edgeVoices = null; } }
  for (const [id, lang] of [["s-voice-ja", "ja"], ["s-voice-en", "en"]]) {
    const list = (edgeVoices || []).filter(v => v.locale.startsWith(lang + "-")).map(v => [v.id, v.name.replace(/^\w\w-\w\w-/, "").replace("Neural", "")]);
    const cur = s.audio.voices[lang];
    if (cur && !list.some(([n]) => n === cur)) list.unshift([cur, cur]);
    if (!state.settingsDirty) fillSelect($("#" + id), list, cur);
  }
}

async function testProvider(name, label, btn) {
  btn.disabled = true;
  btn.textContent = "Testing…";
  try {
    await saveSettings();
    const r = await api(`/api/providers/${name}/test`, {});
    const reply = String(r.reply || "").replace(/^\s*```(?:json)?\s*|\s*```\s*$/g, "").trim();
    let ok = false;
    try { ok = JSON.parse(reply).ok === true; } catch { /* a chatty reply */ }
    toast(ok ? `${label} works.` : `${label} answered: ${reply}`);
  } catch (e) { toast(`${label}: ${e.message}`, true); }
  finally {
    btn.disabled = false;
    btn.textContent = "Save and test";
  }
}

const selectedEngine = () => ($("input[name=engine]:checked") || {}).value || state.settings.audio.tts_engine;
// Local engines (AivisSpeech) start on demand, so opening Settings must not ask them for voices:
// the list loads when you pick the engine or open the voice menu.
const wakeVoiceList = () => loadVoiceList(true);
async function loadVoiceList(wake = false) {
  const engine = selectedEngine();
  const sel = $("#s-voice");
  const a = state.settings.audio;
  if (engine !== "edge" && !wake) {
    const cur = Number(engine === "aivis" ? a.aivis_speaker : a.voicevox_speaker) || 0;
    fillSelect(sel, cur ? [[String(cur), `Voice ${cur} (open to load names)`]] : [], cur ? String(cur) : undefined, { blank: "The engine's first voice" });
    sel.disabled = false;
    sel.addEventListener("pointerdown", wakeVoiceList, { once: true });  // same handler each time, so no duplicates
    sel.addEventListener("focus", wakeVoiceList, { once: true });
    return;
  }
  sel.removeEventListener("pointerdown", wakeVoiceList);
  sel.removeEventListener("focus", wakeVoiceList);
  sel.disabled = true;
  try {
    const list = await api(`/api/tts/voices?engine=${engine}`);
    if (engine !== selectedEngine()) return;
    if (engine === "edge") fillSelect(sel, list.filter(v => v.locale.startsWith("ja-")).map(v => [v.id, v.name]), a.voices.ja);
    else fillSelect(sel, list.map(v => [String(v.id), v.name]), String(engine === "aivis" ? a.aivis_speaker : a.voicevox_speaker), { blank: "The engine's first voice" });
    sel.disabled = false;
  } catch {
    fillSelect(sel, [], undefined, { blank: `${ENGINE_NAMES[engine]} isn't running` });
  }
}
$$("input[name=engine]").forEach(r => r.addEventListener("change", () => loadVoiceList(true)));
$("#s-speed").addEventListener("input", e => ($("#s-speed-v").textContent = `${Number(e.target.value).toFixed(2)}×`));
$("#s-voice-play").addEventListener("click", async e => {
  const btn = e.currentTarget;
  btn.disabled = true;
  try {
    const r = await api("/api/tts/preview", { engine: selectedEngine(), voice: $("#s-voice").value || null, text: $("#s-sample").value, speed: Number($("#s-speed").value) });
    play(`/api/media/${r.file}`, null);
    if (fellBack(r)) toast(`Played a Microsoft voice: ${r.source}`, true);
  } catch (err) { toast(err.message, true); }
  finally { btn.disabled = false; }
});

function updateEngineStates() {
  const t = state.status?.tts;
  for (const engine of ["aivis", "voicevox", "edge"]) {
    const slot = $(`.estate[data-engine="${engine}"]`);
    let label = "Starts when used", cls = "";
    if (engine === "edge") [label, cls] = ["Always available", "ok"];
    else if (t && t.engine === engine && t.state) {
      [label, cls] = { ready: ["Ready", "ok"], not_running: ["Not running", "bad"], fallback: ["Last attempt failed", "bad"] }[t.state] || [label, cls];
    }
    slot.textContent = label;
    slot.className = `estate ${cls}`;
  }
  const local = state.status?.local_audio;
  if (local) $("#local-state").textContent = local.ok ? "· reachable" : "· not reachable (open Anki)";
}

async function saveSettings() {
  const patch = {};
  for (const inp of $$("#settings-form [data-path]")) {
    if (inp.type === "radio") continue;
    let v = inp.value;
    if (inp.hasAttribute("data-num")) v = Number(v);
    setPath(patch, inp.dataset.path, v);
  }
  const engine = selectedEngine();
  setPath(patch, "audio.tts_engine", engine);
  const voice = $("#s-voice").value;
  if (!$("#s-voice").disabled) {
    if (engine === "aivis") setPath(patch, "audio.aivis_speaker", Number(voice) || 0);
    else if (engine === "voicevox") setPath(patch, "audio.voicevox_speaker", Number(voice) || 0);
    else if (voice) setPath(patch, "audio.voices.ja", voice);
  }
  const def = $("input[name=default-provider]:checked");
  if (def) patch.provider = def.value;
  const s = await patchSettings(patch);
  state.settingsDirty = false;
  markDirty();
  $("#settings-saved").textContent = "Saved.";
  setTimeout(() => { if (!state.settingsDirty) $("#settings-saved").textContent = ""; }, 2500);
  adoptSettings(s); // the editor's picker follows the new default
  await refreshStatus(true);
  if (!usable(aiInfo()) && otherAI()) {
    const name = aiInfo(otherAI()).label;
    toast(`${aiProblem(aiInfo())}, so the editor now uses ${name}.`);
    pickAI(otherAI());
  }
  loadCatalog(true); // new keys or addresses change what's available
  state.decks = [];
  loadLists();
}
$("#settings-form").addEventListener("submit", async e => {
  e.preventDefault();
  try { await saveSettings(); } catch (err) { toast(err.message, true); }
});
function settingsChanged(e) {
  if (e.target.id === "s-sample") return;
  state.settingsDirty = true;
  markDirty();
  $("#settings-saved").textContent = "Unsaved changes";
  $("#anki-key-note").hidden = $("#s-anki-url").value.trim() === (state.settings?.anki.url || "");
}
$("#settings-form").addEventListener("input", settingsChanged);
$("#settings-form").addEventListener("change", settingsChanged);

/* ================================================================ keyboard */

new ResizeObserver(([e]) => document.documentElement.style.setProperty("--bar", `${e.target.offsetHeight}px`)).observe($(".actionbar"));
const CARD = "#notes > .note[data-idx]";
function reviewKeys(e) {
  if ($("#view-editor").hidden || e.ctrlKey || e.metaKey || e.altKey || !state.job?.notes.length) return;
  const a = document.activeElement;
  const onCard = a?.matches?.(CARD);
  if (!onCard && a !== document.body) return;
  const cards = $$(CARD);
  if (!cards.length) return;
  const idx = onCard ? Number(a.dataset.idx) : null;
  if (e.key === "j" || e.key === "k") {
    const i = onCard ? cards.indexOf(a) + (e.key === "j" ? 1 : -1) : 0;
    const next = cards[Math.max(0, Math.min(cards.length - 1, i))];
    next.focus();
    next.scrollIntoView({ block: "nearest" });
  } else if (!onCard) return;
  else if (e.key === " ") {
    const n = noteAt(state.job, idx);
    if (n && addable(n)) setInclude(idx, !n.include);
  } else if (e.key === "Enter") {
    if (state.density === "list") toggleRow(idx);
    else $$(".f-val[contenteditable], .term[contenteditable]", a).sort((x, y) => x.classList.contains("term") - y.classList.contains("term"))
      .find(x => x.getClientRects().length)?.focus(); // the first field you can see, else the word
  } else if (e.key.toLowerCase() === "p") {
    ($(".play[data-k='play:sentence_audio']:not(.none)", a) || $(".play:not(.none)", a))?.click();
  } else return;
  e.preventDefault();
}

document.addEventListener("keydown", e => {
  if (e.key === "Escape") { closeMenu(true); return; }
  const mod = e.ctrlKey || e.metaKey;
  if (mod && e.key.toLowerCase() === "j") { e.preventDefault(); setChat(chatEl.hidden); return; }
  if (mod && e.key === "Enter") {
    if (mined.open) { e.preventDefault(); fillMined(); return; }
    const a = document.activeElement;
    if ($("#view-editor").hidden || chatEl.contains(a) || $("dialog[open]")) return;
    e.preventDefault();
    const what = ctrlEnter();
    if (what === "write") writeRun();
    else if (what === "add") addRun();
    else {
      const p = $("#primary");
      if (p.hidden) return;
      if (p.disabled) toast(p.title, true); else p.click();
    }
    return;
  }
  reviewKeys(e);
});

document.addEventListener("visibilitychange", () => {
  if (document.hidden) { commitAll(); flushDraft(); return; }
  refreshStatus();
  pollDraft();
  refreshJob(); // another window or the add-on may have changed it
});
addEventListener("pagehide", () => { commitAll(); flushDraft(); });

/* ================================================================ start */

(async function init() {
  loadLocal();
  updateCount();
  autosize(instructions);
  updateBar();
  show(EMBED ? "editor" : store.get("view", "editor"));
  let told = false;
  while (!state.settings) {
    try { state.settings = await api("/api/settings"); }
    catch (e) {
      if (e.code !== "offline" && !told) { toast(e.message, true); told = true; }
      await sleep(2000);
    }
  }
  await migrateAI();
  adoptSettings(state.settings);
  const b = state.settings.bulk;
  for (const [key, sel] of Object.entries(SWITCHES)) $(sel).checked = !!b[key];
  $("#tags").value = b.tags || "";
  seg($("#image-mode"), b.image_mode || "auto", () => optionChanged("image_mode"));
  state.want = {
    deck: params.get("deck") || b.deck || store.get("deck", ""),
    model: params.get("model") || b.model || store.get("model", ""),
  };
  applyDestination();
  loadCatalog();
  refreshStatus(); // loads decks and note types as soon as Anki answers
  startDraft();
  if (!$("#view-settings").hidden) renderSettings();
  if (!$("#view-notetypes").hidden) visitNoteTypes();
  if (!EMBED && store.get("chatOpen", false)) setChat(true);
  await restoreRun();
  if (params.get("mined") === "1") openMined();
})();
