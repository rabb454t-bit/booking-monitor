# booking-monitor

Checks 253 public county jail booking rosters every 30 minutes and posts **new** bookings to the
🅿️ BONDING LIST Telegram channel. Runs on **GitHub Actions** (`.github/workflows/booking-check.yml`)
with state and publishing handled by the **`booking-relay` Cloudflare Worker** — no Grok Bot usage.

## How it fits together

```
GitHub Actions (self-chaining workflow_dispatch every ~30 min + cron */30 backup + Cloudflare watchdog)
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
* `concurrency: booking-check` (on the `check` job) keeps checks from overlapping; a newer queued check replaces an older queued one.
* **Reliable 30-minute beat.** GitHub's `schedule:` cron is best-effort (observed: runs 6-9 hours apart on this quiet repo), so
  (1) each run's `next` job waits until ~30 min after that run started and re-dispatches the workflow itself
  (`workflow_dispatch` with the built-in `GITHUB_TOKEN` is allowed; a guard makes chains converge to one);
  (2) the `*/30` cron stays as a backup; (3) the `booking-relay` Worker has a `*/5` Cron Trigger watchdog that dispatches
  the workflow if nothing is queued/running and the last run began >= 28 min ago. The watchdog needs the Worker secret
  `GH_DISPATCH_TOKEN` (fine-grained PAT, this repo only, Actions read+write); without it the watchdog is a no-op.
* **Photos.** Every post is a photo message. Real mugshot bytes (downloaded on the runner) when Telegram can take them,
  otherwise the sex-matched anonymous silhouette. A failed mugshot send falls back to the silhouette (never text-only);
  the run log ends with a `PHOTO REPORT`.

## Counties
253 total. Adapters: `counties.py` (Lee, Polk, Orange, Iron, Bexar), `counties_more.py` (FL/GA/IN), `counties_tx.py` (TX),
`counties_wc.py` (OR/WA/CA), `counties_mt.py` (AZ/NM), `counties_mwse.py` (Midwest/Southeast Zuercher + New World),
`counties_mne.py` (BM-9: CO, MT, ME, NH Zuercher; KS WordPress + sheriff-platform rosters; Dickinson KS New World;
Ada + Bonner ID; Salt Lake + Weber UT; Mayes + Oklahoma County OK),
`counties_p300.py` (Push-to-300 batch 1: Will IL + Allen/Muskingum OH New World; Etowah/Escambia/Chilton AL,
Lauderdale MS, Mississippi/Hempstead/Izard AR roster.php; New Hanover/Cabarrus/Alamance/Iredell/Union NC P2C; Alachua FL),
`counties_p300b2.py` (Push-to-300 batch 2: 33 roster.php / inmate-roster counties in AL, AR, MO, MS, LA, IN;
St. John the Baptist LA + Cass MO Zuercher; Houston, Douglas, Lumpkin, Toombs GA Zuercher, placeholder photos),
`counties_p300b3.py` (Push-to-300 batch 3: Madison AL inmate-roster + detail charges/holds; Arlington VA New World;
Beauregard LA, Douglas WI, Cape Girardeau MO, Evangeline LA, Marion AL roster.php / inmate-roster; Warrick IN Zuercher;
Taylor FL SmartWEB; Barry MO roster.php table layout),
`counties_p300b4.py` (Push-to-300 batch 4: 9 CentralSquare cloud portals - East Baton Rouge, Terrebonne, Assumption LA,
Cleveland OK, Marshall IN, Clinton IA, Williams ND, Lincoln MT; Limestone AL + Buffalo NE Zuercher;
Faulkner, Hot Spring, Jefferson AR, Taney, Livingston, Morgan MO, Colbert AL roster; Ascension LA, Sebastian AR, Macon IL New World),
`counties_p300b5.py` (Push-to-300 batch 5: 13 Arkansas myr2m rosters incl. Craighead; 11 TX/LA Kologik rosters;
9 GA/TX InterOp Web jail populations (no mugshots; Address never parsed - see `test_no_address.py`); Gallatin MT CentralSquare).

## Manual run
Actions → *Booking check* → *Run workflow* (`publish` or `dry-run`).
Actions → *Deploy booking-relay Worker* → *Run workflow* (after adding the token secret).

## Files
`check_bookings.py` (entry), `counties*.py` (county adapters, stdlib only), `publish.py`, `gha_auth.py`,
`state_sync.py`, `config.json` (channel + bot username), `certs/` (pinned public intermediates),
`placeholders/*.jpg.b64` (decoded at run time), `relay/worker.js` + `relay/wrangler.toml` (source of the `booking-relay` Worker).
