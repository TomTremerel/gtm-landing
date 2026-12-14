import assert from "node:assert/strict";
import { test } from "node:test";

import { render } from "./render.mjs";

const TEMPLATE = `<!DOCTYPE html><html><head><style>.a{color:red}</style></head><body>
<h1>{{company_name}}</h1>
<div data-if="icp_summary"><span>Label</span>{{icp_summary}}</div>
<div data-if="competitor_1_name"><a href="https://{{competitor_1_domain}}">{{competitor_1_name}}</a></div>
<a href="{{cta_url}}">{{cta_label}}</a>
</body></html>`;

test("replaces placeholders and escapes values", () => {
  const html = render(TEMPLATE, { company_name: "<b>Ramp & Co</b>", cta_label: "Go", cta_url: "mailto:a@b.co?subject=x&body=y" });
  assert.match(html, /<h1>&lt;b&gt;Ramp &amp; Co&lt;\/b&gt;<\/h1>/);
  assert.match(html, /href="mailto:a@b\.co\?subject=x&amp;body=y"/);
  assert.doesNotMatch(html, /\{\{/);
});

test("removes a block when its slot is empty and keeps it, without data-if, otherwise", () => {
  const empty = render(TEMPLATE, { icp_summary: "  ", competitor_1_name: null });
  assert.doesNotMatch(empty, /Label|data-if|competitor/);
  const filled = render(TEMPLATE, { icp_summary: "SMBs", competitor_1_name: "Brex", competitor_1_domain: "brex.com" });
  assert.match(filled, /<span>Label<\/span>SMBs/);
  assert.match(filled, /<a href="https:\/\/brex\.com">Brex<\/a>/);
  assert.doesNotMatch(filled, /data-if/);
});

test("refuses unsafe link targets", () => {
  const html = render(TEMPLATE, { cta_url: "javascript:alert(1)", competitor_1_name: "X", competitor_1_domain: 'evil.com"><script>' });
  assert.match(html, /<a href="">/);
  assert.match(html, /<a href="https:\/\/">X<\/a>/);
});

test("turns | separators into dots, keeps doctype and style content", () => {
  const html = render("<!doctype html><style>.a{color:red}</style><p>{{icp_triggers}}</p>", { icp_triggers: "A | B|C" });
  assert.match(html, /^<!doctype html>/i);
  assert.match(html, /\.a\{color:red\}/);
  assert.match(html, /<p>A · B · C<\/p>/);
});

test("does not re-expand placeholders found inside values", () => {
  const html = render("<p>{{icp_summary}}</p>", { icp_summary: "{{cta_url}}", cta_url: "https://x.co" });
  assert.match(html, /<p>\{\{cta_url\}\}<\/p>/);
});

test("uses the logo as tab icon, https only", () => {
  const page = "<!doctype html><html><head><title>t</title></head><body><img src=\"{{logo_url}}\"></body></html>";
  const html = render(page, { logo_url: "https://ramp.com/apple-touch-icon.png" });
  assert.match(html, /<head><link rel="icon" href="https:\/\/ramp\.com\/apple-touch-icon\.png">/);
  assert.match(html, /<img src="https:\/\/ramp\.com\/apple-touch-icon\.png">/);
  const unsafe = render(page, { logo_url: "http://x.co/a.png" });
  assert.doesNotMatch(unsafe, /rel="icon"|x\.co/);
});

test("repo_url must be https", () => {
  const page = '<a href="{{repo_url}}">{{repo_label}}</a>';
  assert.match(render(page, { repo_url: "https://github.com/a/b", repo_label: "Code" }), /<a href="https:\/\/github\.com\/a\/b">Code<\/a>/);
  assert.match(render(page, { repo_url: "javascript:alert(1)", repo_label: "Code" }), /<a href="">Code<\/a>/);
});

test("contact photo must be https and the LinkedIn link must be a linkedin.com profile", () => {
  const page = '<img src="{{lookalike_1_contact_photo}}"><a href="{{lookalike_1_contact_linkedin}}">in</a>';
  const ok = render(page, { lookalike_1_contact_photo: "https://media.licdn.com/a.jpg", lookalike_1_contact_linkedin: "https://www.linkedin.com/in/claire-martin" });
  assert.match(ok, /src="https:\/\/media\.licdn\.com\/a\.jpg"/);
  assert.match(ok, /href="https:\/\/www\.linkedin\.com\/in\/claire-martin"/);
  for (const bad of ["https://evil.com/in/x", "javascript:alert(1)", "http://www.linkedin.com/in/x", "https://linkedin.com.evil.com/in/x"]) {
    assert.match(render(page, { lookalike_1_contact_photo: "http://x.co/a.jpg", lookalike_1_contact_linkedin: bad }), /<img src=""><a href="">in<\/a>/);
  }
});
