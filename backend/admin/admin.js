// Admin front for the proposal pages API. Plain JS, no build step.
// Every value shown comes from an LLM or a scraped site: it is only ever inserted as text nodes or as a
// checked https attribute. The 5 s refresh updates existing nodes in place and never touches a field
// that is focused, being typed in or being saved.
"use strict";

const KEY_STORAGE = "landing-admin-key";
const IN_PROGRESS = ["pending", "capturing", "coding", "researching"];
const STATUS_LABELS = {
  pending: "Pending", capturing: "Capturing", coding: "Template", researching: "Research", ready: "Ready", failed: "Failed",
};
const STEPS = [["capturing", "Capture"], ["coding", "Template"], ["researching", "Research"], ["ready", "Ready"]];
const MAX_SCREENSHOT_BYTES = 8 * 1024 * 1024;
const SAVE_DELAY_MS = 800;
const POLL_MS = 5000;
const POLL_FAST_MS = 2000; // while a page is being generated or retouched
const LIVE_RELOAD_DEBOUNCE_MS = 700; // after the last successful autosave
const LIVE_LOADING_MAX_MS = 15000; // the loading overlay never stays longer than this
const STEP_NAMES = { capture: "Screenshot capture", template: "Template", research: "Research", retouch: "Retouch", contacts: "Contact lookup", image_search: "Image search" };
const SUGGESTIONS = ["Rounder buttons", "Bigger headings", "Darker background", "More space between sections"];

const $ = (id) => document.getElementById(id);
const state = {
  meta: null,
  jobs: [],
  selected: null,
  ws: null, // DOM refs and per-page UI state of the page on screen, rebuilt on selection
  filter: "",
  view: "generated", // comparison view: generated (live iframe) | original (cached capture)
  tab: "content", // side panel: content | agent | usage
  timer: null,
  loading: false,
  captures: new Map(), // per job, original site only: { url (blob), busy, error, takenAt }
  chats: new Map(), // per job: the agent conversation of this session (the API keeps only the last note)
};

// ---------- helpers ----------

function h(tag, props = {}, ...children) {
  const el = document.createElement(tag);
  for (const [name, value] of Object.entries(props)) {
    if (name === "class") el.className = value;
    else if (name.startsWith("on")) el.addEventListener(name.slice(2), value);
    else if (value !== false && value != null) el.setAttribute(name, value === true ? "" : value);
  }
  for (const child of children.flat()) if (child !== false) el.append(child instanceof Node ? child : document.createTextNode(child ?? ""));
  return el;
}

const getKey = () => sessionStorage.getItem(KEY_STORAGE);
const isHttps = (url) => typeof url === "string" && /^https:\/\/[^\s]+$/i.test(url);

async function api(method, path, body) {
  const response = await fetch(`/api/landing${path}`, {
    method,
    headers: { "X-Admin-Key": getKey() ?? "", ...(body ? { "Content-Type": "application/json" } : {}) },
    body: body ? JSON.stringify(body) : undefined,
  });
  if (response.status === 401 || response.status === 503) {
    logout(response.status === 503 ? "The API is not configured (LANDING_ADMIN_KEY missing)." : "Key rejected.");
    throw new Error("auth");
  }
  const data = await response.json().catch(() => ({}));
  if (!response.ok) {
    const detail = Array.isArray(data.detail) ? data.detail.map((d) => d.msg).join(", ") : data.detail;
    throw new Error(friendlyError(typeof detail === "string" && detail ? detail : `Error ${response.status}`));
  }
  return data;
}

// The API answers in plain English; the few messages an admin can actually hit are reworded here.
function friendlyError(message) {
  const tooLong = /longer than (\d+) characters/.exec(message);
  if (tooLong) return `Too long: ${tooLong[1]} characters max.`;
  return message;
}

function ago(iso) {
  if (!iso) return "";
  const seconds = Math.max(0, (Date.now() - new Date(iso).getTime()) / 1000);
  if (seconds < 45) return "just now";
  const minutes = Math.round(seconds / 60);
  if (minutes < 60) return `${minutes} min ago`;
  const hours = Math.round(minutes / 60);
  if (hours < 24) return `${hours} h ago`;
  const days = Math.round(hours / 24);
  if (days === 1) return "yesterday";
  if (days < 30) return `${days} d ago`;
  return new Date(iso).toLocaleDateString("en", { day: "numeric", month: "short", year: "numeric" });
}

const nf = new Intl.NumberFormat("en-US");
const count = (value) => nf.format(Number.isFinite(value) ? value : 0);
// Dollars: 4 decimals below one cent, otherwise 2. Anything that is not a finite number is unknown and gives "".
function money(value) {
  if (typeof value !== "number" || !Number.isFinite(value)) return "";
  return `$${value < 0.01 ? value.toFixed(4) : value.toFixed(2)}`;
}
const modelName = (model) => String(model ?? "").replace(/^[^/]+\//, "");
const plural = (n, one, many = `${one}s`) => `${count(n)} ${n === 1 ? one : many}`;
function hasUsage(usage) {
  return !!usage && (usage.total_cost > 0 || usage.input_tokens > 0 || usage.output_tokens > 0 || usage.captures > 0 || usage.contact_lookups > 0 || (usage.entries?.length ?? 0) > 0);
}

const statusKind = (status) => (status === "ready" ? "s-ready" : status === "failed" ? "s-failed" : IN_PROGRESS.includes(status) && status !== "pending" ? "s-run" : "s-idle");

function safeLink(url, label, className) {
  const text = label ?? String(url).replace(/^https:\/\//i, "");
  return isHttps(url) ? h("a", { href: url, target: "_blank", rel: "noopener noreferrer", class: className }, text) : document.createTextNode(text);
}

function toast(message, isError = false) {
  const host = $("toasts");
  const node = h("div", { class: `toast${isError ? " is-err" : ""}` }, message);
  host.append(node);
  while (host.children.length > 3) host.firstChild.remove();
  setTimeout(() => node.remove(), isError ? 6000 : 2800);
}

function autosize(area) {
  if (area.tagName !== "TEXTAREA" || !area.offsetParent) return; // hidden (closed section): measured when it opens
  area.style.height = "auto";
  area.style.height = `${area.scrollHeight + 2}px`;
}

// ---------- slot catalog: friendly groups and labels from the raw slot names ----------

const LABELS = {
  company_name: "Company name", company_one_liner: "One-line pitch",
  icp_summary: "Target summary", icp_industries: "Industries", icp_company_size: "Company size",
  icp_triggers: "Buying triggers", icp_logic: "Reasoning",
  persona_title: "Job title", persona_summary: "Persona summary", persona_pains: "Pain points", persona_logic: "Reasoning",
  known_customers: "Known customers",
  logo_url: "Logo", image_1_url: "Image 1", image_2_url: "Image 2",
  repo_label: "Project link text", repo_url: "Project link URL",
};
const PART_LABELS = {
  name: "Name", domain: "Domain", diff: "Difference", why: "Why",
  contact_name: "Name", contact_title: "Job title", contact_photo: "Photo (URL)", contact_linkedin: "LinkedIn (URL)",
};
const GROUPS = [
  { id: "company", title: "Company", test: (s) => /^company_/.test(s), open: true },
  { id: "icp", title: "Target / ICP", test: (s) => /^icp_/.test(s), open: true },
  { id: "persona", title: "Persona", test: (s) => /^persona_/.test(s) },
  { id: "customers", title: "Customers", test: (s) => s === "known_customers" },
  { id: "competitors", title: "Competitors", cards: "competitor", cardLabel: "Competitor", test: (s) => /^competitor_\d+_/.test(s) },
  { id: "lookalikes", title: "Lookalikes", cards: "lookalike", cardLabel: "Lookalike", test: (s) => /^lookalike_\d+_/.test(s) },
  { id: "images", title: "Images and logo", test: (s) => /^(logo|image_\d+)_url$/.test(s) },
  { id: "other", title: "Other", test: () => true },
];
const humanize = (slot) => slot.replace(/_url$/, "").replace(/_/g, " ").replace(/^./, (c) => c.toUpperCase());
const isUrlSlot = (slot) => /(_url|_photo|_linkedin)$/.test(slot);

function labelOf(slot) {
  if (LABELS[slot]) return LABELS[slot];
  const match = /^(?:competitor|lookalike)_\d+_(.+)$/.exec(slot);
  return match ? PART_LABELS[match[1]] ?? humanize(match[1]) : humanize(slot);
}

// ---------- login ----------

function showLogin(message = "") {
  $("shell").hidden = true;
  $("login").hidden = false;
  $("login-error").textContent = message;
  $("login-key").value = "";
  $("login-key").focus();
}

$("login-form").addEventListener("submit", (event) => {
  event.preventDefault();
  const value = $("login-key").value.trim();
  if (!value) return;
  sessionStorage.setItem(KEY_STORAGE, value);
  $("login-error").textContent = "";
  start();
});

function logout(message = "") {
  sessionStorage.removeItem(KEY_STORAGE);
  stopPolling();
  state.selected = null;
  state.ws = null;
  state.jobs = [];
  state.chats.clear();
  clearCaptures();
  $("workspace").replaceChildren();
  showLogin(message);
}
$("logout").addEventListener("click", () => logout());

// ---------- sidebar: list of pages ----------

const rowNodes = new Map(); // job id -> { btn, avatar, domain, dot, label, date }

function toneOf(text) {
  let sum = 0;
  for (const char of text) sum += char.charCodeAt(0);
  return sum % 6;
}

function makeRow(job) {
  const node = {
    avatar: h("span", { class: "avatar", "aria-hidden": "true" }),
    domain: h("span", { class: "row-domain" }),
    dot: h("span", { class: "dot", "aria-hidden": "true" }),
    label: h("span"),
    date: h("span"),
    cost: h("span", { class: "row-cost", hidden: true }),
  };
  node.btn = h("button", { type: "button", class: "row", onclick: () => select(job.id) },
    node.avatar,
    h("span", { class: "row-main" }, node.domain, h("span", { class: "row-sub" }, node.dot, node.label, h("span", { "aria-hidden": "true" }, "·"), node.date, node.cost)));
  return node;
}

function paintRow(node, job) {
  node.avatar.textContent = (job.domain ?? "?").charAt(0);
  node.avatar.className = `avatar tone-${toneOf(job.domain ?? "")}`;
  node.domain.textContent = job.domain ?? "";
  node.dot.className = `dot ${statusKind(job.status)}`;
  node.label.textContent = STATUS_LABELS[job.status] ?? job.status;
  node.date.textContent = ago(job.created_at);
  const cost = money(job.usage?.total_cost);
  const shown = !!cost && job.usage.total_cost > 0;
  node.cost.hidden = !shown;
  node.cost.textContent = shown ? `${cost}${job.usage.cost_complete === false ? "+" : ""}` : "";
  node.btn.setAttribute("aria-current", String(job.id === state.selected));
  node.btn.setAttribute("aria-label", `${job.domain}, ${STATUS_LABELS[job.status] ?? job.status}, ${ago(job.created_at)}`);
}

function renderList() {
  const list = $("list");
  const query = state.filter.trim().toLowerCase();
  const shown = state.jobs.filter((job) => !query || (job.domain ?? "").toLowerCase().includes(query));
  const nodes = [];
  for (const job of shown) {
    if (!rowNodes.has(job.id)) rowNodes.set(job.id, makeRow(job));
    const node = rowNodes.get(job.id);
    paintRow(node, job);
    nodes.push(node.btn);
  }
  if (!shown.length) {
    nodes.push(state.loading
      ? h("div", { class: "skel-wrap" }, [0, 1, 2, 3].map(() => h("div", { class: "skel-row skeleton" })))
      : h("div", { class: "list-empty" },
        h("strong", {}, state.jobs.length ? "No results" : "No pages yet"),
        h("span", {}, state.jobs.length ? "No domain matches this search." : "Click “New page” to generate the first one.")));
  }
  const same = nodes.length === list.children.length && nodes.every((node, i) => list.children[i] === node);
  if (!same) list.replaceChildren(...nodes);
  const total = state.jobs.reduce((sum, job) => sum + (Number.isFinite(job.usage?.total_cost) ? job.usage.total_cost : 0), 0);
  $("list-count").textContent = state.jobs.length ? `${plural(state.jobs.length, "page")}${total > 0 ? ` · ${money(total)} total` : ""}` : "";
}

async function refreshList() {
  state.jobs = await api("GET", "");
  state.loading = false;
  renderList();
}

$("search").addEventListener("input", (event) => { state.filter = event.target.value; renderList(); });
$("search").addEventListener("keydown", (event) => {
  if (event.key === "Escape") { event.target.value = ""; state.filter = ""; renderList(); event.target.blur(); }
});

document.addEventListener("keydown", (event) => {
  if ($("shell").hidden || document.querySelector("dialog[open]")) return;
  const typing = /^(INPUT|TEXTAREA|SELECT)$/.test(event.target.tagName) || event.target.isContentEditable;
  if ((event.key === "/" && !typing && !event.metaKey && !event.ctrlKey) || ((event.metaKey || event.ctrlKey) && event.key.toLowerCase() === "k")) {
    event.preventDefault();
    if (state.selected && window.matchMedia("(max-width: 759px)").matches) showList();
    $("search").focus();
    $("search").select();
  }
});

// ---------- creation dialog ----------

const dialog = $("create-dialog");

function openCreate(domain = "") {
  $("create-form").reset();
  $("create-error").textContent = "";
  $("create-domain").value = domain;
  $("create-note").hidden = !domain;
  $("create-note").textContent = domain ? `A new page will be generated for ${domain}. The old one is kept.` : "";
  $("create-submit").disabled = false;
  $("create-submit").textContent = "Generate page";
  dialog.showModal();
  $("create-domain").focus();
}

function pickedFile() {
  const file = $("create-file").files?.[0];
  if (!file) return null;
  if (!["image/jpeg", "image/png", "image/webp"].includes(file.type)) throw new Error("The screenshot must be a JPEG, PNG or WebP image.");
  if (file.size > MAX_SCREENSHOT_BYTES) throw new Error("The screenshot is larger than 8 MB.");
  return file;
}

const toDataUrl = (file) => new Promise((resolve, reject) => {
  const reader = new FileReader();
  reader.onload = () => resolve(reader.result);
  reader.onerror = () => reject(new Error("Could not read the screenshot."));
  reader.readAsDataURL(file);
});

$("create-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const error = $("create-error");
  const submit = $("create-submit");
  error.textContent = "";
  const domain = $("create-domain").value.trim();
  if (!domain) { error.textContent = "Enter the company domain."; $("create-domain").focus(); return; }
  submit.disabled = true;
  submit.textContent = "Creating…";
  try {
    const file = pickedFile();
    const body = {
      domain,
      language: $("create-form").elements.language.value,
      style: $("create-form").elements.style.value,
    };
    const photos = Number.parseInt($("create-photos").value, 10);
    body.max_images = Number.isFinite(photos) ? Math.min(10, Math.max(0, photos)) : 10;
    const posting = $("create-posting").value.trim();
    if (posting) body.job_posting_url = posting;
    if (file) body.screenshot_data_url = await toDataUrl(file);
    const created = await api("POST", "", body);
    dialog.close();
    await refreshList();
    select(created.id);
    toast(`Generation started for ${domain}`);
  } catch (failure) {
    if (failure.message !== "auth") error.textContent = failure.message;
    submit.disabled = false;
    submit.textContent = "Generate page";
  }
});
$("new-page").addEventListener("click", () => openCreate());
$("create-close").addEventListener("click", () => dialog.close());
$("create-cancel").addEventListener("click", () => dialog.close());
dialog.addEventListener("click", (event) => { if (event.target === dialog) dialog.close(); });

// ---------- captures (each costs a ScreenshotOne credit: loaded once, refreshed only on click) ----------

const captureKey = (jobId, side) => `${jobId}/${side}`;

function clearCaptures() {
  for (const entry of state.captures.values()) if (entry.url) URL.revokeObjectURL(entry.url);
  state.captures.clear();
}

// The endpoint needs the admin key header, which an <img src> cannot send: fetch it and show a blob URL.
// The server keeps each capture, so opening a page again costs nothing.
async function loadCapture(jobId, side, refresh = false) {
  const key = captureKey(jobId, side);
  const known = state.captures.get(key);
  if (known?.busy || (!refresh && (known?.url || known?.error))) { paintCapture(jobId, side); return; }
  const entry = known ?? { url: null, busy: false, error: null, takenAt: null };
  entry.busy = true;
  entry.error = null;
  state.captures.set(key, entry);
  paintCapture(jobId, side);
  try {
    const response = await fetch(`/api/landing/${jobId}/capture/${side}${refresh ? "?refresh=true" : ""}`, { headers: { "X-Admin-Key": getKey() ?? "" } });
    if (response.status === 401) { logout("Key rejected."); return; }
    if (!response.ok) {
      const data = await response.json().catch(() => ({}));
      throw new Error(typeof data.detail === "string" && data.detail ? data.detail : `Error ${response.status}`);
    }
    const url = URL.createObjectURL(await response.blob());
    if (entry.url) URL.revokeObjectURL(entry.url);
    entry.url = url;
    entry.takenAt = response.headers.get("X-Captured-At") || (refresh ? new Date().toISOString() : null);
  } catch (error) {
    entry.error = error.message || "Screenshot failed.";
  }
  entry.busy = false;
  paintCapture(jobId, side);
}

// Updates the existing nodes of the original pane; the <img> is only touched when its blob changes.
function paintCapture(jobId, side) {
  const ws = state.ws;
  if (!ws || ws.jobId !== jobId || side !== "original") return;
  const pane = ws.panes.original;
  const entry = state.captures.get(captureKey(jobId, side));
  pane.loading.hidden = !(entry?.busy && !entry.url);
  pane.loadingText.textContent = "Capturing… (10 to 40 seconds the first time)";
  pane.failure.hidden = !(entry?.error && !entry.busy);
  pane.failureText.textContent = entry?.error ?? "";
  pane.img.hidden = !entry?.url;
  if (entry?.url && pane.img.getAttribute("src") !== entry.url) pane.img.setAttribute("src", entry.url);
  pane.refresh.hidden = !entry?.url && !entry?.error;
  pane.refresh.disabled = !!entry?.busy;
  pane.refresh.textContent = entry?.busy ? "Capturing…" : entry?.url ? "Refresh (1 credit)" : "Retry";
  pane.time.textContent = entry?.url ? (entry.takenAt ? `captured ${ago(entry.takenAt)}` : "saved screenshot") : "";
}

function makePane(side, label) {
  const pane = {
    time: h("span", { class: "muted small" }),
    refresh: h("button", { type: "button", class: "btn btn-small", onclick: () => loadCapture(state.ws.jobId, side, true) }),
    spinner: h("span", { class: "spinner", "aria-hidden": "true" }),
    loadingText: h("span"),
    failureText: h("p", { class: "form-error" }),
    img: h("img", { class: "shot", alt: "Screenshot of the original site", hidden: true }),
  };
  pane.loading = h("div", { class: "pane-state skeleton", "aria-live": "polite" }, pane.spinner, pane.loadingText);
  pane.failure = h("div", { class: "pane-state", hidden: true }, pane.failureText);
  pane.el = h("div", { class: "pane", "data-side": side },
    h("div", { class: "pane-head" },
      h("div", { class: "pane-title" }, h("strong", {}, label), pane.time),
      pane.refresh),
    h("div", { class: "pane-body" }, pane.loading, pane.failure, pane.img));
  return pane;
}

// ---------- generated pane: a live iframe of the published page (no screenshot, no credit) ----------
// One iframe element for the life of the workspace. It is only ever re-pointed (new ?v=) when the page becomes ready,
// the template version changes, an autosave succeeded, or the admin clicks Reload. Polling alone never reloads it.

const isPageUrl = (url) => isHttps(url) || /^http:\/\/localhost/.test(url ?? "");

function makeLivePane(ws) {
  const live = { src: null, version: undefined, stamp: 0, loads: 0, debounce: null, overlayTimer: null };
  live.frame = h("iframe", { class: "live-frame", title: "Generated page, live preview", sandbox: "allow-scripts allow-popups allow-popups-to-escape-sandbox", referrerpolicy: "no-referrer", loading: "eager", hidden: true });
  live.spinner = h("span", { class: "spinner", "aria-hidden": "true" });
  live.overlay = h("div", { class: "live-overlay", "aria-live": "polite", hidden: true }, h("span", { class: "live-pill" }, live.spinner, "Loading…"));
  live.waiting = h("div", { class: "pane-state" }, h("span", {}, "The preview will be available once the page is ready."));
  live.reload = h("button", { type: "button", class: "btn btn-small", disabled: true, onclick: () => reloadLive(ws) }, "Reload");
  live.frame.addEventListener("load", () => { if (live.src) hideLiveOverlay(live); });
  const el = h("div", { class: "pane", "data-side": "generated" },
    h("div", { class: "pane-head" },
      h("div", { class: "pane-title" }, h("strong", {}, "Generated page")),
      live.reload),
    h("div", { class: "pane-body is-live" }, live.waiting, live.frame, live.overlay),
    h("p", { class: "pane-foot muted small" }, "Live preview. Changes can take a few seconds to appear."));
  ws.live = live;
  return el;
}

function hideLiveOverlay(live) {
  clearTimeout(live.overlayTimer);
  live.overlay.hidden = true;
}

function reloadLive(ws) {
  const live = ws.live;
  const url = ws.job?.page_url;
  if (!live || ws.job?.status !== "ready" || !isPageUrl(url)) return;
  clearTimeout(live.debounce);
  live.stamp = Math.max(Date.now(), live.stamp + 1);
  live.src = `${url}?v=${live.stamp}`;
  live.version = ws.job.template?.version ?? null;
  live.loads += 1;
  live.overlay.hidden = false;
  clearTimeout(live.overlayTimer);
  live.overlayTimer = setTimeout(() => hideLiveOverlay(live), LIVE_LOADING_MAX_MS);
  live.frame.hidden = false;
  live.waiting.hidden = true;
  live.frame.setAttribute("src", live.src);
}

// Called on each poll: only a first ready state or a new template version reloads.
function syncLive(ws, job) {
  const live = ws.live;
  const ready = job.status === "ready" && isPageUrl(job.page_url);
  live.reload.disabled = !ready;
  if (!ready) {
    if (!live.src) { live.waiting.hidden = false; live.frame.hidden = true; }
    return;
  }
  const version = job.template?.version ?? null;
  if (!live.src || version !== live.version) reloadLive(ws);
}

function scheduleLiveReload(jobId) {
  const ws = state.ws;
  if (!ws || ws.jobId !== jobId || !ws.live) return;
  clearTimeout(ws.live.debounce);
  ws.live.debounce = setTimeout(() => { if (state.ws === ws) reloadLive(ws); }, LIVE_RELOAD_DEBOUNCE_MS);
}

// ---------- workspace ----------

function showList() {
  $("shell").dataset.view = "list";
  state.selected = null;
  state.ws = null;
  history.replaceState(null, "", location.pathname);
  renderEmptyWorkspace();
  renderList();
}

function renderEmptyWorkspace() {
  $("workspace").replaceChildren(h("div", { class: "ws-empty" },
    h("div", { class: "illus", "aria-hidden": "true" }, h("i"), h("i")),
    h("h2", {}, state.jobs.length ? "Pick a page" : "Generate your first page"),
    h("p", { class: "muted" }, state.jobs.length
      ? "Select a company in the list to compare its site with the generated page, edit the content or retouch the style."
      : "Enter a company domain: the agents capture its site, research its context and prepare a proposal page."),
    h("button", { type: "button", class: "btn btn-primary", onclick: () => openCreate() }, "New page")));
}

function select(jobId) {
  if (state.ws?.jobId === jobId) { $("shell").dataset.view = "page"; return; }
  flushAll();
  state.selected = jobId;
  history.replaceState(null, "", `#${jobId}`);
  $("shell").dataset.view = "page";
  const known = state.jobs.find((job) => job.id === jobId);
  buildWorkspace(jobId, known);
  renderList();
  refreshDetail();
}

function buildWorkspace(jobId, job) {
  const ws = { jobId, job: null, fields: new Map(), fieldsBuilt: false, sections: [] };
  state.ws = ws;
  ws.title = h("h1", { class: "ws-title" }, job?.domain ?? "");
  ws.pill = h("span", { class: "pill" });
  ws.pillDot = h("span", { class: "dot", "aria-hidden": "true" });
  ws.pillText = h("span");
  ws.pill.append(ws.pillDot, ws.pillText);
  ws.cost = h("span", { class: "cost-chip", hidden: true });
  ws.meta = h("p", { class: "ws-meta" });
  ws.copy = h("button", { type: "button", class: "btn", onclick: copyLink }, "Copy link");
  ws.open = h("a", { class: "btn btn-primary", target: "_blank", rel: "noopener noreferrer" }, "Open page");
  ws.openOriginal = h("a", { class: "btn", target: "_blank", rel: "noopener noreferrer" }, "Open original");
  ws.recreate = h("button", { type: "button", class: "btn", onclick: () => openCreate(ws.job?.domain ?? job?.domain ?? "") }, "Recreate");
  const head = h("header", { class: "ws-head" },
    h("button", { type: "button", class: "btn btn-quiet btn-small back-btn", onclick: showList }, "‹ Pages"),
    h("div", { class: "ws-id" }, h("div", { class: "ws-title-row" }, ws.title, ws.pill, ws.cost), ws.meta),
    h("div", { class: "actions" }, ws.copy, ws.open, ws.openOriginal, ws.recreate));

  // Banner: progress stepper, retouch notice or failure, one visible at a time.
  ws.steps = STEPS.map(([status, label], i) => {
    const dot = h("span", { class: "step-dot", "aria-hidden": "true" }, String(i + 1));
    return { status, dot, el: h("li", { class: "step" }, dot, h("span", { class: "step-label" }, label)) };
  });
  ws.stepList = h("ol", { class: "steps", "aria-label": "Progress" }, ws.steps.map((step) => step.el));
  ws.retouchNote = h("p", { class: "muted", hidden: true }, h("span", { class: "spinner", "aria-hidden": "true" }), " The agent is retouching the page…");
  ws.errorText = h("p");
  ws.alert = h("div", { class: "alert", role: "alert", hidden: true },
    h("div", {}, h("strong", {}, "Generation failed"), ws.errorText),
    h("button", { type: "button", class: "btn", onclick: () => openCreate(ws.job?.domain ?? "") }, "Recreate"));
  ws.banner = h("div", { class: "banner", "aria-live": "polite", hidden: true }, ws.stepList, ws.retouchNote, ws.alert);

  ws.panes = { original: makePane("original", "Original site") };
  const viewRadios = [["generated", "Generated"], ["original", "Original"]].map(([value, label]) =>
    h("label", {}, h("input", { type: "radio", name: "view", value, checked: state.view === value, onchange: () => { state.view = value; ws.paneGrid.dataset.view = value; } }), h("span", {}, label)));
  ws.paneGrid = h("div", { class: "panes", "data-view": state.view }, makeLivePane(ws), ws.panes.original.el);
  const compare = h("section", { class: "compare", "aria-label": "Comparison" },
    h("div", { class: "compare-bar" }, h("h2", {}, "Comparison"), h("div", { class: "segmented", role: "radiogroup", "aria-label": "View" }, viewRadios)),
    ws.paneGrid);

  buildSide(ws);
  const split = h("div", { class: "split" }, compare, ws.side);
  $("workspace").replaceChildren(head, ws.banner, split);
  if (job) { ws.job = job; updateHeader(job); }
  ws.headObserver?.disconnect();
  ws.headObserver = new ResizeObserver(() => document.documentElement.style.setProperty("--head-live", `${head.offsetHeight}px`));
  ws.headObserver.observe(head);
  loadCapture(jobId, "original");
  paintCapture(jobId, "original");
}

async function copyLink() {
  const url = state.ws?.job?.page_url;
  if (!isHttps(url) && !/^http:\/\/localhost/.test(url ?? "")) { toast("The link is not available yet.", true); return; }
  try {
    await navigator.clipboard.writeText(url);
  } catch {
    toast("Could not copy: open the page and copy the address from the browser.", true);
    return;
  }
  const button = state.ws.copy;
  button.textContent = "Copied";
  toast("Link copied");
  setTimeout(() => { if (button.isConnected) button.textContent = "Copy link"; }, 1600);
}

function updateHeader(job) {
  const ws = state.ws;
  ws.title.textContent = job.domain ?? "";
  ws.pill.className = `pill ${statusKind(job.status)}`;
  ws.pillDot.className = `dot ${statusKind(job.status)}`;
  ws.pillText.textContent = STATUS_LABELS[job.status] ?? job.status;
  paintCost(ws, job.usage);
  const parts = [];
  if (job.template) parts.push(`template v${job.template.version} · ${String(job.template.model ?? "").replace(/^[^/]+\//, "")}`);
  else if (job.template === null) parts.push("no template yet");
  parts.push(`created ${ago(job.created_at)}`);
  ws.meta.textContent = parts.join(" · ");
  const ready = job.status === "ready";
  const pageUrl = job.page_url;
  ws.open.hidden = !ready || !(isHttps(pageUrl) || /^http:\/\/localhost/.test(pageUrl ?? ""));
  if (!ws.open.hidden) ws.open.setAttribute("href", pageUrl);
  ws.copy.disabled = !ready;
  ws.openOriginal.setAttribute("href", `https://${job.domain}`);
  ws.openOriginal.hidden = !isHttps(`https://${job.domain}`);
}

function paintCost(ws, usage) {
  const shown = hasUsage(usage) && money(usage.total_cost) !== "";
  ws.cost.hidden = !shown;
  if (!shown) { ws.cost.textContent = ""; ws.cost.removeAttribute("title"); return; }
  const complete = usage.cost_complete !== false;
  ws.cost.textContent = `${money(usage.total_cost)}${complete ? "" : "+"}`;
  const tokens = `${count(usage.input_tokens)} tokens in, ${count(usage.output_tokens)} out.`;
  ws.cost.setAttribute("title", complete ? tokens : `${tokens} Some calls did not report a cost, so the real total is higher.`);
}

function updateBanner(job) {
  const ws = state.ws;
  const failed = job.status === "failed";
  const retouching = job.status === "coding" && !!job.template;
  const running = IN_PROGRESS.includes(job.status) && !retouching;
  ws.banner.hidden = !(failed || retouching || running);
  ws.alert.hidden = !failed;
  ws.errorText.textContent = job.error || "An error occurred during generation.";
  ws.retouchNote.hidden = !retouching;
  ws.stepList.hidden = !running;
  const current = Math.max(0, ws.steps.findIndex((step) => step.status === job.status));
  ws.steps.forEach((step, i) => {
    step.el.classList.toggle("is-done", i < current);
    step.el.classList.toggle("is-current", i === current);
    step.el.setAttribute("aria-current", String(i === current));
    step.dot.textContent = i < current ? "✓" : String(i + 1);
  });
}

// ---------- side panel: tabs ----------

function buildSide(ws) {
  const tabDefs = [["content", "Content"], ["agent", "Agent"], ["usage", "Usage"]];
  ws.tabs = {};
  ws.panels = {};
  const tablist = h("div", { class: "tabs", role: "tablist", "aria-label": "Side panel", onkeydown: (event) => {
    const order = tabDefs.map(([id]) => id);
    const at = order.indexOf(state.tab);
    const next = { ArrowRight: order[(at + 1) % order.length], ArrowLeft: order[(at + order.length - 1) % order.length], Home: order[0], End: order[order.length - 1] }[event.key];
    if (!next) return;
    event.preventDefault();
    setTab(next, true);
  } });
  for (const [id, label] of tabDefs) {
    ws.tabs[id] = h("button", { type: "button", class: "tab", role: "tab", id: `tab-${id}`, "aria-controls": `panel-${id}`, onclick: () => setTab(id) }, label);
    tablist.append(ws.tabs[id]);
  }
  buildContentPanel(ws);
  buildAgentPanel(ws);
  buildUsagePanel(ws);
  ws.side = h("aside", { class: "side" }, tablist, ws.panels.content, ws.panels.agent, ws.panels.usage);
  setTab(state.tab);
}

function setTab(id, focus = false) {
  state.tab = id;
  const ws = state.ws;
  for (const [name, tab] of Object.entries(ws.tabs)) {
    tab.setAttribute("aria-selected", String(name === id));
    tab.setAttribute("tabindex", name === id ? "0" : "-1");
    ws.panels[name].hidden = name !== id;
  }
  if (focus) ws.tabs[id].focus();
  if (id === "content") for (const field of ws.fields.values()) autosize(field.input);
}

// ---------- usage tab: what this page cost ----------

function buildUsagePanel(ws) {
  ws.usageBody = h("div", { class: "usage-body" });
  ws.usageSignature = null;
  ws.panels.usage = h("div", { class: "tabpanel", role: "tabpanel", id: "panel-usage", "aria-labelledby": "tab-usage" },
    h("div", { class: "scroll" }, ws.usageBody));
}

const numCell = (value) => h("td", { class: "num" }, value ? count(value) : "–");

// Rebuilt only when the data (or a relative time) changes. The tab holds nothing editable, so nothing is lost.
function renderUsage(ws, usage) {
  const entries = [...(usage?.entries ?? [])].sort((a, b) => String(b.at ?? "").localeCompare(String(a.at ?? "")));
  const signature = JSON.stringify([usage, entries.map((e) => ago(e.at))]);
  if (signature === ws.usageSignature) return;
  ws.usageSignature = signature;
  if (!hasUsage(usage) || !entries.length) {
    ws.usageBody.replaceChildren(h("p", { class: "usage-empty muted" }, "No usage recorded for this page yet."));
    return;
  }
  const rows = entries.map((entry) => {
    const units = entry.step === "capture" ? plural(entry.units ?? 0, "screenshot") : entry.step === "contacts" ? plural(entry.units ?? 0, "Apollo lookup") : entry.step === "image_search" ? plural(entry.units ?? 0, "image tool call") : "";
    const detail = modelName(entry.model) || units;
    return h("tr", {},
      h("td", {}, h("span", { class: "usage-step" }, STEP_NAMES[entry.step] ?? String(entry.step ?? "Other")), detail ? h("span", { class: "usage-sub" }, detail) : ""),
      numCell(entry.input_tokens), numCell(entry.output_tokens),
      h("td", { class: "num" }, money(entry.cost) || "–"),
      h("td", { class: "when" }, ago(entry.at)));
  });
  const complete = usage.cost_complete !== false;
  const table = h("table", { class: "usage-table" },
    h("thead", {}, h("tr", {}, h("th", { scope: "col" }, "Step"), h("th", { scope: "col", class: "num" }, "In"), h("th", { scope: "col", class: "num" }, "Out"), h("th", { scope: "col", class: "num" }, "Cost"), h("th", { scope: "col" }, "When"))),
    h("tbody", {}, rows),
    h("tfoot", {}, h("tr", {}, h("th", { scope: "row" }, "Total"), numCell(usage.input_tokens), numCell(usage.output_tokens),
      h("td", { class: "num" }, `${money(usage.total_cost) || "$0.00"}${complete ? "" : "+"}`), h("td", {}))));
  const counts = [usage.captures > 0 ? plural(usage.captures, "screenshot") : "", usage.contact_lookups > 0 ? plural(usage.contact_lookups, "Apollo lookup") : ""].filter(Boolean).join(", ");
  ws.usageBody.replaceChildren(
    h("div", { class: "usage-scroll" }, table),
    h("p", { class: "usage-note muted small" }, "Screenshot captures and Apollo lookups use plan credits and are not included in the dollar total.", counts ? h("strong", {}, ` ${counts}.`) : ""),
    complete ? "" : h("p", { class: "usage-note muted small" }, "Some calls did not report a cost, so the total is a lower bound."));
}

// ---------- content tab: autosaving fields ----------

function buildContentPanel(ws) {
  ws.filterInput = h("input", { class: "input", type: "search", placeholder: "Filter fields", "aria-label": "Filter fields", autocomplete: "off",
    oninput: () => applyFilter(ws.filterInput.value) });
  ws.contentBody = h("div", { class: "content-body" },
    [0, 1, 2].map(() => h("div", { class: "skel-row skeleton" })));
  ws.panels.content = h("div", { class: "tabpanel", role: "tabpanel", id: "panel-content", "aria-labelledby": "tab-content" },
    h("div", { class: "content-tools" }, ws.filterInput),
    h("div", { class: "scroll" }, ws.contentBody));
}

function buildFields(ws, rows) {
  const slots = state.meta.slots;
  const grouped = new Map(GROUPS.map((group) => [group.id, []]));
  for (const item of slots) grouped.get(GROUPS.find((group) => group.test(item.slot)).id).push(item);
  const sections = [];
  for (const group of GROUPS) {
    const items = grouped.get(group.id);
    if (!items.length) continue;
    const body = h("div", { class: "section-body" });
    const count = h("span", { class: "section-count" });
    const details = h("details", { class: "section", open: !!group.open }, h("summary", {}, group.title, count), body);
    details.addEventListener("toggle", () => { if (details.open) for (const field of ws.fields.values()) autosize(field.input); });
    const section = { group, details, body, count, fields: [], cards: [] };
    if (group.cards) {
      const cards = new Map();
      for (const item of items) {
        const [, n] = new RegExp(`^${group.cards}_(\\d+)_`).exec(item.slot);
        if (!cards.has(n)) cards.set(n, []);
        cards.get(n).push(item);
      }
      const holder = h("div", { class: "cards" });
      for (const [n, cardItems] of cards) holder.append(buildCard(ws, section, group, n, cardItems));
      body.append(holder);
    } else {
      for (const item of items) {
        if (/^(logo|image_\d+)_url$/.test(item.slot)) body.append(buildImageField(ws, section, item));
        else body.append(addField(ws, section, item).el);
      }
    }
    sections.push(section);
  }
  ws.sections = sections;
  ws.contentBody.replaceChildren(...sections.map((section) => section.details));
  ws.fieldsBuilt = true;
  for (const section of sections) updateSectionCount(section);
}

function buildCard(ws, section, group, n, items) {
  const title = h("span", { class: "card-name" });
  const card = { el: h("div", { class: "subcard" }), fields: [] };
  card.el.append(h("h3", {}, `${group.cardLabel} ${n}`, title));
  const plain = items.filter((item) => !/_contact_/.test(item.slot));
  const contact = items.filter((item) => /_contact_/.test(item.slot));
  for (const item of plain) {
    const field = addField(ws, section, item);
    card.fields.push(field);
    if (/_name$/.test(item.slot)) field.listeners.push((value) => { title.textContent = value ? ` · ${value}` : ""; });
    card.el.append(field.el);
  }
  if (contact.length) {
    const photo = h("img", { alt: "", referrerpolicy: "no-referrer", hidden: true });
    const initial = h("span", { "aria-hidden": "true" }, "?");
    const thumb = h("span", { class: "thumb round" }, initial, photo);
    photo.addEventListener("error", () => { photo.hidden = true; initial.hidden = false; });
    const heading = h("strong", {}, "Contact");
    const block = h("div", { class: "contact" }, h("div", { class: "contact-head" }, thumb, heading));
    for (const item of contact) {
      const field = addField(ws, section, item);
      card.fields.push(field);
      if (/_contact_name$/.test(item.slot)) field.listeners.push((value) => { heading.textContent = value || "Contact"; initial.textContent = (value || "?").charAt(0).toUpperCase(); });
      if (/_contact_photo$/.test(item.slot)) field.listeners.push((value) => {
        const ok = isHttps(value);
        photo.hidden = !ok;
        initial.hidden = ok;
        if (ok && photo.getAttribute("src") !== value) photo.setAttribute("src", value);
      });
      block.append(field.el);
    }
    card.el.append(block);
  }
  section.cards.push(card);
  return card.el;
}

function buildImageField(ws, section, item) {
  const field = addField(ws, section, item);
  const img = h("img", { alt: "", referrerpolicy: "no-referrer", loading: "lazy", hidden: true });
  const empty = h("span", {}, "None");
  const thumb = h("span", { class: "thumb wide" }, empty, img);
  img.addEventListener("error", () => { img.hidden = true; empty.hidden = false; empty.textContent = "Unreadable"; });
  field.listeners.push((value) => {
    const ok = isHttps(value);
    img.hidden = !ok;
    empty.hidden = ok;
    empty.textContent = "None";
    if (ok && img.getAttribute("src") !== value) img.setAttribute("src", value);
  });
  field.empty = "Empty: this block is hidden on the page";
  field.note = h("p", { class: "muted img-note", hidden: true });
  return h("div", { class: "imgfield" }, thumb, h("div", { class: "imgfield-main" }, field.el, field.note));
}

function addField(ws, section, { slot, limit }) {
  const url = isUrlSlot(slot);
  const input = url
    ? h("input", { class: "input", type: "text", inputmode: "url", autocomplete: "off", spellcheck: "false", placeholder: "https://…" })
    : h("textarea", { class: "input", rows: "1", spellcheck: "true" });
  const fieldId = `f-${slot}`;
  input.id = fieldId;
  const label = labelOf(slot);
  const field = {
    slot, limit, input, label, section, jobId: ws.jobId,
    saved: "", timer: null, inflight: false, again: false, savedAt: 0, signature: "", listeners: [], empty: "Empty: this block is hidden on the page",
    status: h("span", { class: "save-state", "aria-live": "polite" }),
    counter: h("span", { class: "counter", hidden: true }),
    hint: h("span", { class: "empty-hint" }),
    sources: h("div", { class: "sources-host" }),
  };
  field.el = h("div", { class: "field", "data-slot": slot },
    h("div", { class: "field-top" }, h("label", { class: "field-label", for: fieldId }, label), field.status),
    input,
    h("div", { class: "field-foot" }, field.hint, field.counter),
    field.sources);
  input.addEventListener("input", () => { refreshFieldUi(field); autosize(input); scheduleSave(field); });
  input.addEventListener("focus", () => refreshFieldUi(field));
  input.addEventListener("blur", () => { refreshFieldUi(field); saveNow(field); });
  ws.fields.set(slot, field);
  section.fields.push(field);
  return field;
}

function refreshFieldUi(field) {
  const length = field.input.value.length;
  const focused = document.activeElement === field.input;
  const over = length > field.limit;
  field.counter.hidden = !(focused || over || length > field.limit * 0.8);
  field.counter.textContent = `${length} / ${field.limit}`;
  field.counter.classList.toggle("is-over", over);
  field.input.classList.toggle("is-over", over);
  field.hint.textContent = field.input.value.trim() ? "" : field.empty;
  for (const listener of field.listeners) listener(field.input.value.trim());
  updateSectionCount(field.section);
}

function updateSectionCount(section) {
  const filled = section.fields.filter((field) => field.input.value.trim()).length;
  section.count.textContent = `${filled} / ${section.fields.length}`;
}

function setSaveState(field, kind, text = "") {
  field.status.className = `save-state${kind === "ok" ? " is-ok" : kind === "err" ? " is-err" : ""}`;
  field.status.replaceChildren();
  if (kind === "saving") field.status.append(h("span", { class: "spinner", "aria-hidden": "true" }), "Saving…");
  else if (kind === "ok") field.status.append("✓ Saved");
  else if (kind === "err") field.status.append(text, " ", h("button", { type: "button", class: "link-btn", onclick: () => saveNow(field) }, "Retry"));
}

function scheduleSave(field) {
  clearTimeout(field.timer);
  field.timer = setTimeout(() => saveNow(field), SAVE_DELAY_MS);
}

function flushAll() {
  for (const field of state.ws?.fields.values() ?? []) if (field.timer) saveNow(field);
}

async function saveNow(field) {
  clearTimeout(field.timer);
  field.timer = null;
  const value = field.input.value.trim();
  if (value === field.saved) { if (field.status.classList.contains("is-err")) setSaveState(field, "idle"); return; }
  if (value.length > field.limit) { setSaveState(field, "err", `Too long: ${field.limit} characters max.`); return; }
  if (field.inflight) { field.again = true; return; }
  field.inflight = true;
  setSaveState(field, "saving");
  try {
    await api("PATCH", `/${field.jobId}/content`, { slot: field.slot, value });
    field.saved = value;
    field.savedAt = Date.now();
    setSaveState(field, "ok");
    clearTimeout(field.okTimer);
    field.okTimer = setTimeout(() => { if (field.status.classList.contains("is-ok")) setSaveState(field, "idle"); }, 2500);
    scheduleLiveReload(field.jobId);
  } catch (error) {
    if (error.message !== "auth") setSaveState(field, "err", error.message);
    toast(`${field.label} : ${error.message}`, true);
  }
  field.inflight = false;
  if (field.again || field.input.value.trim() !== field.saved) {
    field.again = false;
    if (field.status.classList.contains("is-err")) return; // a failed value is retried by hand, not in a loop
    scheduleSave(field);
  }
}

const KIND_LABELS = { fact: ["fact", "is-ok"], hypothesis: ["hypothesis", "is-hyp"] };
const CONFIDENCE_LABELS = { high: ["high confidence", "is-ok"], medium: ["medium confidence", "is-hyp"], low: ["low confidence", "is-low"] };

function sourcesBlock(row) {
  if (!row?.value) return null;
  const urls = (row.source_urls ?? []).filter(isHttps);
  const badges = row.research_model === "admin"
    ? [h("span", { class: "badge is-hand" }, "edited by hand")]
    : [KIND_LABELS[row.kind], CONFIDENCE_LABELS[row.confidence]].filter(Boolean).map(([text, tone]) => h("span", { class: `badge ${tone}` }, text));
  if (!badges.length && !urls.length && !row.evidence_quote) return null;
  return h("details", { class: "sources" },
    h("summary", {}, urls.length ? `Sources (${urls.length})` : "Details"),
    h("div", { class: "sources-body" },
      h("div", { class: "badges" }, badges),
      urls.length ? h("ul", {}, urls.slice(0, 5).map((url) => h("li", {}, safeLink(url, url.replace(/^https:\/\/(www\.)?/i, "").slice(0, 70))))) : "",
      row.evidence_quote ? h("q", { class: "muted" }, row.evidence_quote) : ""));
}

// Brings the fields in line with the server. A field being edited, saved or recently saved is left alone.
function syncContent(rows, fetchStartedAt) {
  const ws = state.ws;
  if (!ws.fieldsBuilt) buildFields(ws, rows);
  const bySlot = new Map(rows.map((row) => [row.slot, row]));
  for (const field of ws.fields.values()) {
    const row = bySlot.get(field.slot);
    const serverValue = (row?.value ?? "").trim();
    const busy = document.activeElement === field.input || field.timer || field.inflight || field.input.value.trim() !== field.saved || field.savedAt >= fetchStartedAt;
    if (!busy && (!field.initialised || field.input.value !== serverValue)) {
      field.initialised = true;
      field.input.value = serverValue;
      field.saved = serverValue;
      autosize(field.input);
      refreshFieldUi(field);
    }
    const signature = JSON.stringify([row?.value, row?.kind, row?.confidence, row?.source_urls, row?.evidence_quote, row?.research_model]);
    if (signature !== field.signature) {
      field.signature = signature;
      const open = field.sources.querySelector("details")?.open;
      const block = sourcesBlock(row);
      if (block && open) block.open = true;
      field.sources.replaceChildren(...(block ? [block] : []));
      if (field.note) {
        const text = row?.value && row.research_model !== "admin" ? row.evidence_quote ?? "" : ""; // a replaced image no longer matches its description
        field.note.textContent = text;
        field.note.hidden = !text;
      }
    }
  }
}

function applyFilter(raw) {
  const query = raw.trim().toLowerCase();
  const ws = state.ws;
  for (const field of ws.fields.values()) {
    field.hidden = !!query && !`${field.label} ${field.slot} ${field.input.value}`.toLowerCase().includes(query);
    field.el.hidden = field.hidden;
  }
  for (const section of ws.sections) {
    for (const card of section.cards) card.el.hidden = card.fields.every((field) => field.hidden);
    const none = section.fields.every((field) => field.hidden);
    section.details.hidden = none;
    if (query && !none) section.details.open = true;
  }
  for (const field of ws.fields.values()) autosize(field.input);
}

// ---------- agent tab: chat with the retouch agent ----------

function chatOf(jobId) {
  if (!state.chats.has(jobId)) state.chats.set(jobId, { msgs: [], rendered: 0, seenNote: undefined, seenVersion: undefined, seenError: null, awaiting: null });
  return state.chats.get(jobId);
}

function buildAgentPanel(ws) {
  ws.chatList = h("div", { class: "chat", "aria-live": "polite", "aria-label": "Conversation with the agent" });
  ws.chatEmpty = h("div", { class: "chat-empty" },
    h("strong", {}, "Retouch the style"),
    h("span", {}, "Describe the change you want: the agent builds a new template version and replies here."));
  ws.working = h("div", { class: "msg bot working", hidden: true }, h("span", { class: "spinner", "aria-hidden": "true" }), h("span", {}, "The agent is retouching…"));
  ws.chatScroll = h("div", { class: "scroll" }, ws.chatList);
  ws.chatList.append(ws.chatEmpty);
  ws.instruction = h("textarea", { class: "input", rows: "2", placeholder: "E.g. rounder buttons", "aria-label": "Instruction for the agent",
    oninput: () => { ws.instruction.style.height = "auto"; ws.instruction.style.height = `${Math.min(ws.instruction.scrollHeight + 2, 160)}px`; updateComposer(); },
    onkeydown: (event) => { if (event.key === "Enter" && (event.metaKey || event.ctrlKey)) { event.preventDefault(); sendRetouch(); } } });
  ws.send = h("button", { type: "button", class: "btn btn-primary", onclick: sendRetouch }, "Send");
  const chips = h("div", { class: "chips" }, SUGGESTIONS.map((text) => h("button", { type: "button", class: "chip", onclick: () => {
    ws.instruction.value = text;
    ws.instruction.dispatchEvent(new Event("input"));
    ws.instruction.focus();
  } }, text)));
  ws.composerHint = h("p", { class: "hint" }, "The agent only changes the style (the template). It does not look for images and only uses those already set (logo, image 1, image 2). If it fails, the previous version stays online.");
  ws.panels.agent = h("div", { class: "tabpanel", role: "tabpanel", id: "panel-agent", "aria-labelledby": "tab-agent" },
    ws.chatScroll,
    h("div", { class: "composer" }, chips, h("div", { class: "composer-row" }, ws.instruction, ws.send), ws.composerHint));
}

function pushMsg(jobId, role, text, meta = "") {
  const chat = chatOf(jobId);
  chat.msgs.push({ role, text, meta });
  renderChat();
}

// Append-only: messages already on screen are never rebuilt.
function renderChat() {
  const ws = state.ws;
  if (!ws) return;
  const chat = chatOf(ws.jobId);
  if (chat.msgs.length && ws.chatEmpty.isConnected) ws.chatEmpty.remove();
  const before = chat.rendered;
  if (ws.chatShown !== chat) { ws.chatShown = chat; chat.rendered = 0; ws.chatList.replaceChildren(...(chat.msgs.length ? [] : [ws.chatEmpty])); }
  for (; chat.rendered < chat.msgs.length; chat.rendered++) {
    const msg = chat.msgs[chat.rendered];
    ws.chatList.append(h("div", { class: `msg ${msg.role}` }, msg.text, msg.meta ? h("div", { class: "msg-meta" }, msg.meta) : ""));
  }
  if (ws.working.isConnected) ws.working.remove();
  if (chat.awaiting) ws.chatList.append(ws.working);
  ws.working.hidden = !chat.awaiting;
  if (chat.rendered !== before || chat.awaiting !== ws.chatWasWaiting) ws.chatScroll.scrollTop = ws.chatScroll.scrollHeight;
  ws.chatWasWaiting = chat.awaiting;
}

function updateComposer() {
  const ws = state.ws;
  const chat = chatOf(ws.jobId);
  const ready = ws.job?.status === "ready" && !chat.awaiting;
  ws.send.disabled = !ready || ws.instruction.value.trim().length < 3;
  ws.instruction.disabled = !!ws.job && ws.job.status !== "ready";
  ws.instruction.placeholder = ws.instruction.disabled ? "Available once the page is ready" : "E.g. rounder buttons";
}

async function sendRetouch() {
  const ws = state.ws;
  const chat = chatOf(ws.jobId);
  const instruction = ws.instruction.value.trim();
  if (instruction.length < 3 || ws.job?.status !== "ready" || chat.awaiting) return;
  ws.send.disabled = true;
  try {
    await api("POST", `/${ws.jobId}/retouch`, { instruction });
  } catch (error) {
    if (error.message !== "auth") toast(`Retouch failed: ${error.message}`, true);
    updateComposer();
    return;
  }
  pushMsg(ws.jobId, "me", instruction);
  chat.awaiting = { sentAt: Date.now(), sawRunning: false, baseNote: chat.seenNote, baseVersion: chat.seenVersion, baseError: chat.seenError };
  ws.instruction.value = "";
  ws.instruction.style.height = "auto";
  renderChat();
  updateComposer();
  scheduleNext(true);
  refreshDetail();
}

// Compares the polled job with what this session already showed: a new note or template version is a reply.
function trackAgent(job) {
  const ws = state.ws;
  const chat = chatOf(ws.jobId);
  const version = job.template?.version;
  const note = job.agent_note ?? null;
  const retouchError = typeof job.error === "string" && job.error.startsWith("retouch failed") ? job.error : null;
  if (chat.seenVersion === undefined && !chat.awaiting) {
    // First sight of this page in the session: the stored note is the previous reply, shown as history.
    if (note) pushMsg(ws.jobId, "bot", note, "Last saved reply");
    chat.seenNote = note;
    chat.seenVersion = version ?? null;
    chat.seenError = retouchError;
  } else if (chat.awaiting) {
    const wait = chat.awaiting;
    if (job.status !== "ready") wait.sawRunning = true;
    const answered = job.status === "ready" || job.status === "failed";
    if (answered && retouchError && (wait.sawRunning || retouchError !== wait.baseError)) {
      pushMsg(ws.jobId, "err", `Retouch failed: ${retouchError.replace(/^retouch failed:\s*/, "")}`, "The previous version stays online.");
      chat.awaiting = null;
    } else if (answered && (note !== wait.baseNote || version !== wait.baseVersion)) {
      pushMsg(ws.jobId, "bot", note ?? "The new template version is ready.", version ? `Template v${version}` : "");
      chat.awaiting = null;
    } else if (job.status === "ready" && !wait.sawRunning && Date.now() - wait.sentAt > 25000) {
      pushMsg(ws.jobId, "err", "No reply from the agent. Try again in a moment.");
      chat.awaiting = null;
    }
    chat.seenNote = note;
    chat.seenVersion = version ?? null;
    chat.seenError = retouchError;
  } else {
    chat.seenNote = note;
    chat.seenVersion = version ?? null;
    chat.seenError = retouchError;
  }
  renderChat();
  updateComposer();
}

// ---------- detail refresh (polling) ----------

async function refreshDetail() {
  const jobId = state.selected;
  if (!jobId || state.detailBusy === jobId) return;
  state.detailBusy = jobId;
  const startedAt = Date.now();
  try {
    const job = await api("GET", `/${jobId}`);
    if (state.selected === jobId && state.ws?.jobId === jobId) onDetail(job, startedAt);
  } catch (error) {
    if (error.message !== "auth" && state.ws?.jobId === jobId && !state.ws.job) {
      state.ws.contentBody.replaceChildren(h("p", { class: "form-error" }, error.message));
    }
  } finally {
    state.detailBusy = null;
  }
}

function onDetail(job, startedAt) {
  const ws = state.ws;
  ws.job = job;
  updateHeader(job);
  updateBanner(job);
  const index = state.jobs.findIndex((item) => item.id === job.id);
  const usageSummary = job.usage ? Object.fromEntries(Object.entries(job.usage).filter(([key]) => key !== "entries")) : undefined;
  if (index >= 0 && (state.jobs[index].status !== job.status || JSON.stringify(state.jobs[index].usage) !== JSON.stringify(usageSummary))) {
    state.jobs[index] = { ...state.jobs[index], status: job.status, usage: usageSummary };
    renderList();
  }
  paintCapture(job.id, "original");
  syncLive(ws, job);
  renderUsage(ws, job.usage);
  trackAgent(job);
  syncContent(job.content ?? [], startedAt);
}

function stopPolling() {
  clearTimeout(state.timer);
  state.timer = null;
}

function scheduleNext(fast = false) {
  stopPolling();
  const running = state.jobs.some((job) => IN_PROGRESS.includes(job.status)) || (state.ws && chatOf(state.ws.jobId).awaiting);
  state.timer = setTimeout(tick, fast || running ? POLL_FAST_MS : POLL_MS);
}

async function tick() {
  try {
    await refreshList();
    if (state.selected) await refreshDetail();
    state.ws?.panes && paintTimes();
  } catch { /* auth failures are handled in api(); anything else is retried on the next tick */ }
  if (getKey()) scheduleNext();
}

function paintTimes() {
  const ws = state.ws;
  if (ws.job) updateHeader(ws.job);
  paintCapture(ws.jobId, "original");
}

// ---------- boot ----------

async function start() {
  if (!getKey()) { showLogin(); return; }
  $("login").hidden = true;
  $("shell").hidden = false;
  $("shell").dataset.view = "list";
  state.loading = true;
  renderList();
  renderEmptyWorkspace();
  try {
    state.meta = await api("GET", "/meta");
    await refreshList();
  } catch (error) {
    if (error.message !== "auth") showLogin(error.message);
    return;
  }
  renderEmptyWorkspace();
  const wanted = location.hash.slice(1);
  if (wanted && state.jobs.some((job) => job.id === wanted)) select(wanted);
  scheduleNext();
}

window.addEventListener("resize", () => {
  clearTimeout(state.resizeTimer);
  state.resizeTimer = setTimeout(() => { for (const field of state.ws?.fields.values() ?? []) autosize(field.input); }, 120);
});

start();
