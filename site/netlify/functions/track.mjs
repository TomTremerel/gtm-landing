import { buildVisit } from "./lib/track.mjs";

const done = () => new Response(null, { status: 204 });

export default async (request, context) => {
  if (request.method !== "POST") return new Response(null, { status: 405 });
  try {
    const text = await request.text();
    if (text.length > 2000) return done();
    const row = buildVisit(JSON.parse(text), {
      ip: context.ip,
      geo: context.geo,
      userAgent: request.headers.get("user-agent") ?? "",
    });
    if (!row) return done();
    // Upsert by visit id: the first beacon creates the row, the next ones only move the time forward.
    // An unknown job id fails on the foreign key, so nobody can fill the table for pages that do not exist.
    const key = process.env.SUPABASE_SECRET_KEY;
    const response = await fetch(`${process.env.SUPABASE_URL}/rest/v1/lp_visits?on_conflict=id`, {
      method: "POST",
      headers: { apikey: key, Authorization: `Bearer ${key}`, "Content-Type": "application/json", Prefer: "resolution=merge-duplicates,return=minimal" },
      body: JSON.stringify(row),
    });
    if (!response.ok && response.status !== 409) console.error("lp_visits", response.status, await response.text());
  } catch (error) {
    console.error("track", error);
  }
  return done(); // a tracking problem must never show on the page
};
