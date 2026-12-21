// PUPScan keep-alive.
// One job: make a real request to the site on a schedule, so the free Render
// instance never sits idle long enough to spin down.
//
// Deployed by Cloudflare's Git integration from this folder only. Nothing here
// is imported by the Flask app, and Render ignores this directory.

const SITE = "https://pupscan.onrender.com/";

export default {
  // Runs on the Cron Trigger declared in wrangler.toml.
  async scheduled(event, env, ctx) {
    ctx.waitUntil(ping());
  },

  // Runs if the Worker's own URL is opened, so one ping can be tested by hand
  // without waiting for the cron.
  async fetch() {
    return Response.json(await ping());
  },
};

async function ping() {
  const started = Date.now();
  try {
    const response = await fetch(SITE, {
      method: "GET",
      // A real User-Agent, so the origin sees an ordinary request.
      headers: { "User-Agent": "PUPScan keep-alive (Cloudflare Worker cron)" },
      // The point is to reach the origin, never a cached copy.
      cf: { cacheTtl: 0, cacheEverything: false },
      // A cold Render boot takes about 23 seconds.
      signal: AbortSignal.timeout(60000),
    });
    // Drop the body: the request reaching the origin is all that matters, and
    // the free plan gives a cron invocation only 10ms of CPU.
    await response.body?.cancel();
    const result = { status: response.status, ms: Date.now() - started };
    console.log("pupscan ping", JSON.stringify(result));
    return result;
  } catch (error) {
    console.log("pupscan ping failed", String(error));
    return { error: String(error), ms: Date.now() - started };
  }
}
