// Visit tracking for the proposal pages: what the page sends, and what the server keeps.

const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;
// Link previews, mail scanners and crawlers load pages without a person looking at them.
const BOT = /bot|crawl|spider|slurp|preview|facebookexternalhit|linkedin|slack|whatsapp|telegram|discord|headless|lighthouse|pingdom|monitor|curl|wget|python|node-fetch|go-http|java\/|scanner/i;
const MAX_SECONDS = 4 * 60 * 60;
const clip = (value, max) => (typeof value === "string" ? value.slice(0, max) : null) || null;

export const isBot = (userAgent) => !userAgent || BOT.test(userAgent);

/** The row to store for one beacon, or null when it must be ignored. */
export function buildVisit(payload, { ip, geo, userAgent }) {
  if (!payload || !UUID.test(payload.job ?? "") || !UUID.test(payload.visit ?? "") || isBot(userAgent)) return null;
  const seconds = Math.max(0, Math.min(MAX_SECONDS, Math.floor(Number(payload.seconds) || 0)));
  const row = { id: payload.visit, job_id: payload.job, seconds, last_seen_at: new Date().toISOString() };
  if (payload.type === "start") {
    // Where the visitor is only matters once: later beacons just update the time.
    Object.assign(row, {
      ip: clip(ip, 64),
      country: clip(geo?.country?.code, 8),
      region: clip(geo?.subdivision?.name ?? geo?.subdivision?.code, 80),
      city: clip(geo?.city, 80),
      latitude: Number.isFinite(geo?.latitude) ? geo.latitude : null,
      longitude: Number.isFinite(geo?.longitude) ? geo.longitude : null,
      timezone: clip(geo?.timezone, 64),
      user_agent: clip(userAgent, 300),
      referrer: clip(payload.referrer, 300),
    });
  }
  return row;
}

/** The snippet added to every page. It tracks active time: the clock stops when the tab is hidden. */
export function trackerScript(jobId) {
  return `<script>(()=>{try{
var q=location.search;if(q.indexOf("me=1")>-1)localStorage.setItem("lp_notrack","1");
if(localStorage.getItem("lp_notrack")||navigator.doNotTrack==="1")return;
var job=${JSON.stringify(jobId)},visit=crypto.randomUUID(),secs=0,last=Date.now(),on=!document.hidden;
function send(type){var d=JSON.stringify({type:type,job:job,visit:visit,seconds:Math.round(secs),referrer:document.referrer});
if(!(navigator.sendBeacon&&navigator.sendBeacon("/api/track",d)))fetch("/api/track",{method:"POST",body:d,keepalive:true}).catch(function(){})}
function tick(){var n=Date.now();if(on)secs+=(n-last)/1000;last=n}
document.addEventListener("visibilitychange",function(){tick();on=!document.hidden;if(!on)send("ping")});
addEventListener("pagehide",function(){tick();send("ping")});
setInterval(function(){tick();if(on)send("ping")},15000);
send("start");
}catch(e){}})();</script>`;
}

/** Adds the tracker before </body>. Previews inside the admin (?v=...) are never tracked. */
export function withTracker(html, jobId, url) {
  if (url.searchParams.has("v") || !html.includes("</body>")) return html;
  return html.replace("</body>", () => `${trackerScript(jobId)}</body>`);
}
