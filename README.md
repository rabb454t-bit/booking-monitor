# booking-monitor

Checks 134 public county jail booking rosters every 30 minutes and posts **new** bookings to the
🅿️ BONDING LIST Telegram channel. Runs on **GitHub Actions** (`.github/workflows/booking-check.yml`)
with state and publishing handled by the **`booking-relay` Cloudflare Worker** — no Grok Bot usage.

## How it fits together

```
GitHub Actions (cron */30, workflow_dispatch)
  ├─ state_sync.py pull   GET  booking-relay/state/{state,wc_stale_ids}   (Cloudflare KV: booking-monitor-state)
  ├─ check_bookings.py --publish
  │     └─ publish.py     POST booking-relay/publish  ──service binding──▶ press-bot /publish ──▶ Telegram
  └─ state_sync.py push   PUT  booking-relay/state/…   (only if changed; previous kept at <key>.prev)
```

* **No secrets in GitHub for the check.** The booking-check workflow requests a short-lived GitHub OIDC token (`id-token: write`,
  audience `booking-relay`). The relay verifies its signature against GitHub's JWKS and requires
  repository `rabb454t-bit/booking-monitor` (+ repository id) and ref `refs/heads/main`.
  The press-bot `PUBLISH_SECRET` lives only as a Cloudflare secret on the relay.
* **Automatic Worker deployments.** Pushes to `relay/` (or the deploy workflow) trigger `.github/workflows/deploy-relay.yml`,
  which runs `wrangler deploy` via the official Cloudflare action. Requires the `CLOUDFLARE_API_TOKEN` secret
  (Workers Scripts Edit permission) in the repo settings. Account ID is hard-coded.
* **No backfill floods.** `state_sync.py pull` fails the job if state can't be loaded (or has < 50 counties);
  `check_bookings.py` aborts before any state change if publishing isn't ready; the relay refuses a state
  write that drops >10% of counties. A county's first successful run auto-seeds (records current bookings, posts nothing),
  so newly added counties never backfill. Per-county cap 12 / global cap 45 posts per run still apply.
* `concurrency: booking-check` keeps runs from overlapping.

## Counties
134 total. Adapters: `counties.py` (Lee, Polk, Orange, Iron, Bexar), `counties_more.py` (FL/GA/IN), `counties_tx.py` (TX),
`counties_wc.py` (OR/WA/CA), `counties_mt.py` (AZ/NM), `counties_mwse.py` (Midwest/Southeast Zuercher + New World),
`counties_mne.py` (BM-9: CO, MT, ME, NH Zuercher; KS WordPress + sheriff-platform rosters; Dickinson KS New World;
Ada + Bonner ID; Salt Lake + Weber UT; Mayes + Oklahoma County OK).

## Manual run
Actions → *Booking check* → *Run workflow* (`publish` or `dry-run`).
Actions → *Deploy booking-relay Worker* → *Run workflow* (after adding the token secret).

## Files
`check_bookings.py` (entry), `counties*.py` (county adapters, stdlib only), `publish.py`, `gha_auth.py`,
`state_sync.py`, `config.json` (channel + bot username), `certs/` (pinned public intermediates),
`placeholders/*.jpg.b64` (decoded at run time), `relay/worker.js` + `relay/wrangler.toml` (source of the `booking-relay` Worker).
