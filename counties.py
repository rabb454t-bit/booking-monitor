#!/usr/bin/env python3
"""Public jail-roster fetchers for the expansion counties.

Each fetcher returns normalized "item" dicts (see make_item) and never raises
for one bad row. Network/site errors raise CountyError so the caller can
isolate the failure to that county. DOB / home address / physical descriptors
are read only to compute age or pick an anonymous placeholder; they are never
stored on the item.
"""

from __future__ import annotations

import base64
import json
import re
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta, timezone
from html import unescape
from http.cookiejar import CookieJar
from typing import Any, Callable
from zoneinfo import ZoneInfo

EASTERN = ZoneInfo("America/New_York")
UA = "BookingMonitor/1.0 (public records roster monitor)"
MIN_YEAR = 2025  # hard floor: never accept older booking years
MAX_AGE = 120
SUFFIXES = {"JR", "SR", "II", "III", "IV", "V"}


class CountyError(RuntimeError):
    """A county source failed (network, parse, or unexpected payload)."""


# --------------------------------------------------------------------------- helpers

def _ctx() -> ssl.SSLContext:
    return ssl.create_default_context()


def http_request(
    url: str,
    *,
    data: bytes | None = None,
    headers: dict[str, str] | None = None,
    opener: urllib.request.OpenerDirector | None = None,
    timeout: int = 40,
) -> tuple[bytes, dict[str, str]]:
    hdrs = {"User-Agent": UA}
    hdrs.update(headers or {})
    last: CountyError | None = None
    for attempt in range(3):  # retry transient network errors / 5xx a couple of times
        req = urllib.request.Request(url, data=data, headers=hdrs, method="POST" if data is not None else "GET")
        try:
            if opener is not None:
                resp = opener.open(req, timeout=timeout)
            else:
                resp = urllib.request.urlopen(req, context=_ctx(), timeout=timeout)
            with resp:
                return resp.read(), {k.lower(): v for k, v in resp.headers.items()}
        except urllib.error.HTTPError as exc:
            last = CountyError(f"HTTP {exc.code} for {url}")
            if exc.code < 500:
                raise last from exc
        except urllib.error.URLError as exc:
            last = CountyError(f"network error for {url}: {exc.reason}")
        except (TimeoutError, OSError) as exc:
            last = CountyError(f"network error for {url}: {exc}")
        time.sleep(1.5 * (attempt + 1))
    assert last is not None
    raise last


def http_json(url: str, **kw: Any) -> Any:
    body, _ = http_request(url, **kw)
    try:
        return json.loads(body.decode("utf-8-sig"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise CountyError(f"non-JSON response from {url}") from exc


def normalize_name(raw: str | None) -> str:
    """'LAST, FIRST M, JR' -> 'FIRST M LAST JR' (uppercase, whitespace collapsed)."""
    text = re.sub(r"\s+", " ", str(raw or "")).strip().upper()
    if not text:
        return "Name not listed"
    if "," not in text:
        return text
    parts = [p.strip() for p in text.split(",") if p.strip()]
    last = parts[0]
    rest = parts[1:]
    suffix = ""
    if rest and rest[-1].replace(".", "") in SUFFIXES:
        suffix = rest.pop().replace(".", "")
    first = " ".join(rest)
    name = " ".join(p for p in (first, last, suffix) if p)
    return name or "Name not listed"


def age_on(dob: date, on: date) -> int | None:
    if on < dob:
        return None
    years = on.year - dob.year - ((on.month, on.day) < (dob.month, dob.day))
    return years if 0 <= years <= MAX_AGE else None


def sex_key(value: Any) -> str:
    """Internal-only: map a source's sex/gender token to male/female/unknown."""
    raw = str(value or "").strip().lower()
    if not raw:
        return "unknown"
    token = re.split(r"[\s/\-]", raw)[0].strip(".,;:()[]")
    if token in {"m", "male", "man", "boy"}:
        return "male"
    if token in {"f", "female", "woman", "girl"}:
        return "female"
    return "unknown"


def money(value: Any) -> str | None:
    try:
        amount = float(str(value).replace("$", "").replace(",", "").strip())
    except ValueError:
        return None
    if amount <= 0:
        return None
    return f"${amount:,.2f}"


def image_b64_from_bytes(data: bytes) -> str | None:
    """Return base64 only for real-looking JPEG/PNG bytes; otherwise None."""
    if len(data) < 800:
        return None
    if data[:3] == b"\xff\xd8\xff" or data[:8] == b"\x89PNG\r\n\x1a\n":
        return base64.b64encode(data).decode("ascii")
    return None


def make_item(
    *,
    county: str,
    county_label: str,
    source_label: str,
    raw_id: str,
    name: str,
    age: int | None,
    sex: str,
    booked: datetime | None,
    booked_text: str | None,
    status: str,
    charges: list[str] | None = None,
    charge_note: str | None = None,
    image_b64: str | None = None,
    image_url: str | None = None,
    hydrate: Callable[[dict[str, Any]], None] | None = None,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "county": county,
        "county_label": county_label,
        "source_label": source_label,
        "id": str(raw_id),
        "name": name,
        "age": age,
        "sex": sex,  # internal use only (placeholder choice); never printed
        "booked": booked,
        "booked_text": booked_text,
        "status": status,
        "charges": charges or [],
        "charge_note": charge_note,
        "image_b64": image_b64,
        "image_url": image_url,
        "_hydrate": hydrate,
        "hydrated": hydrate is None,
        "extra": extra or {},
    }


def hydrate_item(item: dict[str, Any]) -> None:
    """Load charges/photo for an item that is about to be posted (idempotent)."""
    if item.get("hydrated"):
        return
    fn = item.get("_hydrate")
    if fn is not None:
        try:
            fn(item)
        except Exception as exc:  # noqa: BLE001
            item["charge_note"] = item.get("charge_note") or "Charges unavailable right now"
            item["hydrate_error"] = str(exc)
    item["hydrated"] = True


# --------------------------------------------------------------------------- Polk County, FL
# Public Sheriff jail-inquiry site: booking-date search (JSON), profile page (charges, needs the
# page's anti-forgery token), and a public photo URL.

POLK_BASE = "https://www.polksheriff.org"
POLK_LABEL = "Polk County, FL"
POLK_SOURCE = "Polk County Sheriff Jail Inquiry"


def _polk_date(text: str | None) -> date | None:
    try:
        return datetime.strptime((text or "").strip(), "%m/%d/%Y").date()
    except ValueError:
        return None


def _polk_hydrate(item: dict[str, Any]) -> None:
    book_yr = item["extra"]["book_yr"]
    book_no = item["extra"]["book_no"]
    bnum = item["id"]
    # Photo (public URL); download so we can post bytes and fall back cleanly.
    try:
        data, _headers = http_request(f"{POLK_BASE}/inmate/GetPhoto?bookYr={book_yr}&bookNo={book_no}", timeout=30)
        # Content-Type is unreliable (sometimes binary/octet-stream); trust JPEG/PNG magic bytes.
        item["image_b64"] = image_b64_from_bytes(data)
    except CountyError:
        pass
    # Charges: profile page gives cookie + anti-forgery token, as the public page does.
    jar = CookieJar()
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar), urllib.request.HTTPSHandler(context=_ctx()))
    try:
        page, _ = http_request(f"{POLK_BASE}/inmate-profile/{urllib.parse.quote(bnum)}", opener=opener, timeout=30)
        html = page.decode("utf-8", "replace")
        match = re.search(r'name="__RequestVerificationToken"[^>]*value="([^"]+)"', html)
        token = match.group(1) if match else ""
        body = urllib.parse.urlencode({"bookingNum": bnum, "__RequestVerificationToken": token}).encode()
        raw, _ = http_request(
            f"{POLK_BASE}/inmate/GetCharges",
            data=body,
            opener=opener,
            headers={
                "X-Requested-With": "XMLHttpRequest",
                "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
                "Referer": f"{POLK_BASE}/inmate-profile/{bnum}",
                "Origin": POLK_BASE,
            },
            timeout=30,
        )
        rows = json.loads(raw.decode("utf-8-sig"))
        lines: list[str] = []
        for row in sorted(rows, key=lambda r: int(str(r.get("ChgNum") or 0) or 0)):
            desc = str(row.get("ChargeDesc") or row.get("ArrestDocketCharge") or "").strip()
            if not desc:
                continue
            extras = []
            bond = money(row.get("BondAmountDue"))
            if bond:
                extras.append(f"Bond {bond}")
            lines.append(desc.upper() + (f" — {'; '.join(extras)}" if extras else ""))
        item["charges"] = lines
        if not lines:
            item["charge_note"] = "Charges not yet posted by the Sheriff's Office"
    except (CountyError, json.JSONDecodeError, ValueError):
        # Brand-new bookings often have no charge rows yet (the site errors out).
        item["charge_note"] = "Charges not yet posted by the Sheriff's Office"


def fetch_polk(now: datetime, hours: int) -> list[dict[str, Any]]:
    days_back = max(1, round(hours / 24) - 1)
    items: dict[str, dict[str, Any]] = {}
    today = now.date()
    for offset in range(days_back + 1):
        day = today - timedelta(days=offset)
        body = urllib.parse.urlencode({"SelectedSearchType": "BookingDate", "BookingDate": day.isoformat()}).encode()
        rows = http_json(
            f"{POLK_BASE}/detention/jail-inquiry/SearchJail/",
            data=body,
            headers={
                "X-Requested-With": "XMLHttpRequest",
                "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
            },
        )
        if not isinstance(rows, list):
            raise CountyError("unexpected Polk SearchJail payload")
        for row in rows:
            if not isinstance(row, dict) or row.get("IsAka"):
                continue
            entry = _polk_date(row.get("EntryDate"))
            if entry is None or entry.year < MIN_YEAR or entry < today - timedelta(days=days_back) or entry > today:
                continue
            bnum = str(row.get("BookingNum") or "").strip()
            if not bnum:
                continue
            dob = _polk_date(row.get("DOB"))
            release = _polk_date(row.get("ReleaseDate"))
            status = "In Custody" if not release else f"Released ({release.strftime('%b %-d, %Y')})"
            rs = str(row.get("RS") or "").strip()
            items[bnum] = make_item(
                county="polk",
                county_label=POLK_LABEL,
                source_label=POLK_SOURCE,
                raw_id=bnum,
                name=normalize_name(row.get("FullName")),
                age=age_on(dob, entry) if dob else None,
                sex=sex_key(rs[-1:]) if rs else "unknown",
                booked=None,
                booked_text=entry.strftime("%a, %b %-d, %Y"),
                status=status,
                hydrate=_polk_hydrate,
                extra={"book_yr": str(row.get("BookYr") or ""), "book_no": str(row.get("BookNo") or ""), "entry": entry, "display_id": str(row.get("BookNumberDisplay") or bnum)},
            )
    return sorted(items.values(), key=lambda i: (i["extra"]["entry"], i["id"]), reverse=True)


# --------------------------------------------------------------------------- Orange County, FL
# BestJail "Current Inmate Database": search by last-name prefix (A-Z sweep), then per-booking
# detail JSON (date/time booked, gender, numeric age, base64 JPEG) and charges JSON.

OC_BASE = "https://netapps.ocfl.net/BestJail/Home"
OC_LABEL = "Orange County, FL"
OC_SOURCE = "Orange County Corrections BestJail"
OC_CANDIDATE_SPAN = 400  # look at the newest N booking numbers only
OC_HEADERS = {"X-Requested-With": "XMLHttpRequest"}


def _oc_post(path: str) -> Any:
    return http_json(f"{OC_BASE}/{path}", data=b"id=", headers=OC_HEADERS)


def _oc_hydrate(item: dict[str, Any]) -> None:
    rows = _oc_post(f"getCharges/{urllib.parse.quote(item['id'])}")
    lines: list[str] = []
    for row in rows if isinstance(rows, list) else []:
        desc = str(row.get("Charge") or "").strip()
        if not desc:
            continue
        bond = money(row.get("BondAmount"))
        lines.append(desc.upper() + (f" — Bond {bond}" if bond else ""))
    item["charges"] = lines
    if not lines:
        item["charge_note"] = "Charges not yet posted"


def fetch_orange(
    now: datetime,
    hours: int,
    *,
    known_ids: set[str] | None = None,
    stale_ids: set[str] | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Return (in-window items, meta). meta['stale'] = booking numbers checked and too old."""
    known_ids = known_ids or set()
    stale_ids = stale_ids or set()
    cutoff = now - timedelta(hours=hours)
    names: dict[str, str] = {}
    for letter in "ABCDEFGHIJKLMNOPQRSTUVWXYZ":
        rows = _oc_post(f"getInmates/{letter}")
        if not isinstance(rows, list):
            raise CountyError("unexpected Orange getInmates payload")
        for row in rows:
            bnum = str(row.get("bookingNumber") or "").strip()
            if bnum.isdigit():
                names[bnum] = str(row.get("inmateName") or "")
        time.sleep(0.1)
    if not names:
        raise CountyError("Orange search returned no inmates")
    nums = sorted((int(n) for n in names), reverse=True)
    year_prefix = str(now.year)[2:]
    candidates = [str(n) for n in nums[:OC_CANDIDATE_SPAN] if str(n).startswith(year_prefix)]
    items: list[dict[str, Any]] = []
    new_stale: set[str] = set()
    fetched = 0
    known_in_window = 0
    for bnum in candidates:
        if bnum in stale_ids:
            continue
        if bnum in known_ids:
            known_in_window += 1  # already posted/seeded; no need to re-download its detail record
            continue
        detail_rows = _oc_post(f"getInmateDetails/{bnum}")
        fetched += 1
        time.sleep(0.12)
        if not isinstance(detail_rows, list) or not detail_rows:
            continue
        d = detail_rows[0]
        try:
            booked = datetime.strptime(
                f"{str(d.get('DATEBOOKED') or '').strip()} {str(d.get('TIMEBOOKED') or '12:00AM').strip()}",
                "%m/%d/%Y %I:%M%p",
            ).replace(tzinfo=EASTERN)
        except ValueError:
            continue
        if booked.year < MIN_YEAR or booked < cutoff or booked > now + timedelta(hours=2):
            new_stale.add(bnum)
            continue
        age_txt = str(d.get("BIRTH") or "").strip()
        age = int(age_txt) if age_txt.isdigit() and 0 <= int(age_txt) <= MAX_AGE else None
        image = str(d.get("IMAGE") or "").strip()
        items.append(
            make_item(
                county="orange",
                county_label=OC_LABEL,
                source_label=OC_SOURCE,
                raw_id=bnum,
                name=normalize_name(d.get("NAME") or names.get(bnum)),
                age=age,
                sex=sex_key(d.get("GENDER")),
                booked=booked,
                booked_text=None,
                status="In Custody",
                image_b64=image if image else None,
                hydrate=_oc_hydrate,
            )
        )
    items.sort(key=lambda i: i["booked"], reverse=True)
    return items, {"stale": new_stale, "fetched_details": fetched, "inmates_listed": len(names), "known_in_window": known_in_window}


# --------------------------------------------------------------------------- Iron County, UT
# Public recent-bookings JSON feed (no photos, no age/sex fields).

IRON_URL = "https://api2025.ironcounty.net/recent-bookings"
IRON_LABEL = "Iron County, UT"
IRON_SOURCE = "Iron County Sheriff Jail Roster"


def fetch_iron(now: datetime, hours: int) -> list[dict[str, Any]]:
    rows = http_json(IRON_URL)
    if not isinstance(rows, list):
        raise CountyError("unexpected Iron recent-bookings payload")
    cutoff = now - timedelta(hours=hours)
    items: list[dict[str, Any]] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        raw_date = str(row.get("RecentBooking_BookDate") or "").strip()
        try:
            booked = datetime.fromisoformat(raw_date.replace("Z", "+00:00"))
        except ValueError:
            continue
        if booked.tzinfo is None:
            booked = booked.replace(tzinfo=timezone.utc)
        booked = booked.astimezone(EASTERN)
        if booked.year < MIN_YEAR or booked < cutoff or booked > now + timedelta(hours=2):
            continue
        number = str(row.get("RecentBooking_Number") or "").strip()
        if not number:
            continue
        charges: list[str] = []
        for off in row.get("Offenses") or []:
            if not isinstance(off, dict):
                continue
            desc = str(off.get("RecentBookOffense_Law") or "").strip()
            if not desc:
                continue
            counts = off.get("RecentBookOffense_Counts")
            suffix = f" (x{counts})" if isinstance(counts, int) and counts > 1 else ""
            charges.append(desc.upper() + suffix)
        name = " ".join(
            p for p in (str(row.get("RecentBooking_FirstName") or "").strip(), str(row.get("RecentBooking_LastName") or "").strip()) if p
        ).upper()
        in_custody = str(row.get("RecentBooking_InCustody") or "").strip().upper()
        items.append(
            make_item(
                county="iron",
                county_label=IRON_LABEL,
                source_label=IRON_SOURCE,
                raw_id=number,
                name=name or "Name not listed",
                age=None,
                sex="unknown",
                booked=booked,
                booked_text=None,
                status="In Custody" if in_custody == "Y" else "Released" if in_custody == "N" else "Status unknown",
                charges=charges,
                charge_note=None if charges else "Charges not listed",
            )
        )
    items.sort(key=lambda i: i["booked"], reverse=True)
    return items


# --------------------------------------------------------------------------- Bexar County, TX
# Central Magistrate Search: HTML table of people processed in the last 24 hours (Class B or
# higher). Columns: name, race, date of birth (MMDDYYYY, mislabeled "Age"), SID, booking number.

BEXAR_URL = "https://centralmagistrate.bexar.org/"
BEXAR_LABEL = "Bexar County, TX"
BEXAR_SOURCE = "Bexar County Central Magistrate Search"
_BEXAR_ROW = re.compile(r"<tr>\s*((?:<td>.*?</td>\s*){5})</tr>", re.S)
_BEXAR_CELL = re.compile(r"<td>(.*?)</td>", re.S)


def fetch_bexar(now: datetime, hours: int) -> list[dict[str, Any]]:
    body, _ = http_request(BEXAR_URL)
    html = body.decode("utf-8", "replace")
    if "bcitDataTable" not in html:
        raise CountyError("Bexar roster table not found")
    items: list[dict[str, Any]] = []
    years_ok = {str(now.year), str(now.year - 1)}
    for match in _BEXAR_ROW.finditer(html):
        cells = [unescape(re.sub(r"<[^>]+>", "", c)).strip() for c in _BEXAR_CELL.findall(match.group(1))]
        if len(cells) != 5:
            continue
        name, _race, dob_raw, _sid, booking = cells
        # Booking numbers look like B202648586 -> year 2026 must be current (or last, around New Year).
        m = re.fullmatch(r"B(\d{4})\d{5,7}", booking)
        if not m or m.group(1) not in years_ok:
            continue
        age = None
        if re.fullmatch(r"\d{8}", dob_raw):
            try:
                dob = datetime.strptime(dob_raw, "%m%d%Y").date()
                age = age_on(dob, now.date())
            except ValueError:
                age = None
        items.append(
            make_item(
                county="bexar",
                county_label=BEXAR_LABEL,
                source_label=BEXAR_SOURCE,
                raw_id=booking,
                name=normalize_name(name),
                age=age,
                sex="unknown",
                booked=None,
                booked_text="Within the last 24 hours",
                status="Processed by Central Magistrate",
                charge_note="Not listed in the public roster (Class B misdemeanor or higher)",
            )
        )
    if not items:
        raise CountyError("Bexar roster returned no current rows")
    items.sort(key=lambda i: i["id"], reverse=True)
    return items
