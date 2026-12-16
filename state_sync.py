#!/usr/bin/env python3
"""Pull/push the monitor's seen-ID state from/to the booking-relay Worker (Cloudflare KV).

  python3 state_sync.py pull   # before the check; FAILS (non-zero) if state can't be loaded -> no backfill flood
  python3 state_sync.py push   # after the check; uploads only files that changed
  python3 state_sync.py merge-guard  # after pull: add back bookings posted by earlier runs whose state push failed
  python3 state_sync.py stage-guard  # after the check: copy the new state into .state_guard/ for the Actions cache
"""
from __future__ import annotations

import hashlib
import json
import os
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

import gha_auth

ROOT = Path(__file__).resolve().parent
RELAY = os.environ.get("BOOKING_RELAY_URL", "https://booking-relay.rabb454t.workers.dev").rstrip("/")
FILES = {
    "state": (ROOT / "state.json", True),  # (path, required)
    "wc_stale_ids": (ROOT / "wc_cache" / "stale_ids.json", False),
}
HASHES = ROOT / ".state_hashes.json"
MIN_COUNTIES = 50
GUARD_DIR = ROOT / ".state_guard"
SEED = ROOT / "posted_guard_seed.json"  # bookings posted while KV writes were failing (Dec 16 2026)


def _req(method: str, key: str, data: bytes | None = None) -> tuple[int, bytes]:
    last: Exception | None = None
    for attempt in range(5):
        req = urllib.request.Request(
            f"{RELAY}/state/{key}",
            data=data,
            method=method,
            headers={"Authorization": gha_auth.auth_header(), "Content-Type": "application/json",
                     "User-Agent": "booking-monitor-state-sync/1.0"},
        )
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                return resp.status, resp.read()
        except urllib.error.HTTPError as exc:
            if exc.code in (400, 401, 403, 404, 409):
                return exc.code, exc.read()
            last = exc
            try:
                detail = exc.read()[:200].decode("utf-8", "replace")
            except Exception:  # noqa: BLE001
                detail = ""
            print(f"{method} {key}: HTTP {exc.code} {detail} (attempt {attempt + 1}/5)", file=sys.stderr)
        except Exception as exc:  # noqa: BLE001
            last = exc
        if attempt < 4:
            time.sleep(3 * (attempt + 1))
    raise RuntimeError(f"{method} {key} failed: {last}")


def pull() -> int:
    hashes = {}
    for key, (path, required) in FILES.items():
        status, body = _req("GET", key)
        if status == 404 and not required:
            print(f"{key}: none stored (ok)")
            continue
        if status != 200:
            print(f"error: GET {key} -> HTTP {status}: {body[:200]!r}", file=sys.stderr)
            return 1
        data = json.loads(body)
        if key == "state":
            n = len(data.get("counties") or {})
            if n < MIN_COUNTIES:
                print(f"error: stored state has only {n} counties; refusing to run (would backfill)", file=sys.stderr)
                return 1
            print(f"state: {n} counties, last_run_at {data.get('last_run_at')}, {len(body)} bytes")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(body)
        hashes[key] = hashlib.sha256(body).hexdigest()
    HASHES.write_text(json.dumps(hashes))
    return 0


def _seen_block(state: dict, slug: str) -> dict:
    if slug == "lee":
        if not isinstance(state.get("seen"), dict):
            state["seen"] = {}
        return state["seen"]
    counties = state.setdefault("counties", {})
    block = counties.setdefault(slug, {})
    if not isinstance(block.get("seen"), dict):
        block["seen"] = {}
    return block["seen"]


def _merge_state(state: dict, other: dict) -> int:
    """Union of seen IDs (never removes anything). Lee lives in top-level 'seen'."""
    added = 0
    for bid, entry in (other.get("seen") or {}).items():
        lee = _seen_block(state, "lee")
        if bid not in lee:
            lee[bid] = entry
            added += 1
    for slug, block in (other.get("counties") or {}).items():
        if not isinstance(block, dict):
            continue
        dst = _seen_block(state, slug)
        for bid, entry in (block.get("seen") or {}).items():
            if bid not in dst:
                dst[bid] = entry
                added += 1
        if slug != "lee" and block.get("stale"):
            d = state["counties"][slug]
            d["stale"] = sorted(set(map(str, d.get("stale", []))) | set(map(str, block["stale"])))
    return added


def merge_guard() -> int:
    """Runs after pull. The KV state can lag behind when a previous push failed (e.g. KV daily write limit);
    the Actions cache holds the state each earlier run produced, and the seed lists bookings posted in that gap."""
    state_path = FILES["state"][0]
    state = json.loads(state_path.read_text())
    added = 0
    g = GUARD_DIR / "state.json"
    if g.exists():
        try:
            other = json.loads(g.read_text())
            if isinstance(other, dict) and len(other.get("counties") or {}) >= MIN_COUNTIES:
                n = _merge_state(state, other)
                added += n
                print(f"guard cache: merged {n} seen booking(s) (guard last_run_at {other.get('last_run_at')})")
            else:
                print("guard cache: ignored (unexpected content)")
        except Exception as exc:  # noqa: BLE001
            print(f"guard cache: ignored ({exc})")
    else:
        print("guard cache: none")
    gw = GUARD_DIR / "wc_stale_ids.json"
    wc = FILES["wc_stale_ids"][0]
    if gw.exists():
        try:
            a = json.loads(gw.read_text())
            b = json.loads(wc.read_text()) if wc.exists() else {}
            if isinstance(a, dict) and isinstance(b, dict):
                for k, v in a.items():
                    if isinstance(v, list):
                        b[k] = sorted(set(map(str, b.get(k, []) if isinstance(b.get(k), list) else [])) | set(map(str, v)))
                    elif k not in b:
                        b[k] = v
                wc.parent.mkdir(parents=True, exist_ok=True)
                wc.write_text(json.dumps(b))
        except Exception as exc:  # noqa: BLE001
            print(f"guard wc_stale_ids: ignored ({exc})")
    if SEED.exists():
        try:
            seed = json.loads(SEED.read_text())
            n = 0
            for slug, ids in (seed.get("posted") or {}).items():
                dst = _seen_block(state, slug)
                for bid in ids:
                    if str(bid) not in dst:
                        dst[str(bid)] = {"first_seen_at": seed.get("note", "posted-guard seed"), "seeded": True}
                        n += 1
            added += n
            print(f"guard seed: merged {n} posted booking(s)")
        except Exception as exc:  # noqa: BLE001
            print(f"guard seed: ignored ({exc})")
    if added:
        state_path.write_text(json.dumps(state, indent=2, sort_keys=True) + "\n")
    print(f"guard: {added} booking(s) added to state")
    return 0


def stage_guard() -> int:
    GUARD_DIR.mkdir(parents=True, exist_ok=True)
    for key, (path, _req_) in FILES.items():
        if path.exists():
            (GUARD_DIR / f"{key}.json").write_bytes(path.read_bytes())
    print("guard staged:", sorted(p.name for p in GUARD_DIR.iterdir()))
    return 0


def push() -> int:
    hashes = json.loads(HASHES.read_text()) if HASHES.exists() else {}
    rc = 0
    for key, (path, _required) in FILES.items():
        if not path.exists():
            continue
        body = path.read_bytes()
        if hashlib.sha256(body).hexdigest() == hashes.get(key):
            print(f"{key}: unchanged")
            continue
        json.loads(body)  # never upload a corrupt file
        status, resp = _req("PUT", key, body)
        print(f"{key}: PUT -> HTTP {status} {resp[:200].decode('utf-8', 'replace')}")
        if status != 200:
            rc = 1
    return rc


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else ""
    sys.exit({"pull": pull, "push": push, "merge-guard": merge_guard, "stage-guard": stage_guard}.get(cmd, lambda: 2)())
