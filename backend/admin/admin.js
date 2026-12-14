// Admin front for the proposal pages API. Plain JS, no build step.
// Every value shown comes from an LLM or a scraped site: it is only ever inserted as text nodes.
"use strict";

const KEY_STORAGE = "landing-admin-key";
const IN_PROGRESS = ["pending", "capturing", "coding", "researching"];
const STATUS_LABELS = {
  pending: "En attente", capturing: "Capture", coding: "Code", researching: "Recherche", ready: "Prête", failed: "Échec",
};
const MAX_SCREENSHOT_BYTES = 8 * 1024 * 1024;

const app = document.getElementById("app");
const logoutButton = document.getElementById("logout");
const state = {
  meta: null, jobs: [], selected: null, detail: null, timer: null, previewStamp: Date.now(),
  view: "split", // comparison layout: split | generated | original
  originals: new Map(), // per job, the company's own site: { info, error, shotUrl, shotBusy, shotError, showShot }
};
const VIEWS = [["split", "Côte à côte"], ["generated", "Généré"], ["original", "Original"]];

function h(tag, props = {}, ...children) {
  const el = document.createElement(tag);
  for (const [name, value] of Object.entries(props)) {
    if (name === "class") el.className = value;
    else if (name.startsWith("on")) el.addEventListener(name.slice(2), value);
    else if (value !== false && value != null) el.setAttribute(name, value === true ? "" : value);
  }
  for (const child of children.flat()) el.append(child instanceof Node ? child : document.createTextNode(child ?? ""));
  return el;
}

const getKey = () => sessionStorage.getItem(KEY_STORAGE);

async function api(method, path, body) {
  const response = await fetch(`/api/landing${path}`, {
    method,
    headers: { "X-Admin-Key": getKey() ?? "", ...(body ? { "Content-Type": "application/json" } : {}) },
    body: body ? JSON.stringify(body) : undefined,
  });
  if (response.status === 401 || response.status === 503) {
    sessionStorage.removeItem(KEY_STORAGE);
    stopPolling();
    renderLogin(response.status === 503 ? "L'API n'est pas configurée (LANDING_ADMIN_KEY manquante)." : "Clé refusée.");
    throw new Error("auth");
  }
  const data = await response.json().catch(() => ({}));
  if (!response.ok) {
    const detail = Array.isArray(data.detail) ? data.detail.map((d) => d.msg).join(", ") : data.detail;
    throw new Error(typeof detail === "string" && detail ? detail : `Erreur ${response.status}`);
  }
  return data;
}

function formatDate(iso) {
  return iso ? new Date(iso).toLocaleString("fr-FR", { dateStyle: "short", timeStyle: "short" }) : "";
}

function badge(status) {
  const kind = status === "ready" ? "s-ready" : status === "failed" ? "s-failed" : "s-run";
  return h("span", { class: `badge ${kind}` }, STATUS_LABELS[status] ?? status);
}

function safeLink(url, label) {
  return /^https?:\/\//i.test(url) ? h("a", { href: url, target: "_blank", rel: "noopener noreferrer" }, label ?? url) : document.createTextNode(label ?? url);
}

// ---------- login ----------

function renderLogin(message = "") {
  logoutButton.hidden = true;
  const input = h("input", { type: "password", placeholder: "Clé admin", autocomplete: "current-password", required: true });
  app.replaceChildren(
    h("form", { class: "card", onsubmit: async (event) => {
      event.preventDefault();
      sessionStorage.setItem(KEY_STORAGE, input.value.trim());
      await start();
    } },
      h("h2", {}, "Connexion"),
      h("div", { class: "row" }, h("label", {}, "Clé admin", input), h("button", { type: "submit" }, "Entrer")),
      h("p", { class: "err" }, message),
    ),
  );
}

// ---------- list + create ----------

function renderShell() {
  logoutButton.hidden = false;
  app.replaceChildren(h("section", { id: "create", class: "card" }), h("section", { id: "list", class: "card" }), h("section", { id: "detail" }));
  renderCreate();
  renderList();
  renderDetail();
}

function renderCreate() {
  const domain = h("input", { name: "domain", placeholder: "acme.com", required: true });
  const language = h("select", {}, state.meta.languages.map((l) => h("option", { value: l }, l === "fr" ? "Français" : "English")));
  const style = h("select", {}, state.meta.styles.map((s) => h("option", { value: s }, s === "screenshot" ? "screenshot (capture + mesures CSS)" : "outline (HTML rendu, sans image)")));
  const posting = h("input", { name: "posting", type: "url", placeholder: "https://… (optionnel)" });
  const file = h("input", { type: "file", accept: "image/png,image/jpeg,image/webp" });
  const message = h("span", { class: "muted" });
  const submit = h("button", { type: "submit" }, "Générer");

  async function toDataUrl() {
    const picked = file.files[0];
    if (!picked) return undefined;
    if (picked.size > MAX_SCREENSHOT_BYTES) throw new Error("Capture trop lourde (8 Mo max).");
    return await new Promise((resolve, reject) => {
      const reader = new FileReader();
      reader.onload = () => resolve(reader.result);
      reader.onerror = () => reject(new Error("Lecture du fichier impossible."));
      reader.readAsDataURL(picked);
    });
  }

  document.getElementById("create").replaceChildren(
    h("h2", {}, "Nouvelle page"),
    h("form", { onsubmit: async (event) => {
      event.preventDefault();
      submit.disabled = true;
      message.className = "muted";
      message.textContent = "Lancement…";
      try {
        const body = { domain: domain.value.trim(), language: language.value, style: style.value };
        if (posting.value.trim()) body.job_posting_url = posting.value.trim();
        const screenshot = await toDataUrl();
        if (screenshot) body.screenshot_data_url = screenshot;
        const created = await api("POST", "", body);
        message.className = "ok";
        message.textContent = "Lancée : environ 2 minutes.";
        domain.value = "";
        file.value = "";
        await refreshList();
        select(created.id);
      } catch (error) {
        if (error.message !== "auth") { message.className = "err"; message.textContent = error.message; }
      } finally {
        submit.disabled = false;
      }
    } },
      h("div", { class: "row" },
        h("label", {}, "Domaine", domain), h("label", {}, "Langue", language), h("label", {}, "Style", style),
        h("label", {}, "Offre d'emploi", posting),
        h("label", {}, "Capture (si le site bloque les robots)", file),
        submit, message),
    ),
  );
}

function renderList() {
  const rows = state.jobs.map((job) =>
    h("tr", { class: `pick${job.id === state.selected ? " sel" : ""}`, onclick: () => select(job.id) },
      h("td", {}, job.domain), h("td", {}, badge(job.status)), h("td", { class: "muted" }, formatDate(job.created_at)),
      h("td", { class: "muted" }, job.status === "failed" ? job.error ?? "" : ""),
    ));
  document.getElementById("list").replaceChildren(
    h("h2", {}, `Pages (${state.jobs.length})`),
    state.jobs.length
      ? h("table", {}, h("thead", {}, h("tr", {}, ["Domaine", "Statut", "Créée", "Erreur"].map((t) => h("th", {}, t)))), h("tbody", {}, rows))
      : h("p", { class: "muted" }, "Aucune page pour l'instant."),
  );
}

async function refreshList() {
  state.jobs = await api("GET", "");
  renderList();
}

// ---------- detail ----------

async function select(jobId) {
  state.selected = jobId;
  state.previewStamp = Date.now();
  renderList();
  await refreshDetail();
  document.getElementById("detail").scrollIntoView({ behavior: "smooth", block: "start" });
}

async function refreshDetail() {
  if (!state.selected) return;
  const editing = document.activeElement?.closest?.("#detail .slot, #detail .retouch");
  const next = await api("GET", `/${state.selected}`);
  const readyNow = state.detail?.id === next.id && state.detail.status !== "ready" && next.status === "ready";
  const versionChanged = state.detail?.id === next.id && state.detail.template?.version !== next.template?.version;
  if (readyNow || versionChanged) state.previewStamp = Date.now();
  const changed = JSON.stringify(next) !== JSON.stringify(state.detail) || readyNow || versionChanged;
  state.detail = next;
  // Rebuilding the panel reloads the preview and drops what is being typed: only do it when the data changed,
  // and never while the admin is typing in it.
  if (changed && !editing) renderDetail();
}

// ---------- comparison with the company's own site ----------

function clearOriginals() {
  for (const entry of state.originals.values()) if (entry.shotUrl) URL.revokeObjectURL(entry.shotUrl);
  state.originals.clear();
}

// Only this pane is rebuilt when the original loads or the screenshot arrives: the generated iframe is never touched.
function paintOriginal() {
  const body = document.getElementById("original-body");
  const original = state.originals.get(state.selected);
  if (!body || !original) return;
  const { info, error, shotUrl, shotBusy, shotError, showShot } = original;

  const captureButton = (label) => h("button", { type: "button", class: "secondary", disabled: shotBusy, onclick: () => captureOriginal(original) }, shotBusy ? "Capture en cours…" : label);
  const shotMessage = shotError ? h("p", { class: "err" }, shotError) : "";

  if (!info && !error) { body.replaceChildren(h("p", { class: "muted" }, "Vérification du site original…")); return; }
  if (showShot && shotUrl) {
    body.replaceChildren(
      h("img", { class: "shot", src: shotUrl, alt: `Capture de ${state.detail?.domain ?? ""}` }),
      info?.embeddable ? h("p", {}, h("button", { type: "button", class: "secondary", onclick: () => { original.showShot = false; paintOriginal(); } }, "Voir le site en direct")) : "",
    );
    return;
  }
  if (info?.embeddable) {
    body.replaceChildren(
      h("iframe", { src: info.url, title: `Site original ${state.detail?.domain ?? ""}`, referrerpolicy: "no-referrer", sandbox: "allow-scripts allow-same-origin allow-forms allow-popups" }),
      h("div", { class: "row" },
        shotUrl ? h("button", { type: "button", class: "secondary", onclick: () => { original.showShot = true; paintOriginal(); } }, "Voir en capture") : captureButton("Voir en capture (1 crédit ScreenshotOne)"),
        h("span", { class: "muted" }, "Un site qui s'affiche mal ici peut être vu en capture."),
      ),
      shotMessage,
    );
    return;
  }
  body.replaceChildren(
    h("p", { class: "muted" }, error ?? info.reason ?? "Le site ne peut pas être affiché ici."),
    error ? "" : h("div", { class: "row" }, captureButton("Générer une capture (1 crédit ScreenshotOne)")),
    shotMessage,
  );
}

async function loadOriginal() {
  const jobId = state.selected;
  const known = state.originals.get(jobId);
  if (known && !known.error) { paintOriginal(); return; } // checked once per job; a failed check is retried
  const mine = { info: null, error: null, shotUrl: null, shotBusy: false, shotError: null, showShot: false };
  state.originals.set(jobId, mine);
  paintOriginal();
  try {
    mine.info = await api("GET", `/${jobId}/original`);
  } catch (error) {
    if (error.message === "auth") return;
    mine.error = error.message;
  }
  paintOriginal();
}

// Costs one ScreenshotOne capture, so it only runs on a click. The endpoint needs the admin key header,
// which an <img src> cannot send: fetch it and show the bytes from a blob URL. The result stays cached
// with the job so that a paid capture survives switching to another page and back.
async function captureOriginal(mine) {
  if (mine.shotBusy) return;
  const jobId = state.selected;
  mine.shotBusy = true;
  mine.shotError = null;
  paintOriginal();
  try {
    const response = await fetch(`/api/landing/${jobId}/original.jpg`, { headers: { "X-Admin-Key": getKey() ?? "" } });
    if (!response.ok) {
      const data = await response.json().catch(() => ({}));
      throw new Error(typeof data.detail === "string" && data.detail ? data.detail : `Erreur ${response.status}`);
    }
    const url = URL.createObjectURL(await response.blob());
    if (mine.shotUrl) URL.revokeObjectURL(mine.shotUrl);
    mine.shotUrl = url;
    mine.showShot = true;
  } catch (error) {
    mine.shotError = error.message || "Capture impossible.";
  }
  mine.shotBusy = false;
  paintOriginal();
}

function renderComparison(job, ready, url) {
  const pane = (name, label, ...content) => h("div", { class: `pane pane-${name}` }, h("div", { class: "pane-label" }, label), ...content);
  const toggles = VIEWS.map(([view, label]) => h("button", { type: "button", class: "secondary view-toggle", "data-view": view, "aria-pressed": String(state.view === view), onclick: (event) => {
    state.view = view;
    const card = event.target.closest(".compare");
    card.className = `card compare view-${view}`;
    for (const button of card.querySelectorAll(".view-toggle")) button.setAttribute("aria-pressed", String(button.dataset.view === view));
  } }, label));
  return h("div", { class: `card compare view-${state.view}` },
    h("div", { class: "row" },
      h("h2", {}, "Comparaison"),
      h("div", { class: "row toggles" }, toggles),
      safeLink(`https://${job.domain}`, "Ouvrir l'original"),
      ready ? safeLink(job.page_url, "Ouvrir la page générée") : "",
    ),
    h("div", { class: "panes" },
      pane("original", `Original · ${job.domain}`, h("div", { id: "original-body", class: "pane-body" })),
      pane("generated", "Généré",
        h("div", { class: "pane-body" },
          ready ? h("iframe", { src: url, title: `Aperçu ${job.domain}`, referrerpolicy: "no-referrer" }) : h("p", { class: "muted" }, "Aperçu disponible quand la page est prête."),
          ready ? h("p", { class: "muted" }, "Pas de mise à jour ? La page est mise en cache une minute.") : "")),
    ),
  );
}

function renderDetail() {
  const root = document.getElementById("detail");
  const job = state.detail;
  if (!job || job.id !== state.selected) { root.replaceChildren(); return; }

  const values = Object.fromEntries(job.content.map((row) => [row.slot, row]));
  const ready = job.status === "ready";

  const instruction = h("textarea", { rows: "3", maxlength: "1000", placeholder: "Ex. : mets les titres plus gros, passe le fond du hero en crème, arrondis les boutons…" });
  const retouchMessage = h("span", { class: "muted" });
  const retouchButton = h("button", { type: "button", disabled: !ready, onclick: async () => {
    retouchButton.disabled = true;
    retouchMessage.className = "muted";
    retouchMessage.textContent = "Retouche lancée…";
    try {
      await api("POST", `/${job.id}/retouch`, { instruction: instruction.value.trim() });
      instruction.value = "";
      await refreshDetail();
      await refreshList();
    } catch (error) {
      if (error.message !== "auth") { retouchMessage.className = "err"; retouchMessage.textContent = error.message; retouchButton.disabled = false; }
    }
  } }, "Retoucher");

  const slotEditors = state.meta.slots.map(({ slot, limit }) => {
    const row = values[slot];
    const area = h("textarea", { rows: limit > 120 ? "3" : "2", maxlength: String(limit) }, row?.value ?? "");
    const count = h("span", { class: "count" }, `${(row?.value ?? "").length}/${limit}`);
    const status = h("span", { class: "muted" });
    area.addEventListener("input", () => { count.textContent = `${area.value.length}/${limit}`; });
    const save = h("button", { type: "button", class: "secondary", onclick: async () => {
      save.disabled = true;
      status.className = "muted";
      status.textContent = "Enregistrement…";
      try {
        await api("PATCH", `/${job.id}/content`, { slot, value: area.value });
        status.className = "ok";
        status.textContent = "Enregistré (la page se met à jour sous 1 minute).";
        state.previewStamp = Date.now();
      } catch (error) {
        if (error.message !== "auth") { status.className = "err"; status.textContent = error.message; }
      } finally {
        save.disabled = false;
      }
    } }, "Enregistrer");
    const sources = (row?.source_urls ?? []).slice(0, 3).map((url, i) => [i ? " · " : "", safeLink(url, `source ${i + 1}`)]);
    const metaText = row?.value ? `${row.kind}, confiance ${row.confidence}${row.research_model === "admin" ? ", modifié à la main" : ""}` : "vide";
    return h("div", { class: "slot" },
      h("label", {}, slot, area),
      h("div", { class: "row" }, save, count, status),
      h("div", { class: "meta" }, metaText, sources.length ? " — " : "", sources, row?.evidence_quote ? h("div", {}, `« ${row.evidence_quote} »`) : ""),
    );
  });

  const url = `${job.page_url}?v=${state.previewStamp}`;
  root.replaceChildren(
    h("div", { class: "card" },
      h("div", { class: "row" },
        h("h2", {}, job.domain), badge(job.status),
        h("span", { class: "muted" }, job.template ? `template v${job.template.version} · ${job.template.model}` : "pas de template"),
      ),
      job.error ? h("p", { class: job.status === "failed" ? "err" : "muted" }, job.error) : "",
      h("p", {}, ready ? [safeLink(job.page_url, job.page_url), " ", h("button", { type: "button", class: "secondary", onclick: () => navigator.clipboard?.writeText(job.page_url) }, "Copier")] : h("span", { class: "muted" }, "La page sera accessible quand le statut sera « Prête ».")),
    ),
    renderComparison(job, ready, url),
    h("div", { class: "cols" },
      h("div", { class: "card retouch" },
        h("h2", {}, "Agent de retouche"),
        h("p", { class: "muted" }, "Décris le changement de style en français : l'agent produit une nouvelle version du template. Le contenu ne change pas. En cas d'échec, la version précédente reste en ligne."),
        instruction,
        h("div", { class: "row" }, retouchButton, retouchMessage),
      ),
      h("div", { class: "card" },
        h("h2", {}, "Contenu"),
        h("p", { class: "hint" }, "Les images se changent avec image_1_url, image_2_url et logo_url (liens https). Une valeur vide masque le bloc concerné."),
        slotEditors,
      ),
    ),
  );
  loadOriginal();
}

// ---------- boot ----------

function stopPolling() {
  clearInterval(state.timer);
  state.timer = null;
}

function startPolling() {
  stopPolling();
  state.timer = setInterval(async () => {
    try {
      await refreshList();
      if (state.selected) await refreshDetail();
    } catch { /* auth failures are handled in api(); anything else is retried on the next tick */ }
  }, 5000);
}

async function start() {
  if (!getKey()) { renderLogin(); return; }
  try {
    state.meta = await api("GET", "/meta");
    state.jobs = await api("GET", "");
  } catch (error) {
    if (error.message !== "auth") renderLogin(error.message);
    return;
  }
  renderShell();
  startPolling();
}

logoutButton.addEventListener("click", () => {
  sessionStorage.removeItem(KEY_STORAGE);
  stopPolling();
  state.selected = null;
  state.detail = null;
  clearOriginals();
  renderLogin();
});

start();
