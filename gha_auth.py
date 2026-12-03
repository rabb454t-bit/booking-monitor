"""GitHub Actions OIDC token helper (needs `permissions: id-token: write`). Never prints the token."""
from __future__ import annotations

import json
import os
import time
import urllib.parse
import urllib.request

_CACHE: dict[str, tuple[float, str]] = {}
_TTL = 180  # GitHub OIDC tokens are short-lived; refresh well before expiry


def oidc_token(audience: str) -> str:
    hit = _CACHE.get(audience)
    if hit and time.time() - hit[0] < _TTL:
        return hit[1]
    url = os.environ.get("ACTIONS_ID_TOKEN_REQUEST_URL")
    req_token = os.environ.get("ACTIONS_ID_TOKEN_REQUEST_TOKEN")
    if not url or not req_token:
        raise RuntimeError("ACTIONS_ID_TOKEN_REQUEST_URL/TOKEN missing (workflow needs permissions: id-token: write)")
    sep = "&" if "?" in url else "?"
    req = urllib.request.Request(
        f"{url}{sep}audience={urllib.parse.quote(audience)}",
        headers={"Authorization": f"Bearer {req_token}", "Accept": "application/json"},
    )
    last: Exception | None = None
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                value = json.loads(resp.read().decode("utf-8"))["value"]
            _CACHE[audience] = (time.time(), value)
            return value
        except Exception as exc:  # noqa: BLE001
            last = exc
            time.sleep(2 * (attempt + 1))
    raise RuntimeError(f"OIDC token request failed: {last}")


def auth_header(audience: str | None = None) -> str:
    aud = audience or os.environ.get("BOOKING_MONITOR_OIDC_AUDIENCE")
    if aud:
        return f"Bearer {oidc_token(aud)}"
    secret = os.environ.get("PUBLISH_SECRET", "").strip()
    if secret:
        return f"Bearer {secret}"
    raise RuntimeError("no auth: set BOOKING_MONITOR_OIDC_AUDIENCE (in Actions) or PUBLISH_SECRET")
