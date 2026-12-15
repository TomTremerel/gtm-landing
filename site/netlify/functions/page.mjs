import { render } from "./lib/render.mjs";
import { withTracker } from "./lib/track.mjs";

// Same for every page; a lp_content row named repo_url / repo_label overrides it for one job.
const REPO_URL = "https://github.com/TomTremerel/gtm-landing";
const REPO_LABEL = "See how this page was built";
const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

async function query(path) {
  const key = process.env.SUPABASE_SECRET_KEY;
  const response = await fetch(`${process.env.SUPABASE_URL}/rest/v1/${path}`, {
    headers: { apikey: key, Authorization: `Bearer ${key}` },
  });
  if (!response.ok) throw new Error(`${path} -> ${response.status}: ${await response.text()}`);
  return response.json();
}

const notFound = () => new Response("Not found", { status: 404, headers: { "X-Robots-Tag": "noindex" } });

export default async (request) => {
  // A rewrite keeps the original URL (/<uid>), so the uid is read from the path, not from a query string.
  const uid = new URL(request.url).pathname.split("/").filter(Boolean).pop() ?? "";
  if (!UUID.test(uid)) return notFound();

  try {
    const [jobs, templates, content] = await Promise.all([
      query(`lp_jobs?id=eq.${uid}&select=domain,status,author_name,cta_label,cta_url`),
      query(`lp_templates?job_id=eq.${uid}&is_current=eq.true&select=html&limit=1`),
      query(`lp_content?job_id=eq.${uid}&select=slot,value`),
    ]);
    const job = jobs[0];
    if (!job || job.status !== "ready" || !templates[0]) return notFound();

    const values = Object.fromEntries(content.map(({ slot, value }) => [slot, value]));
    Object.assign(values, {
      author_name: job.author_name,
      cta_label: job.cta_label,
      cta_url: job.cta_url,
    });
    // The researcher stores the site's own icon as the logo_url slot; Google's favicon service is the blurry fallback.
    values.repo_url ||= REPO_URL;
    values.repo_label ||= REPO_LABEL;
    values.logo_url ||= `https://www.google.com/s2/favicons?domain=${encodeURIComponent(job.domain)}&sz=128`;

    const html = withTracker(render(templates[0].html, values), uid, new URL(request.url));
    return new Response(html, {
      headers: {
        "Content-Type": "text/html; charset=utf-8",
        // These pages imitate a company's look: keep them out of search engines.
        "X-Robots-Tag": "noindex, nofollow",
        "Cache-Control": "public, max-age=60",
      },
    });
  } catch (error) {
    console.error(error);
    return new Response("Server error", { status: 500 });
  }
};
