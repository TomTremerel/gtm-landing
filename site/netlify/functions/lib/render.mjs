import { parse } from "node-html-parser";

const PLACEHOLDER = /\{\{\s*([a-z0-9_]+)\s*\}\}/g;
const ESCAPES = { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" };
const escapeHtml = (text) => text.replace(/[&<>"']/g, (c) => ESCAPES[c]);

// Values come from an LLM or from the admin: only safe link targets get through.
function cleanValue(slot, value) {
  const text = (value ?? "").trim();
  if (slot === "cta_url") return /^(mailto:|https:\/\/)/i.test(text) ? text : "";
  if (slot === "logo_url" || slot === "repo_url" || /^image_\d+_url$/.test(slot)) return /^https:\/\//i.test(text) ? text : "";
  if (/^lookalike_\d_contact_photo$/.test(slot)) return /^https:\/\//i.test(text) ? text : "";
  if (/^lookalike_\d_contact_linkedin$/.test(slot)) return /^https:\/\/([a-z]{2,3}\.)?linkedin\.com\/in\//i.test(text) ? text : "";
  if (slot.endsWith("_domain")) return /^[a-z0-9.-]+$/i.test(text) ? text : "";
  // The researcher separates list items with "|".
  return text.replace(/\s*\|\s*/g, " · ");
}

/** Fill a template: drop blocks whose slot is empty, then replace each {{slot}} by its escaped value. */
export function render(templateHtml, rawValues) {
  const values = Object.fromEntries(
    Object.entries(rawValues).map(([slot, value]) => [slot, cleanValue(slot, value)]),
  );
  const root = parse(templateHtml, { blockTextElements: { script: true, style: true, noscript: true, pre: true } });
  for (const el of root.querySelectorAll("[data-if]")) {
    if (values[el.getAttribute("data-if")]) el.removeAttribute("data-if");
    else el.remove();
  }
  if (values.logo_url) {
    root.querySelector("head")?.insertAdjacentHTML("afterbegin", `<link rel="icon" href="${escapeHtml(values.logo_url)}">`);
  }
  const html = root.toString().replace(PLACEHOLDER, (_, slot) => escapeHtml(values[slot] ?? ""));
  return /^\s*<!doctype/i.test(html) ? html : `<!doctype html>${html}`;
}
