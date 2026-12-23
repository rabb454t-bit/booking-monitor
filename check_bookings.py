#!/usr/bin/env python3
"""Multi-county jail booking monitor (Lee FL, Polk FL, Orange FL, Iron UT, Bexar TX).

Fetches recent public jail bookings from each county's public roster, filters strictly
to the last N hours, and formats spaced-out, emoji Telegram channel updates. Each county
 is isolated: one site failing never blocks the others.

Usage:
  python3 check_bookings.py --sample          # print recent posts; do not update state
  python3 check_bookings.py --dry-run         # show what would be posted as new; no state write
  python3 check_bookings.py                   # print only unseen bookings and record them
  python3 check_bookings.py --hours 24 --limit 5
  python3 check_bookings.py --publish         # check ALL counties; POST new bookings to press-bot /publish
  python3 check_bookings.py --county polk     # single county (lee, polk, orange, iron, bexar; repeatable)
  python3 check_bookings.py --seed            # record current bookings as seen WITHOUT posting

Never includes old-year records (e.g. 2014). Does not print or store
mugshot image bytes, home addresses, or dates of birth.
"""

from __future__ import annotations

import argparse
import os
import re
import json
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

# Make sibling modules importable no matter which directory the routine runs from.
sys.path.insert(0, str(Path(__file__).resolve().parent))

import counties as cty  # noqa: E402
import counties_more as more  # noqa: E402
import counties_tx as tx  # noqa: E402
import counties_wc as wc  # noqa: E402
import counties_mt as mt  # noqa: E402
import counties_mwse as mwse  # noqa: E402
import counties_mne as mne  # noqa: E402
import counties_p300 as p300  # noqa: E402
import counties_p300b2 as b2  # noqa: E402
import counties_p300b3 as b3  # noqa: E402
import counties_p300b4 as b4  # noqa: E402
import counties_p300b5 as b5  # noqa: E402
from publish import (
    is_ready as publish_is_ready,
    placeholder_base64,
    publish_post,
    resolve_photo_for_booking,
)

EASTERN = ZoneInfo("America/New_York")
BASE_URL = "https://www.sheriffleefl.org"
BOOKINGS_PATH = "/public-api/bookings"
USER_AGENT = (
    "BookingMonitor/1.0 (practice monitor; public records; "
    "+https://www.sheriffleefl.org/arrest-search/)"
)
DEFAULT_HOURS = 48
PAGE_SIZE = 100
CHARGE_DELAY_SEC = 0.2
# Hard floor: never accept a booking year this old, even if the clock is wrong.
MIN_BOOKING_YEAR = 2025

STATE_PATH = Path(__file__).resolve().parent / "state.json"


def now_eastern() -> datetime:
    return datetime.now(EASTERN)


def parse_lee_datetime(value: str | None) -> datetime | None:
    """Parse Lee County naive timestamps as America/New_York local time."""
    if not value:
        return None
    text = str(value).strip()
    if not text:
        return None
    for fmt in (
        "%Y-%m-%d %H:%M:%S.%f",
        "%Y-%m-%d %H:%M:%S",
        "%Y-%m-%d",
        "%Y-%m-%dT%H:%M:%S.%f",
        "%Y-%m-%dT%H:%M:%S",
    ):
        try:
            return datetime.strptime(text.replace("Z", ""), fmt).replace(tzinfo=EASTERN)
        except ValueError:
            continue
    return None


def format_when(dt: datetime | None, raw: str | None = None) -> str:
    if dt is None:
        return raw or "unknown"
    return dt.strftime("%a, %b %-d, %Y, %-I:%M %p ET")


def display_name(rec: dict[str, Any]) -> str:
    parts = [
        str(rec.get("givenName") or "").strip(),
        str(rec.get("middleName") or "").strip(),
        str(rec.get("surName") or "").strip(),
    ]
    suffix = str(rec.get("suffixName") or "").strip()
    name = " ".join(p for p in parts if p)
    if suffix:
        name = f"{name} {suffix}".strip()
    return name or "Name not listed"


MIN_AGE_YEARS = 0
MAX_AGE_YEARS = 120
_AGE_KEYS = ("age", "Age", "AGE", "inmateAge", "inmate_age", "personAge")
_DOB_KEYS = (
    "birthDate",
    "BirthDate",
    "birth_date",
    "dateOfBirth",
    "date_of_birth",
    "dob",
    "DOB",
    "dateofbirth",
)


def _parse_explicit_age(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        n = value
    elif isinstance(value, float):
        if not value.is_integer():
            return None
        n = int(value)
    else:
        raw = str(value).strip()
        if not raw:
            return None
        match = re.search(r"(\d{1,3})", raw)
        if not match:
            return None
        n = int(match.group(1))
    if MIN_AGE_YEARS <= n <= MAX_AGE_YEARS:
        return n
    return None


def _dob_from_record(rec: dict[str, Any]) -> datetime | None:
    for key in _DOB_KEYS:
        val = rec.get(key)
        if isinstance(val, str) and val.strip():
            dt = parse_lee_datetime(val.strip())
            if dt is not None:
                return dt
    return None


def _age_years_on(dob: datetime, on: datetime) -> int | None:
    """Whole years of age on a date. Never returns the date of birth."""
    dob_d: date = dob.astimezone(EASTERN).date() if dob.tzinfo else dob.replace(tzinfo=EASTERN).date()
    on_d: date = on.astimezone(EASTERN).date() if on.tzinfo else on.replace(tzinfo=EASTERN).date()
    if on_d < dob_d:
        return None
    years = on_d.year - dob_d.year
    if (on_d.month, on_d.day) < (dob_d.month, dob_d.day):
        years -= 1
    if MIN_AGE_YEARS <= years <= MAX_AGE_YEARS:
        return years
    return None


def booking_age(rec: dict[str, Any], *, now: datetime | None = None) -> int | None:
    """Age in whole years for a booking caption, or None if unknown.

    Prefers an explicit age field when present and valid; otherwise computes
    age at booking (or now) from a date-of-birth field. Never returns or
    formats the date of birth itself.
    """
    if not isinstance(rec, dict):
        return None
    for key in _AGE_KEYS:
        if rec.get(key) in (None, ""):
            continue
        parsed = _parse_explicit_age(rec.get(key))
        if parsed is not None:
            return parsed
    dob = _dob_from_record(rec)
    if dob is None:
        return None
    as_of = now or now_eastern()
    raw_booked = rec.get("bookingDate")
    booked = parse_lee_datetime(raw_booked if isinstance(raw_booked, str) else None)
    if booked is not None:
        as_of = booked
    return _age_years_on(dob, as_of)


def http_get_json(path: str, timeout: int = 30) -> tuple[Any, dict[str, str]]:
    url = BASE_URL + path
    ctx = ssl.create_default_context()
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(req, context=ctx, timeout=timeout) as resp:
            body = resp.read()
            headers = {k.lower(): v for k, v in resp.headers.items()}
            return json.loads(body.decode("utf-8")), headers
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f"HTTP {exc.code} for {url}") from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f"Network error for {url}: {exc.reason}") from exc


def fetch_bookings(start: datetime, end: datetime) -> list[dict[str, Any]]:
    """Page through bookings in [start, end) using official date filters."""
    start_s = start.strftime("%Y-%m-%d")
    # API 'toBooking' is exclusive in the official UI (they add one day).
    to_s = end.strftime("%Y-%m-%d")
    collected: list[dict[str, Any]] = []
    offset = 0
    total_hint: int | None = None

    while True:
        query = urllib.parse.urlencode(
            {
                "limit": PAGE_SIZE,
                "offset": offset,
                "startBooking": start_s,
                "toBooking": to_s,
            }
        )
        data, headers = http_get_json(f"{BOOKINGS_PATH}?{query}")
        if not isinstance(data, list):
            raise RuntimeError(f"Unexpected bookings payload type: {type(data).__name__}")
        if "x-total-count" in headers:
            try:
                total_hint = int(headers["x-total-count"])
            except ValueError:
                pass
        collected.extend(rec for rec in data if isinstance(rec, dict))
        offset += len(data)
        if len(data) < PAGE_SIZE:
            break
        if total_hint is not None and offset >= total_hint:
            break
        if offset > 5000:
            break
    return collected


def fetch_charges(booking_number: str) -> list[dict[str, Any]]:
    path = f"{BOOKINGS_PATH}/{urllib.parse.quote(str(booking_number), safe='')}/charges"
    data, _headers = http_get_json(path)
    if data is None:
        return []
    if isinstance(data, list):
        return [c for c in data if isinstance(c, dict)]
    if isinstance(data, dict):
        return [data]
    return []


def is_current_booking(rec: dict[str, Any], cutoff: datetime, now: datetime) -> bool:
    raw = rec.get("bookingDate")
    dt = parse_lee_datetime(raw if isinstance(raw, str) else None)
    if dt is None:
        return False
    if dt.year < MIN_BOOKING_YEAR:
        return False
    if dt < cutoff or dt > now + timedelta(hours=2):
        return False
    return True


def format_charge(charge: dict[str, Any]) -> str:
    desc = str(charge.get("offenseDescription") or "").strip() or "Charge not listed"
    count = charge.get("count")
    if isinstance(count, int) and count > 1:
        desc = f"{desc} (x{count})"
    elif isinstance(count, str) and count.strip() not in ("", "1"):
        desc = f"{desc} (x{count.strip()})"

    extras: list[str] = []
    disposition = str(charge.get("disposition") or "").strip()
    bond_type = str(charge.get("bondTypeName") or "").strip()
    bond_amount = str(charge.get("bondAmount") or "").strip()
    if disposition:
        extras.append(disposition.title() if disposition.isupper() else disposition)
    if bond_type:
        extras.append(bond_type.title() if bond_type.isupper() else bond_type)
    if bond_amount and bond_amount.lower() not in ("", "not set"):
        amount = bond_amount if bond_amount.startswith("$") else f"${bond_amount}"
        extras.append(amount)
    elif bond_amount.lower() == "not set":
        extras.append("bond not set")
    if extras:
        return f"{desc} — {'; '.join(extras)}"
    return desc


def custody_status(rec: dict[str, Any], charges: list[dict[str, Any]]) -> str:
    text = str(rec.get("inCustodyText") or "").strip()
    if rec.get("inCustody") is True and not text:
        text = "In Custody"
    elif rec.get("inCustody") is False and not text:
        text = "Released"
    if not text:
        text = "Status unknown"

    release = parse_lee_datetime(
        rec.get("releaseDate") if isinstance(rec.get("releaseDate"), str) else None
    )
    if text.lower() == "released" and release:
        text = f"Released ({format_when(release)})"

    # If every charge is no-bond and they are still in custody, note it once.
    dispositions = [
        str(c.get("disposition") or "").strip().upper()
        for c in charges
        if str(c.get("disposition") or "").strip()
    ]
    if text.lower().startswith("in custody") and dispositions and all(d == "NO BOND" for d in dispositions):
        text = f"{text} / No bond"
    return text


def booking_id(rec: dict[str, Any]) -> str:
    number = str(rec.get("bookingNumber") or "").strip()
    if number:
        return number
    return str(rec.get("id") or "").strip()


def custody_label(text: str) -> str:
    """Tidy 'In Custody / No bond' -> 'In Custody — No Bond'."""
    cleaned = text.replace(" / No bond", " — No Bond")
    return cleaned


# --------------------------------------------------------------------------- county registry

ORIGINAL_COUNTIES = ["lee", "polk", "orange", "iron", "bexar"]
EXTRA_FETCHERS = {**more.FETCHERS, **tx.FETCHERS, **wc.FETCHERS, **mt.FETCHERS, **mwse.FETCHERS, **mne.FETCHERS, **p300.FETCHERS, **b2.FETCHERS, **b3.FETCHERS, **b4.FETCHERS, **b5.FETCHERS}
ALL_COUNTIES = ORIGINAL_COUNTIES + more.NEW_COUNTIES + tx.NEW_COUNTIES + wc.NEW_COUNTIES + mt.NEW_COUNTIES + mwse.NEW_COUNTIES + mne.NEW_COUNTIES + p300.NEW_COUNTIES + b2.NEW_COUNTIES + b3.NEW_COUNTIES + b4.NEW_COUNTIES + b5.NEW_COUNTIES
COUNTY_INFO = {
    "lee": {"label": "Lee County, FL", "source": "Lee County Sheriff Public Roster", "photos": "mugshot (base64)", "age": "DOB→age"},
    "polk": {"label": "Polk County, FL", "source": cty.POLK_SOURCE, "photos": "mugshot (photo URL)", "age": "DOB→age"},
    "orange": {"label": "Orange County, FL", "source": cty.OC_SOURCE, "photos": "mugshot (JPEG data)", "age": "age field"},
    "iron": {"label": "Iron County, UT", "source": cty.IRON_SOURCE, "photos": "placeholder only", "age": "not published"},
    "bexar": {"label": "Bexar County, TX", "source": cty.BEXAR_SOURCE, "photos": "placeholder only", "age": "DOB→age"},
}
COUNTY_INFO.update(more.INFO)
COUNTY_INFO.update(tx.INFO)
COUNTY_INFO.update(wc.INFO)
COUNTY_INFO.update(mt.INFO)
COUNTY_INFO.update(mwse.INFO)
COUNTY_INFO.update(mne.INFO)
COUNTY_INFO.update(p300.INFO)
COUNTY_INFO.update(b2.INFO)
COUNTY_INFO.update(b3.INFO)
COUNTY_INFO.update(b4.INFO)
COUNTY_INFO.update(b5.INFO)
PUBLISH_DELAY_SEC = 3.2  # stay well under Telegram's ~20 posts/min channel limit

# ---- private routing (Dec 22 2026): Utah + Washington bookings go ONLY to the owner's private chat with the
# press bot, never to the BONDING LIST channel. Routed by the county's state label ("..., UT" / "..., WA"), so
# counties added later are covered too. Washington County, TX / IN end in ", TX" / ", IN" and are not affected.
OWNER_DM_CHAT_ID = "8296749144"  # owner chat = first id of press-bot PRESS_ALLOWED_CHAT_IDS (GATE_OWNER_ID)
PRIVATE_DM_STATES = frozenset({"UT", "WA"})


def county_state(slug: str) -> str:
    label = str((COUNTY_INFO.get(slug) or {}).get("label") or "")
    m = re.search(r",\s*([A-Za-z]{2})\s*$", label)
    return m.group(1).upper() if m else ""


def is_private_dm_county(slug: str) -> bool:
    return county_state(slug) in PRIVATE_DM_STATES


def dest_chat_for(slug: str) -> str | None:
    """Owner DM chat id for UT/WA counties; None = the default channel from config.json."""
    return OWNER_DM_CHAT_ID if is_private_dm_county(slug) else None
MAX_NEW_PER_COUNTY = 12  # flood guard: older extras are marked seen without posting
MAX_NEW_PER_RUN = 45  # global cap across all counties, newest first; extras stay UNSEEN and post next run
FETCH_WORKERS = 20  # counties fetched concurrently; publishing stays sequential
ORIGINAL_TIMEOUTS = {"lee": 150, "polk": 120, "orange": 240, "iron": 60, "bexar": 90}
CAPTION_BUDGET = 950  # Telegram photo caption limit is 1024 (UTF-16 units); keep headroom


def lee_make_item(rec: dict[str, Any]) -> dict[str, Any]:
    bid = booking_id(rec)
    booked = parse_lee_datetime(rec.get("bookingDate") if isinstance(rec.get("bookingDate"), str) else None)
    image = rec.get("image") if isinstance(rec.get("image"), str) and rec.get("image").strip() else None
    is_url = bool(image and image.strip().startswith(("http://", "https://")))

    def hydrate(item: dict[str, Any]) -> None:
        try:
            charges = fetch_charges(bid)
            item["charges"] = [format_charge(c) for c in charges]
            item["status"] = custody_status(rec, charges)
            if not charges:
                item["charge_note"] = "None listed"
        except Exception as exc:  # noqa: BLE001
            item["charge_note"] = "Unavailable right now"
            item["hydrate_error"] = str(exc)
        time.sleep(CHARGE_DELAY_SEC)

    return cty.make_item(
        county="lee",
        county_label=COUNTY_INFO["lee"]["label"],
        source_label=COUNTY_INFO["lee"]["source"],
        raw_id=bid,
        name=display_name(rec),
        age=booking_age(rec),
        sex=sex_key_from_record_safe(rec),
        booked=booked,
        booked_text=rec.get("bookingDate") if isinstance(rec.get("bookingDate"), str) else None,
        status=custody_status(rec, []),
        image_b64=None if is_url else image,
        image_url=image if is_url else None,
        hydrate=hydrate,
    )


def sex_key_from_record_safe(rec: dict[str, Any]) -> str:
    from publish import sex_key_from_record

    return sex_key_from_record(rec)


def fetch_lee(now: datetime, hours: int) -> list[dict[str, Any]]:
    cutoff = now - timedelta(hours=hours)
    raw = fetch_bookings(cutoff - timedelta(days=1), now + timedelta(days=1))
    recent = [r for r in raw if booking_id(r) and is_current_booking(r, cutoff, now)]
    recent.sort(
        key=lambda r: parse_lee_datetime(r.get("bookingDate") if isinstance(r.get("bookingDate"), str) else None)
        or datetime.min.replace(tzinfo=EASTERN),
        reverse=True,
    )
    return [lee_make_item(r) for r in recent]


# --------------------------------------------------------------------------- post layout

def u16len(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


def when_text(item: dict[str, Any]) -> str:
    booked = item.get("booked")
    if isinstance(booked, datetime):
        if getattr(booked.tzinfo, "key", "") == "America/Chicago":
            zone = "CT"  # Central-time counties (Escambia, Santa Rosa, Walton) show local CT
        elif getattr(booked.tzinfo, "key", "") == "America/Los_Angeles":
            zone = "PT"  # West Coast counties (OR, WA, CA) show local Pacific time
        elif getattr(booked.tzinfo, "key", "") in ("America/Denver", "America/Phoenix"):
            zone = "MT"  # Arizona / New Mexico counties show local Mountain time
        else:
            booked, zone = booked.astimezone(EASTERN), "ET"
        return f"{booked.strftime('%a, %b %-d, %Y')} · {booked.strftime('%-I:%M %p')} {zone}"
    return item.get("booked_text") or "Date not listed"


def build_post(item: dict[str, Any], *, placeholder: bool = False) -> str:
    """Spaced-out, emoji post. No DOB, address, or physical descriptors."""
    display_id = item.get("extra", {}).get("display_id") or item["id"]
    name_line = f"👤 {item['name']}"
    if item.get("age") is not None:
        name_line += f" (Age {item['age']})"
    head = [
        f"🚨 {item['county_label']} — New Booking",
        "",
        name_line,
        f"🆔 Booking #{display_id}",
        *([] if item.get("extra", {}).get("omit_when") else [f"📅 {when_text(item)}"]),  # e.g. Maricopa: source gives no date/time
        f"⚖️ {custody_label(str(item.get('status') or 'Status unknown'))}",
        "",
    ]
    tail = ["", f"📍 {item['source_label']}"]
    if placeholder:
        tail.append("🖼️ No mugshot available — anonymous placeholder")

    merged: list[str] = []
    counts: dict[str, int] = {}
    for c in item.get("charges") or []:
        if c in counts:
            counts[c] += 1
        else:
            counts[c] = 1
            merged.append(c)
    charges = []
    for c in merged:
        label = f"{c} (x{counts[c]})" if counts[c] > 1 else c
        charges.append(label if len(label) <= 140 else label[:137].rstrip() + "…")
    if charges:
        body = ["📋 Charges"]
        shown: list[str] = []
        for i, c in enumerate(charges):
            candidate = head + body + shown + [f"• {c}"] + tail
            remaining = len(charges) - i - 1
            reserve = [f"• +{remaining} more charge{'s' if remaining != 1 else ''}"] if remaining else []
            if u16len("\n".join(candidate + reserve)) > CAPTION_BUDGET:
                break
            shown.append(f"• {c}")
        hidden = len(charges) - len(shown)
        if hidden > 0:
            shown.append(f"• +{hidden} more charge{'s' if hidden != 1 else ''}")
        body += shown
    else:
        note = item.get("charge_note") or "None listed"
        body = ["📋 Charges", f"• {note}"]
    text = "\n".join(head + body + tail)
    return text if u16len(text) <= 1024 else text[:1000].rstrip() + "…"


def photo_for(item: dict[str, Any]) -> dict[str, Any]:
    rec = {"image": item.get("image_b64") or item.get("image_url"), "sex": item.get("sex") or "unknown"}
    return resolve_photo_for_booking(rec, use_placeholder=True)


PHOTO_STATS: dict[str, int] = {"mugshot": 0, "placeholder": 0, "mugshot_to_placeholder": 0, "retried": 0, "failed": 0}
PHOTO_LOG: list[str] = []  # compact per-post photo outcomes, printed once at the end of the run


def _image_dims(raw: bytes) -> tuple[int, int] | None:
    """(width, height) of a JPEG/PNG, or None if it can't be read."""
    import struct
    try:
        if raw[:8] == b"\x89PNG\r\n\x1a\n":
            w, h = struct.unpack(">II", raw[16:24])
            return w, h
        i = 2
        while i + 9 < len(raw):
            if raw[i] != 0xFF:
                i += 1
                continue
            m = raw[i + 1]
            if m in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
                h, w = struct.unpack(">HH", raw[i + 5:i + 9])
                return w, h
            i += 2 + struct.unpack(">H", raw[i + 2:i + 4])[0]
    except Exception:  # noqa: BLE001
        pass
    return None


def _telegram_accepts(b64: str) -> bool:
    """Cheap pre-check of Telegram sendPhoto limits (<=10 MB, w+h<=10000, ratio<=20); a failure means 'use placeholder'."""
    import base64
    try:
        raw = base64.b64decode(b64)
    except Exception:  # noqa: BLE001
        return False
    if not (800 <= len(raw) <= 9_500_000):
        return False
    dims = _image_dims(raw)
    if dims is None:
        return False
    w, h = dims
    return w >= 20 and h >= 20 and w + h <= 10000 and max(w, h) / min(w, h) <= 20


def _download_image_b64(url: str) -> str | None:
    """Fetch a mugshot URL on the runner (browser-like headers) and return base64, or None."""
    try:
        req = urllib.request.Request(url, headers={
            "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36",
            "Accept": "image/*,*/*;q=0.5",
        })
        with urllib.request.urlopen(req, timeout=25, context=ssl.create_default_context()) as resp:
            return cty.image_b64_from_bytes(resp.read(10_000_000))
    except Exception:  # noqa: BLE001
        return None


def _publish_ok(result: dict[str, Any]) -> bool:
    """False only on an explicit failure signal from the relay (ok != true, or it degraded to text-only)."""
    body = result.get("body") or {}
    return isinstance(body, dict) and body.get("ok") is True and not body.get("photo_failed")


def _has_photo_echo(result: dict[str, Any]) -> bool:
    """Telegram echoes a `photo` array only for real photo messages; used for the end-of-run report only."""
    tg = (result.get("body") or {}).get("telegram_result") or {}
    msg = tg.get("photo", tg) if isinstance(tg, dict) else {}
    r = msg.get("result") if isinstance(msg, dict) else None
    return bool(isinstance(r, dict) and r.get("photo"))


def _delivered_chat_id(result: dict[str, Any]) -> str | None:
    """chat.id Telegram echoed for the sent message, if present in the relay response."""
    tg = (result.get("body") or {}).get("telegram_result")
    if not isinstance(tg, dict):
        return None
    for cand in (tg, tg.get("photo"), tg.get("message")):
        if isinstance(cand, dict):
            r = cand.get("result") if isinstance(cand.get("result"), dict) else cand
            chat = r.get("chat") if isinstance(r, dict) else None
            if isinstance(chat, dict) and chat.get("id") is not None:
                return str(chat["id"])
    return None


def _send(text: str, b64: str, deep_id: str, chat_id: str | None = None) -> dict[str, Any]:
    """publish_post with one retry on Telegram flood-wait (429) / transient 5xx. Raises if it still fails."""
    for attempt in (1, 2):
        try:
            result = publish_post(text=text, photo_base64=b64, booking_id=deep_id, chat_id=chat_id)
            if not _publish_ok(result):
                raise RuntimeError(f"relay did not confirm a photo message: {str(result.get('body'))[:200]}")
            if chat_id:
                # Private DM: a queued/held post or a delivery to any other chat is NOT a delivery to the owner.
                body = result.get("body") or {}
                if body.get("queued") or body.get("paused"):
                    raise RuntimeError(f"DM to {chat_id} was queued, not delivered: {str(body)[:200]}")
                got = _delivered_chat_id(result)
                if got is not None and got != str(chat_id):
                    raise RuntimeError(f"DM destination mismatch: wanted {chat_id}, Telegram delivered to {got}")
            return result
        except Exception as exc:  # noqa: BLE001
            msg = str(exc)
            if attempt == 2:
                raise
            m = re.search(r"retry_after\D{0,5}(\d+)", msg)
            transient = bool(m) or "429" in msg or re.search(r"HTTP 5\d\d", msg) is not None
            if not transient:
                raise
            PHOTO_STATS["retried"] += 1
            time.sleep(min(int(m.group(1)) + 1 if m else 5, 40))
    raise RuntimeError("unreachable")


def publish_item(item: dict[str, Any], *, no_photo: bool, chat_id: str | None = None) -> tuple[dict[str, Any], str]:
    """Send one booking to /publish. ALWAYS a photo message: real mugshot if it is usable, else the
    sex-matched anonymous silhouette (guaranteed fallback). Mugshot URLs are fetched here, on the runner,
    and sent as bytes — the relay never hot-links and never degrades to a text-only post."""
    deep_id = f"{item['county']}_{item['id']}"
    if no_photo:
        result = publish_post(text=build_post(item), booking_id=deep_id, chat_id=chat_id)
        if chat_id and not (isinstance(result.get("body"), dict) and result["body"].get("ok") is True and not result["body"].get("queued")):
            raise RuntimeError(f"relay did not confirm the DM: {str(result.get('body'))[:200]}")
        return result, "text only"
    sex = item.get("sex") or "unknown"
    b64 = item.get("image_b64")
    if not b64 and item.get("image_url"):
        b64 = _download_image_b64(str(item["image_url"]))
    if b64 and _telegram_accepts(b64):
        try:
            result = _send(build_post(item, placeholder=False), b64, deep_id, chat_id)
            PHOTO_STATS["mugshot"] += 1
            PHOTO_LOG.append(f"{deep_id}: mugshot" + ("" if _has_photo_echo(result) else " (no photo echo?)"))
            return result, "mugshot"
        except Exception as exc:  # noqa: BLE001
            print(f"warning: mugshot failed for {deep_id} ({str(exc)[:160]}); sending anonymous placeholder", file=sys.stderr)
            PHOTO_STATS["mugshot_to_placeholder"] += 1
            PHOTO_LOG.append(f"{deep_id}: mugshot FAILED -> placeholder")
    elif b64:
        print(f"warning: mugshot for {deep_id} not Telegram-compatible; sending anonymous placeholder", file=sys.stderr)
        PHOTO_STATS["mugshot_to_placeholder"] += 1
        PHOTO_LOG.append(f"{deep_id}: mugshot unusable -> placeholder")
    fb = resolve_photo_for_booking({"image": None, "sex": sex}, use_placeholder=True)
    try:
        result = _send(build_post(item, placeholder=True), fb["photo_base64"], deep_id, chat_id)
    except Exception:
        PHOTO_STATS["failed"] += 1
        PHOTO_LOG.append(f"{deep_id}: placeholder FAILED (not posted; retried next run)")
        raise
    PHOTO_STATS["placeholder"] += 1
    if not _has_photo_echo(result):
        PHOTO_LOG.append(f"{deep_id}: placeholder (no photo echo?)")
    return result, f"placeholder:{fb['sex_key']}"


# --------------------------------------------------------------------------- state

def load_state(path: Path) -> dict[str, Any]:
    blank = {"version": 2, "source": "multi-county", "seen": {}, "counties": {}, "last_run_at": None}
    if not path.exists():
        return blank
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return blank
    if not isinstance(data, dict):
        return blank
    if not isinstance(data.get("seen"), dict):
        ids = data.get("seen_ids")
        data["seen"] = {str(i): {} for i in ids} if isinstance(ids, list) else {}
    if not isinstance(data.get("counties"), dict):
        data["counties"] = {}
    return data


def save_state(path: Path, state: dict[str, Any]) -> None:
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(state, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    tmp.replace(path)


def county_block(state: dict[str, Any], slug: str) -> dict[str, Any]:
    """Lee keeps its original top-level 'seen' map (backward compatible); others live under counties."""
    if slug == "lee":
        return {"seen": state["seen"], "_lee": True}
    block = state["counties"].setdefault(slug, {})
    if not isinstance(block.get("seen"), dict):
        block["seen"] = {}
    return block


def record_seen(block: dict[str, Any], item: dict[str, Any], run_iso: str, *, seeded: bool = False) -> None:
    prev = block["seen"].get(item["id"], {})
    booked = item.get("booked")
    entry = {
        "name": item["name"],
        "booking_date": booked.isoformat() if isinstance(booked, datetime) else item.get("booked_text"),
        "first_seen_at": prev.get("first_seen_at") or run_iso,
        "last_seen_at": run_iso,
    }
    if seeded or prev.get("seeded"):
        entry["seeded"] = True
    block["seen"][item["id"]] = entry


# --------------------------------------------------------------------------- per-county run

def list_county(slug: str, now: datetime, hours: int, state: dict[str, Any], *, sample: bool = False) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Fetch current in-window items for one county. Raises on failure (caller isolates)."""
    meta: dict[str, Any] = {}
    if slug == "lee":
        return fetch_lee(now, hours), meta
    if slug == "polk":
        return cty.fetch_polk(now, hours), meta
    if slug == "iron":
        return cty.fetch_iron(now, hours), meta
    if slug == "bexar":
        return cty.fetch_bexar(now, hours), meta
    if slug in EXTRA_FETCHERS:
        known = set() if sample else set(county_block_view(state, slug))
        return EXTRA_FETCHERS[slug](now, hours, known), meta
    if slug == "orange":
        block = county_block(state, "orange")
        items, meta = cty.fetch_orange(
            now,
            hours,
            known_ids=set() if sample else set(block["seen"]),
            stale_ids={str(x) for x in block.get("stale", [])},
        )
        return items, meta
    raise ValueError(f"unknown county: {slug}")


def county_block_view(state: dict[str, Any], slug: str) -> dict[str, Any]:
    """Read-only view of a county's seen map (safe to call from fetch threads)."""
    block = state.get("counties", {}).get(slug) or {}
    seen = block.get("seen")
    return seen if isinstance(seen, dict) else {}


def county_timeout(slug: str) -> int:
    return ORIGINAL_TIMEOUTS.get(slug) or more.TIMEOUTS.get(slug) or tx.TIMEOUTS.get(slug) or wc.TIMEOUTS.get(slug) or mt.TIMEOUTS.get(slug) or mwse.TIMEOUTS.get(slug) or mne.TIMEOUTS.get(slug) or p300.TIMEOUTS.get(slug) or b2.TIMEOUTS.get(slug) or b3.TIMEOUTS.get(slug) or b4.TIMEOUTS.get(slug) or b5.TIMEOUTS.get(slug, more.DEFAULT_TIMEOUT)


def sort_dt(item: dict[str, Any]) -> datetime:
    booked = item.get("booked")
    if isinstance(booked, datetime):
        return booked
    raw = item.get("extra", {}).get("sort_dt")
    if raw:
        try:
            return datetime.fromisoformat(raw)
        except ValueError:
            pass
    return datetime(1970, 1, 1, tzinfo=EASTERN)


def fetch_all(slugs: list[str], now: datetime, hours: int, state: dict[str, Any], *, sample: bool) -> dict[str, dict[str, Any]]:
    """Fetch every county concurrently with a per-county timeout; one county's failure never affects others."""
    out: dict[str, dict[str, Any]] = {}
    started: dict[str, float] = {}

    def job(slug: str) -> tuple[list[dict[str, Any]], dict[str, Any], float]:
        started[slug] = time.monotonic()
        items, meta = list_county(slug, now, hours, state, sample=sample)
        return items, meta, time.monotonic() - started[slug]

    pool = ThreadPoolExecutor(max_workers=FETCH_WORKERS, thread_name_prefix="county")
    futs = {pool.submit(job, s): s for s in slugs}
    pending = set(futs)
    while pending:
        done, pending = wait(pending, timeout=0.5, return_when=FIRST_COMPLETED)
        for fut in done:
            slug = futs[fut]
            try:
                items, meta, secs = fut.result()
                out[slug] = {"items": items, "meta": meta, "error": None, "secs": secs}
            except Exception as exc:  # noqa: BLE001 — isolate this county
                secs = time.monotonic() - started.get(slug, time.monotonic())
                out[slug] = {"items": [], "meta": {}, "error": str(exc) or exc.__class__.__name__, "secs": secs}
        for fut in list(pending):
            slug = futs[fut]
            st = started.get(slug)
            if st is not None and time.monotonic() - st > county_timeout(slug):
                pending.discard(fut)
                fut.cancel()
                out[slug] = {"items": [], "meta": {}, "error": f"timed out after {county_timeout(slug)}s", "secs": time.monotonic() - st}
    pool.shutdown(wait=False, cancel_futures=True)
    return out


def photo_mix(items: list[dict[str, Any]], slug: str = "") -> str:
    n = len(items)
    if not n:
        return "—"
    if slug == "polk":  # photo URLs are fetched per booking at post time; placeholder if missing
        return "mugshot URL / placeholder fallback"
    have = sum(bool(i.get("image_b64") or i.get("image_url") or i.get("extra", {}).get("photo_url")) for i in items)
    return f"{have} mugshot / {n - have} placeholder"


# --------------------------------------------------------------------------- CLI

def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Check recent county jail bookings across all enabled counties (FL, GA, IN, TX, UT, OR, WA, CA, AZ, NM, AL, AR, LA, NC, SC, TN, IA, IL, KS, MI, MN, MO, NE, OH, SD, WI, CO, MT, ID, OK, ME, NH, MS).")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--sample", action="store_true", help="Print the most recent bookings per county; no state change, never publishes.")
    mode.add_argument("--dry-run", action="store_true", help="Show which bookings would be posted as new; no state change, never publishes.")
    mode.add_argument("--seed", action="store_true", help="Record currently-listed bookings as seen WITHOUT posting anything.")
    parser.add_argument("--county", action="append", choices=ALL_COUNTIES, help="Limit to one county (repeatable). Default: all enabled counties.")
    parser.add_argument("--hours", type=int, default=DEFAULT_HOURS, help=f"Look back this many hours (default {DEFAULT_HOURS}).")
    parser.add_argument("--limit", type=int, default=2, help="Posts to print per county in --sample mode (default 2).")
    parser.add_argument("--state", type=Path, default=STATE_PATH, help=f"Seen-ID state file (default {STATE_PATH}).")
    parser.add_argument("--json", action="store_true", dest="as_json", help="Also print a JSON summary.")
    parser.add_argument("--publish", action="store_true", help="POST new bookings to press-bot /publish (ignored for --sample/--dry-run/--seed).")
    parser.add_argument("--no-photo", action="store_true", help="When publishing, send text only.")
    parser.add_argument("--max-new", type=int, default=MAX_NEW_PER_COUNTY, help=f"Max posts per county per run (default {MAX_NEW_PER_COUNTY}); extras are marked seen silently.")
    return parser.parse_args(argv)


def enabled_counties() -> list[str]:
    try:
        cfg = json.loads((Path(__file__).resolve().parent / "config.json").read_text(encoding="utf-8"))
        chosen = [c for c in cfg.get("enabled_counties", []) if c in ALL_COUNTIES]
        if chosen:
            return chosen
    except (OSError, json.JSONDecodeError, AttributeError):
        pass
    return list(ALL_COUNTIES)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if args.hours <= 0 or args.hours > 24 * 14:
        print("error: --hours must be between 1 and 336", file=sys.stderr)
        return 2
    slugs = args.county or enabled_counties()
    now = now_eastern()
    state = load_state(args.state)
    read_only = args.sample or args.dry_run
    publishing = args.publish and not read_only and not args.seed
    run_iso = now.isoformat()

    print(f"Booking monitor — {now.strftime('%a, %b %-d, %Y, %-I:%M %p ET')} | counties: {', '.join(slugs)} | window: last {args.hours}h")
    if args.publish and (read_only or args.seed):
        print("Publish skipped: --sample/--dry-run/--seed never send to Telegram.")
    ready = True
    if publishing:
        ready, reason = publish_is_ready()
        if not ready:
            # Fail hard: falling through would mark new bookings "seen" without ever posting them.
            print(f"error: publish not ready, aborting before any state change: {reason}", file=sys.stderr)
            return 3

    t_fetch = time.monotonic()
    fetched = fetch_all(slugs, now, args.hours, state, sample=args.sample)
    fetch_secs = time.monotonic() - t_fetch
    print(f"Fetched {len(slugs)} counties concurrently in {fetch_secs:.1f}s")

    results: list[dict[str, Any]] = []
    plans: list[dict[str, Any]] = []
    state_dirty = False
    for slug in slugs:
        info = COUNTY_INFO[slug]
        res: dict[str, Any] = {"slug": slug, "label": info["label"], "ok": False, "error": None, "secs": 0.0,
                               "listed": 0, "new": 0, "posted": 0, "failed": 0, "seeded": 0, "deferred": 0,
                               "note": "", "photo": "", "age": ""}
        results.append(res)
        got = fetched[slug]
        res["secs"] = round(got["secs"], 1)
        if got["error"]:
            res["error"] = got["error"]
            print(f"\n[{slug}] ERROR: {got['error']}", file=sys.stderr)
            continue
        items, meta = got["items"], got["meta"]
        res["ok"] = True
        res["listed"] = len(items) + int(meta.get("known_in_window", 0))
        res["photo"] = photo_mix(items, slug)
        res["age"] = f"{sum(i['age'] is not None for i in items)}/{len(items)}" if items else "—"
        block = county_block(state, slug)
        seen = block["seen"]
        first_run = slug != "lee" and not block.get("seeded_at") and not seen

        # Orange keeps a stale cache so repeat runs skip old booking numbers.
        if slug == "orange" and not read_only:
            stale = {str(x) for x in block.get("stale", [])} | set(meta.get("stale", set()))
            top = max((int(x) for x in stale | set(seen) if str(x).isdigit()), default=0)
            block["stale"] = sorted((x for x in stale if x.isdigit() and int(x) >= top - 2000), key=int)
            state_dirty = True

        if args.seed or (first_run and not read_only):
            added = 0
            for item in items:
                if item["id"] not in seen:
                    record_seen(block, item, run_iso, seeded=True)
                    added += 1
            block["seeded_at"] = block.get("seeded_at") or run_iso
            block["last_run_at"] = run_iso
            res["seeded"] = added
            res["note"] = "seeded (nothing posted)" if args.seed else "first run — auto-seeded, nothing posted"
            state_dirty = True
            print(f"\n[{slug}] {res['note']}: {added} current booking(s) recorded, {len(items)} listed")
            continue

        if args.sample:
            selected = items[: max(1, args.limit)]
        else:
            selected = [i for i in items if i["id"] not in seen]
            # Some county rosters list the same booking twice. Keep one entry per booking id so it is posted once.
            unique: list[dict[str, Any]] = []
            seen_now: set[str] = set()
            for i in selected:
                if i["id"] in seen_now:
                    continue
                seen_now.add(i["id"])
                unique.append(i)
            if len(unique) != len(selected):
                print(f"\n[{slug}] {len(selected) - len(unique)} repeated listing(s) of the same booking skipped")
            selected = unique
        res["new"] = len(selected) if not args.sample else 0
        silent: list[dict[str, Any]] = []
        if not args.sample and len(selected) > args.max_new:
            selected.sort(key=sort_dt, reverse=True)
            silent = selected[args.max_new:]
            selected = selected[: args.max_new]
            print(f"\n[{slug}] flood guard: {len(silent)} older booking(s) marked seen without posting")
        plans.append({"slug": slug, "res": res, "block": block, "selected": selected, "silent": silent, "items": items})

    # ---- global per-run cap: newest first across counties; extras stay unseen (queued for next run)
    if not args.sample:
        pool_items = [it for p in plans for it in p["selected"]]
        if len(pool_items) > MAX_NEW_PER_RUN:
            pool_items.sort(key=sort_dt, reverse=True)
            keep = {id(it) for it in pool_items[:MAX_NEW_PER_RUN]}
            total_deferred = 0
            for p in plans:
                before = len(p["selected"])
                p["selected"] = [it for it in p["selected"] if id(it) in keep]
                p["res"]["deferred"] = before - len(p["selected"])
                total_deferred += p["res"]["deferred"]
            print(f"\nGlobal cap: {total_deferred} new booking(s) over the {MAX_NEW_PER_RUN}/run cap left unseen — they post next run")

    # ---- hydrate (charges/photos) concurrently for the bookings we are about to show/post
    to_hydrate = [it for p in plans for it in p["selected"]]
    if to_hydrate:
        with ThreadPoolExecutor(max_workers=FETCH_WORKERS, thread_name_prefix="hydrate") as hpool:
            list(hpool.map(cty.hydrate_item, to_hydrate))

    # ---- print / publish sequentially (Telegram spacing), then record state
    for p in plans:
        slug, res, block, selected, silent, items = p["slug"], p["res"], p["block"], p["selected"], p["silent"], p["items"]
        info = COUNTY_INFO[slug]
        label = "sample" if args.sample else "dry-run" if args.dry_run else "new"
        print(f"\n=== {info['label']}: {len(items)} in window; {len(selected)} {label} ===")
        if not selected:
            print("No new bookings." if not res["deferred"] else "All new bookings deferred to next run (global cap).")
        posted_ok: list[dict[str, Any]] = []
        dest = dest_chat_for(slug)
        if dest and selected:
            print(f"[{slug}] private routing: {county_state(slug)} -> owner DM {dest} (not the channel)")
        for index, item in enumerate(selected, start=1):
            photo = photo_for(item)
            print(f"--- {slug} post {index} of {len(selected)} ---")
            print(build_post(item, placeholder=photo["used_placeholder"]))
            print("")
            if publishing:
                try:
                    result, kind = publish_item(item, no_photo=args.no_photo, chat_id=dest)
                    posted_ok.append(item)
                    where = f"owner DM {dest} (chat {_delivered_chat_id(result) or '?'})" if dest else "channel"
                    print(f"Published {slug}_{item['id']} ({kind}) HTTP {result['http_status']} -> {where}")
                except Exception as exc:  # noqa: BLE001
                    res["failed"] += 1
                    print(f"error: failed to publish {slug}_{item['id']}: {exc}", file=sys.stderr)
                time.sleep(PUBLISH_DELAY_SEC)
        res["posted"] = len(posted_ok)

        if not read_only:
            to_record = posted_ok if publishing else selected
            for item in to_record + silent:
                record_seen(block, item, run_iso)
            block["last_run_at"] = run_iso
            state_dirty = True

    if publishing and (sum(PHOTO_STATS.values()) or PHOTO_LOG):
        print(f"\nPHOTO REPORT: {PHOTO_STATS}")
        for line in PHOTO_LOG:
            if "->" in line or "FAILED" in line or "echo" in line:
                print(f"  {line}")

    if state_dirty:
        state["last_run_at"] = run_iso
        state["version"] = 2
        state["source"] = "multi-county"
        save_state(args.state, state)
        print(f"\nState updated: {args.state}")

    # ---- per-county status table
    print("\nCounty status")
    print(f"{'county':<24}{'status':<8}{'secs':<7}{'in window':<11}{'new':<5}{'posted':<8}{'photos':<36}{'age':<8}")
    for r in results:
        status = "ok" if r["ok"] else "ERROR"
        new = "—" if r["note"] else str(r["new"])
        print(f"{r['label']:<24}{status:<8}{r['secs']:<7}{r['listed']:<11}{new:<5}{r['posted']:<8}{r['photo']:<36}{r['age']:<8}")
    errors = [r for r in results if not r["ok"]]
    if errors:
        print("ERRORS: " + "; ".join(f"{r['slug']}: {r['error']}" for r in errors))
    summary_path = Path(__file__).resolve().parent / "last_run_status.json"
    summary = {
        "checked_at": run_iso,
        "fetch_seconds": round(fetch_secs, 1),
        "mode": "sample" if args.sample else "dry-run" if args.dry_run else "seed" if args.seed else ("publish" if publishing else "check"),
        "counties": [{k: v for k, v in r.items()} for r in results],
    }
    if not read_only:
        summary_path.write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    if args.as_json:
        print("--- json ---")
        print(json.dumps(summary, indent=2))
    return 0 if any(r["ok"] for r in results) else 1


if __name__ == "__main__":
    _rc = main()
    sys.stdout.flush()
    sys.stderr.flush()
    # State and status files are already written. Exit hard so a timed-out county's hung fetch thread
    # can't hold the process open (ThreadPoolExecutor threads are otherwise joined at interpreter exit).
    os._exit(_rc)
