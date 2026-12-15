import test from "node:test";
import assert from "node:assert/strict";
import { buildVisit, isBot, trackerScript, withTracker } from "./track.mjs";

const JOB = "11111111-1111-4111-8111-111111111111";
const VISIT = "22222222-2222-4222-8222-222222222222";
const UA = "Mozilla/5.0 (Macintosh) AppleWebKit/537.36 Chrome/124 Safari/537.36";
const geo = { city: "Paris", country: { code: "FR" }, subdivision: { name: "Île-de-France" }, latitude: 48.85, longitude: 2.35, timezone: "Europe/Paris" };

test("a start beacon keeps who and where, a ping only moves the time", () => {
  const start = buildVisit({ type: "start", job: JOB, visit: VISIT, seconds: 0, referrer: "https://mail.google.com/" }, { ip: "203.0.113.7", geo, userAgent: UA });
  assert.equal(start.ip, "203.0.113.7");
  assert.equal(start.city, "Paris");
  assert.equal(start.country, "FR");
  assert.equal(start.referrer, "https://mail.google.com/");
  const ping = buildVisit({ type: "ping", job: JOB, visit: VISIT, seconds: 42.9 }, { ip: "203.0.113.7", geo, userAgent: UA });
  assert.equal(ping.seconds, 42);
  assert.ok(!("ip" in ping) && !("city" in ping), "a ping must not overwrite the location");
});

test("bots, bad ids and absurd values are ignored or clamped", () => {
  assert.equal(buildVisit({ type: "start", job: JOB, visit: VISIT }, { userAgent: "Slackbot-LinkExpanding 1.0" }), null);
  assert.equal(buildVisit({ type: "start", job: "x", visit: VISIT }, { userAgent: UA }), null);
  assert.equal(buildVisit({ type: "start", job: JOB, visit: "../" }, { userAgent: UA }), null);
  assert.equal(buildVisit(null, { userAgent: UA }), null);
  assert.equal(buildVisit({ type: "ping", job: JOB, visit: VISIT, seconds: 99999999 }, { userAgent: UA }).seconds, 4 * 60 * 60);
  assert.equal(buildVisit({ type: "ping", job: JOB, visit: VISIT, seconds: -5 }, { userAgent: UA }).seconds, 0);
  assert.equal(buildVisit({ type: "ping", job: JOB, visit: VISIT, seconds: "abc" }, { userAgent: UA }).seconds, 0);
  assert.ok(isBot("") && isBot("curl/8.1") && isBot("LinkedInBot/1.0") && !isBot(UA));
});

test("long text is clipped", () => {
  const row = buildVisit({ type: "start", job: JOB, visit: VISIT, referrer: "x".repeat(5000) }, { ip: "1.1.1.1", userAgent: UA + "y".repeat(900) });
  assert.equal(row.referrer.length, 300);
  assert.equal(row.user_agent.length, 300);
});

test("the tracker is added once before </body>, skipped for admin previews and for pages without a body", () => {
  const page = "<html><body><p>$&</p></body></html>";
  const out = withTracker(page, JOB, new URL("https://x.co/" + JOB));
  assert.equal(out.match(/<script>/g).length, 1);
  assert.ok(out.includes("<p>$&</p>"), "replacement patterns in the page must stay untouched");
  assert.ok(out.indexOf("<script>") < out.indexOf("</body>"));
  assert.equal(withTracker(page, JOB, new URL("https://x.co/" + JOB + "?v=123")), page);
  assert.equal(withTracker("<p>no body</p>", JOB, new URL("https://x.co/a")), "<p>no body</p>");
});

test("the script embeds the job id as a JSON string and honours the opt-outs", () => {
  const script = trackerScript(JOB);
  assert.ok(script.includes("/api/r") && !script.includes("/api/track") && script.includes(`"${JOB}"`) && script.includes("lp_notrack") && script.includes("doNotTrack") && script.includes("sendBeacon"));
  assert.ok(!script.includes("</script><"), "no early script end");
});
