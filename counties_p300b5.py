#!/usr/bin/env python3
"""Fetchers for County Scout's Push-to-300 Batch 5 (#226-#264).

Ported from county-scout adapters (myr2m.py, kologik.py, interopweb.py, _b5_common.py) into the repo's helpers:
  * myr2m.com R2M 'List Inmates' ASP.NET roster (16 + Craighead AR): GET (cookies + __VIEWSTATE) -> POST ddlPageSize=30 (newest
    arrest first). Card fields read: lblName, lblRace (ONLY the 'NN years' age is kept), lblArrestDate, lblArrestBy, chargeGrid.
    lblAddress is never read. Mugshot = GetPhoto6.aspx?OurImageID=<id>, fetched with the roster session cookies.
  * Kologik public jail roster (11 TX/LA): POST /Roster/GetJailRosterPost?agencyOri=<ORI>&searchByLetter=ALL (empty body) -> JSON
    rows; only ccn / name / age / sex / book_date_time / arresting_agency / charges are read (address fields exist: never read).
    Mugshot = /Roster/GetPhoto?ori=&ccn= unless the agency's 'HIDE PUBLIC JAIL ROSTER PHOTO' param is Y.
  * InterOp Web jail population (9 GA/TX, no mugshots -> placeholder): Inmates24Hours.aspx (booked in the last 24h) +
    InmatesByArrestDate.aspx page 1. Only Name / Status / Sex / 'Arrest Date: MM/DD/YYYY -- agency' / Total Bond / charge
    Description cells are read. Some sites (Burke GA) print UNREDACTED home addresses in the row: the Address field is never
    parsed, and scrub_address() drops any charge cell that looks like a street address as a second guard.
  * CentralSquare cloud (Gallatin MT): Batch 4 fetcher (juveniles skipped, DOB->age only).

Skipped at wiring (no bookings in the last 48h on Dec 16, 2026): Boone, Sharp, Stone, Searcy AR (myr2m); Clay SD (CentralSquare).

Holds: ICE / USMS flagged only from real agency wording (counties_mne.hold_flag: 'US MARSHAL', 'USMS', 'ICE', 'IMMIGRATION' ...),
never from county names such as 'Marshall'. Privacy: DOB, race, address, physical descriptors are never stored or printed.
"""

from __future__ import annotations

import ast
import json
import re
import urllib.parse
from datetime import datetime
from html import unescape
from typing import Any, Callable
from zoneinfo import ZoneInfo

from counties import CountyError, http_request, make_item, normalize_name, sex_key
from counties_more import BROWSER_UA, CENTRAL, date_in_window, date_only_text, download_photo, in_window, int_age, parse_d, parse_dt
from counties_mne import _BAD_IMG, bond_sum, hold_flag, opener, with_hold
from counties_p300b4 import _csc_fetcher
from counties_tx import sid, sort_iso

MOUNTAIN = ZoneInfo("America/Denver")
EASTERN = ZoneInfo("America/New_York")
HDRS = {"User-Agent": BROWSER_UA}


def _text(h: str) -> str:
    h = re.sub(r"(?s)<script.*?<\/script>|<style.*?</style>", " ", h or "")
    return re.sub(r"\s+", " ", unescape(re.sub(r"<[^>]+>", " ", h))).replace("\xa0", " ").strip()


def _get(op, url: str, data: bytes | None = None, headers: dict[str, str] | None = None, timeout: int = 45) -> str:
    body, _ = http_request(url, data=data, headers=dict(HDRS, **(headers or {})), opener=op, timeout=timeout)
    return body.decode("utf-8", "replace")


# --------------------------------------------------------------------------- myr2m

MYR2M_TABLE: list[tuple[str, str, str]] = [
    ("dallas_ar", "Dallas County, AR", "https://www.myr2m.com/DallasCoRoster/"),
    ("independence_ar", "Independence County, AR", "https://www.myr2m.com/IndependenceCoRoster/"),
    ("lonoke_ar", "Lonoke County, AR", "https://www.myr2m.com/LonokeCoRoster/"),
    ("johnson_ar", "Johnson County, AR", "https://www.myr2m.com/JohnsonCoRoster/"),
    ("van_buren_ar", "Van Buren County, AR", "https://www.myr2m.com/VanBurenCoRoster/"),
    ("franklin_ar", "Franklin County, AR", "https://www.myr2m.com/FranklinCoRoster/"),
    ("yell_ar", "Yell County, AR", "https://www.myr2m.com/YellCoRoster/"),
    ("madison_ar", "Madison County, AR", "https://www.myr2m.com/MadisonCoRoster/"),
    ("marion_ar", "Marion County, AR", "https://www.myr2m.com/MarionCoRoster/"),
    ("prairie_ar", "Prairie County, AR", "https://www.myr2m.com/PrairieCoRoster/"),
    ("calhoun_ar", "Calhoun County, AR", "https://www.myr2m.com/CalhounCoRoster/"),
    ("fulton_ar", "Fulton County, AR", "https://myr2m.com/FultonConRoster/"),
    ("craighead_ar", "Craighead County, AR", "https://www.myr2m.com/craigheadroster/Default.aspx"),
]


def _hidden(h: str) -> dict[str, str]:
    d = {m.group(1): unescape(m.group(2)) for m in re.finditer(r'<input type="hidden" name="([^"]+)" id="[^"]*" value="([^"]*)"', h)}
    for m in re.finditer(r'(?s)<select name="([^"]+)"[^>]*>(.*?)</select>', h):
        sel = re.search(r'<option selected="selected" value="([^"]*)"', m.group(2)) or re.search(r'<option value="([^"]*)"', m.group(2))
        if sel:
            d[m.group(1)] = sel.group(1)
    return d


def myr2m_parse(h: str, page_url: str) -> list[dict[str, Any]]:
    out = []
    for card in re.split(r'<div class="card mb-3">', h)[1:]:
        def g(k: str) -> str:
            m = re.search(r'id="ContentPlaceHolder1_rptListInmates_' + k + r'_\d+"[^>]*>(.*?)</span>', card, re.S)
            return _text(m.group(1)) if m else ""
        name = g("lblName")
        if not name:
            continue
        am = re.search(r"(\d+)\s*years", g("lblRace"))  # 'R / S / NN years': only the age is kept
        sx = re.search(r"/\s*([MF])\s*/", g("lblRace"))
        img = re.search(r'id="ContentPlaceHolder1_rptListInmates_imgPhoto_\d+"[^>]*src="([^"]+)"', card)
        charges = [c for c in (_text(x) for x in re.findall(r'id="ContentPlaceHolder1_rptListInmates_chargeGrid_\d+_Label1_\d+">(.*?)</span>', card, re.S)) if c]
        out.append({"name": name, "age": am.group(1) if am else None, "sex": sx.group(1) if sx else None,
                    "arrested": g("lblArrestDate"), "agency": g("lblArrestBy"), "charges": charges,
                    "image_url": urllib.parse.urljoin(page_url, unescape(img.group(1))) if img and not _BAD_IMG.search(img.group(1)) else None})
    return out


def _myr2m_fetcher(slug: str, label: str, url: str) -> Callable[..., list[dict[str, Any]]]:
    source = f"{label.split(',')[0]} Sheriff Inmate Roster"

    def fetch(now: datetime, hours: int, known: set[str]) -> list[dict[str, Any]]:
        op = opener()
        h = _get(op, url)
        if "rptListInmates" not in h and "ddlPageSize" not in h:
            raise CountyError("myr2m roster markup not found")
        hd = _hidden(h)
        if "ctl00$ContentPlaceHolder1$ddlPageSize" in hd:
            hd.update({"ctl00$ContentPlaceHolder1$ddlPageSize": "30", "__EVENTTARGET": "ctl00$ContentPlaceHolder1$ddlPageSize", "__EVENTARGUMENT": ""})
            h = _get(op, url, data=urllib.parse.urlencode(hd).encode(), headers={"Referer": url, "Content-Type": "application/x-www-form-urlencoded"})
        items, ids = [], set()
        for r in myr2m_parse(h, url):
            booked = parse_dt(r["arrested"], ("%m/%d/%Y %I:%M:%S %p", "%m/%d/%Y %I:%M %p"), CENTRAL)
            if not in_window(booked, now, hours):
                continue
            rid = sid(r["name"], booked.isoformat())
            if rid in ids:
                continue
            ids.add(rid)
            charges = [c.upper()[:140] for c in r["charges"]]
            note = hold_flag(r["agency"], " ".join(charges))
            items.append(make_item(
                county=slug, county_label=label, source_label=source, raw_id=rid, name=normalize_name(r["name"]),
                age=int_age(r["age"]), sex=sex_key(r["sex"]), booked=booked, booked_text=None, status=with_hold("In Custody", note),
                charges=charges, charge_note=None if charges else "Charges not yet posted", hydrate=download_photo,
                extra={"display_id": f"{booked.strftime('%Y%m%d')}-{rid[:6].upper()}", "photo_url": r["image_url"], "_opener": op,
                       "photo_headers": {"Accept": "image/*", "Referer": url}},
            ))
        return sorted(items, key=lambda i: i["booked"], reverse=True)

    return fetch


# --------------------------------------------------------------------------- Kologik

KOLOGIK = "https://jailroster.kologik.com"
KOLOGIK_TABLE: list[tuple[str, str, str]] = [
    ("webster_la", "Webster Parish, LA", "LA0600000"),
    ("frio_tx", "Frio County, TX", "TX0820000"),
    ("falls_tx", "Falls County, TX", "TX0730000"),
    ("rains_tx", "Rains County, TX", "TX1900000"),
    ("shelby_tx", "Shelby County, TX", "TX2100000"),
    ("clay_tx", "Clay County, TX", "TX0390000"),
    ("callahan_tx", "Callahan County, TX", "TX0300000"),
    ("bosque_tx", "Bosque County, TX", "TX0180000"),
    ("martin_tx", "Martin County, TX", "TX1590000"),
    ("lynn_tx", "Lynn County, TX", "TX1530000"),
    ("kimble_tx", "Kimble County, TX", "TX1340000"),
]


def kologik_charges(v: Any) -> tuple[list[str], list[str]]:
    try:
        rows = ast.literal_eval(v) if isinstance(v, str) else (v or [])
    except (ValueError, SyntaxError):
        return [], []
    ch, bd = [], []
    for c in rows if isinstance(rows, list) else []:
        if not isinstance(c, dict):
            continue
        d = next((c.get(k) for k in c if re.search(r"desc|literal|offense", k, re.I) and c.get(k)), None) or c.get("charge_code")
        if d:
            ch.append(re.sub(r"\s+", " ", str(d)).strip().upper()[:140])
        if c.get("bond_amount") not in (None, "", "0", 0, "0.00"):
            bd.append(str(c.get("bond_amount")))
    return ch, bd


def _kologik_fetcher(slug: str, label: str, ori: str) -> Callable[..., list[dict[str, Any]]]:
    source = f"{label.split(',')[0]} Sheriff Jail Roster"

    def fetch(now: datetime, hours: int, known: set[str]) -> list[dict[str, Any]]:
        op = opener()
        ref = {"Referer": f"{KOLOGIK}/?_{ori}", "Accept": "application/json"}
        raw = _get(op, f"{KOLOGIK}/Roster/GetJailRosterPost?agencyOri={ori}&searchByLetter=ALL", data=b"", headers=ref)
        try:
            rows = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise CountyError("Kologik roster: non-JSON response") from exc
        if not isinstance(rows, list):
            raise CountyError("unexpected Kologik payload")
        hide = "N"
        try:
            params = json.loads(_get(op, f"{KOLOGIK}/Roster/GetParams?agencyOri={ori}", headers=ref, timeout=20))
            hide = next((p.get("codE_VALUE") for p in params if p.get("codE_TITLE") == "HIDE PUBLIC JAIL ROSTER PHOTO"), "N")
        except Exception:  # noqa: BLE001 - photo flag is optional
            pass
        items, ids = [], set()
        for r in rows:
            ccn = str(r.get("ccn") or "").strip()
            booked = parse_dt(str(r.get("book_date_time") or r.get("arr_date_time") or ""), ("%m/%d/%Y %H:%M:%S",), CENTRAL)
            if not ccn or ccn in ids or not in_window(booked, now, hours):
                continue
            ids.add(ccn)
            name = ", ".join(x for x in [str(r.get("last") or "").strip(), " ".join(str(r.get(k) or "").strip() for k in ("first", "middle", "suffix")).strip()] if x)
            charges, bonds = kologik_charges(r.get("charges"))
            bond = bond_sum(bonds)
            status = "Released" if r.get("rel_date_time") else "In Custody"
            if bond:
                status += f" / Bond {bond}"
            status = with_hold(status, hold_flag(str(r.get("arresting_agency") or ""), " ".join(charges)))
            items.append(make_item(
                county=slug, county_label=label, source_label=source, raw_id=ccn, name=normalize_name(name),
                age=int_age(r.get("age")), sex=sex_key(r.get("sex")), booked=booked, booked_text=None, status=status,
                charges=charges, charge_note=None if charges else "Charges not yet posted", hydrate=download_photo,
                extra={"photo_url": None if hide == "Y" else f"{KOLOGIK}/Roster/GetPhoto?ori={ori}&ccn={urllib.parse.quote(ccn)}",
                       "_opener": op, "photo_headers": {"Accept": "image/*", "Referer": f"{KOLOGIK}/?_{ori}"}},
            ))
        return sorted(items, key=lambda i: i["booked"], reverse=True)

    return fetch


# --------------------------------------------------------------------------- InterOp Web

INTEROP_TABLE: list[tuple[str, str, str, ZoneInfo]] = [
    ("bryan_ga", "Bryan County, GA", "https://interopweb.com/bryanjailpop", EASTERN),
    ("upson_ga", "Upson County, GA", "https://interopweb.com/upson", EASTERN),
    ("franklin_ga", "Franklin County, GA", "https://interopweb.com/franklinso", EASTERN),
    ("tattnall_ga", "Tattnall County, GA", "https://interopweb.com/tattnall", EASTERN),
    ("burke_ga", "Burke County, GA", "https://interopweb.com/burkejailpop", EASTERN),
    ("palo_pinto_tx", "Palo Pinto County, TX", "https://www.interopweb.com/palopintosotx", CENTRAL),
    ("telfair_ga", "Telfair County, GA", "https://interopweb.com/telfairjailpop", EASTERN),
    ("seminole_ga", "Seminole County, GA", "https://interopweb.com/SEMINOLESOJAILPOP", EASTERN),
    ("ochiltree_tx", "Ochiltree County, TX", "https://interopweb.com/ochiltreesotx", CENTRAL),
]

_STREET = re.compile(
    r"\b\d{1,6}\s+(?:[NSEW]\.?\s+)?[A-Z0-9][A-Z0-9 .'-]{1,40}\s(?:ST|STREET|RD|ROAD|AVE|AVENUE|DR|DRIVE|LN|LANE|HWY|HIGHWAY|BLVD|CT|COURT|CIR|CIRCLE|WAY|PL|PLACE|PKWY|TRL|TRAIL|LOOP)\b"
    r"|\b\d{1,6}\s+(?:[NSEW]\.?\s+)?(?:HWY|HIGHWAY|US|SR|STATE ROUTE|COUNTY ROAD|CR)\s*\d+"
    r"|\bP\.?\s?O\.?\s+BOX\b|\b(?:GA|TX)\s+\d{5}(?:-\d{4})?\b", re.I)


def scrub_address(s: str) -> str:
    """Second guard: return '' for anything that looks like a street/mailing address (the Address field itself is never parsed)."""
    return "" if _STREET.search(s or "") else s


def interop_parse(h: str) -> list[dict[str, Any]]:
    out = []
    for seg in re.split(r"Name:", h)[1:]:
        t = _text(seg)
        nm = re.match(r"\s*([^:]+?)\s+Status:", t)
        if not nm:
            continue
        st = re.search(r"Status:\s*([A-Z ]+?)\s+Sex:", t)
        sx = re.search(r"Sex:\s*([A-Z]+)", t)
        ad = re.search(r"Arrest Date:\s*(\d{2}/\d{2}/\d{4})\s*(?:--\s*(.+?))?\s+Days In Jail", t)
        bd = re.search(r"Total Bond:\s*([\d.,]+|NOT SET|[A-Z ]+?)\s+Warrant#", t)
        cells = [_text(c) for c in re.findall(r'<td class="dxgv"[^>]*>(.*?)</td>', seg, re.S)]
        charges = [scrub_address(cells[i + 3]) for i in range(0, len(cells) - 5, 6)]
        out.append({"name": nm.group(1).strip(), "status": st.group(1).strip() if st else "",
                    "sex": sx.group(1) if sx else None, "arrest_date": ad.group(1) if ad else None,
                    "agency": (ad.group(2) or "").strip() if ad else "", "bond": bd.group(1) if bd else "",
                    "charges": [c for c in charges if c]})
    return out


def _interop_fetcher(slug: str, label: str, root: str, tz: ZoneInfo) -> Callable[..., list[dict[str, Any]]]:
    source = f"{label.split(',')[0]} Sheriff Jail Population"

    def fetch(now: datetime, hours: int, known: set[str]) -> list[dict[str, Any]]:
        op = opener()
        recs: list[dict[str, Any]] = []
        for page in ("Inmates24Hours.aspx", "InmatesByArrestDate.aspx"):
            h = _get(op, f"{root}/{page}")
            if page == "Inmates24Hours.aspx" and "Name:" not in h and "dxgv" not in h and "items)" not in h:
                raise CountyError("InterOp jail population markup not found")
            recs += interop_parse(h)
        items, ids = [], set()
        for r in recs:
            day = parse_d(r["arrest_date"] or "")
            if day is None or not date_in_window(day, now.astimezone(tz), hours):
                continue
            first = r["charges"][0] if r["charges"] else ""
            rid = sid(r["name"], day.isoformat(), first)
            if rid in ids:
                continue
            ids.add(rid)
            charges = [c.upper()[:140] for c in r["charges"]]
            status = "Released" if "RELEASED" in r["status"].upper() else "In Custody"
            bond = bond_sum([r["bond"]]) if re.search(r"\d", r["bond"]) else None
            if bond:
                status += f" / Bond {bond}"
            status = with_hold(status, hold_flag(r["agency"], " ".join(charges)))
            items.append(make_item(
                county=slug, county_label=label, source_label=source, raw_id=rid, name=normalize_name(r["name"]),
                age=None, sex=sex_key(r["sex"]), booked=None, booked_text=date_only_text(day), status=status,
                charges=charges, charge_note=None if charges else "Charges not yet posted",
                extra={"display_id": f"{day.strftime('%Y%m%d')}-{rid[:6].upper()}", "sort_dt": sort_iso(day)},
            ))
        return items

    return fetch


# --------------------------------------------------------------------------- registry

CSC_TABLE: list[tuple[str, str, str, ZoneInfo]] = [
    ("gallatin_mt", "Gallatin County, MT", "https://portal-mt-gallatin-so.centralsquarecloudgov.com", MOUNTAIN),
]

FETCHERS: dict[str, Callable[..., list[dict[str, Any]]]] = {}
for _s, _l, _u in MYR2M_TABLE:
    FETCHERS[_s] = _myr2m_fetcher(_s, _l, _u)
for _s, _l, _o in KOLOGIK_TABLE:
    FETCHERS[_s] = _kologik_fetcher(_s, _l, _o)
for _s, _l, _u, _tz in INTEROP_TABLE:
    FETCHERS[_s] = _interop_fetcher(_s, _l, _u, _tz)
for _s, _l, _u, _tz in CSC_TABLE:
    FETCHERS[_s] = _csc_fetcher(_s, _l, _u, _tz)

NEW_COUNTIES = list(FETCHERS)
TIMEOUTS = {slug: 120 for slug in FETCHERS}

INFO: dict[str, dict[str, str]] = {}
for _s, _l, _u in MYR2M_TABLE:
    INFO[_s] = {"label": _l, "source": f"{_l.split(',')[0]} Sheriff Inmate Roster", "photos": "mugshot when posted, else placeholder", "age": "when listed"}
for _s, _l, _o in KOLOGIK_TABLE:
    INFO[_s] = {"label": _l, "source": f"{_l.split(',')[0]} Sheriff Jail Roster", "photos": "mugshot when posted, else placeholder", "age": "when listed"}
for _s, _l, _u, _tz in INTEROP_TABLE:
    INFO[_s] = {"label": _l, "source": f"{_l.split(',')[0]} Sheriff Jail Population", "photos": "placeholder only (no mugshots published)",
                "age": "not published"}
for _s, _l, _u, _tz in CSC_TABLE:
    INFO[_s] = {"label": _l, "source": f"{_l.split(',')[0]} Sheriff Inmate Portal (CentralSquare)",
                "photos": "mugshot (inline JPEG) when portal lists one, else placeholder", "age": "age field or DOB->age (never printed)"}
