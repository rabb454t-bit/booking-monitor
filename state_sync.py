#!/usr/bin/env python3
"""Pull/push the monitor's seen-ID state from/to the booking-relay Worker (Cloudflare KV).

  python3 state_sync.py pull   # before the check; FAILS (non-zero) if state can't be loaded -> no backfill flood
  python3 state_sync.py push   # after the check; uploads only files that changed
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


def _req(method: str, key: str, data: bytes | None = None) -> tuple[int, bytes]:
    last: Exception | None = None
    for attempt in range(4):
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
        except Exception as exc:  # noqa: BLE001
            last = exc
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
    sys.exit(pull() if cmd == "pull" else push() if cmd == "push" else 2)
