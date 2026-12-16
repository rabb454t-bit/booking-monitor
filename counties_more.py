#!/usr/bin/env python3
"""Fetchers for the 20 expansion counties (County Scout batch + DeKalb/Allen/Hamilton IN + Hernando FL).

Self-contained: the SmartWEB and Tyler New World parsers were adapted from
/workspace/county-scout/adapters (copied in, no import dependency).

Every fetcher: fetch(now, hours, known_ids) -> list of make_item() dicts (may be empty).
Network/site errors raise counties.CountyError (caller isolates the county).
Privacy: DOB is read only to compute age; home address, height/weight, race, eye/hair
are never stored on an item or printed. Sex is kept internally only to pick a placeholder.
Mugshots are downloaded as bytes during hydrate (item["extra"]["photo_url"]) and sent as
base64, because several sources are cookie/Accept-gated and Telegram can't load them by URL.
"""

from __future__ import annotations

import hashlib
import json
import re
import ssl
import time
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta
from html import unescape
from http.cookiejar import CookieJar
from typing import Any, Callable
from zoneinfo import ZoneInfo

from counties import (
    EASTERN, MIN_YEAR, UA, CountyError, age_on, http_json, http_request,
    image_b64_from_bytes, make_item, money, normalize_name, sex_key,
)

CENTRAL = ZoneInfo("America/Chicago")
BROWSER_UA = "Mozilla/5.0 (" + UA + ")"


# --------------------------------------------------------------------------- shared helpers

def txt(s: str | None) -> str:
    return re.sub(r"\s+", " ", unescape(re.sub(r"<[^>]+>", " ", s or ""))).strip()


def cookie_opener() -> urllib.request.OpenerDirector:
    return urllib.request.build_opener(
        urllib.request.HTTPCookieProcessor(CookieJar()),
        urllib.request.HTTPSHandler(context=ssl.create_default_context()),
    )


def get_text(url: str, **kw: Any) -> str:
    body, _ = http_request(url, **kw)
    return body.decode("utf-8", "replace")


def in_window(booked: datetime | None, now: datetime, hours: int) -> bool:
    if booked is None:
        return False
    return booked.year >= MIN_YEAR and now - timedelta(hours=hours) <= booked <= now + timedelta(hours=3)


def date_in_window(d: date | None, now: datetime, hours: int) -> bool:
    if d is None or d.year < MIN_YEAR:
        return False
    return (now - timedelta(hours=hours)).date() <= d <= now.date()


def date_only_text(d: date) -> str:
    return f"{d.strftime('%a, %b %-d, %Y')} · time not listed"


def parse_dt(text: str, fmts: tuple[str, ...], tz: ZoneInfo) -> datetime | None:
    text = re.sub(r"\s+", " ", (text or "").strip())
    for f in fmts:
        try:
            return datetime.strptime(text, f).replace(tzinfo=tz)
        except ValueError:
            continue
    return None


def parse_d(text: str, fmts: tuple[str, ...] = ("%m/%d/%Y",)) -> date | None:
    for f in fmts:
        try:
            return datetime.strptime((text or "").strip(), f).date()
        except ValueError:
            continue
    return None


def dob_age(dob_text: str, on: date) -> int | None:
    d = parse_d(dob_text, ("%m/%d/%Y", "%Y-%m-%d"))
    return age_on(d, on) if d else None


def int_age(v: Any) -> int | None:
    try:
        a = int(str(v).strip())
    except (TypeError, ValueError):
        return None
    return a if 0 < a < 120 else None


def download_photo(item: dict[str, Any]) -> None:
    """Fetch extra.photo_url (with optional opener/headers) into image_b64; silent on failure."""
    ex = item.get("extra", {})
    url = ex.get("photo_url")
    if not url or item.get("image_b64"):
        return
    for candidate in (url, ex.get("photo_fallback")):
        if not candidate:
            continue
        try:
            body, _ = http_request(candidate, opener=ex.get("_opener"), headers=ex.get("photo_headers") or {"Accept": "image/*"}, timeout=25)
            item["image_b64"] = image_b64_from_bytes(body)
            if item["image_b64"]:
                return
        except Exception as exc:  # noqa: BLE001 — placeholder fallback
            item["photo_error"] = str(exc)


def chain(*fns: Callable[[dict[str, Any]], None]) -> Callable[[dict[str, Any]], None]:
    def run(item: dict[str, Any]) -> None:
        for fn in fns:
            fn(item)
    return run


def dedupe_charges(charges: list[str]) -> list[str]:
    return [c for c in charges if c]


def custody(released: bool | None, bond: str | None = None) -> str:
    base = "Released" if released else "In Custody" if released is False else "Booked"
    return f"{base} / Bond {bond}" if bond else base


# --------------------------------------------------------------------------- CTS-America SmartWEB (8 FL)

SMARTWEB: dict[str, tuple[str, str, ZoneInfo]] = {
    "escambia": ("Escambia County, FL", "https://inmatelookup.myescambia.com/smartwebclient/jail.aspx", CENTRAL),
    "santa_rosa": ("Santa Rosa County, FL", "https://jailview.srso.net/SmartWebClient/jail.aspx", CENTRAL),
    "sumter": ("Sumter County, FL", "https://portal.sumtercountysheriff.org/smartwebclient/jail.aspx", EASTERN),
    "madison": ("Madison County, FL", "https://smartweb.mcso-fl.org/smartwebclient/jail.aspx", EASTERN),
    "glades": ("Glades County, FL", "https://smartweb.gladessheriff.org/smartwebclient/Jail.aspx", EASTERN),
    "gilchrist": ("Gilchrist County, FL", "https://inmate.gcso.us/SmartWEBClient/Jail.aspx", EASTERN),
    "dixie": ("Dixie County, FL", "https://smartcop.dixiecountysheriff.com/SmartWEBClient/jail.aspx", EASTERN),
    "suwannee": ("Suwannee County, FL", "https://smartcop.suwanneesheriff.com/smartwebclient/jail.aspx", EASTERN),
}


def smartweb_parse(html: str) -> list[dict[str, Any]]:
    out = []
    for b in re.split(r'<tr (?:class|style)="InmateRecordRow"', html)[1:]:
        rec: dict[str, Any] = {}
        m = re.search(r"ViewImage\.aspx\?bookno=([^'\"&]+)", b)
        rec["image_path"] = f"ViewImage.aspx?bookno={m.group(1)}" if m else None
        m = re.search(r'class="SearchHeader"[^>]*>(.*?)</td>', b, re.S)
        hdr = txt(m.group(1)) if m else ""
        hm = re.match(r"(.*?)\s*\((.*)\)", hdr)
        rec["name"] = (hm.group(1) if hm else hdr).strip()
        rec["race_sex"] = re.sub(r"\s*/\s*DOB:.*", "", hm.group(2)).strip() if hm else ""  # DOB dropped
        cells = [txt(c) for c in re.findall(r'<td class="InmateInfoGridTd"[^>]*>(.*?)</td>', b, re.S)]
        for i, c in enumerate(cells[:-1]):
            if c.endswith(":"):
                rec[c[:-1].lower().replace(" ", "_")] = cells[i + 1]
        rec.pop("address_given", None)
        holds = re.search(r"HOLDS\s*</td>.*?</table>", b, re.S)
        rec["holds"] = [txt(x) for x in re.findall(r"<td[^>]*>(.*?)</td>", holds.group(0), re.S)[1:] if txt(x)] if holds else []
        ch = re.search(r'id="JailViewCharges".*?</table>', b, re.S)
        charges = []
        if ch:
            head = None
            for r in re.findall(r"<tr[^>]*>(.*?)</tr>", ch.group(0), re.S):
                cs = [txt(x) for x in re.findall(r"<td[^>]*>(.*?)</td>", r, re.S)]
                if "STATUTE" in cs:
                    head = cs
                    continue
                if head and len(cs) >= len(head) - 1 and any(cs):
                    d = dict(zip([h.lower() or "x" for h in head], cs))
                    d.pop("x", None)
                    if "bond" in d:
                        d["bond"] = re.split(r"\s*NOTE:", d["bond"])[0].replace(" Court Information", "").strip()
                    charges.append(d)
        rec["charges"] = charges
        out.append(rec)
    return out


def _smartweb_fetcher(slug: str) -> Callable[..., list[dict[str, Any]]]:
    label, url, tz = SMARTWEB[slug]
    base = url.rsplit("/", 1)[0] + "/"
    source = f"{label.split(',')[0]} Sheriff SmartWEB Jail View"

    def fetch(now: datetime, hours: int, known: set[str]) -> list[dict[str, Any]]:
        html = get_text(url, timeout=30)
        if "InmateRecordRow" not in html and "lbGridInfo" not in html:
            raise CountyError("SmartWEB jail view markup not found")
        items = []
        for r in smartweb_parse(html):
            bno = (r.get("booking_no") or "").strip()
            booked = parse_dt(r.get("booking_date", ""), ("%m/%d/%Y %I:%M %p",), tz)
            if not bno or not in_window(booked, now, hours):
                continue
            charges = []
            for c in r.get("charges", []):
                desc = (c.get("charge") or "").strip()
                if not desc:
                    continue
                bond = money(c.get("bond")) if c.get("bond") else None
                charges.append(f"{desc.upper()} — Bond {bond}" if bond else desc.upper())
            status_raw = (r.get("status") or "").strip()
            bond_txt = (r.get("bond_amount") or "").strip()
            status = status_raw or "Status not listed"
            if bond_txt:
                status += f" / Bond {money(bond_txt) or bond_txt.title()}"
            if r.get("holds"):
                status += " · Hold on file"
            sex = sex_key((r.get("race_sex") or "").split("/")[-1])
            item = make_item(
                county=slug, county_label=label, source_label=source, raw_id=bno,
                name=normalize_name(r.get("name")), age=int_age(r.get("age_on_booking_date")), sex=sex,
                booked=booked, booked_text=None, status=status, charges=charges,
                charge_note=None if charges else "Charges not yet posted",
                hydrate=download_photo,
                extra={"photo_url": base + r["image_path"].replace("ViewImage.aspx", "ViewImageFull.aspx") if r.get("image_path") else None,
                       "photo_fallback": base + r["image_path"] if r.get("image_path") else None},
            )
            items.append(item)
        items.sort(key=lambda i: i["booked"], reverse=True)
        return items

    return fetch


# --------------------------------------------------------------------------- Tyler New World (Walton, Flagler FL; Hamilton IN)

NEWWORLD: dict[str, tuple[str, str, ZoneInfo, str]] = {
    "walton": ("Walton County, FL", "https://nwscorrections.waltonso.org/NewWorld.InMateInquiry/WaltonCounty", CENTRAL, "Walton County Sheriff Inmate Inquiry"),
    "flagler": ("Flagler County, FL", "https://nwwebcad.fcpsn.org/NewWorld.InmateInquiry/FL0180000/", EASTERN, "Flagler County Sheriff Inmate Inquiry"),
    "hamilton": ("Hamilton County, IN", "https://secure2.hamiltoncounty.in.gov/inmates2/Jail/Inmate/", EASTERN, "Hamilton County Sheriff Current Inmates"),
}


def _nw_field(html: str, cls: str) -> str:
    m = re.search(rf'<li class="{cls}">\s*<label[^>]*>.*?</label>\s*<span[^>]*>(.*?)</span>', html, re.S)
    return txt(m.group(1)) if m else ""


def _nw_tables(html: str) -> list[tuple[list[str], list[list[str]]]]:
    out = []
    for t in re.findall(r"(?s)<table.*?</table>", html):
        hs = [txt(h) for h in re.findall(r"(?s)<th[^>]*>(.*?)</th>", t)]
        rows = [[txt(c) for c in re.findall(r"(?s)<td[^>]*>(.*?)</td>", r)] for r in re.findall(r"(?s)<tr[^>]*>(.*?)</tr>", t)]
        out.append((hs, [r for r in rows if r]))
    return out


def _with_nw_hold(status: str, texts: list[str]) -> str:
    if not texts:
        return status
    from counties_mne import hold_flag  # lazy: counties_mne imports this module
    note = hold_flag(*texts)
    return f"{status} · {note}" if note else status


def _newworld_fetcher(slug: str) -> Callable[..., list[dict[str, Any]]]:
    label, base, tz, source = NEWWORLD[slug]
    return make_newworld_fetcher(slug, label, base, tz, source)


def make_newworld_fetcher(slug: str, label: str, base: str, tz: ZoneInfo, source: str,
                          cafile: str | None = None, loose_bno: bool = False,
                          detail_bno: bool = False, flag_holds: bool = False) -> Callable[..., list[dict[str, Any]]]:
    """Generic New World fetcher; cafile adds an extra trusted CA (e.g. a missing intermediate) — verification stays strict.
    flag_holds=True appends an ICE / USMS / federal hold note from BookingOrigin, the charge table's Arresting Agency column and
    the charge text (off by default so older counties are unchanged)."""
    op = None
    if cafile:
        ctx = ssl.create_default_context()
        ctx.load_verify_locations(cafile)
        op = urllib.request.build_opener(urllib.request.HTTPSHandler(context=ctx))
    u = urllib.parse.urlsplit(base)
    origin = f"{u.scheme}://{u.netloc}"

    def detail(person: dict[str, Any], now: datetime, hours: int) -> list[dict[str, Any]]:
        html = get_text(origin + person["href"], timeout=30, opener=op)
        demo_m = re.search(r'(?s)id="DemographicInformation".*?</ul>', html)
        demo = demo_m.group(0) if demo_m else ""
        age = int_age(_nw_field(demo, "Age"))
        sex = sex_key(_nw_field(demo, "Gender") or person.get("gender"))
        photo = person.get("photo")
        if not photo:
            pm = re.search(r'href="([^"]*/Inmate/Photo/[^"?]+)\?type=Full"', html)
            photo = origin + pm.group(1) + "?type=Full" if pm else None
        items = []
        for blk in re.split(r'<div class="Booking">', html)[1:]:
            m = re.search(r"(?s)<h3>.*?<span[^>]*>(.*?)</span>", blk)
            booked = parse_dt(_nw_field(blk, "BookingDate"), ("%m/%d/%Y %I:%M %p",), tz)
            bno = txt(m.group(1)) if m else ""
            if not bno and loose_bno:  # San Juan NM: no <h3> booking header; number sits in a ChargeBond cell, else detail id + date
                mb = re.search(r'<td class="ChargeBond">\s*(\d{4}-\d{4,})\s*</td>', blk)
                dm = re.search(r"-?(\d+)$", person["href"])
                bno = mb.group(1) if mb else (f"D{dm.group(1)}-{booked.strftime('%Y%m%d')}" if dm and booked else "")
            if not bno and detail_bno and booked:  # Dickinson KS: no booking number published -> detail id + booking date
                dm = re.search(r"-?(\d+)$", person["href"])
                bno = f"D{dm.group(1)}-{booked.strftime('%Y%m%d')}" if dm else ""
            if not bno or not in_window(booked, now, hours):
                continue
            released = bool(_nw_field(blk, "ReleaseDate"))
            charges, bond_total = [], money(_nw_field(blk, "TotalBondAmount").replace("$", ""))
            hold_txt = [_nw_field(blk, "BookingOrigin")] if flag_holds else []
            for hs, rows in _nw_tables(blk):
                if "Charge Description" in hs:
                    for r in rows:
                        d = dict(zip(hs, r))
                        if flag_holds:
                            hold_txt += [d.get("Arresting Agency", ""), d.get("Charge Description", "")]
                        desc = d.get("Charge Description", "").strip().lstrip("/ ").strip()
                        if desc:
                            cls = d.get("Crime Class", "").strip()
                            if cls and cls.upper() in desc.upper():
                                cls = ""
                            charges.append(desc.upper()[:140] + (f" ({cls})" if cls else ""))
                if not bond_total and "Bond Amount" in hs:
                    tot = sum(float(re.sub(r"[^\d.]", "", dict(zip(hs, r)).get("Bond Amount", "")) or 0) for r in rows)
                    bond_total = money(tot)
            items.append(make_item(
                county=slug, county_label=label, source_label=source, raw_id=bno,
                name=normalize_name(person["name"]), age=age, sex=sex, booked=booked, booked_text=None,
                status=_with_nw_hold(custody(released, bond_total), hold_txt), charges=charges,
                charge_note=None if charges else "Charges not yet posted",
                hydrate=download_photo, extra={"photo_url": photo, "_opener": op},
            ))
        return items

    def fetch(now: datetime, hours: int, known: set[str]) -> list[dict[str, Any]]:
        frm = (now - timedelta(hours=hours)).strftime("%m/%d/%Y")
        to = now.strftime("%m/%d/%Y")
        people: dict[str, dict[str, Any]] = {}
        for page in range(1, 6):
            q = urllib.parse.urlencode({"Name": "", "SubjectNumber": "", "BookingNumber": "", "BookingFromDate": frm,
                                        "BookingToDate": to, "Facility": "", "Page": page})
            html = get_text(f"{base}?{q}", timeout=30, opener=op)
            if page == 1 and "<table" not in html and "Inmate" not in html:
                raise CountyError("New World list markup not found")
            added = 0
            for row in re.findall(r"(?s)<tr>(.*?)</tr>", html):
                lm = re.search(r'href="([^"]*/Inmate/Detail/-?\d+)"[^>]*>(.*?)</a>', row, re.S)
                if not lm or lm.group(1) in people:
                    continue
                pm = re.search(r'src="([^"]*/Inmate/Photo/[^"?]+)\?type=Search"', row)
                gm = re.search(r'<td class="Gender">(.*?)</td>', row, re.S)
                people[lm.group(1)] = {"href": lm.group(1), "name": txt(lm.group(2)),
                                       "photo": origin + pm.group(1) + "?type=Full" if pm else None,
                                       "gender": txt(gm.group(1)) if gm else ""}
                added += 1
            if not added or not re.search(rf"Page={page + 1}\b", html):
                break
        items: list[dict[str, Any]] = []
        with ThreadPoolExecutor(max_workers=4) as pool:
            for res in pool.map(lambda p: detail(p, now, hours), people.values()):
                items.extend(res)
        uniq = {i["id"]: i for i in items}
        return sorted(uniq.values(), key=lambda i: i["booked"], reverse=True)

    return fetch


# --------------------------------------------------------------------------- Palm Beach FL (PBSO blotter)

PB_BASE = "https://www3.pbso.org/blotter/"
PB_MAX_PAGES = 4  # 20 newest bookings max per run (site paging is slow/flaky); normal runs stop at the first seen booking


def _pb_parse(html: str, now: datetime) -> list[dict[str, Any]]:
    out = []
    for blk in re.split(r'id="allresults_\d+"', html)[1:]:
        img = re.search(r'src="data:image/[a-z]+;base64,([A-Za-z0-9+/=]+)"', blk)
        clean = re.sub(r"data:image/[a-z]+;base64,[A-Za-z0-9+/=]+", "", blk)
        toks = [t for t in (txt(x) for x in re.split(r"<[^>]+>", clean)) if t]
        rec: dict[str, Any] = {"bookings": [], "charges": []}
        i = 0
        while i < len(toks):
            t = toks[i]
            nxt = toks[i + 1] if i + 1 < len(toks) else ""
            if t == "Name:":
                rec["name"] = nxt
            elif t == "Gender:":
                rec["gender"] = nxt
            elif t == "Release Date:":
                rec["release"] = nxt
            elif t == "Booking Number:":
                rec["bookings"].append(nxt)
            elif t == "Booking Date/Time:" and "booked" not in rec:
                rec["booked"] = nxt
            elif re.match(r"^\S+.*\((?:[FM][A-Z]|[A-Z]{2})\)$|^\d{3}\.\d+", t) and nxt and not nxt.endswith(":") \
                    and i + 3 < len(toks) and toks[i + 3].startswith("Current Bond:"):
                bond = money(toks[i + 3].split(":", 1)[1])
                rec["charges"].append(nxt.upper() + (f" — Bond {bond}" if bond else ""))
                i += 3
            i += 1
        rec["image_b64"] = None
        if img:
            try:
                import base64
                rec["image_b64"] = image_b64_from_bytes(base64.b64decode(img.group(1)))
            except Exception:  # noqa: BLE001
                rec["image_b64"] = None
        if rec.get("name") and rec["bookings"]:
            out.append(rec)
    return out


def fetch_palm_beach(now: datetime, hours: int, known: set[str]) -> list[dict[str, Any]]:
    op = cookie_opener()
    home = get_text(PB_BASE, opener=op, timeout=40)
    m = re.search(r'name="xisi" id="xisi" value="([^"]+)"', home)
    if not m:
        raise CountyError("PBSO blotter form token not found")
    form = {"dave": "", "fa": "searchresults1", "fr": "1", "f": "1", "xisi": m.group(1),
            "start_date": (now - timedelta(hours=hours)).strftime("%m/%d/%Y"), "end_date": now.strftime("%m/%d/%Y"),
            "lastName": "", "firstName": "", "Address1": "", "City": "", "Statute": "", "arrestingAgency": "",
            "process": "Process Search"}
    hdr = {"Referer": PB_BASE, "Origin": "https://www3.pbso.org", "Content-Type": "application/x-www-form-urlencoded"}
    html = get_text(PB_BASE + "searchresults.cfm", data=urllib.parse.urlencode(form).encode(), headers=hdr, opener=op, timeout=90)
    if "allresults_" not in html and "Booking Number" not in html:
        if "No records" in html or "no records" in html:
            return []
        raise CountyError("PBSO search returned no results page (form rejected)")
    items: dict[str, dict[str, Any]] = {}
    seen_pages = {1}
    for page_no in range(PB_MAX_PAGES):  # newest-first; 5 people per page, ~4s per page
        stop = False
        recs = _pb_parse(html, now)
        page_new = 0
        for r in recs:
            booked = parse_dt(r.get("booked", ""), ("%m/%d/%Y %H:%M",), EASTERN)
            if booked and booked < now - timedelta(hours=hours):
                stop = True
            if not in_window(booked, now, hours):
                continue
            bid = r["bookings"][0]
            if bid in known:
                stop = True  # everything after an already-seen booking is older
            else:
                page_new += 1
            rel = (r.get("release") or "").strip()
            items[bid] = make_item(
                county="palm_beach", county_label="Palm Beach County, FL", source_label="PBSO Booking Blotter",
                raw_id=bid, name=normalize_name(r["name"]), age=None, sex=sex_key(r.get("gender")),
                booked=booked, booked_text=None,
                status="In Custody" if rel in ("", "N/A") else "Released",
                charges=r["charges"], charge_note=None if r["charges"] else "Charges not yet posted",
                image_b64=r.get("image_b64"),
                extra={"display_id": " / ".join(r["bookings"]) if len(r["bookings"]) > 1 else bid},
            )
        if stop or not recs or page_no == PB_MAX_PAGES - 1:
            break
        nxt_links = sorted({int(a) for a, _ in re.findall(r"searchresults\.cfm\?fr=(\d+)&(?:amp;)?f=1&(?:amp;)?xisi=([A-Fa-f0-9-]+)", html)})
        x = re.findall(r"searchresults\.cfm\?fr=\d+&(?:amp;)?f=1&(?:amp;)?xisi=([A-Fa-f0-9-]+)", html)
        cur = max(seen_pages)
        nxt = [n for n in nxt_links if n > cur]
        if not nxt or not x:
            break
        seen_pages.add(nxt[0])
        html = get_text(f"{PB_BASE}searchresults.cfm?fr={nxt[0]}&f=1&xisi={x[0]}", opener=op, headers={"Referer": PB_BASE + "searchresults.cfm"}, timeout=60)
    return sorted(items.values(), key=lambda i: i["booked"], reverse=True)


# --------------------------------------------------------------------------- Collier FL

COL_BASE = "https://www2.colliersheriff.org/arrestsearch/"


def _hidden(html: str) -> dict[str, str]:
    return {n: unescape(v) for n, v in re.findall(r'<input type="hidden" name="([^"]+)" id="[^"]*" value="([^"]*)"', html)}


def fetch_collier(now: datetime, hours: int, known: set[str]) -> list[dict[str, Any]]:
    op = cookie_opener()
    hdr = {"User-Agent": BROWSER_UA, "Referer": COL_BASE + "Default.aspx"}
    form_hdr = dict(hdr, **{"Content-Type": "application/x-www-form-urlencoded"})
    h = get_text(COL_BASE + "Default.aspx", opener=op, headers=hdr)
    f = _hidden(h)
    f["btnAccept"] = "I ACCEPT"
    h = get_text(COL_BASE + "Default.aspx", data=urllib.parse.urlencode(f).encode(), opener=op, headers=form_hdr)
    if "txtArrestDt" not in h:
        raise CountyError("Collier terms/accept step failed")
    start = (now - timedelta(hours=hours)).date() - timedelta(days=1)  # site lags ~1 day
    days = [start + timedelta(days=n) for n in range((now.date() - start).days + 1)]
    items: dict[str, dict[str, Any]] = {}
    search_page = h
    for d in days:
        f = _hidden(search_page)
        f.update({"__EVENTTARGET": "", "__EVENTARGUMENT": "", "txtLastName": "", "txtFirstName": "", "txtDOB": "",
                  "txtArrestDt": d.strftime("%m/%d/%Y"), "txtBookingNbr": "", "ArrestWarrant": "ARREST", "btnSearch": "Search"})
        res = get_text(COL_BASE + "Search.aspx", data=urllib.parse.urlencode(f).encode(), opener=op,
                       headers=dict(form_hdr, Referer=COL_BASE + "Search.aspx"))
        if "txtArrestDt" in res:
            search_page = res
        for row in re.findall(r"<tr[^>]*>(.*?)</tr>", res, re.S):
            pm = re.search(r"PicThumb\.aspx\?p=(\d+)", row)
            if not pm:
                continue
            cells = [txt(c) for c in re.findall(r"<td[^>]*>(.*?)</td>", row, re.S)]
            if len(cells) < 9 or cells[1].upper() != "ARREST":
                continue
            pin = pm.group(1)
            rid = f"{pin}-{d.strftime('%Y%m%d')}"
            name = " ".join(x for x in (cells[3], cells[4], cells[2]) if x and x != "\xa0").upper()
            items[rid] = make_item(
                county="collier", county_label="Collier County, FL", source_label="Collier County Sheriff Arrest Search",
                raw_id=rid, name=re.sub(r"\s+", " ", name), age=dob_age(cells[5], d), sex=sex_key(cells[7]),
                booked=None, booked_text=date_only_text(d),
                status="In Custody" if cells[8].lower().startswith("y") else "Released",
                charge_note="Charges not yet posted",
                hydrate=chain(_collier_detail, download_photo),
                extra={"pin": pin, "date": d.isoformat(), "sort_dt": datetime(d.year, d.month, d.day, tzinfo=EASTERN).isoformat(),
                       "_opener": op, "photo_url": f"{COL_BASE}PicThumb.aspx?p={pin}",
                       "photo_headers": {"Accept": "image/*", "User-Agent": BROWSER_UA, "Referer": COL_BASE + "Search.aspx"}},
            )
    return sorted(items.values(), key=lambda i: i["extra"]["sort_dt"], reverse=True)


def _collier_detail(item: dict[str, Any]) -> None:
    ex = item["extra"]
    html = get_text(f"{COL_BASE}Person.aspx?p={ex['pin']}", opener=ex["_opener"],
                    headers={"User-Agent": BROWSER_UA, "Referer": COL_BASE + "Search.aspx"})
    toks = [t for t in (txt(x) for x in re.split(r"<[^>]+>", re.sub(r"<script.*?</script>", "", html, flags=re.S))) if t and t != "\xa0"]
    want = date.fromisoformat(ex["date"]).strftime("%m/%d/%Y")
    for i, t in enumerate(toks):
        if t == "Booking Date" and i + 1 < len(toks) and toks[i + 1] == want:
            seg = toks[i: i + 200]
            end = next((k for k, x in enumerate(seg) if x in ("Jail Summary", "Arrested Person Name:")), len(seg))
            seg = seg[:end]
            if "Booking Number" in seg:
                ex["display_id"] = seg[seg.index("Booking Number") + 1]
            if "Age at Arrest" in seg:
                item["age"] = int_age(seg[seg.index("Age at Arrest") + 1]) or item["age"]
            charges = []
            if "Court Date" in seg:
                rest = seg[seg.index("Court Date") + 1:]
                k = 0
                while k + 2 < len(rest):
                    if re.fullmatch(r"\d{2}/\d{2}/\d{4}", rest[k]) and rest[k + 1].isdigit():
                        cnt = int(rest[k + 1])
                        charges.append(rest[k + 2].upper() + (f" (x{cnt})" if cnt > 1 else ""))
                        k += 3
                    else:
                        k += 1
            if charges:
                item["charges"], item["charge_note"] = charges, None
            break


# --------------------------------------------------------------------------- Hernando FL

HER_BASE = "https://www.hernandosheriff.org/Jail/Applications/JailSearch/"


def fetch_hernando(now: datetime, hours: int, known: set[str]) -> list[dict[str, Any]]:
    op = cookie_opener()
    hdr = {"User-Agent": BROWSER_UA, "Referer": HER_BASE}
    h = get_text(HER_BASE, opener=op, headers=hdr)
    f = _hidden(h)
    if "__VIEWSTATE" not in f:
        raise CountyError("Hernando search form not found")
    p = "ctl00$ContentPlaceHolder1$"
    f.update({p + "tbFirstName": "", p + "tbLastName": "",
              p + "tbBookingDateFrom": (now - timedelta(hours=hours)).strftime("%m/%d/%Y"),
              p + "tbBookingDateTo": now.strftime("%m/%d/%Y"), p + "tbReleaseDate": "",
              p + "cbShowReleased": "on", p + "btnSearch": "Search..."})
    res = get_text(HER_BASE, data=urllib.parse.urlencode(f).encode(), opener=op,
                   headers=dict(hdr, **{"Content-Type": "application/x-www-form-urlencoded"}))
    if "inmate(s) returned" not in res and "JailSearchDetails" not in res:
        raise CountyError("Hernando results not returned")
    items = []
    for row in re.findall(r"<tr[^>]*>(.*?)</tr>", res, re.S):
        if "JailSearchDetails.aspx?BookNo=" not in row:
            continue
        cells = re.findall(r"<td[^>]*>(.*?)</td>", row, re.S)
        if len(cells) < 5:
            continue
        lines = [txt(x) for x in re.split(r"<br\s*/?>", cells[1]) if txt(x)]
        if len(lines) < 3:
            continue
        name, rsd, bno = lines[0], lines[1], lines[-1]
        sm = re.match(r"\s*\w+\s*/\s*(\w)", rsd)
        dm = re.search(r"(\d{2}/\d{2}/\d{4})", rsd)
        when = " ".join(txt(x) for x in re.split(r"<br\s*/?>", cells[2]))
        booked = parse_dt(when, ("%m/%d/%Y %H:%M",), EASTERN)
        if not in_window(booked, now, hours):
            continue
        charges = []
        for ln in (txt(x) for x in re.split(r"<br\s*/?>", cells[3])):
            if not ln.strip("- "):
                continue
            m = re.match(r"(?:\S+\s+-\s+)?(.*?)\s*\[(\d+)ct\(s\)\]", ln)
            if m:
                if m.group(1).strip(" -"):
                    cnt = int(m.group(2))
                    charges.append(m.group(1).upper() + (f" (x{cnt})" if cnt > 1 else ""))
            elif ln:
                charges.append(ln.upper())
        items.append(make_item(
            county="hernando", county_label="Hernando County, FL", source_label="Hernando County Detention Center Inmate Search",
            raw_id=bno, name=normalize_name(name), age=dob_age(dm.group(1), booked.date()) if dm else None,
            sex=sex_key(sm.group(1) if sm else ""), booked=booked, booked_text=None, status="Booked",
            charges=charges, charge_note=None if charges else "Charges not yet posted",
            hydrate=download_photo,
            extra={"photo_url": f"{HER_BASE}ShowThumb.aspx?BookNo={urllib.parse.quote(bno)}", "_opener": op,
                   "photo_headers": {"Accept": "image/*", "User-Agent": BROWSER_UA, "Referer": HER_BASE}},
        ))
    return sorted(items, key=lambda i: i["booked"], reverse=True)


# --------------------------------------------------------------------------- Clayton GA

CLAYTON_URL = "https://weba.claytoncountyga.gov/sjiinqcgi-bin/wsj210r.pgm?days=02&rtype=F"


def fetch_clayton(now: datetime, hours: int, known: set[str]) -> list[dict[str, Any]]:
    html = get_text(CLAYTON_URL, timeout=40)
    if "table-row" not in html:
        raise CountyError("Clayton docket table not found")
    people: dict[str, dict[str, Any]] = {}
    for row in re.split(r'<div class="table-row', html)[1:]:
        if row.startswith(" header-row"):
            continue
        cells = re.split(r'role="cell"', row)[1:]
        if len(cells) < 7:
            continue
        lm = re.search(r"dkt=(\d+)&(?:amp;)?le=(\d+)", cells[0])
        tm = re.search(r"<time[^>]*>(.*?)</time>", cells[1], re.S)
        if not lm or not tm:
            continue
        booked = parse_dt(txt(tm.group(1)), ("%m/%d/%Y %I:%M %p",), EASTERN)
        if not in_window(booked, now, hours):
            continue
        clean = lambda c: txt(re.sub(r"^[^>]*>", "", c, count=1).split("</div>")[0])  # noqa: E731
        dkt = lm.group(1)
        key = f"{lm.group(2)}|{booked.isoformat()}"
        rec = people.setdefault(key, {"dkt": dkt, "booked": booked, "release": clean(cells[2]), "name": clean(cells[3]),
                                      "age": int_age(clean(cells[4])), "charges": [], "bond": 0.0})
        ch = clean(cells[5]).upper()
        bm = re.search(r"Property:\s*([\d,.]+)", clean(cells[6]))
        bond = money(bm.group(1)) if bm else None
        if ch:
            rec["charges"].append(ch + (f" — Bond {bond}" if bond else ""))
    items = []
    for rec in people.values():
        released = "IN JAIL" not in rec["release"].upper()
        items.append(make_item(
            county="clayton", county_label="Clayton County, GA", source_label="Clayton County Sheriff 48-Hour Docket Book",
            raw_id=rec["dkt"], name=re.sub(r"\s+", " ", rec["name"]).upper(), age=rec["age"], sex="unknown",
            booked=rec["booked"], booked_text=None, status="Released" if released else "In Custody",
            charges=rec["charges"], charge_note=None if rec["charges"] else "Charges not listed",
        ))
    return sorted(items, key=lambda i: i["booked"], reverse=True)


# --------------------------------------------------------------------------- Chatham GA

CHATHAM_URL = "https://sheriff.chathamcountyga.gov/Corrections/Bookings?days=2"


def fetch_chatham(now: datetime, hours: int, known: set[str]) -> list[dict[str, Any]]:
    html = get_text(CHATHAM_URL, timeout=45)
    if "bookingsListTable" not in html:
        raise CountyError("Chatham bookings table not found")
    items = []
    for td in re.findall(r"<td>(.*?)</td>", html[html.find("bookingsListTable"):], re.S):
        if "Arrest #" not in td:
            continue
        fields: dict[str, str] = {}
        for lab, val in re.findall(r"<strong>\s*([^<:]+):\s*</strong>(.*?)(?=<strong>|$)", td, re.S):
            fields[lab.strip()] = val
        arrest_no = txt(fields.get("Arrest #"))
        d = parse_d(txt(fields.get("Arrest Date")))
        if not arrest_no or not date_in_window(d, now, hours):
            continue
        charges = []
        for ln in re.split(r"<br\s*/?>", fields.get("Charge(s)", "")):
            parts = [p.strip() for p in txt(ln).split(" - ")]
            if len(parts) >= 2:
                lvl = parts[-1] if parts[-1] in ("F", "M") else ""
                desc = " - ".join(parts[1:-1] if lvl else parts[1:])
                charges.append(desc.upper() + (" (Felony)" if lvl == "F" else " (Misd.)" if lvl == "M" else ""))
        bond = money(txt(fields.get("Bond")))
        items.append(make_item(
            county="chatham", county_label="Chatham County, GA", source_label="Chatham County Sheriff Bookings",
            raw_id=arrest_no, name=normalize_name(txt(fields.get("Name"))), age=dob_age(txt(fields.get("Birth Date")), d),
            sex=sex_key(txt(fields.get("Sex"))), booked=None, booked_text=date_only_text(d),
            status=custody(None, bond), charges=charges, charge_note=None if charges else "Charges not listed",
            extra={"sort_dt": datetime(d.year, d.month, d.day, tzinfo=EASTERN).isoformat()},
        ))
    return items


# --------------------------------------------------------------------------- Bibb GA

BIBB_API = "https://inmate.bibbsheriff.us/api/inmates/"


def fetch_bibb(now: datetime, hours: int, known: set[str]) -> list[dict[str, Any]]:
    tok = http_json(BIBB_API + "request-token", timeout=30).get("access_token")
    if not tok:
        raise CountyError("Bibb anonymous token not issued")
    h = {"Authorization": "Bearer " + tok, "Accept": "application/json"}
    rows = http_json(BIBB_API + "todaysarrests", headers=h, timeout=30)
    if not isinstance(rows, list):
        raise CountyError("unexpected Bibb todaysarrests payload")

    def one(r: dict[str, Any]) -> dict[str, Any] | None:
        bid = str(r.get("bookingID") or "")
        if not bid:
            return None
        det = http_json(f"{BIBB_API}details?jacketid={r.get('jacketID')}&bookingid={bid}", headers=h, timeout=30)
        booked = parse_dt(f"{det.get('booking_date', '')} {det.get('booking_time', '')}", ("%m-%d-%Y %H:%M:%S",), EASTERN)
        if not in_window(booked, now, hours):
            return None
        charges = [re.sub(r"\s*\{\d+\}\s*$", "", str(c.get("charges_literal") or "")).strip().upper()
                   for c in det.get("charges") or [] if c.get("charges_literal")]
        name = " ".join(str(det.get(k) or r.get(k) or "").strip() for k in ("first_name", "middle_name", "last_name", "suffix"))
        return make_item(
            county="bibb", county_label="Bibb County, GA", source_label="Bibb County Sheriff Today's Arrests",
            raw_id=bid, name=re.sub(r"\s+", " ", name).strip().upper() or "Name not listed", age=int_age(det.get("age")),
            sex=sex_key(det.get("sex") or r.get("sex")), booked=booked, booked_text=None,
            status=custody(None, money(det.get("bond_amount"))), charges=charges,
            charge_note=None if charges else "Charges not listed",
        )

    with ThreadPoolExecutor(max_workers=4) as pool:
        items = [i for i in pool.map(one, [r for r in rows if isinstance(r, dict)]) if i]
    return sorted(items, key=lambda i: i["booked"], reverse=True)


# --------------------------------------------------------------------------- Catoosa GA (Zuercher portal)

CATOOSA_URL = "https://catoosa-so-ga.zuercherportal.com/api/portal/inmates/load"


def fetch_catoosa(now: datetime, hours: int, known: set[str]) -> list[dict[str, Any]]:
    body = {"name": "", "race": "all", "sex": "all", "cell_block": "all", "held_for_agency": "any",
            "in_custody": now.strftime("%Y-%m-%dT05:00:00.000Z"),
            "paging": {"start": 0, "count": 500},
            "sorting": {"sort_by_column_tag": "arrest_date", "sort_descending": True}}
    d = http_json(CATOOSA_URL, data=json.dumps(body).encode(),
                  headers={"Content-Type": "application/json", "Accept": "application/json"}, timeout=40)
    recs = d.get("records") if isinstance(d, dict) else None
    if not isinstance(recs, list):
        raise CountyError("unexpected Catoosa payload")
    items = []
    for r in recs:
        ad = parse_d(str(r.get("arrest_date") or ""), ("%Y-%m-%d",))
        if not date_in_window(ad, now, hours):
            continue
        name = str(r.get("name") or "").strip()
        rid = hashlib.sha1(f"{name.upper()}|{ad.isoformat()}".encode()).hexdigest()[:10]
        charges = []
        for seg in re.split(r"(?:^|\s)Charge:\s*", str(r.get("hold_reasons") or "")):
            seg = re.sub(r"\s+", " ", seg).strip(" ;,")
            if not seg:
                continue
            bm = re.search(r"BOND[^$]*\$\s*([\d,]+(?:\.\d+)?)", seg, re.I)
            desc = seg.split(";")[0]
            dm = re.search(r"\(\s*[\w.()-]+\s+-\s+(.*?)\)?\s*$", desc)
            desc = (dm.group(1) if dm else re.sub(r"^UNSPECIFIED WARRANT\s*\d*\s*", "", desc, flags=re.I)).strip(" ()")
            bond = money(bm.group(1)) if bm else None
            if desc:
                charges.append(desc.upper()[:140] + (f" — Bond {bond}" if bond else ""))
        items.append(make_item(
            county="catoosa", county_label="Catoosa County, GA", source_label="Catoosa County Sheriff Inmate Portal",
            raw_id=rid, name=normalize_name(name), age=int_age(r.get("dob")),  # 'dob' field actually holds age
            sex=sex_key(r.get("sex")), booked=None, booked_text=date_only_text(ad),
            status="Released" if r.get("release_date") else "In Custody",
            charges=charges, charge_note=None if charges else "Charges not listed",
            extra={"display_id": f"{ad.strftime('%Y%m%d')}-{rid[:6].upper()}",
                   "sort_dt": datetime(ad.year, ad.month, ad.day, tzinfo=EASTERN).isoformat()},
        ))
    return items


# --------------------------------------------------------------------------- DeKalb IN (JSON API)

DEKALB_URL = "https://www.dekalbsheriff.in.gov/api/inmates/search?page={page}&limit=100"


def fetch_dekalb(now: datetime, hours: int, known: set[str]) -> list[dict[str, Any]]:
    items = []
    for page in (1, 2):
        d = http_json(DEKALB_URL.format(page=page), timeout=30)
        rows = d.get("data") if isinstance(d, dict) else None
        if not isinstance(rows, list):
            raise CountyError("unexpected DeKalb payload")
        for r in rows:
            bi = r.get("bookingInfo") or {}
            booked = parse_dt(str(bi.get("bookingDate") or ""), ("%H:%M:%S %m/%d/%Y",), EASTERN)
            if not in_window(booked, now, hours):
                continue
            nm = r.get("name") or {}
            name = " ".join(str(nm.get(k) or "").strip() for k in ("first", "middle", "last")).upper()
            pi = r.get("personalInfo") or {}
            charges = []
            for c in r.get("charges") or []:
                desc = str(c.get("description") or "").strip()
                if desc:
                    b = money(c.get("bond"))
                    cnt = int_age(c.get("counts")) or 1
                    charges.append(desc.upper() + (f" (x{cnt})" if cnt > 1 else "") + (f" — Bond {b}" if b else ""))
            items.append(make_item(
                county="dekalb", county_label="DeKalb County, IN", source_label="DeKalb County Sheriff Inmate Roster",
                raw_id=str(r.get("bookingNumber")), name=re.sub(r"\s+", " ", name).strip(), age=int_age(pi.get("age")),
                sex=sex_key(pi.get("sex")), booked=booked, booked_text=None,
                status="In Custody" if str(bi.get("status", "")).lower() == "booked" else str(bi.get("status") or "Status not listed"),
                charges=charges, charge_note=None if charges else "Charges not listed",
                hydrate=download_photo, extra={"photo_url": r.get("mugshot") or None},
            ))
        pag = d.get("pagination") or {}
        if page >= int(pag.get("totalPages") or 1):
            break
    return sorted(items, key=lambda i: i["booked"], reverse=True)


# --------------------------------------------------------------------------- Allen IN

ALLEN_FEED = "https://www.allencountysheriff.org/json-feeds/?type=inmate&first=&last=&date="
ALLEN_VIEW = "https://www.allencountysheriff.org/inmate-view/?id="


def _allen_detail(item: dict[str, Any]) -> None:
    html = get_text(ALLEN_VIEW + item["extra"]["inmate"], timeout=30)
    toks = [t for t in (txt(x) for x in re.split(r"<[^>]+>", re.sub(r"<(script|style).*?</\1>", "", html, flags=re.S))) if t]
    def after(label: str) -> str:
        return toks[toks.index(label) + 1] if label in toks and toks.index(label) + 1 < len(toks) else ""
    item["age"] = int_age(after("Age:")) or item["age"]
    item["sex"] = sex_key(after("Gender:")) if after("Gender:") in ("M", "F") else item["sex"]
    charges = []
    for i, t in enumerate(toks):
        if t == "Statute Description" and i + 1 < len(toks):
            desc = toks[i + 1].upper()
            seg = toks[i + 1: i + 10]
            bond = money(seg[seg.index("Bond Amt") + 1]) if "Bond Amt" in seg and seg.index("Bond Amt") + 1 < len(seg) else None
            charges.append(desc + (f" — Bond {bond}" if bond else ""))
    if charges:
        item["charges"], item["charge_note"] = charges, None


def fetch_allen(now: datetime, hours: int, known: set[str]) -> list[dict[str, Any]]:
    d = http_json(ALLEN_FEED, timeout=45)
    rows = d.get("data") if isinstance(d, dict) else d
    if not isinstance(rows, list):
        raise CountyError("unexpected Allen feed payload")
    items = []
    for r in rows:
        bd = parse_d(str(r.get("date") or ""))
        if not date_in_window(bd, now, hours):
            continue
        inmate = str(r.get("id") or "").strip()
        if not inmate:
            continue
        img = re.search(r'src="([^"]+)"', str(r.get("image") or ""))
        items.append(make_item(
            county="allen", county_label="Allen County, IN", source_label="Allen County Sheriff Inmate Search",
            raw_id=f"{inmate}-{bd.strftime('%Y%m%d')}",
            name=f"{str(r.get('first') or '').strip()} {str(r.get('last') or '').strip()}".strip().upper() or "Name not listed",
            age=None, sex="unknown", booked=None, booked_text=date_only_text(bd), status="In Custody",
            charge_note="Charges not yet posted", hydrate=chain(_allen_detail, download_photo),
            extra={"inmate": inmate, "display_id": inmate, "photo_url": img.group(1) if img else None,
                   "sort_dt": datetime(bd.year, bd.month, bd.day, tzinfo=EASTERN).isoformat()},
        ))
    return items


# --------------------------------------------------------------------------- registry

FETCHERS: dict[str, Callable[..., list[dict[str, Any]]]] = {s: _smartweb_fetcher(s) for s in SMARTWEB}
FETCHERS.update({s: _newworld_fetcher(s) for s in NEWWORLD})
FETCHERS.update({
    "palm_beach": fetch_palm_beach, "collier": fetch_collier, "hernando": fetch_hernando,
    "clayton": fetch_clayton, "chatham": fetch_chatham, "bibb": fetch_bibb, "catoosa": fetch_catoosa,
    "dekalb": fetch_dekalb, "allen": fetch_allen,
})

_SW = {"photos": "mugshot (JPEG)", "age": "age field"}
INFO: dict[str, dict[str, str]] = {}
for _s, (_label, _url, _tz) in SMARTWEB.items():
    INFO[_s] = {"label": _label, "source": f"{_label.split(',')[0]} Sheriff SmartWEB Jail View", **_SW}
INFO.update({
    "walton": {"label": "Walton County, FL", "source": NEWWORLD["walton"][3], "photos": "mugshot when posted", "age": "age field"},
    "flagler": {"label": "Flagler County, FL", "source": NEWWORLD["flagler"][3], "photos": "placeholder only", "age": "age field"},
    "palm_beach": {"label": "Palm Beach County, FL", "source": "PBSO Booking Blotter", "photos": "mugshot (inline JPEG)", "age": "not published"},
    "collier": {"label": "Collier County, FL", "source": "Collier County Sheriff Arrest Search", "photos": "mugshot (PNG)", "age": "DOB→age (date only, ~1 day lag)"},
    "hernando": {"label": "Hernando County, FL", "source": "Hernando County Detention Center Inmate Search", "photos": "mugshot (JPEG)", "age": "DOB→age"},
    "clayton": {"label": "Clayton County, GA", "source": "Clayton County Sheriff 48-Hour Docket Book", "photos": "placeholder only (GA)", "age": "age field"},
    "chatham": {"label": "Chatham County, GA", "source": "Chatham County Sheriff Bookings", "photos": "placeholder only (GA)", "age": "DOB→age (date only)"},
    "bibb": {"label": "Bibb County, GA", "source": "Bibb County Sheriff Today's Arrests", "photos": "placeholder only (GA)", "age": "age field"},
    "catoosa": {"label": "Catoosa County, GA", "source": "Catoosa County Sheriff Inmate Portal", "photos": "placeholder only (GA)", "age": "age field (date only)"},
    "dekalb": {"label": "DeKalb County, IN", "source": "DeKalb County Sheriff Inmate Roster", "photos": "mugshot (JPEG)", "age": "age field"},
    "allen": {"label": "Allen County, IN", "source": "Allen County Sheriff Inmate Search", "photos": "mugshot (JPEG)", "age": "detail page (date only)"},
    "hamilton": {"label": "Hamilton County, IN", "source": NEWWORLD["hamilton"][3], "photos": "mugshot (JPEG)", "age": "not published"},
})
NEW_COUNTIES = list(FETCHERS)
TIMEOUTS = {"palm_beach": 150, "collier": 90}  # seconds; default below
DEFAULT_TIMEOUT = 75
