# PUPScan keep-alive Worker

A Cloudflare Worker that requests https://pupscan.onrender.com/ every five
minutes so the free Render web service never sits idle long enough to spin down.
Render spins a free instance down after 15 minutes without traffic.

It is deployed on its own, by Cloudflare's Git integration, with this directory
as the root. Render builds the repository root and never looks in here.

## What it does

`worker.js` has a `scheduled()` handler for the cron trigger and a `fetch()`
handler so opening the Worker's own URL runs one ping immediately. Each ping
sends a real `User-Agent`, refuses a cached copy, allows 60 seconds for a cold
boot, and cancels the response body so the invocation stays well inside the free
plan's 10ms of CPU per cron run.

`wrangler.toml` declares the entry point, the name, the compatibility date, and
the `*/5 * * * *` cron trigger. Changing the schedule means editing the `crons`
list here and redeploying.

## The two limits

- It prevents the idle spin-down. That is the whole point.
- It does not remove the ~23 second cold start. If the instance has already spun
  down, because of a deploy, a restart, or a ping that never arrived, the next
  request still pays that cold start. Only a paid Render instance removes it.

The GitHub Actions workflow at `.github/workflows/keep-awake.yml` stays as a
manual ping button; it is not required by this Worker.
