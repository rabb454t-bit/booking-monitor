#!/usr/bin/env python3
"""Fetchers for County Scout's Arizona / New Mexico counties (BM-7): Eddy NM, San Juan NM, Dona Ana NM, Apache AZ, Maricopa AZ.

Self-contained (adapted from /workspace/county-scout/adapters; nothing imported from there at runtime).
Mountain-time sources label times `MT`. DOB, home address, race/height/weight/hair/eyes, arrest location and
attorney data are never stored or printed. Sex is read only to choose the male/female/unknown placeholder.

Curry NM (Summit portal) is intentionally NOT enabled: its TLS certificate expired 2026-05-28 and the only
workaround (leaf pin) requires an SSL context with verification turned off. See README / BM-7 notes.
"""

from __future__ import annotations

import base64  # noqa: F401
import json
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from html import unescape
from typing import Any, Callable
from zoneinfo import ZoneInfo

from counties import CountyError, http_json, image_b64_from_bytes, make_item, money, normalize_name, sex_key
from counties_more import (
    BROWSER_UA, custody, download_photo, get_text, in_window, int_age, make_newworld_fetcher, parse_dt,
)
from counties_tx import _zuercher_fetcher, hold_note

MT = ZoneInfo("America/Denver")      # New Mexico
AZ = ZoneInfo("America/Phoenix")     # Arizona (MST all year; labelled MT)


def txt(h: str | None) -> str:
    h = re.sub(r"(?s)<(style|script|noscript)\b.*?</\1>", " ", h or "")
    return re.sub(r"\s+", " ", unescape(re.sub(r"<[^>]+>", " ", h))).strip()


def hold_status(base: str, text: str) -> str:
    note = hold_note(re.sub(r"\bDUSM\b", "USMS", text or ""))
    return f"{base} · {note}" if note else base


# --------------------------------------------------------------------------- Eddy NM (Zuercher, JPEG mugshots as base64)

_eddy_raw = _zuercher_fetcher("eddy")


def fetch_eddy(now: datetime, hours: int, known: set[str]) -> list[dict[str, Any]]:
    """Eddy's portal only publishes warrant/complaint types ('CRIMINAL COMPLAINT for EDDY COUNTY DETENTION CENTER');
    drop the repetitive ' for <agency>' tail so the post stays short. Hold notes (ICE/USMS/federal) come from the base fetcher."""
    items = _eddy_raw(now, hours, known)
    for it in items:
        it["charges"] = [re.sub(r"\s+FOR\s+EDDY COUNTY [A-Z' ]+?(?= — Bond|$)", "", c) for c in it["charges"]]
        it["charges"] = [c.replace("CHARGE — Bond", "CHARGE TYPE NOT LISTED — Bond") if c.startswith("CHARGE —") else c for c in it["charges"]]
        it["charges"] = ["CHARGE TYPE NOT LISTED" if c == "CHARGE" else c for c in it["charges"]]
        it["source_label"] = "Eddy County Detention Center Inmate Portal"
    return items

# --------------------------------------------------------------------------- San Juan NM (New World; booking-number quirk handled)

fetch_san_juan = make_newworld_fetcher(
    "san_juan", "San Juan County, NM", "https://sjcadc.net/NewWorld.InmateInquiry/NM024023C", MT,
    "San Juan County Adult Detention Center Inmate Inquiry", loose_bno=True,
)

# --------------------------------------------------------------------------- Dona Ana NM (custom HTML; Address etc. never parsed)

DA_BASE = "https://apps.donaanacounty.org"
DA_SOURCE = "Doña Ana County Detention Center Inmates Online"


def _da_list() -> list[dict[str, str]]:
    s = get_text(DA_BASE + "/www/searchinmates/l", timeout=45)
    out = []
    for tr in re.findall(r"(?s)<tr[^>]*>(.*?)</tr>", s):
        tds = [txt(x) for x in re.findall(r"(?s)<td[^>]*>(.*?)</td>", tr)]
        if len(tds) >= 6 and tds[0].isdigit():
            out.append({"id": tds[0], "name": f"{tds[1]}, {tds[2]} {tds[3]}".strip(), "sex": tds[4], "booked_text": tds[5].rstrip(".")})
    return out


def _da_detail(bk: str) -> dict[str, Any]:
    s = get_text(f"{DA_BASE}/www/inmates/viewprofile/{bk}", timeout=45)
    img = re.search(r'src="([^"]*image3bytea\.php\?img=\d+)"', s)
    t = txt(re.sub(r"(?s)<(script|style).*?</\1>", "", s))
    age = re.search(r"AGE:\s*(\d{1,3})\b", t)
    cpart = t.split("CHARGES", 1)[1] if "CHARGES" in t else ""
    charges, hold_blob = [], []
    for blk in re.split(r"Statute:", cpart)[1:]:
        def g(lab: str, nxt: str) -> str:
            m = re.search((re.escape(lab) + r"\s*" if lab else "") + r"(.*?)\s*" + re.escape(nxt), blk)
            return m.group(1).strip() if m else ""
        desc, ctype = g("", "Charge Type:"), g("Charge Type:", "Arrest Location:")  # Arrest Location is never kept
        agency, judge = g("Arrest Agency:", "Judge:"), g("Judge:", "Warrant No:")
        court, bamt, btype = g("Court:", "Court Date:"), g("Bond Amount:", "Bond Type:"), g("Bond Type:", "Bail Amount:")
        hold_blob.append(f"{agency} {judge} {court}")
        label = desc.upper() + (f" ({ctype})" if ctype else "")
        b = money(bamt)
        label += f" — Bond {b}" if b else (" — No Bond" if "NO BOND" in btype.upper() else "")
        charges.append(label[:140])
    return {"age": int_age(age.group(1)) if age else None, "photo": DA_BASE + img.group(1) if img else None,
            "charges": charges, "hold_blob": " ".join(hold_blob)}


def fetch_dona_ana(now: datetime, hours: int, known: set[str]) -> list[dict[str, Any]]:
    rows = _da_list()
    if not rows:
        raise CountyError("Dona Ana list empty/unparseable")
    todo = []
    for r in rows:
        r["booked"] = parse_dt(r["booked_text"], ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"), MT)
        if r["id"] not in known and in_window(r["booked"], now, hours):
            todo.append(r)
    items: list[dict[str, Any]] = []
    with ThreadPoolExecutor(max_workers=4) as pool:
        for r, d in zip(todo, pool.map(lambda r: _da_detail(r["id"]), todo)):
            items.append(make_item(
                county="dona_ana", county_label="Doña Ana County, NM", source_label=DA_SOURCE, raw_id=r["id"],
                name=normalize_name(r["name"]), age=d["age"], sex=sex_key(r["sex"]), booked=r["booked"], booked_text=None,
                status=hold_status("In Custody", d["hold_blob"]), charges=d["charges"],
                charge_note=None if d["charges"] else "Charges not yet posted",
                hydrate=download_photo, extra={"photo_url": d["photo"]},
            ))
    return sorted(items, key=lambda i: i["booked"], reverse=True)


# --------------------------------------------------------------------------- Apache AZ (CitizenRIMS guest API; no photos)

CR_API = "https://api.v1.citizenrims.com"
APACHE_PREFIX = "apachecounty"


def _cr(path: str, body: Any = None, tok: str | None = None, method: str = "GET", qs: str = "") -> Any:
    hdrs = {"Accept": "application/json", "Content-Type": "application/json"}
    if tok:
        hdrs["Authorization"] = "Bearer " + tok
    data = json.dumps(body).encode() if body is not None else (b"" if method == "POST" else None)
    if data == b"":  # empty POST body: http_json would treat falsy data as GET, so go through urllib directly
        import urllib.request
        req = urllib.request.Request(CR_API + path + qs, data=b"", headers=hdrs, method="POST")
        with urllib.request.urlopen(req, timeout=40) as r:
            return json.loads(r.read() or b"null")
    return http_json(CR_API + path + qs, data=data, headers=hdrs, timeout=45)


def fetch_apache(now: datetime, hours: int, known: set[str]) -> list[dict[str, Any]]:
    tok = (_cr("/api/v1/auth/citizen", method="POST") or {}).get("token")
    if not tok:
        raise CountyError("CitizenRIMS guest token not returned")
    cfg = _cr("/api/v1/AgencyConfig/AgencyConfigGetByUrlPrefix", tok=tok, qs="?citizenRimsUrlPrefix=" + APACHE_PREFIX)
    f = {"agencyId": cfg["agencyId"], "limit": 30, "offset": 0, "crimeTypes": [], "activityTypes": [],
         "startDate": None, "endDate": None, "firstName": None, "lastName": None}
    total = _cr("/api/v1/Inmate/Count", f, tok, "POST")
    rows: list[dict[str, Any]] = []
    while len(rows) < min(int(total or 0), 300):
        page = _cr("/api/v1/Inmate/GetInmates", f, tok, "POST")
        if not page:
            break
        rows += page
        f["offset"] += 30
    items = []
    for r in rows:
        d = str(r.get("bookingDate") or "")[:10]
        booked = parse_dt(f"{d} {r.get('bookingTime') or '00:00'}", ("%Y-%m-%d %H:%M", "%Y-%m-%d %H:%M:%S"), AZ)
        if not in_window(booked, now, hours):
            continue
        chs, blob = [], []
        for c in r.get("charges") or []:
            desc = str(c.get("chargeDescription") or c.get("chargeCode") or "").upper()[:130]
            b = money(c.get("bailAmount"))
            chs.append(desc + (f" — Bond {b}" if b else ""))
            blob.append(f"{c.get('arrestingAgencyCode') or ''} {desc}")
        blob.append(f"{r.get('bookingAgencyCode') or ''} {r.get('originalArrestingAgencyCode') or ''}")
        base = custody(bool(r.get("released")), money(r.get("totalBail")))
        items.append(make_item(
            county="apache", county_label="Apache County, AZ", source_label="Apache County Sheriff Incarcerated People (CitizenRIMS)",
            raw_id=str(r.get("bookingId")), name=normalize_name(r.get("fullName")), age=None, sex=sex_key(r.get("sex")),
            booked=booked, booked_text=None, status=hold_status(base, " ".join(blob)), charges=chs,
            charge_note=None if chs else "Charges not yet posted",
        ))
    return sorted(items, key=lambda i: i["booked"], reverse=True)


# --------------------------------------------------------------------------- Maricopa AZ (public mugshot feed only; reCAPTCHA data NOT used)

MCSO_URL = "https://www.mcso.org/Mugshot/"


def fetch_maricopa(now: datetime, hours: int, known: set[str]) -> list[dict[str, Any]]:
    s = get_text(MCSO_URL, headers={"User-Agent": "Mozilla/5.0 (BookingMonitor/1.0 public records roster monitor)"}, timeout=90)
    i, j = s.find("<tbody>"), s.find("</tbody>")
    if i < 0 or j < 0:
        raise CountyError("MCSO mugshot table not found")
    parsed = []
    for tr in re.findall(r"(?s)<tr>(.*?)</tr>", s[i:j]):
        tds = re.findall(r"(?s)<td[^>]*>(.*?)</td>", tr)
        if len(tds) < 6:
            continue
        bid = txt(tds[1])
        if not re.fullmatch(r"[A-Z]\d{5,}", bid):
            continue
        img = re.search(r'src="data:image/(?:png|jpe?g);base64,([^"]+)"', tr)
        ch = [txt(x).upper()[:140] for x in re.findall(r"(?s)<li>(.*?)</li>", tds[4])] or ([txt(tds[4]).upper()[:140]] if txt(tds[4]) else [])
        parsed.append((bid, f"{txt(tds[3])}, {txt(tds[2])}", ch, txt(tds[5]), img.group(1) if img else None))
    if not parsed:
        raise CountyError("MCSO mugshot feed returned no rows")
    # The page IS the 100 newest bookings (booking # is monotonic); it carries no date/time, so order by booking #
    # and give a synthetic sort key (newest = now) purely for the per-county / global caps. No date is printed.
    parsed.sort(key=lambda p: p[0], reverse=True)
    items = []
    for rank, (bid, name, ch, agency, b64) in enumerate(parsed):
        if bid in known:
            continue
        img = None
        if b64:
            try:
                img = image_b64_from_bytes(base64.b64decode(b64))
            except Exception:  # noqa: BLE001
                img = None
        items.append(make_item(
            county="maricopa", county_label="Maricopa County, AZ", source_label="Maricopa County Sheriff's Office Recent Mugshots",
            raw_id=bid, name=normalize_name(name), age=None, sex="unknown", booked=None, booked_text="",
            status=hold_status("Booked", agency), charges=ch, charge_note=None if ch else "Charges not listed", image_b64=img,
            extra={"omit_when": True, "sort_dt": (now - timedelta(seconds=rank)).isoformat()},
        ))
    return items


FETCHERS: dict[str, Callable[..., list[dict[str, Any]]]] = {
    "eddy": fetch_eddy, "san_juan": fetch_san_juan, "dona_ana": fetch_dona_ana, "apache": fetch_apache, "maricopa": fetch_maricopa,
}
NEW_COUNTIES = list(FETCHERS)
TIMEOUTS = {"maricopa": 120, "eddy": 90, "dona_ana": 90}

INFO: dict[str, dict[str, str]] = {
    "eddy": {"label": "Eddy County, NM", "source": "Eddy County Detention Center Inmate Portal", "photos": "mugshot (base64 JPEG)", "age": "age field (date only)"},
    "san_juan": {"label": "San Juan County, NM", "source": "San Juan County Adult Detention Center Inmate Inquiry", "photos": "mugshot (JPEG)", "age": "age field"},
    "dona_ana": {"label": "Doña Ana County, NM", "source": DA_SOURCE, "photos": "mugshot (JPEG)", "age": "age field"},
    "apache": {"label": "Apache County, AZ", "source": "Apache County Sheriff (CitizenRIMS)", "photos": "placeholder only (photos disabled by agency)", "age": "not published"},
    "maricopa": {"label": "Maricopa County, AZ", "source": "MCSO Recent Mugshots", "photos": "mugshot (inline PNG)", "age": "not published"},
}
