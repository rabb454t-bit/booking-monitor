#!/usr/bin/env python3
"""Fetchers for County Scout's Mountain West / Plains / New England batch (BM-9, #109-#131).

  * 6 Zuercher portals (Gilpin CO, Jefferson MT, Ravalli MT, Androscoggin ME, Somerset ME, Rockingham NH) via the shared
    counties_tx parser (DOB->age, separate ICE/USMS hold flags, first-seen handling for undated rows).
  * 5 KS WordPress/Toolset "agency-data/jail-roster" sites (Brown, Jackson, Montgomery, Sumner, Wabaunsee): alphabetical,
    so every page is polled each run and rows are diffed on booking number.
  * 5 KS sheriff-platform "inmate-roster" v2 sites (Bourbon, Cherokee, Jefferson, Labette, Leavenworth) + Mayes OK (roster.php v1).
  * Dickinson KS (Tyler New World), Ada ID (arrest report, inline mugshots), Bonner ID (Spillman PDF), Salt Lake UT (DSI-ITI IML,
    pinned public Sectigo DV R36 intermediate - verification stays strict), Weber UT (PHP roster + detail), Oklahoma County OK
    (daily JailTracker blotter PDF with one embedded mugshot per page).

Adapted from /workspace/county-scout/adapters (copied in; nothing imported from there at runtime).
Privacy: DOB / year of birth, race, height/weight/hair/eyes, home city/address, arrest location, arresting officer and
attorney are never parsed into items, stored, or printed. Sex is internal only (placeholder choice).
"""

from __future__ import annotations

import base64
import os
import re
import ssl
import subprocess
import tempfile
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta
from html import unescape
from http.cookiejar import CookieJar
from pathlib import Path
from typing import Any, Callable
from zoneinfo import ZoneInfo

from counties import CountyError, http_request, image_b64_from_bytes, make_item, money, normalize_name, sex_key
from counties_more import (
    BROWSER_UA, CENTRAL, date_in_window, date_only_text, download_photo, get_text, in_window, int_age,
    make_newworld_fetcher, parse_d, parse_dt, txt,
)
from counties_tx import ICE_RX, USMS_RX, _zuercher_fetcher, sid

HERE = Path(__file__).resolve().parent
MOUNTAIN = ZoneInfo("America/Denver")
PACIFIC = ZoneInfo("America/Los_Angeles")  # Bonner County is in the Idaho panhandle (Pacific time)
EASTERN = ZoneInfo("America/New_York")
HDRS = {"User-Agent": BROWSER_UA}


def hold_flag(*texts: str) -> str | None:
    """Concise federal/agency hold note from charge + agency text: ICE / USMS / FEDERAL / DETAINER, else generic hold."""
    whole = " ".join(t for t in texts if t)
    found = []
    if ICE_RX.search(whole) or re.search(r"\bINS HOLD\b", whole, re.I):
        found.append("ICE")
    if USMS_RX.search(whole) or re.search(r"\bU\.?\s?S\.?\s?MARSHALL?S?\b", whole, re.I):
        found.append("USMS")
    if re.search(r"FEDERAL (DETAINEE|HOLD|PRISONER|INMATE)|77-29-5", whole, re.I) and "USMS" not in found:
        found.append("FEDERAL")
    if re.search(r"\bDETAINER\b", whole, re.I):
        found.append("DETAINER")
    if found:
        return "⚠️ Hold: " + "/".join(found[:3])
    if re.search(r"\bHOLD FOR (?!PROPERTY)|\bOUT OF COUNTY HOLD\b|\b(AGENCY|COURTESY|PAROLE|PROBATION) HOLD\b", whole, re.I):
        return "⚠️ Hold on file"
    return None


def with_hold(status: str, note: str | None) -> str:
    return f"{status} · {note}" if note else status


def flat(h: str) -> str:
    return re.sub(r"(\|\s*)+", "| ", re.sub(r"\s+", " ", unescape(re.sub(r"<[^>]+>", " | ", re.sub(r"(?s)<(script|style)[^>]*>.*?</\1>", "", h)))))


def opener(cafile: str | None = None) -> urllib.request.OpenerDirector:
    ctx = ssl.create_default_context()
    if cafile:
        ctx.load_verify_locations(cafile)  # adds a public intermediate; verification stays strict
    return urllib.request.build_opener(urllib.request.HTTPCookieProcessor(CookieJar()), urllib.request.HTTPSHandler(context=ctx))


def pdf_text(body: bytes) -> str:
    with tempfile.NamedTemporaryFile(suffix=".pdf") as f:
        f.write(body)
        f.flush()
        try:
            out = subprocess.run(["pdftotext", "-layout", f.name, "-"], capture_output=True, text=True, timeout=60)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise CountyError(f"pdftotext failed: {exc}") from exc
    return out.stdout


def bond_sum(values: list[str]) -> str | None:
    tot = 0.0
    for v in values:
        for n in re.findall(r"\$?\s*([\d,]+(?:\.\d{2})?)", str(v)):
            try:
                tot += float(n.replace(",", ""))
            except ValueError:
                pass
    return money(tot) if tot > 0 else None


# --------------------------------------------------------------------------- Zuercher portals (6)

ZUERCHER_TABLE: list[tuple[str, str, str]] = [
    ("gilpin_co", "Gilpin County, CO", "https://gilpin-so-co.zuercherportal.com"),
    ("jefferson_mt", "Jefferson County, MT", "https://jefferson-so-mt.zuercherportal.com"),
    ("ravalli_mt", "Ravalli County, MT", "https://ravalli-so-mt.zuercherportal.com"),
    ("androscoggin_me", "Androscoggin County, ME", "https://androscoggin-so-me.zuercherportal.com"),
    ("somerset_me", "Somerset County, ME", "https://somerset-so-me.zuercherportal.com"),
    ("rockingham_nh", "Rockingham County, NH", "https://rockingham-so-nh.zuercherportal.com"),
]


# --------------------------------------------------------------------------- KS WordPress/Toolset jail-roster (5)

WP_TABLE: dict[str, tuple[str, str]] = {
    "brown_ks": ("Brown County, KS", "https://www.brownso.org"),
    "jackson_ks": ("Jackson County, KS", "https://www.jasoks.org"),
    "montgomery_ks": ("Montgomery County, KS", "https://www.mgso.us"),
    "sumner_ks": ("Sumner County, KS", "https://www.sumnersheriff.net"),
    "wabaunsee_ks": ("Wabaunsee County, KS", "https://wbcso.org"),
}
WP_MAX_PAGES = 15


def wp_parse(html: str, base: str) -> list[dict[str, Any]]:
    out = []
    for blk in re.split(r"<h3[^>]*>", html)[1:]:
        blk = blk.split('<div style="clear: both;"></div>')[0]
        if "Booking Number" not in blk:
            continue
        r: dict[str, Any] = {"name": txt(blk.split("</h3>")[0])}
        m = re.search(r'<img[^>]*src="([^"]+)"', blk)
        r["image_url"] = urllib.parse.urljoin(base + "/", m.group(1)).replace("http://", "https://") if m else None
        for k, v in re.findall(r"(?s)<b>([^<:]+):</b>(.*?)(?=<b>|Age:|</div>)", blk):
            k = k.strip().lower().replace(" ", "_")
            if re.search(r"dob|birth|address|race|height|weight|hair|eye|location", k):
                continue
            r[k] = txt(v.replace("<br>", " "))
        r["charges"] = [c.strip() for c in str(r.get("charges") or "").split("|") if c.strip()]
        m = re.search(r"Age:\s*(\d+)", blk)
        r["age"] = int(m.group(1)) if m else None
        m = re.search(r"Sex:\s*([A-Za-z])", blk)
        r["sex"] = m.group(1) if m else None
        if r.get("booking_number"):
            out.append(r)
    return out


def _wp_fetcher(slug: str) -> Callable[..., list[dict[str, Any]]]:
    label, base = WP_TABLE[slug]
    source = f"{label.split(',')[0]} Sheriff Jail Roster"
    url = base + "/agency-data/jail-roster/"

    def fetch(now: datetime, hours: int, known: set[str]) -> list[dict[str, Any]]:
        html = get_text(url, timeout=45, headers=HDRS)
        if "Booking Number" not in html and "jail-roster" not in html:
            raise CountyError("jail-roster markup not found")
        recs = wp_parse(html, base)
        view = re.search(r'data-viewnumber="(\d+)"', html)
        npages = max([int(x) for x in re.findall(r'data-page="(\d+)"', html)] or [1])
        for p in range(2, min(npages, WP_MAX_PAGES) + 1):
            recs += wp_parse(get_text(f"{url}?wpv_view_count={view.group(1) if view else ''}&wpv_paged={p}", timeout=45, headers=HDRS), base)
        items, ids = [], set()
        for r in recs:
            bno = str(r["booking_number"]).strip()
            booked = parse_dt(str(r.get("date") or ""), ("%Y%m%d %H:%M",), CENTRAL)
            if bno in ids or not in_window(booked, now, hours):
                continue
            ids.add(bno)
            charges = [c.upper() for c in r["charges"]]
            agency = r.get("arresting_agency") or ""
            bond = bond_sum([r.get("bond") or ""])
            status = with_hold(f"In Custody / Bond {bond}" if bond else "In Custody", hold_flag(" ".join(charges), agency))
            img = r.get("image_url")
            items.append(make_item(
                county=slug, county_label=label, source_label=source, raw_id=bno, name=normalize_name(r["name"]),
                age=int_age(r.get("age")), sex=sex_key(r.get("sex")), booked=booked, booked_text=None, status=status,
                charges=charges, charge_note=None if charges else "Charges not yet posted",
                hydrate=download_photo, extra={"photo_url": img if img and img.startswith("https://") else None},
            ))
        return sorted(items, key=lambda i: i["booked"], reverse=True)

    return fetch


# --------------------------------------------------------------------------- sheriff-platform inmate-roster v2 (5 KS) + roster.php v1 (Mayes OK)

RP2_TABLE: dict[str, tuple[str, str]] = {
    "bourbon_ks": ("Bourbon County, KS", "https://www.bourboncountysheriffks.org"),
    "cherokee_ks": ("Cherokee County, KS", "https://www.cherokeecountykssheriff.com"),
    "jefferson_ks": ("Jefferson County, KS", "https://www.jeffersoncountykssheriff.com"),
    "labette_ks": ("Labette County, KS", "https://www.labettecountykssheriff.org"),
    "leavenworth_ks": ("Leavenworth County, KS", "https://www.lvsheriff.org"),
}
_BAD_IMG = re.compile(r"pna\.gif|no[-_]?photo|placeholder|no_image", re.I)


def _cell(s: str) -> str:
    return re.sub(r"\s+", " ", unescape(re.sub(r"<[^>]+>", " ", re.sub(r"<br\s*/?>", " | ", re.sub(r"(?s)<!--.*?-->", "", s))))).strip(" |")


def rp2_parse(html: str) -> list[dict[str, Any]]:
    """inmate-roster v2 cards. Handles both layouts: 'Booking #'/'Charges' lists and grouped repeated 'Charge:'/'Bond Amount:'."""
    out = []
    for card in re.split(r'<div class="col-lg-6">\s*<div class="row">', html)[1:]:
        r: dict[str, Any] = {"charges": [], "bonds": []}
        m = re.search(r'<div class="col-lg-4 inmate_mugshot[^"]*">\s*<img[^>]*src="([^"]+)"', card)
        r["image_url"] = unescape(m.group(1)) if m else None
        m = re.search(r'class="roster_name">(.*?)</div>', card, re.S)
        r["name"] = _cell(m.group(1)) if m else None
        for k, v in re.findall(r'(?s)<div class="inmate_data_bold">\s*<strong>(.*?)</strong>\s*</div>\s*<div class="inmate_data_content">(.*?)</div>', card):
            k = _cell(k).rstrip(":").strip().lower()
            if re.search(r"dob|birth|address|height|weight|race|attorney|hair|eye|location|officer", k):
                continue
            v = _cell(v)
            if k in ("charge", "charges"):
                r["charges"] += [c.strip() for c in v.split("|") if c.strip()]
            elif k in ("bond", "bond amount"):
                r["bonds"] += [b.strip() for b in v.split("|") if b.strip()]
            elif k in ("booking #", "booking number"):
                r["booking_num"] = v
            elif k in ("booking date", "booking time"):
                r["booked"] = v
            elif k in ("age", "gender", "sex", "holding agency", "arresting agency", "arrest agency"):
                r[k.replace(" ", "_")] = v
        if r.get("name") and r.get("booking_num"):
            out.append(r)
    return out


def rp1_parse(html: str, base: str) -> list[dict[str, Any]]:
    from counties_tx import rp_parse_v1
    out = []
    for r in rp_parse_v1(html, base):
        when = r.get("booking_time") or r.get("booking_date") or ""
        if r.get("booking_date") and r.get("booking_time") and not re.search(r"\d{1,2}:\d{2}", r["booking_date"]):
            when = f"{r['booking_date']} {r['booking_time']}"
        out.append({"name": r.get("name"), "booking_num": r.get("booking_num"), "booked": when, "age": r.get("age"),
                    "gender": r.get("gender"), "charges": r.get("charges") or [], "bonds": r.get("bond") or [],
                    "holding_agency": r.get("holding_agency") or "", "arresting_agency": r.get("arresting_agency") or r.get("arrest_agency") or "",
                    "image_url": r.get("image_url")})
    return out


_RP_FMTS = ("%m-%d-%Y %I:%M %p", "%m-%d-%Y - %I:%M %p", "%m/%d/%Y %I:%M %p", "%m/%d/%Y - %I:%M %p")


def _rp_fetcher(slug: str, label: str, base: str, variant: str) -> Callable[..., list[dict[str, Any]]]:
    source = f"{label.split(',')[0]} Sheriff Inmate Roster"

    def fetch(now: datetime, hours: int, known: set[str]) -> list[dict[str, Any]]:
        recs: list[dict[str, Any]] = []
        for page in (1, 2, 3):  # newest first; deeper pages only while every row is new and in window
            if variant == "v2":
                html = get_text(f"{base}/inmate-roster/filters/current/booking_time=desc/{page}", timeout=40, headers=HDRS)
                if page == 1 and "roster_name" not in html:
                    raise CountyError("inmate-roster markup not found")
                got = rp2_parse(html)
            else:
                html = get_text(f"{base}/roster.php" + (f"?&grp={(page - 1) * 10}" if page > 1 else ""), timeout=40, headers=HDRS)
                if page == 1 and "inmate_div" not in html:
                    raise CountyError("roster.php markup not found")
                got = rp1_parse(html, base)
            recs += got
            if not got or any(r["booking_num"] in known for r in got):
                break
            lb = parse_dt(got[-1].get("booked") or "", _RP_FMTS, CENTRAL)
            if lb is None or not in_window(lb, now, hours):
                break
        items, ids = [], set()
        for r in recs:
            bno = str(r.get("booking_num") or "").strip()
            booked = parse_dt(r.get("booked") or "", _RP_FMTS, CENTRAL)
            if not bno or bno in ids or not in_window(booked, now, hours):
                continue
            ids.add(bno)
            charges = [re.sub(r"^\d{6,}\s+", "", c).upper() for c in r["charges"] if c]
            bond = bond_sum(r["bonds"])
            note = hold_flag(" ".join(charges), r.get("holding_agency") or "", r.get("arresting_agency") or "")
            img = r.get("image_url") or ""
            if img and not img.startswith("http"):  # some sites (e.g. DeKalb AL) link mugshots by relative path
                img = urllib.parse.urljoin(base + "/", img)
            photo = img if img.startswith("http") and not _BAD_IMG.search(img) else None
            items.append(make_item(
                county=slug, county_label=label, source_label=source, raw_id=bno,
                name=normalize_name(r.get("name")), age=int_age(r.get("age")), sex=sex_key(r.get("gender") or r.get("sex")),
                booked=booked, booked_text=None, status=with_hold(f"In Custody / Bond {bond}" if bond else "In Custody", note),
                charges=charges, charge_note=None if charges else "Charges not yet posted",
                hydrate=download_photo, extra={"photo_url": photo},
            ))
        return sorted(items, key=lambda i: i["booked"], reverse=True)

    return fetch


# --------------------------------------------------------------------------- Ada County, ID (arrests report, last ~24h)

ADA_URL = "https://apps.adacounty.id.gov/sheriff/reports/default.aspx"


def _infer_year(month: int, day: int, now: datetime) -> date | None:
    for y in (now.year, now.year - 1):
        try:
            d = date(y, month, day)
        except ValueError:
            continue
        if d <= now.date() + timedelta(days=1):
            return d
    return None


def fetch_ada(now: datetime, hours: int, known: set[str]) -> list[dict[str, Any]]:
    h = get_text(ADA_URL, timeout=60, headers=HDRS)
    parts = re.split(r"<div id='(\d+)' class='arrest'", h)
    if len(parts) < 2 and "arrest" not in h:
        raise CountyError("Ada arrests markup not found")
    items = []
    for pid, blk in zip(parts[1::2], parts[2::2]):
        m = re.search(r"<strong>(.*?)</strong>", blk)
        info = re.search(r"(?s)<div class='info'>(.*?)</div>", blk)
        f = dict((k.lower().replace(" ", "_"), v.strip()) for k, v in re.findall(r"(Age|Arrest Date|Time|Status):\s*([^<]*)", info.group(1))) if info else {}
        dm = re.search(r"(\d{1,2})/(\d{1,2})", f.get("arrest_date", ""))
        d = _infer_year(int(dm.group(1)), int(dm.group(2)), now) if dm else None
        booked = parse_dt(f"{d.isoformat()} {f.get('time', '')}", ("%Y-%m-%d %I:%M %p",), MOUNTAIN) if d else None
        if not in_window(booked, now, hours):
            continue
        charges, texts = [], []
        tbl = re.search(r'(?s)<table class="charge table.*?</table>', blk)
        if tbl:
            for row in re.findall(r"(?s)<tr class=\"small bg[^\"]*\">(.*?)</tr>", tbl.group(0)):
                c = [txt(x) for x in re.findall(r"(?s)<td[^>]*>(.*?)</td>", row)]
                if len(c) == 5:
                    agency, sev, charge, _statute, typ = c
                    texts.append(f"{agency} {charge} {typ}")
                    label = charge.upper()[:120] + (f" ({sev})" if sev else "")
                    if typ and typ.lower() != "criminal charge":
                        label += f" — {typ.title()}"
                    charges.append(label)
        img = re.search(r"src='data:image/jpeg;base64,([A-Za-z0-9+/=]+)'", blk)
        b64 = None
        if img:
            try:
                b64 = image_b64_from_bytes(base64.b64decode(img.group(1)))
            except Exception:  # noqa: BLE001
                b64 = None
        st = {"I": "In Custody", "O": "Released"}.get(f.get("status", ""), "Booked")
        items.append(make_item(
            county="ada_id", county_label="Ada County, ID", source_label="Ada County Sheriff Arrests Report", raw_id=pid,
            name=normalize_name(txt(m.group(1)) if m else ""), age=int_age(f.get("age")), sex="unknown",
            booked=booked, booked_text=None, status=with_hold(st, hold_flag(" ".join(texts))),
            charges=charges, charge_note=None if charges else "Charges not listed", image_b64=b64,
        ))
    return sorted(items, key=lambda i: i["booked"], reverse=True)


# --------------------------------------------------------------------------- Bonner County, ID (Spillman current inmate offense list PDF)

BONNER_PDF = "https://bonnerso.org/public-reports/rpjlcil.x4.pdf"


def fetch_bonner(now: datetime, hours: int, known: set[str]) -> list[dict[str, Any]]:
    body, _ = http_request(BONNER_PDF, timeout=60, headers=HDRS)
    if not body.startswith(b"%PDF"):
        raise CountyError("Bonner roster is not a PDF")
    out, cur = [], None
    for line in pdf_text(body).splitlines():
        if re.match(r"^[A-Z][A-Za-z'\- ]+, [A-Za-z].*$", line) and "Page" not in line:
            cur = {"name": line.strip(), "charges": [], "agency": ""}
            out.append(cur)
            continue
        if cur is None:
            continue
        m = re.search(r"Incarceration Date:\s+(\d\d:\d\d:\d\d \d\d/\d\d/\d\d)", line)
        if m:
            cur["incarcerated"] = m.group(1)
        m = re.search(r"Arresting Agency:\s+(.*)$", line)
        if m:
            cur["agency"] = m.group(1).strip()
        m = re.match(r"\s+(\d\d:\d\d:\d\d \d\d/\d\d/\d\d)\s+(.+?)\s{2,}(?:(\S+)\s+)?([\d,]+\.\d\d)\s*$", line)
        if m:
            cur["charges"].append({"charge": m.group(2).strip(), "case": m.group(3), "bond": m.group(4)})
    if not out:
        raise CountyError("Bonner PDF had no inmate rows")
    items = []
    for r in out:
        booked = parse_dt(r.get("incarcerated") or "", ("%H:%M:%S %m/%d/%y",), PACIFIC)
        if not in_window(booked, now, hours):
            continue
        charges = []
        for c in r["charges"]:
            m = re.match(r"^(FE|MI|IN|MD|FL)\s*-\s*(.*)$", c["charge"])
            charges.append(f"{m.group(2).upper()} ({'F' if m.group(1) in ('FE', 'FL') else 'M'})" if m else c["charge"].upper())
        bond = bond_sum([amt for _case, amt in {(c["case"], c["bond"]) for c in r["charges"]}])  # same bond repeats per charge of a case
        rid = sid(r["name"], r["incarcerated"])
        items.append(make_item(
            county="bonner_id", county_label="Bonner County, ID", source_label="Bonner County Sheriff Current Inmate List", raw_id=rid,
            name=normalize_name(r["name"]), age=None, sex="unknown", booked=booked, booked_text=None,
            status=with_hold(f"In Custody / Bond {bond}" if bond else "In Custody", hold_flag(" ".join(charges), r["agency"])),
            charges=charges, charge_note=None if charges else "Charges not listed",
            extra={"display_id": f"{booked.strftime('%Y%m%d')}-{rid[:6].upper()}"},
        ))
    return sorted(items, key=lambda i: i["booked"], reverse=True)


# --------------------------------------------------------------------------- Salt Lake County, UT (DSI-ITI IML)

SLC_URL = "https://iml.saltlakecounty.gov/IML"
SLC_CA = str(HERE / "certs" / "sectigo-dv-r36.pem")


def _slc_get(op: urllib.request.OpenerDirector, data: dict[str, str] | None = None, query: str = "") -> str:
    body, _ = http_request(SLC_URL + query, data=urllib.parse.urlencode(data).encode() if data else None, opener=op, timeout=45,
                           headers={"User-Agent": BROWSER_UA, **({"Content-Type": "application/x-www-form-urlencoded"} if data else {})})
    return body.decode("utf-8", "replace")


def _slc_rows(page: str) -> list[tuple[str, str, str]]:
    """(sysID, imgSysID, booking #) per result row; the DOB / release columns are never read."""
    out = []
    for row in re.findall(r"(?s)<tr[^>]*onClick=\"rowClicked\([^)]*\)\"[^>]*>(.*?)</tr>", page):
        cells = re.findall(r"(?s)<td[^>]*>(.*?)</td>", row)
        ids = re.search(r"submitInmate\('(\d+)','(\d+)'\)", row)
        if ids and len(cells) >= 2:
            out.append((ids.group(1), ids.group(2), txt(cells[1])))
    return out


def fetch_salt_lake(now: datetime, hours: int, known: set[str]) -> list[dict[str, Any]]:
    """Newest bookings sit on the LAST page of the PIN search (booking numbers ascend). Two newest pages (~60 bookings) are listed;
    detail pages (date, bonds, charges) are fetched only for booking numbers new to the monitor."""
    op = opener(SLC_CA)
    h = _slc_get(op, query="?flow_action=searchbyid&quantity=10&searchtype=PIN")
    last = re.search(r'name="lastSearch".*?name="currentStart" value="(\d+)"', h, re.S) or \
        re.search(r'name="flow_action" value="last">\s*<input type="hidden" name="currentStart" value="(\d+)"', h)
    if not last:
        raise CountyError("Salt Lake IML paging markup not found")
    page = _slc_get(op, {"flow_action": "last", "currentStart": last.group(1)})
    rows = _slc_rows(page)
    prev = re.search(r'name="prevSearch".*?name="currentStart" value="(\d+)"', page, re.S)
    if prev:
        rows = _slc_rows(_slc_get(op, {"flow_action": "prev", "currentStart": prev.group(1)})) + rows
    if not rows:
        raise CountyError("Salt Lake IML result rows not found")
    cand = [r for r in dict.fromkeys(rows) if r[2] and r[2] not in known][-60:]
    items = []
    for a, b, bno in reversed(cand):  # sequential: detail pages share one server-side session
        t = flat(_slc_get(op, {"flow_action": "edit", "sysID": a, "imgSysID": b}))
        if (re.search(r"Booking #: \| (\S+)", t) or [None, None])[1] != bno:
            continue
        nm = (re.search(r"Name: \| (.*?) \|", t) or [None, ""])[1]
        bd = parse_d((re.search(r"Booking Date: \| ([\d/]+)", t) or [None, ""])[1])
        if not date_in_window(bd, now, hours):
            continue
        bi, ci = t.find("Bond Information"), t.find("Charge Information")
        bond_txt = t[bi + 16: ci] if bi >= 0 and ci > bi else ""
        bond = bond_sum(re.findall(r"\| \S+ \| ([\d,]+\.\d\d) \| Open", bond_txt))
        cs = t[ci:].split("| Degree |", 1)[-1].split("\u00a9")[0] if ci >= 0 else ""
        charges = [f"{d.strip()} ({g})" for _c, d, g in re.findall(r"\| ([\d\-A-Z().+]+) \| ([A-Z][^|]{3,}?) \| ([A-Z0-9]{1,3}) ", " " + cs)]
        items.append(make_item(
            county="salt_lake_ut", county_label="Salt Lake County, UT", source_label="Salt Lake County Jail Inmate Lookup",
            raw_id=bno, name=normalize_name(nm), age=None, sex="unknown", booked=None, booked_text=date_only_text(bd),
            status=with_hold(f"In Custody / Bond {bond}" if bond else "In Custody", hold_flag(cs)),
            charges=charges, charge_note=None if charges else "Charges not yet posted",
            extra={"sort_dt": datetime(bd.year, bd.month, bd.day, tzinfo=MOUNTAIN).isoformat()},
        ))
    return items


# --------------------------------------------------------------------------- Weber County, UT (PHP roster + detail)

WEBER_URL = "https://webercountyutah.gov/sheriff/roster/"


def _weber_hydrate(item: dict[str, Any]) -> None:
    t = flat(get_text(item["extra"]["detail_url"], timeout=30, headers=HDRS))
    m = re.search(r"Charges - State Statute \|(.*?)\| Type - Bail Fine \|(.*?)\| TERMS OF USE", t)
    charges = [c.strip().upper() for c in m.group(1).split("|") if c.strip()] if m else []
    bail = [b.strip() for b in m.group(2).split("|") if b.strip()] if m else []
    amounts = [bail[i + 1] for i, b in enumerate(bail[:-1]) if b.upper().startswith(("BOND", "BAIL", "CASH", "FINE")) and "$" in bail[i + 1]]
    bond = bond_sum(amounts)
    item["charges"] = charges
    item["charge_note"] = None if charges else "Charges not yet posted"
    item["status"] = with_hold(f"In Custody / Bond {bond}" if bond else "In Custody", hold_flag(" ".join(charges)))


def fetch_weber(now: datetime, hours: int, known: set[str]) -> list[dict[str, Any]]:
    h = get_text(WEBER_URL, timeout=60, headers=HDRS)
    rows = re.findall(r"(?s)<div class='flex-table-row'>(.*?)</a>", h)
    if not rows:
        raise CountyError("Weber roster markup not found")
    items = []
    for row in rows:
        f = dict(re.findall(r"data-label='([^']+)'>([^<]*)<", row))
        u = re.search(r"href=['\"]?(\S+?roster_number=(\d+))", row)
        d = parse_d(f.get("WHEN BOOKED", ""), ("%Y-%m-%d", "%m/%d/%Y"))
        if not u or not date_in_window(d, now, hours):
            continue
        rn = u.group(2)
        detail = urllib.parse.urljoin(WEBER_URL, unescape(u.group(1).strip("'\"")))
        rid = f"{rn}-{d.strftime('%Y%m%d')}"
        items.append(make_item(
            county="weber_ut", county_label="Weber County, UT", source_label="Weber County Sheriff Jail Roster", raw_id=rid,
            name=normalize_name(f"{f.get('LAST NAME', '').strip()}, {f.get('FIRST NAME', '').strip()}".strip(", ")),
            age=int_age(f.get("AGE")), sex=sex_key(f.get("GENDER")), booked=None, booked_text=date_only_text(d), status="In Custody",
            charges=[], charge_note="Charges not yet posted", hydrate=_weber_hydrate,
            extra={"detail_url": detail, "display_id": rid, "sort_dt": datetime(d.year, d.month, d.day, tzinfo=MOUNTAIN).isoformat()},
        ))
    return items


# --------------------------------------------------------------------------- Oklahoma County, OK (daily JailTracker blotter PDF)

OKC_PDF = "https://www.okcountydc.net/about/blotter/pdf.php"


def fetch_oklahoma(now: datetime, hours: int, known: set[str]) -> list[dict[str, Any]]:
    try:
        body, _ = http_request(OKC_PDF, timeout=90, headers=HDRS)
    except CountyError as exc:
        if re.search(r"HTTP 40[34]", str(exc)):
            return []
        raise
    if not body.startswith(b"%PDF"):
        return []
    with tempfile.TemporaryDirectory() as td:
        pdf = os.path.join(td, "b.pdf")
        Path(pdf).write_bytes(body)
        try:
            text = subprocess.run(["pdftotext", "-layout", pdf, "-"], capture_output=True, text=True, timeout=60).stdout
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise CountyError(f"pdftotext failed: {exc}") from exc
        pages = text.split("\f")
        period = re.search(r"\[(\d\d/\d\d/\d{4}) \d\d:\d\d - (\d\d/\d\d/\d{4}) \d\d:\d\d\]", pages[0] if pages else "")
        end = parse_d(period.group(2)) if period else None
        if end is None or not date_in_window(end, now, hours):
            return []  # stale blotter (not yet republished): nothing current
        recs = []
        for pno, pg in enumerate(pages, start=1):
            if "Booking#" not in pg:
                continue
            lines = pg.splitlines()
            r: dict[str, Any] = {"page": pno, "charges": [], "agency": ""}
            for i, ln in enumerate(lines):
                m = re.match(r"\s{20,}(\S.*?)\s{5,}(\d\d/\d\d/\d{4} \d\d:\d\d)\s*$", ln)
                if m:
                    r["name"], r["dt"] = m.group(1).strip(), m.group(2)
                    nxt = lines[i + 1] if i + 1 < len(lines) else ""
                    if re.match(r"\s{20,}[A-Z][A-Z'\- ]+$", nxt) and "Booking#" not in nxt:
                        r["name"] += " " + nxt.strip()
                if "Booking#" in ln and i + 1 < len(lines):
                    r["bno"] = lines[i + 1].strip()
                m = re.search(r"Arresting Agency:\s*(.*?)(?:\s{2,}Arrest Type:|$)", ln)
                if m:
                    r["agency"] = m.group(1).strip()
                m = re.match(r"\s+(\S+)\s{2,}(.+?)\s{2,}(\S+)?\s{2,}([\d,]+\.\d\d)", ln)
                if m and "Arrest Code" not in ln:
                    r["charges"].append((m.group(2).strip(), m.group(4)))
            if r.get("bno") and r.get("name"):
                recs.append(r)
        want = [r for r in recs if r["bno"] not in known]
        photos: dict[int, str] = {}
        if want:
            try:
                subprocess.run(["pdfimages", "-j", "-p", pdf, os.path.join(td, "img")], capture_output=True, timeout=90)
                for fn in os.listdir(td):
                    m = re.match(r"img-(\d+)-\d+\.jpg$", fn)
                    if m and int(m.group(1)) not in photos:
                        b64 = image_b64_from_bytes(Path(td, fn).read_bytes())
                        if b64:
                            photos[int(m.group(1))] = b64
            except (OSError, subprocess.TimeoutExpired):
                photos = {}
    items = []
    for r in want:
        booked = parse_dt(r.get("dt") or "", ("%m/%d/%Y %H:%M",), CENTRAL)
        if booked is None or not (now - timedelta(days=4) <= booked <= now + timedelta(hours=3)):
            continue  # blotter lists the prior day's bookings; arrest time may precede booking by a day or two
        charges = [c.upper()[:120] + (f" — Bond {money(b.replace(',', ''))}" if money(b.replace(",", "")) else "") for c, b in r["charges"]]
        bond = bond_sum([b for _c, b in r["charges"]])
        items.append(make_item(
            county="oklahoma_ok", county_label="Oklahoma County, OK", source_label="Oklahoma County Detention Center Jail Blotter",
            raw_id=r["bno"], name=normalize_name(r["name"]), age=None, sex="unknown", booked=booked, booked_text=None,
            status=with_hold(f"Booked / Bond {bond}" if bond else "Booked", hold_flag(" ".join(c for c, _ in r["charges"]), r["agency"])),
            charges=charges, charge_note=None if charges else "Charges not listed", image_b64=photos.get(r["page"]),
        ))
    return sorted(items, key=lambda i: i["booked"], reverse=True)


# --------------------------------------------------------------------------- registry

FETCHERS: dict[str, Callable[..., list[dict[str, Any]]]] = {
    slug: _zuercher_fetcher(slug, label, base, first_seen=True) for slug, label, base in ZUERCHER_TABLE
}
FETCHERS.update({slug: _wp_fetcher(slug) for slug in WP_TABLE})
FETCHERS.update({slug: _rp_fetcher(slug, label, base, "v2") for slug, (label, base) in RP2_TABLE.items()})
FETCHERS["mayes_ok"] = _rp_fetcher("mayes_ok", "Mayes County, OK", "https://www.mayessheriff.org", "v1")
FETCHERS["dickinson_ks"] = make_newworld_fetcher(
    "dickinson_ks", "Dickinson County, KS", "https://www.dkcokslaw.org/NewWorld.InmateInquiry/dickinsonco", CENTRAL,
    "Dickinson County Sheriff Inmate Inquiry", detail_bno=True,
)
FETCHERS["ada_id"] = fetch_ada
FETCHERS["bonner_id"] = fetch_bonner
FETCHERS["salt_lake_ut"] = fetch_salt_lake
FETCHERS["weber_ut"] = fetch_weber
FETCHERS["oklahoma_ok"] = fetch_oklahoma

NEW_COUNTIES = list(FETCHERS)
TIMEOUTS = {slug: 100 for slug in FETCHERS}
TIMEOUTS.update({"salt_lake_ut": 150, "sumner_ks": 120, "montgomery_ks": 120, "oklahoma_ok": 120})

_LABELS = {s: l for s, l, _ in ZUERCHER_TABLE}
_LABELS.update({s: v[0] for s, v in WP_TABLE.items()})
_LABELS.update({s: v[0] for s, v in RP2_TABLE.items()})
_LABELS.update({"mayes_ok": "Mayes County, OK", "dickinson_ks": "Dickinson County, KS", "ada_id": "Ada County, ID",
                "bonner_id": "Bonner County, ID", "salt_lake_ut": "Salt Lake County, UT", "weber_ut": "Weber County, UT",
                "oklahoma_ok": "Oklahoma County, OK"})
INFO: dict[str, dict[str, str]] = {
    slug: {"label": _LABELS[slug], "source": f"{_LABELS[slug].split(',')[0]} Sheriff roster",
           "photos": "mugshot when published, else placeholder", "age": "age field or DOB->age (never printed)"}
    for slug in FETCHERS
}
