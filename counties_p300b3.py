#!/usr/bin/env python3
"""Fetchers for County Scout's Push-to-300 Batch 3 (#194-#204; Caldwell MO skipped: no bookings since Dec 11).

  * Madison AL (Huntsville): inmate-roster v2 list (booking #, time, age, sex, first charge, bond, Holds) + detail page
    /inmate-roster/<id> at post time for the full charge table (Description / Arresting Agency / Bond Amount).
    ICE / USMS flags come from the list Holds field + detail arresting agencies.
  * Arlington VA: Tyler New World (shared parser, flag_holds=True).
  * roster.php v1 Beauregard LA; inmate-roster v2 Douglas WI, Cape Girardeau MO, Evangeline LA, Marion AL
    (Batch 2 wrapper over the shared counties_mne parser).
  * Warrick IN: Zuercher (warrick-pd-in portal = Warrick County jail).
  * Taylor FL: CTS SmartWEB, 24-hour booking times ("12/16/2026 17:38"); default view is the last 24h, which the 30-min
    poll covers. "Address Given" is never kept.
  * Barry MO: roster.php *table* layout (<table class="inmateTable">), alphabetical, so every page is read each run.

Privacy: DOB, race, address, physical descriptors are never parsed into items, stored or printed.
"""

from __future__ import annotations

import re
import urllib.parse
from datetime import datetime
from html import unescape
from typing import Any, Callable
from zoneinfo import ZoneInfo

from counties import CountyError, make_item, money, normalize_name, sex_key
from counties_more import (
    BROWSER_UA, CENTRAL, download_photo, get_text, in_window, int_age, make_newworld_fetcher, parse_dt, smartweb_parse,
)
from counties_mne import _BAD_IMG, bond_sum, hold_flag, with_hold
from counties_p300b2 import _wrap_rp
from counties_tx import _zuercher_fetcher

EASTERN = ZoneInfo("America/New_York")
HDRS = {"User-Agent": BROWSER_UA}
_RP_FMTS = ("%m-%d-%Y %I:%M %p", "%m-%d-%Y - %I:%M %p", "%m/%d/%Y %I:%M %p", "%m/%d/%Y - %I:%M %p")


def _cell(s: str) -> str:
    s = re.sub(r"(?s)<!--.*?-->", "", s)
    s = re.sub(r"<br\s*/?>", " | ", s)
    return re.sub(r"\s+", " ", unescape(re.sub(r"<[^>]+>", " ", s))).strip(" |")


# --------------------------------------------------------------------------- Madison AL (v2 list + detail)

MADISON_BASE = "https://www.madisoncountysheriffal.org"
MADISON_LABEL = "Madison County, AL"
MADISON_SOURCE = "Madison County Sheriff Inmate Roster"


def _madison_cards(html: str) -> list[dict[str, Any]]:
    out = []
    for card in re.split(r'<div class="col-lg-6">', html)[1:]:
        nm = re.search(r'class="roster_name">(.*?)</div>', card, re.S)
        if not nm:
            continue
        r: dict[str, Any] = {"name": _cell(nm.group(1))}
        im = re.search(r'<img[^>]*src="([^"]+)"', card)
        r["image_url"] = unescape(im.group(1)) if im else None
        for k, v in re.findall(r'(?s)<div class="inmate_data_bold">\s*<strong>(.*?)</strong>\s*</div>\s*<div class="inmate_data_content">(.*?)</div>', card):
            k = _cell(k).rstrip(":").strip().lower()
            if re.search(r"dob|birth|address|height|weight|race|attorney|hair|eye", k):
                continue
            r[k] = _cell(v)
        lk = re.search(r'href="(/inmate-roster/[0-9a-f]{10,})"', card)
        r["detail"] = MADISON_BASE + lk.group(1) if lk else None
        out.append(r)
    return out


def _madison_hydrate(item: dict[str, Any]) -> None:
    ex = item["extra"]
    if ex.get("detail"):
        try:
            html = get_text(ex["detail"], headers=HDRS, timeout=40)
        except Exception:  # noqa: BLE001 - keep the list-level first charge
            html = ""
        charges, agencies, bonds = [], [], []
        for t in re.findall(r"(?s)<table.*?</table>", html):
            rows = [[_cell(c) for c in re.findall(r"(?s)<t[hd][^>]*>(.*?)</t[hd]>", tr)] for tr in re.findall(r"(?s)<tr[^>]*>(.*?)</tr>", t)]
            rows = [x for x in rows if any(x)]
            if rows and "Description" in rows[0]:
                hdr = rows[0]
                for x in rows[1:]:
                    d = dict(zip(hdr, x))
                    if d.get("Description"):
                        charges.append(d["Description"].upper()[:140])
                        agencies.append(d.get("Arresting Agency", ""))
                        bonds.append(d.get("Bond Amount", ""))
        if charges:
            item["charges"], item["charge_note"] = charges, None
            bond = bond_sum(bonds)
            base = f"In Custody / Bond {bond}" if bond else "In Custody"
            item["status"] = with_hold(base, hold_flag(ex.get("holds", ""), " ".join(agencies), " ".join(charges)))
    download_photo(item)


def fetch_madison_al(now: datetime, hours: int, known: set[str]) -> list[dict[str, Any]]:
    recs: list[dict[str, Any]] = []
    for page in (1, 2, 3):  # ~13 bookings/day, 20 per page
        html = get_text(f"{MADISON_BASE}/inmate-roster/filters/current/booking_time=desc/{page}", headers=HDRS, timeout=40)
        if page == 1 and "roster_name" not in html:
            raise CountyError("Madison inmate-roster markup not found")
        got = _madison_cards(html)
        recs += got
        if not got or any(r.get("booking number") in known for r in got):
            break
        lb = parse_dt(got[-1].get("booking time") or "", _RP_FMTS, CENTRAL)
        if lb is None or not in_window(lb, now, hours):
            break
    items, ids = [], set()
    for r in recs:
        bno = (r.get("booking number") or "").strip()
        booked = parse_dt(r.get("booking time") or "", _RP_FMTS, CENTRAL)
        if not bno or bno in ids or not in_window(booked, now, hours):
            continue
        ids.add(bno)
        first = re.sub(r"\s*\|?\s*\+\s*\d+\s+more\s+description.*$", "", r.get("description") or "", flags=re.I).strip(" |")
        holds = "" if (r.get("holds") or "").strip().lower() in ("", "none") else r["holds"]
        bond = bond_sum([r.get("bond amount") or ""])
        img = r.get("image_url") or ""
        if img and not img.startswith("http"):
            img = urllib.parse.urljoin(MADISON_BASE + "/", img)
        photo = img if img.startswith("http") and not _BAD_IMG.search(img) else None
        items.append(make_item(
            county="madison_al", county_label=MADISON_LABEL, source_label=MADISON_SOURCE, raw_id=bno,
            name=normalize_name(r.get("name")), age=int_age(r.get("age")), sex=sex_key(r.get("gender")),
            booked=booked, booked_text=None,
            status=with_hold(f"In Custody / Bond {bond}" if bond else "In Custody", hold_flag(holds, first)),
            charges=[first.upper()] if first else [], charge_note=None if first else "Charges not yet posted",
            hydrate=_madison_hydrate, extra={"photo_url": photo, "detail": r.get("detail"), "holds": holds},
        ))
    return sorted(items, key=lambda i: i["booked"], reverse=True)


# --------------------------------------------------------------------------- Taylor FL (SmartWEB, 24h clock)

TAYLOR_URL = "https://smartweb.taylorsheriff.org/smartwebclient/jail.aspx"
TAYLOR_LABEL = "Taylor County, FL"
TAYLOR_SOURCE = "Taylor County Sheriff SmartWEB Jail View"


def fetch_taylor_fl(now: datetime, hours: int, known: set[str]) -> list[dict[str, Any]]:
    html = get_text(TAYLOR_URL, headers=HDRS, timeout=40)
    if "InmateRecordRow" not in html and "lbGridInfo" not in html:
        raise CountyError("SmartWEB jail view markup not found")
    base = TAYLOR_URL.rsplit("/", 1)[0] + "/"
    items = []
    for r in smartweb_parse(html):
        r.pop("cell_assigned", None)  # carries the 'Address Given:' label on this site - never used
        r.pop("address_given", None)
        bno = (r.get("booking_no") or "").strip()
        booked = parse_dt(r.get("booking_date", ""), ("%m/%d/%Y %H:%M", "%m/%d/%Y %I:%M %p"), EASTERN)
        if not bno or not in_window(booked, now, hours):
            continue
        charges = []
        for c in r.get("charges", []):
            desc = (c.get("charge") or "").strip()
            if desc:
                b = money(c.get("bond")) if c.get("bond") else None
                charges.append(f"{desc.upper()} — Bond {b}" if b else desc.upper())
        bond = money((r.get("bond_amount") or "").replace("$", "")) if r.get("bond_amount") else None
        status = "In Custody" if "jail" in (r.get("status") or "jail").lower() else (r.get("status") or "In Custody").title()
        if bond:
            status += f" / Bond {bond}"
        status = with_hold(status, hold_flag(" ".join(r.get("holds") or []), " ".join(charges)))
        img = r.get("image_path")
        items.append(make_item(
            county="taylor_fl", county_label=TAYLOR_LABEL, source_label=TAYLOR_SOURCE, raw_id=bno,
            name=normalize_name(r.get("name")), age=int_age(r.get("age_on_booking_date")),
            sex=sex_key((r.get("race_sex") or "").split("/")[-1]), booked=booked, booked_text=None, status=status,
            charges=charges, charge_note=None if charges else "Charges not yet posted", hydrate=download_photo,
            extra={"photo_url": base + img.replace("ViewImage.aspx", "ViewImageFull.aspx") if img else None,
                   "photo_fallback": base + img if img else None},
        ))
    return sorted(items, key=lambda i: i["booked"], reverse=True)


# --------------------------------------------------------------------------- Barry MO (roster.php table layout)

BARRY_BASE = "https://www.barrycountysheriff.com"
BARRY_LABEL = "Barry County, MO"
BARRY_SOURCE = "Barry County Sheriff Inmate Roster"
BARRY_MAX_PAGES = 8  # 10 per page, alphabetical (~40 in custody): read every page


def barry_parse(html: str, base: str) -> list[dict[str, Any]]:
    """<td><img src=...></td><td><table class="inmateTable"> name / Booking # / Booking Date / Charges / Bond </table></td>."""
    out = []
    for m in re.finditer(r'(?s)<td[^>]*>\s*<img[^>]*src="([^"]+)"[^>]*>\s*</td>\s*<td[^>]*>\s*<table[^>]*class="inmateTable"[^>]*>(.*?)</table>', html):
        img, tb = m.group(1), m.group(2)
        r: dict[str, Any] = {"image_url": urllib.parse.urljoin(base + "/", unescape(img))}
        nm = re.search(r'(?s)class="ptitle[^"]*">(.*?)</span>', tb)
        r["name"] = _cell(nm.group(1)) if nm else ""
        fields: dict[str, str] = {}
        for tr in re.findall(r"(?s)<tr[^>]*>(.*?)</tr>", tb):
            tds = re.findall(r"(?s)<td[^>]*>(.*?)</td>", tr)
            if len(tds) >= 2:
                k = _cell(tds[0]).rstrip(":").strip().lower()
                if k and not re.search(r"dob|birth|address|height|weight|race|attorney", k):
                    fields[k] = tds[1]
        r["booking_num"] = _cell(fields.get("booking #", ""))
        r["booked"] = _cell(fields.get("booking date", ""))
        r["charges"] = [c for c in (_cell(x) for x in re.split(r"<br\s*/?>", fields.get("charges", fields.get("charge", "")))) if c]
        r["bonds"] = [_cell(fields.get("bond", ""))]
        if r["name"] and r["booking_num"]:
            out.append(r)
    return out


def fetch_barry_mo(now: datetime, hours: int, known: set[str]) -> list[dict[str, Any]]:
    recs: list[dict[str, Any]] = []
    seen_nums: set[str] = set()
    for page in range(BARRY_MAX_PAGES):
        html = get_text(f"{BARRY_BASE}/roster.php" + (f"?grp={(page + 1) * 10}" if page else ""), headers=HDRS, timeout=40)
        if page == 0 and "inmateTable" not in html:
            raise CountyError("Barry roster table markup not found")
        new = [r for r in barry_parse(html, BARRY_BASE) if r["booking_num"] not in seen_nums]
        seen_nums.update(r["booking_num"] for r in new)
        recs += new
        if not new or f"grp={(page + 2) * 10}" not in html:
            break
    items, ids = [], set()
    for r in recs:
        bno = r["booking_num"]
        booked = parse_dt(r["booked"], _RP_FMTS, CENTRAL)
        if bno in ids or not in_window(booked, now, hours):
            continue
        ids.add(bno)
        charges = [c.upper() for c in r["charges"]]
        bond = bond_sum(r["bonds"])
        img = r.get("image_url") or ""
        items.append(make_item(
            county="barry_mo", county_label=BARRY_LABEL, source_label=BARRY_SOURCE, raw_id=bno,
            name=normalize_name(r["name"]), age=None, sex="unknown", booked=booked, booked_text=None,
            status=with_hold(f"In Custody / Bond {bond}" if bond else "In Custody", hold_flag(" ".join(charges))),
            charges=charges, charge_note=None if charges else "Charges not yet posted", hydrate=download_photo,
            extra={"photo_url": img if img.startswith("http") and not _BAD_IMG.search(img) else None},
        ))
    return sorted(items, key=lambda i: i["booked"], reverse=True)


# --------------------------------------------------------------------------- registry

RP_TABLE: list[tuple[str, str, str, str]] = [
    ("beauregard_la", "Beauregard Parish, LA", "https://www.beauregardparishsheriff.org", "v1"),
    ("douglas_wi", "Douglas County, WI", "https://www.sheriffofdouglascountywi.org", "v2"),
    ("cape_girardeau_mo", "Cape Girardeau County, MO", "https://www.capecountysheriff.org", "v2"),
    ("evangeline_la", "Evangeline Parish, LA", "https://www.evangelineparishsheriff.org", "v2"),
    ("marion_al", "Marion County, AL", "https://www.marionsoal.com", "v2"),
]

FETCHERS: dict[str, Callable[..., list[dict[str, Any]]]] = {"madison_al": fetch_madison_al}
FETCHERS["arlington_va"] = make_newworld_fetcher(
    "arlington_va", "Arlington County, VA", "https://inmatewebquery.arlingtonva.us/NewWorld.InmateInquiry/VA0070000", EASTERN,
    "Arlington County Sheriff Inmate Inquiry", flag_holds=True,
)
FETCHERS.update({s: _wrap_rp(s, l, b, v) for s, l, b, v in RP_TABLE})
FETCHERS["warrick_in"] = _zuercher_fetcher("warrick_in", "Warrick County, IN", "https://warrick-pd-in.zuercherportal.com", first_seen=True)
FETCHERS["taylor_fl"] = fetch_taylor_fl
FETCHERS["barry_mo"] = fetch_barry_mo

NEW_COUNTIES = list(FETCHERS)
TIMEOUTS = {slug: 100 for slug in FETCHERS}

_LABELS = {"madison_al": MADISON_LABEL, "arlington_va": "Arlington County, VA", "warrick_in": "Warrick County, IN",
           "taylor_fl": TAYLOR_LABEL, "barry_mo": BARRY_LABEL}
_LABELS.update({s: l for s, l, _b, _v in RP_TABLE})

INFO: dict[str, dict[str, str]] = {
    s: {"label": _LABELS[s], "source": f"{_LABELS[s].split(',')[0]} Sheriff Inmate Roster",
        "photos": "mugshot when posted, else placeholder", "age": "when listed"}
    for s in FETCHERS
}
INFO["madison_al"]["source"] = MADISON_SOURCE
INFO["arlington_va"]["source"] = "Arlington County Sheriff Inmate Inquiry"
INFO["warrick_in"]["source"] = "Warrick County Sheriff Inmate Portal"
INFO["taylor_fl"]["source"] = TAYLOR_SOURCE
INFO["barry_mo"]["source"] = BARRY_SOURCE
INFO["barry_mo"]["age"] = "not published"
