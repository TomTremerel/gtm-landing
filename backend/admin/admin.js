// Admin front for the proposal pages API. Plain JS, no build step.
// Every value shown comes from an LLM or a scraped site: it is only ever inserted as text nodes or as a
// checked https attribute. The 5 s refresh updates existing nodes in place and never touches a field
// that is focused, being typed in or being saved.
"use strict";

const KEY_STORAGE = "landing-admin-key";
const IN_PROGRESS = ["pending", "capturing", "coding", "researching"];
const STATUS_LABELS = {
  pending: "En attente", capturing: "Capture", coding: "Template", researching: "Recherche", ready: "Prête", failed: "Échec",
};
const STEPS = [["capturing", "Capture"], ["coding", "Template"], ["researching", "Recherche"], ["ready", "Prête"]];
const MAX_SCREENSHOT_BYTES = 8 * 1024 * 1024;
const SAVE_DELAY_MS = 800;
const POLL_MS = 5000;
const POLL_FAST_MS = 2000; // while a page is being generated or retouched
const SUGGESTIONS = ["Boutons plus arrondis", "Titres plus gros", "Fond plus sombre", "Plus d'espace entre les sections"];

const $ = (id) => document.getElementById(id);
const state = {
  meta: null,
  jobs: [],
  selected: null,
  ws: null, // DOM refs and per-page UI state of the page on screen, rebuilt on selection
  filter: "",
  view: "split", // comparison layout: split | original | generated
  tab: "content", // side panel: content | agent
  timer: null,
  loading: false,
  captures: new Map(), // per job and side: { url (blob), busy, error, takenAt, requested }
  stale: new Set(), // jobs whose generated capture predates an edit or a retouch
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
    logout(response.status === 503 ? "L'API n'est pas configurée (LANDING_ADMIN_KEY manquante)." : "Clé refusée.");
    throw new Error("auth");
  }
  const data = await response.json().catch(() => ({}));
  if (!response.ok) {
    const detail = Array.isArray(data.detail) ? data.detail.map((d) => d.msg).join(", ") : data.detail;
    throw new Error(friendlyError(typeof detail === "string" && detail ? detail : `Erreur ${response.status}`));
  }
  return data;
}

// The API answers in English; the few messages an admin can actually hit are shown in French.
function friendlyError(message) {
  const tooLong = /longer than (\d+) characters/.exec(message);
  if (tooLong) return `Trop long : ${tooLong[1]} caractères maximum.`;
  return message;
}

function ago(iso) {
  if (!iso) return "";
  const seconds = Math.max(0, (Date.now() - new Date(iso).getTime()) / 1000);
  if (seconds < 45) return "à l'instant";
  const minutes = Math.round(seconds / 60);
  if (minutes < 60) return `il y a ${minutes} min`;
  const hours = Math.round(minutes / 60);
  if (hours < 24) return `il y a ${hours} h`;
  const days = Math.round(hours / 24);
  if (days < 30) return `il y a ${days} j`;
  return new Date(iso).toLocaleDateString("fr-FR", { day: "numeric", month: "short", year: "numeric" });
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
  company_name: "Nom de l'entreprise", company_one_liner: "Accroche en une phrase",
  icp_summary: "Résumé de la cible", icp_industries: "Secteurs", icp_company_size: "Taille d'entreprise",
  icp_triggers: "Déclencheurs d'achat", icp_logic: "Raisonnement",
  persona_title: "Poste", persona_summary: "Résumé du persona", persona_pains: "Problèmes rencontrés", persona_logic: "Raisonnement",
  known_customers: "Clients connus",
  logo_url: "Logo", image_1_url: "Image 1", image_2_url: "Image 2",
  repo_label: "Texte du lien projet", repo_url: "URL du lien projet",
};
const PART_LABELS = {
  name: "Nom", domain: "Domaine", diff: "Différence", why: "Pourquoi",
  contact_name: "Nom", contact_title: "Poste", contact_photo: "Photo (URL)", contact_linkedin: "LinkedIn (URL)",
};
const GROUPS = [
  { id: "company", title: "Entreprise", test: (s) => /^company_/.test(s), open: true },
  { id: "icp", title: "Cible / ICP", test: (s) => /^icp_/.test(s), open: true },
  { id: "persona", title: "Persona", test: (s) => /^persona_/.test(s) },
  { id: "customers", title: "Clients", test: (s) => s === "known_customers" },
  { id: "competitors", title: "Concurrents", cards: "competitor", cardLabel: "Concurrent", test: (s) => /^competitor_\d+_/.test(s) },
  { id: "lookalikes", title: "Lookalikes", cards: "lookalike", cardLabel: "Lookalike", test: (s) => /^lookalike_\d+_/.test(s) },
  { id: "images", title: "Images et logo", test: (s) => /^(logo|image_\d+)_url$/.test(s) },
  { id: "other", title: "Autres", test: () => true },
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
  state.stale.clear();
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
  };
  node.btn = h("button", { type: "button", class: "row", onclick: () => select(job.id) },
    node.avatar,
    h("span", { class: "row-main" }, node.domain, h("span", { class: "row-sub" }, node.dot, node.label, h("span", { "aria-hidden": "true" }, "·"), node.date)));
  return node;
}

function paintRow(node, job) {
  node.avatar.textContent = (job.domain ?? "?").charAt(0);
  node.avatar.className = `avatar tone-${toneOf(job.domain ?? "")}`;
  node.domain.textContent = job.domain ?? "";
  node.dot.className = `dot ${statusKind(job.status)}`;
  node.label.textContent = STATUS_LABELS[job.status] ?? job.status;
  node.date.textContent = ago(job.created_at);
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
        h("strong", {}, state.jobs.length ? "Aucun résultat" : "Aucune page pour l'instant"),
        h("span", {}, state.jobs.length ? "Aucun domaine ne correspond à cette recherche." : "Clique sur « Nouvelle page » pour générer la première.")));
  }
  const same = nodes.length === list.children.length && nodes.every((node, i) => list.children[i] === node);
  if (!same) list.replaceChildren(...nodes);
  $("list-count").textContent = state.jobs.length ? `${state.jobs.length} page${state.jobs.length > 1 ? "s" : ""}` : "";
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
  $("create-note").textContent = domain ? `Une nouvelle page sera générée pour ${domain}. L'ancienne est conservée.` : "";
  $("create-submit").disabled = false;
  $("create-submit").textContent = "Générer la page";
  dialog.showModal();
  $("create-domain").focus();
}

function pickedFile() {
  const file = $("create-file").files?.[0];
  if (!file) return null;
  if (!["image/jpeg", "image/png", "image/webp"].includes(file.type)) throw new Error("La capture doit être au format JPEG, PNG ou WebP.");
  if (file.size > MAX_SCREENSHOT_BYTES) throw new Error("La capture dépasse 8 Mo.");
  return file;
}

const toDataUrl = (file) => new Promise((resolve, reject) => {
  const reader = new FileReader();
  reader.onload = () => resolve(reader.result);
  reader.onerror = () => reject(new Error("Lecture de la capture impossible."));
  reader.readAsDataURL(file);
});

$("create-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const error = $("create-error");
  const submit = $("create-submit");
  error.textContent = "";
  const domain = $("create-domain").value.trim();
  if (!domain) { error.textContent = "Indique le domaine de l'entreprise."; $("create-domain").focus(); return; }
  submit.disabled = true;
  submit.textContent = "Création…";
  try {
    const file = pickedFile();
    const body = {
      domain,
      language: $("create-form").elements.language.value,
      style: $("create-form").elements.style.value,
    };
    const posting = $("create-posting").value.trim();
    if (posting) body.job_posting_url = posting;
    if (file) body.screenshot_data_url = await toDataUrl(file);
    const created = await api("POST", "", body);
    dialog.close();
    await refreshList();
    select(created.id);
    toast(`Génération lancée pour ${domain}`);
  } catch (failure) {
    if (failure.message !== "auth") error.textContent = failure.message;
    submit.disabled = false;
    submit.textContent = "Générer la page";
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
    if (response.status === 401) { logout("Clé refusée."); return; }
    if (!response.ok) {
      const data = await response.json().catch(() => ({}));
      throw new Error(typeof data.detail === "string" && data.detail ? data.detail : `Erreur ${response.status}`);
    }
    const url = URL.createObjectURL(await response.blob());
    if (entry.url) URL.revokeObjectURL(entry.url);
    entry.url = url;
    entry.takenAt = response.headers.get("X-Captured-At") || (refresh ? new Date().toISOString() : null);
    if (side === "generated") state.stale.delete(jobId);
  } catch (error) {
    entry.error = error.message || "Capture impossible.";
  }
  entry.busy = false;
  paintCapture(jobId, side);
}

function markStale(jobId) {
  if (state.stale.has(jobId)) return;
  state.stale.add(jobId);
  paintCapture(jobId, "generated");
}

// Updates the existing nodes of a pane; the <img> is only touched when its blob changes.
function paintCapture(jobId, side) {
  const ws = state.ws;
  if (!ws || ws.jobId !== jobId) return;
  const pane = ws.panes[side];
  const entry = state.captures.get(captureKey(jobId, side));
  const job = ws.job;
  const waiting = side === "generated" && job?.status !== "ready";
  const stale = side === "generated" && state.stale.has(jobId);
  pane.loading.hidden = !(entry?.busy && !entry.url) && !waiting;
  pane.loadingText.textContent = waiting ? "La capture sera disponible quand la page sera prête." : "Capture en cours… (10 à 40 secondes la première fois)";
  pane.spinner.hidden = waiting;
  pane.failure.hidden = !(entry?.error && !entry.busy && !waiting);
  pane.failureText.textContent = entry?.error ?? "";
  pane.img.hidden = !entry?.url;
  if (entry?.url && pane.img.getAttribute("src") !== entry.url) pane.img.setAttribute("src", entry.url);
  pane.stale.hidden = !stale || !entry?.url;
  pane.refresh.hidden = waiting || (!entry?.url && !entry?.error);
  pane.refresh.disabled = !!entry?.busy;
  pane.refresh.textContent = entry?.busy ? "Capture en cours…" : stale ? "Actualiser la capture (1 crédit)" : entry?.url ? "Actualiser (1 crédit)" : "Réessayer";
  pane.refresh.classList.toggle("btn-primary", stale && !entry?.busy);
  pane.time.textContent = entry?.url ? (entry.takenAt ? `capturée ${ago(entry.takenAt)}` : "capture enregistrée") : "";
}

function makePane(side, label) {
  const pane = {
    stale: h("span", { class: "badge is-stale", hidden: true }, "obsolète"),
    time: h("span", { class: "muted small" }),
    refresh: h("button", { type: "button", class: "btn btn-small", onclick: () => loadCapture(state.ws.jobId, side, true) }),
    spinner: h("span", { class: "spinner", "aria-hidden": "true" }),
    loadingText: h("span"),
    failureText: h("p", { class: "form-error" }),
    img: h("img", { class: "shot", alt: `Capture ${side === "original" ? "du site d'origine" : "de la page générée"}`, hidden: true }),
  };
  pane.loading = h("div", { class: "pane-state skeleton", "aria-live": "polite" }, pane.spinner, pane.loadingText);
  pane.failure = h("div", { class: "pane-state", hidden: true }, pane.failureText);
  pane.el = h("div", { class: "pane", "data-side": side },
    h("div", { class: "pane-head" },
      h("div", { class: "pane-title" }, h("strong", {}, label, pane.stale), pane.time),
      pane.refresh),
    h("div", { class: "pane-body" }, pane.loading, pane.failure, pane.img));
  return pane;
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
    h("h2", {}, state.jobs.length ? "Choisis une page" : "Génère ta première page"),
    h("p", { class: "muted" }, state.jobs.length
      ? "Sélectionne une entreprise dans la liste pour comparer son site avec la page générée, éditer le contenu ou retoucher le style."
      : "Entre le domaine d'une entreprise : les agents capturent son site, recherchent son contexte et préparent une page de proposition."),
    h("button", { type: "button", class: "btn btn-primary", onclick: () => openCreate() }, "Nouvelle page")));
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
  const ws = { jobId, job: null, fields: new Map(), fieldsBuilt: false, sections: [], version: undefined };
  state.ws = ws;
  ws.title = h("h1", { class: "ws-title" }, job?.domain ?? "");
  ws.pill = h("span", { class: "pill" });
  ws.pillDot = h("span", { class: "dot", "aria-hidden": "true" });
  ws.pillText = h("span");
  ws.pill.append(ws.pillDot, ws.pillText);
  ws.meta = h("p", { class: "ws-meta" });
  ws.copy = h("button", { type: "button", class: "btn", onclick: copyLink }, "Copier le lien");
  ws.open = h("a", { class: "btn btn-primary", target: "_blank", rel: "noopener noreferrer" }, "Ouvrir la page");
  ws.openOriginal = h("a", { class: "btn", target: "_blank", rel: "noopener noreferrer" }, "Ouvrir l'original");
  ws.recreate = h("button", { type: "button", class: "btn", onclick: () => openCreate(ws.job?.domain ?? job?.domain ?? "") }, "Recréer");
  const head = h("header", { class: "ws-head" },
    h("button", { type: "button", class: "btn btn-quiet btn-small back-btn", onclick: showList }, "‹ Pages"),
    h("div", { class: "ws-id" }, h("div", { class: "ws-title-row" }, ws.title, ws.pill), ws.meta),
    h("div", { class: "actions" }, ws.copy, ws.open, ws.openOriginal, ws.recreate));

  // Banner: progress stepper, retouch notice or failure, one visible at a time.
  ws.steps = STEPS.map(([status, label], i) => {
    const dot = h("span", { class: "step-dot", "aria-hidden": "true" }, String(i + 1));
    return { status, dot, el: h("li", { class: "step" }, dot, h("span", { class: "step-label" }, label)) };
  });
  ws.stepList = h("ol", { class: "steps", "aria-label": "Progression" }, ws.steps.map((step) => step.el));
  ws.retouchNote = h("p", { class: "muted", hidden: true }, h("span", { class: "spinner", "aria-hidden": "true" }), " L'agent retouche la page…");
  ws.errorText = h("p");
  ws.alert = h("div", { class: "alert", role: "alert", hidden: true },
    h("div", {}, h("strong", {}, "La génération a échoué"), ws.errorText),
    h("button", { type: "button", class: "btn", onclick: () => openCreate(ws.job?.domain ?? "") }, "Recréer"));
  ws.banner = h("div", { class: "banner", "aria-live": "polite", hidden: true }, ws.stepList, ws.retouchNote, ws.alert);

  ws.panes = { original: makePane("original", "Site d'origine"), generated: makePane("generated", "Page générée") };
  const viewRadios = [["split", "Côte à côte"], ["original", "Original"], ["generated", "Généré"]].map(([value, label]) =>
    h("label", {}, h("input", { type: "radio", name: "view", value, checked: state.view === value, onchange: () => { state.view = value; ws.paneGrid.dataset.view = value; } }), h("span", {}, label)));
  ws.paneGrid = h("div", { class: "panes", "data-view": state.view }, ws.panes.original.el, ws.panes.generated.el);
  const compare = h("section", { class: "compare", "aria-label": "Comparaison" },
    h("div", { class: "compare-bar" }, h("h2", {}, "Comparaison"), h("div", { class: "segmented", role: "radiogroup", "aria-label": "Affichage" }, viewRadios)),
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
  paintCapture(jobId, "generated");
}

async function copyLink() {
  const url = state.ws?.job?.page_url;
  if (!isHttps(url) && !/^http:\/\/localhost/.test(url ?? "")) { toast("Le lien n'est pas encore disponible.", true); return; }
  try {
    await navigator.clipboard.writeText(url);
  } catch {
    toast("Copie impossible : ouvre la page et copie l'adresse depuis le navigateur.", true);
    return;
  }
  const button = state.ws.copy;
  button.textContent = "Copié";
  toast("Lien copié");
  setTimeout(() => { if (button.isConnected) button.textContent = "Copier le lien"; }, 1600);
}

function updateHeader(job) {
  const ws = state.ws;
  ws.title.textContent = job.domain ?? "";
  ws.pill.className = `pill ${statusKind(job.status)}`;
  ws.pillDot.className = `dot ${statusKind(job.status)}`;
  ws.pillText.textContent = STATUS_LABELS[job.status] ?? job.status;
  const parts = [];
  if (job.template) parts.push(`template v${job.template.version} · ${String(job.template.model ?? "").replace(/^[^/]+\//, "")}`);
  else if (job.template === null) parts.push("pas encore de template");
  parts.push(`créée ${ago(job.created_at)}`);
  ws.meta.textContent = parts.join(" · ");
  const ready = job.status === "ready";
  const pageUrl = job.page_url;
  ws.open.hidden = !ready || !(isHttps(pageUrl) || /^http:\/\/localhost/.test(pageUrl ?? ""));
  if (!ws.open.hidden) ws.open.setAttribute("href", pageUrl);
  ws.copy.disabled = !ready;
  ws.openOriginal.setAttribute("href", `https://${job.domain}`);
  ws.openOriginal.hidden = !isHttps(`https://${job.domain}`);
}

function updateBanner(job) {
  const ws = state.ws;
  const failed = job.status === "failed";
  const retouching = job.status === "coding" && !!job.template;
  const running = IN_PROGRESS.includes(job.status) && !retouching;
  ws.banner.hidden = !(failed || retouching || running);
  ws.alert.hidden = !failed;
  ws.errorText.textContent = job.error || "Une erreur est survenue pendant la génération.";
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
  const tabDefs = [["content", "Contenu"], ["agent", "Agent"]];
  ws.tabs = {};
  ws.panels = {};
  const tablist = h("div", { class: "tabs", role: "tablist", "aria-label": "Panneau latéral", onkeydown: (event) => {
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
  ws.side = h("aside", { class: "side" }, tablist, ws.panels.content, ws.panels.agent);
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

// ---------- content tab: autosaving fields ----------

function buildContentPanel(ws) {
  ws.filterInput = h("input", { class: "input", type: "search", placeholder: "Filtrer les champs", "aria-label": "Filtrer les champs", autocomplete: "off",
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
  const empty = h("span", {}, "Aucune");
  const thumb = h("span", { class: "thumb wide" }, empty, img);
  img.addEventListener("error", () => { img.hidden = true; empty.hidden = false; empty.textContent = "Illisible"; });
  field.listeners.push((value) => {
    const ok = isHttps(value);
    img.hidden = !ok;
    empty.hidden = ok;
    empty.textContent = "Aucune";
    if (ok && img.getAttribute("src") !== value) img.setAttribute("src", value);
  });
  field.empty = "Vide : ce bloc est masqué sur la page";
  return h("div", { class: "imgfield" }, thumb, field.el);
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
    saved: "", timer: null, inflight: false, again: false, savedAt: 0, signature: "", listeners: [], empty: "Vide : ce bloc est masqué sur la page",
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
  if (kind === "saving") field.status.append(h("span", { class: "spinner", "aria-hidden": "true" }), "Enregistrement…");
  else if (kind === "ok") field.status.append("✓ Enregistré");
  else if (kind === "err") field.status.append(text, " ", h("button", { type: "button", class: "link-btn", onclick: () => saveNow(field) }, "Réessayer"));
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
  if (value.length > field.limit) { setSaveState(field, "err", `Trop long : ${field.limit} caractères maximum.`); return; }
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
    markStale(field.jobId);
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

const KIND_LABELS = { fact: ["fait", "is-ok"], hypothesis: ["hypothèse", "is-hyp"] };
const CONFIDENCE_LABELS = { high: ["confiance haute", "is-ok"], medium: ["confiance moyenne", "is-hyp"], low: ["confiance faible", "is-low"] };

function sourcesBlock(row) {
  if (!row?.value) return null;
  const urls = (row.source_urls ?? []).filter(isHttps);
  const badges = row.research_model === "admin"
    ? [h("span", { class: "badge is-hand" }, "modifié à la main")]
    : [KIND_LABELS[row.kind], CONFIDENCE_LABELS[row.confidence]].filter(Boolean).map(([text, tone]) => h("span", { class: `badge ${tone}` }, text));
  if (!badges.length && !urls.length && !row.evidence_quote) return null;
  return h("details", { class: "sources" },
    h("summary", {}, urls.length ? `Sources (${urls.length})` : "Détails"),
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
  ws.chatList = h("div", { class: "chat", "aria-live": "polite", "aria-label": "Conversation avec l'agent" });
  ws.chatEmpty = h("div", { class: "chat-empty" },
    h("strong", {}, "Retouche le style en français"),
    h("span", {}, "Décris le changement voulu : l'agent produit une nouvelle version du template et te répond ici."));
  ws.working = h("div", { class: "msg bot working", hidden: true }, h("span", { class: "spinner", "aria-hidden": "true" }), h("span", {}, "L'agent retouche…"));
  ws.chatScroll = h("div", { class: "scroll" }, ws.chatList);
  ws.chatList.append(ws.chatEmpty);
  ws.instruction = h("textarea", { class: "input", rows: "2", placeholder: "Ex. : des boutons plus arrondis", "aria-label": "Instruction pour l'agent",
    oninput: () => { ws.instruction.style.height = "auto"; ws.instruction.style.height = `${Math.min(ws.instruction.scrollHeight + 2, 160)}px`; updateComposer(); },
    onkeydown: (event) => { if (event.key === "Enter" && (event.metaKey || event.ctrlKey)) { event.preventDefault(); sendRetouch(); } } });
  ws.send = h("button", { type: "button", class: "btn btn-primary", onclick: sendRetouch }, "Envoyer");
  const chips = h("div", { class: "chips" }, SUGGESTIONS.map((text) => h("button", { type: "button", class: "chip", onclick: () => {
    ws.instruction.value = text;
    ws.instruction.dispatchEvent(new Event("input"));
    ws.instruction.focus();
  } }, text)));
  ws.composerHint = h("p", { class: "hint" }, "L'agent ne modifie que le style (le template) : il ne cherche pas d'images et n'utilise que celles déjà renseignées (logo, image 1, image 2). En cas d'échec, la version précédente reste en ligne.");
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
  ws.instruction.placeholder = ws.instruction.disabled ? "Disponible quand la page est prête" : "Ex. : des boutons plus arrondis";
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
    if (error.message !== "auth") toast(`Retouche impossible : ${error.message}`, true);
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
    if (note) pushMsg(ws.jobId, "bot", note, "Dernière réponse enregistrée");
    chat.seenNote = note;
    chat.seenVersion = version ?? null;
    chat.seenError = retouchError;
  } else if (chat.awaiting) {
    const wait = chat.awaiting;
    if (job.status !== "ready") wait.sawRunning = true;
    const answered = job.status === "ready" || job.status === "failed";
    if (answered && retouchError && (wait.sawRunning || retouchError !== wait.baseError)) {
      pushMsg(ws.jobId, "err", `La retouche a échoué : ${retouchError.replace(/^retouch failed:\s*/, "")}`, "La version précédente reste en ligne.");
      chat.awaiting = null;
    } else if (answered && (note !== wait.baseNote || version !== wait.baseVersion)) {
      pushMsg(ws.jobId, "bot", note ?? "La nouvelle version du template est prête.", version ? `Template v${version}` : "");
      chat.awaiting = null;
      markStale(ws.jobId);
    } else if (job.status === "ready" && !wait.sawRunning && Date.now() - wait.sentAt > 25000) {
      pushMsg(ws.jobId, "err", "Aucune réponse de l'agent. Réessaie dans un instant.");
      chat.awaiting = null;
    }
    chat.seenNote = note;
    chat.seenVersion = version ?? null;
    chat.seenError = retouchError;
  } else {
    if (version !== undefined && chat.seenVersion !== null && version > chat.seenVersion) markStale(ws.jobId); // retouched elsewhere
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
  if (index >= 0 && (state.jobs[index].status !== job.status)) { state.jobs[index] = { ...state.jobs[index], status: job.status }; renderList(); }
  if (job.status === "ready") loadCapture(job.id, "generated");
  paintCapture(job.id, "generated");
  paintCapture(job.id, "original");
  trackAgent(job);
  syncContent(job.content ?? [], startedAt);
  const version = job.template?.version;
  if (ws.version !== undefined && version > ws.version) markStale(job.id);
  ws.version = version;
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
  paintCapture(ws.jobId, "generated");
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
