#!/usr/bin/env python3
"""Publish booking posts to the press-bot /publish endpoint.

Reads:
  - auth: GitHub Actions OIDC token when BOOKING_MONITOR_OIDC_AUDIENCE is set, else PUBLISH_SECRET env,
    else ./publish_secret (or BOOKING_MONITOR_PUBLISH_SECRET_FILE)
  - chat_id / URL from /workspace/booking-monitor/config.json or env vars
    BOOKING_MONITOR_CHAT_ID, BOOKING_MONITOR_PUBLISH_URL

Does not print the publish secret.
"""

from __future__ import annotations

import base64
import json
import os
import ssl
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent
DEFAULT_CONFIG = ROOT / "config.json"
DEFAULT_SECRET = ROOT / "publish_secret"
DEFAULT_URL = "https://press-bot.rabb454t.workers.dev/publish"
PLACEHOLDERS_DIR = ROOT / "placeholders"
PLACEHOLDER_FILES = {
    "male": PLACEHOLDERS_DIR / "male.jpg",
    "female": PLACEHOLDERS_DIR / "female.jpg",
    "unknown": PLACEHOLDERS_DIR / "unknown.jpg",
}
_SEX_KEYS = (
    "sex",
    "Sex",
    "SEX",
    "gender",
    "Gender",
    "GENDER",
    "sexCode",
    "SexCode",
    "inmateSex",
    "SEX_CODE",
)
_IMAGE_KEYS = (
    "image",
    "Image",
    "IMAGE",
    "photo",
    "Photo",
    "mugshot",
    "mugShot",
    "photoUrl",
    "imageUrl",
    "image_url",
    "photo_url",
)
_MALE_TOKENS = frozenset({"m", "male", "man", "men", "boy"})
_FEMALE_TOKENS = frozenset({"f", "female", "w", "woman", "women", "girl", "wf"})


class PublishConfigError(RuntimeError):
    pass


def load_config(config_path: Path | None = None) -> dict[str, Any]:
    path = config_path or Path(os.environ.get("BOOKING_MONITOR_CONFIG", DEFAULT_CONFIG))
    data: dict[str, Any] = {}
    if path.exists():
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise PublishConfigError(f"config is not an object: {path}")
    url = os.environ.get("BOOKING_MONITOR_PUBLISH_URL") or data.get("publish_url") or DEFAULT_URL
    chat_id = os.environ.get("BOOKING_MONITOR_CHAT_ID") or data.get("chat_id")
    if chat_id is not None:
        chat_id = str(chat_id).strip() or None
    bot_username = os.environ.get("BOOKING_MONITOR_BOT_USERNAME") or data.get("bot_username")
    if bot_username is not None:
        bot_username = str(bot_username).strip().lstrip("@") or None
    return {
        "publish_url": str(url).rstrip("/"),
        "chat_id": chat_id,
        "bot_username": bot_username,
        "config_path": str(path),
    }


def load_secret(secret_path: Path | None = None) -> str:
    # GitHub Actions: short-lived OIDC token verified by the booking-relay Worker (no stored secret).
    if secret_path is None and os.environ.get("BOOKING_MONITOR_OIDC_AUDIENCE"):
        import gha_auth

        try:
            return gha_auth.oidc_token(os.environ["BOOKING_MONITOR_OIDC_AUDIENCE"])
        except Exception as exc:  # noqa: BLE001
            raise PublishConfigError(f"GitHub OIDC token unavailable: {exc}") from exc
    env_secret = os.environ.get("PUBLISH_SECRET", "").strip()
    if secret_path is None and env_secret:
        return env_secret
    path = secret_path or Path(os.environ.get("BOOKING_MONITOR_PUBLISH_SECRET_FILE", DEFAULT_SECRET))
    if not path.exists():
        raise PublishConfigError(f"publish secret file not found: {path}")
    value = path.read_text(encoding="utf-8").strip()
    if not value:
        raise PublishConfigError(f"publish secret file is empty: {path}")
    return value


def is_ready(config: dict[str, Any] | None = None) -> tuple[bool, str]:
    cfg = config or load_config()
    if not cfg.get("chat_id"):
        return False, (
            "Telegram chat_id is not set. Put the channel @username or numeric chat ID "
            f"in {cfg.get('config_path') or DEFAULT_CONFIG} (chat_id) or set BOOKING_MONITOR_CHAT_ID. "
            "The bot must be an admin in that channel with permission to post."
        )
    try:
        load_secret()
    except PublishConfigError as exc:
        return False, str(exc)
    return True, "ok"


def safe_start_param(value: str, max_len: int = 64) -> str:
    """Telegram start payloads allow A-Z, a-z, 0-9, underscore, and hyphen, max 64 chars."""
    cleaned = "".join(ch if ch.isalnum() or ch in "_-" else "_" for ch in str(value))
    return cleaned[:max_len]


# Private Utah/Washington posts land in the owner's DM and never go through the channel claim flow,
# so they get no "Booking Report" button. Add one: callback "brp" makes press-bot build the sheet
# from the post's own caption (same as the button on claimed DM copies).
OWNER_DM_CHAT_ID = "8296749144"


def with_booking_report_button(markup: dict[str, Any] | None) -> dict[str, Any]:
    rows = [list(r) for r in (markup or {}).get("inline_keyboard") or [] if isinstance(r, list)]
    if any(isinstance(b, dict) and str(b.get("callback_data") or "").startswith("brp") for r in rows for b in r):
        return {"inline_keyboard": rows}
    rows.append([{"text": "\U0001F4C4 Booking Report", "callback_data": "brp"}])
    return {"inline_keyboard": rows}


def booking_reply_markup(booking_id: str | None, bot_username: str | None) -> dict[str, Any] | None:
    if not bot_username:
        return None
    username = str(bot_username).strip().lstrip("@")
    if not username:
        return None
    safe_id = safe_start_param(booking_id or "unknown", max_len=48)
    return {
        "inline_keyboard": [
            [
                {
                    "text": "More",
                    "url": f"https://t.me/{username}?start=booking_{safe_id}",
                },
                {
                    "text": "Search detainee",
                    "url": f"https://t.me/{username}?start=search_{safe_id}",
                },
            ]
        ]
    }


def sex_key_from_record(rec: dict[str, Any] | None) -> str:
    """Map a booking record's sex/gender field to male, female, or unknown.

    Used only to choose a placeholder image. Never print this in post captions.
    """
    if not isinstance(rec, dict):
        return "unknown"
    for key in _SEX_KEYS:
        val = rec.get(key)
        if val is None:
            continue
        raw = str(val).strip().lower()
        if not raw:
            continue
        token = raw.replace("/", " ").replace("-", " ").split()[0].strip(".,;:()[]")
        if token in _MALE_TOKENS or token.startswith("male"):
            return "male"
        if token in _FEMALE_TOKENS or token.startswith("female"):
            return "female"
    return "unknown"


def placeholder_path(sex_key: str | None) -> Path:
    key = sex_key if sex_key in PLACEHOLDER_FILES else "unknown"
    path = PLACEHOLDER_FILES[key]
    if not path.is_file():
        raise FileNotFoundError(f"placeholder image missing: {path}")
    return path


def placeholder_base64(sex_key: str | None) -> str:
    return base64.b64encode(placeholder_path(sex_key).read_bytes()).decode("ascii")


def image_field(rec: dict[str, Any] | None) -> str | None:
    if not isinstance(rec, dict):
        return None
    for key in _IMAGE_KEYS:
        val = rec.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return None


def _strip_data_uri(value: str) -> str:
    text = value.strip()
    if text.lower().startswith("data:") and "," in text:
        return text.split(",", 1)[1].strip()
    return text


def is_valid_image_base64(value: str | None) -> bool:
    if not value or not str(value).strip():
        return False
    raw = _strip_data_uri(str(value))
    try:
        data = base64.b64decode(raw, validate=False)
    except Exception:  # noqa: BLE001
        return False
    if len(data) < 32:
        return False
    return (
        data[:3] == b"\xff\xd8\xff"
        or data[:8] == b"\x89PNG\r\n\x1a\n"
        or data[:6] in (b"GIF87a", b"GIF89a")
        or data[:2] == b"BM"
        or data[:4] == b"RIFF"
    )


def resolve_photo_for_booking(
    rec: dict[str, Any] | None,
    *,
    use_placeholder: bool = True,
    force_placeholder: bool = False,
) -> dict[str, Any]:
    """Choose a real mugshot when present, otherwise a sex-matched silhouette.

    Caption text should use photo_note() so sex/gender is never printed.
    """
    sex_key = sex_key_from_record(rec)
    image = None if force_placeholder else image_field(rec)
    if image:
        if image.startswith(("http://", "https://")):
            return {
                "kind": "url",
                "photo_url": image,
                "photo_base64": None,
                "used_placeholder": False,
                "sex_key": sex_key,
                "placeholder_file": None,
            }
        payload = _strip_data_uri(image)
        if is_valid_image_base64(payload):
            return {
                "kind": "mugshot",
                "photo_url": None,
                "photo_base64": payload,
                "used_placeholder": False,
                "sex_key": sex_key,
                "placeholder_file": None,
            }
        # Present but undecodable — fall through to placeholder when allowed.
    if not use_placeholder:
        return {
            "kind": "none",
            "photo_url": None,
            "photo_base64": None,
            "used_placeholder": False,
            "sex_key": sex_key,
            "placeholder_file": None,
        }
    path = placeholder_path(sex_key)
    return {
        "kind": "placeholder",
        "photo_url": None,
        "photo_base64": placeholder_base64(sex_key),
        "used_placeholder": True,
        "sex_key": sex_key,
        "placeholder_file": str(path),
    }


def photo_note(rec: dict[str, Any] | None, photo: dict[str, Any] | None = None) -> str:
    """Caption line for the Photo: field. Never includes sex or other descriptors."""
    info = photo if photo is not None else resolve_photo_for_booking(rec, use_placeholder=True)
    kind = info.get("kind")
    if kind == "url":
        return f"Mugshot available (URL: {info.get('photo_url')})"
    if kind == "mugshot":
        payload = str(info.get("photo_base64") or "")
        fmt = "JPEG" if payload.startswith("/9j/") else "image"
        return f"Mugshot available ({fmt}, base64 in official API; no public image URL)"
    return "No mugshot available (anonymous placeholder)"


def publish_post(
    *,
    text: str,
    photo_base64: str | None = None,
    photo_url: str | None = None,
    photo_caption: str | None = None,
    chat_id: str | None = None,
    parse_mode: str | None = None,
    booking_id: str | None = None,
    reply_markup: dict[str, Any] | None = None,
    config_path: Path | None = None,
    timeout: int = 45,
) -> dict[str, Any]:
    """POST one update to press-bot /publish. Raises on HTTP or network errors."""
    cfg = load_config(config_path)
    dest = chat_id or cfg.get("chat_id")
    if not dest:
        raise PublishConfigError("chat_id is not configured")
    secret = load_secret()
    markup = reply_markup
    if markup is None:
        markup = booking_reply_markup(booking_id, cfg.get("bot_username"))
    if str(dest).strip() == OWNER_DM_CHAT_ID:
        markup = with_booking_report_button(markup)
    body: dict[str, Any] = {"chat_id": dest, "text": text}
    if photo_base64:
        body["photo_base64"] = photo_base64
    if photo_url:
        body["photo_url"] = photo_url
    if photo_caption:
        body["photo_caption"] = photo_caption
    if parse_mode:
        body["parse_mode"] = parse_mode
    if markup:
        body["reply_markup"] = markup

    data = json.dumps(body).encode("utf-8")
    req = urllib.request.Request(
        cfg["publish_url"],
        data=data,
        method="POST",
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {secret}",
            "User-Agent": "BookingMonitor/1.0 (press-bot publish)",
        },
    )
    ctx = ssl.create_default_context()
    try:
        with urllib.request.urlopen(req, context=ctx, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8")
            parsed = json.loads(raw) if raw else {}
            return {"http_status": resp.status, "body": parsed}
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", "replace") if exc.fp else ""
        try:
            parsed = json.loads(raw) if raw else {}
        except json.JSONDecodeError:
            parsed = {"ok": False, "error": raw[:300]}
        raise RuntimeError(f"publish HTTP {exc.code}: {parsed}") from exc


if __name__ == "__main__":
    ready, reason = is_ready()
    print("ready" if ready else f"not ready: {reason}")
