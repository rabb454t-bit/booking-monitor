#!/usr/bin/env python3
"""Fetchers for County Scout's Push-to-300 Batch 1 (#135-#154 in the scout registry).

  * Tyler New World: Will IL (photos disabled -> placeholder), Allen OH, Muskingum OH - shared counties_more parser with
    flag_holds=True (BookingOrigin / Arresting Agency / charge text -> ICE / USMS / federal hold note).
  * roster.php v1 (sheriff-website platform): Etowah AL, Escambia AL, Chilton AL, Lauderdale MS, Mississippi AR,
    Hempstead AR, Izard AR - shared counties_mne parser (holding/arresting agency + charge hold flags).
  * CentralSquare P2C (5 NC): New Hanover, Cabarrus, Alamance, Iredell, Union - jqGrid list (date only), detail + mugshot
    from the same cookie session at post time (Galveston pattern, generalised).
  * Alachua FL: custom ASP.NET all-inmates list (book date+time, age, agency) + name-keyed detail (charges, bond, case
    agency/status, mugshot). Agency codes USM / ICE are flagged; 'DOJ' is NOT treated as federal (it sits on state felony cases).

Adapted from /workspace/county-scout/adapters + specs (nothing imported from there at runtime).
Privacy: DOB, race, height/weight, address/city, arrest location, attorney are never parsed into items, stored or printed.
P2C list JSON carries 'dob' and a race token inside disp_name - both are dropped here. Sex is internal only (placeholder).
"""

from __future__ import annotations

import re
import threading
import time
import urllib.parse
from datetime import datetime, timedelta
from html import unescape
from typing import Any, Callable
from zoneinfo import ZoneInfo

from counties import CountyError, http_json, http_request, image_b64_from_bytes, make_item, money, normalize_name, sex_key
from counties_more import (
    BROWSER_UA, CENTRAL, cookie_opener, date_in_window, date_only_text, download_photo, get_text, in_window, int_age,
    make_newworld_fetcher, parse_d, parse_dt, txt,
)
from counties_mne import _rp_fetcher, bond_sum, hold_flag, with_hold
from counties_tx import sid, sort_iso

EASTERN = ZoneInfo("America/New_York")
HDRS = {"User-Agent": BROWSER_UA}


# --------------------------------------------------------------------------- Tyler New World (3)

NW_TABLE: list[tuple[str, str, str, ZoneInfo, str]] = [
    ("will_il", "Will County, IL", "https://inquiry.willcosheriff.org/NewWorld.InmateInquiry/Public", CENTRAL, "placeholder only (portal photos disabled)"),
    ("allen_oh", "Allen County, OH", "https://cadwebview.acso-oh.us/NewWorld.InmateInquiry/OH0020000", EASTERN, "mugshot (JPEG)"),
    ("muskingum_oh", "Muskingum County, OH", "https://inmatesearch.corp1840.ohiomuskingumsheriff.org/NewWorld.InmateInquiry/OH0600000", EASTERN, "mugshot (JPEG)"),
]


# --------------------------------------------------------------------------- roster.php v1 (8)

RP_TABLE: list[tuple[str, str, str]] = [
    ("etowah_al", "Etowah County, AL", "https://www.etowahcountysheriff.com"),
    ("escambia_al", "Escambia County, AL", "https://www.escambiacountysheriffal.org"),
    ("lauderdale_ms", "Lauderdale County, MS", "https://www.lauderdaleso.org"),
    ("chilton_al", "Chilton County, AL", "https://www.chiltoncountyso.org"),
    ("mississippi_ar", "Mississippi County, AR", "https://www.mississippicountysheriffar.org"),
    ("hempstead_ar", "Hempstead County, AR", "https://www.hempsteadcountysheriff.org"),
    ("izard_ar", "Izard County, AR", "https://www.izardcountysheriff.org"),
]
# Skipped (Dec 16): Phillips AR (phillipscountysheriffar.org/roster.php) parses, but listed 1 booking in 10 days (none in 48h) and
# publishes no mugshots - re-add once it shows current bookings.


# --------------------------------------------------------------------------- CentralSquare P2C (5 NC)

P2C_TABLE: list[tuple[str, str, str]] = [
    ("new_hanover_nc", "New Hanover County, NC", "https://p2c.nhcgov.com/p2c"),
    ("cabarrus_nc", "Cabarrus County, NC", "https://onlineservices.cabarruscounty.us/p2c"),
    ("alamance_nc", "Alamance County, NC", "https://apps.alamance-nc.com/p2c"),
    ("iredell_nc", "Iredell County, NC", "https://p2c.iredellcountync.gov"),
    ("union_nc", "Union County, NC", "https://sheriff.unioncountync.gov"),
]
P2C_NO_DETAIL = {"union_nc"}  # its jailinmates.aspx has no hfRecordIndex/btnInmateDetail postback: list data + placeholder
P2C_ROWS = 250  # newest-first slice (date_arr desc); ~13/day max here, so 48h is well inside it
P2C_DETAIL_BUDGET_SEC = 75  # per county per run for detail+mugshot postbacks; beyond it posts use list data + placeholder


def _p2c_fetcher(slug: str, label: str, base: str, detail: bool = True) -> Callable[..., list[dict[str, Any]]]:
    source = f"{label.split(',')[0]} Sheriff P2C Inmate Inquiry"
    lock = threading.Lock()  # the P2C session is stateful: one detail postback at a time
    st: dict[str, Any] = {"started": None}
    page_url = base + "/jailinmates.aspx"

    def hydrate(item: dict[str, Any]) -> None:
        ex = item["extra"]
        op = ex.get("_opener")
        if not detail:
            return
        with lock:
            if st["started"] is None:
                st["started"] = time.monotonic()
            if time.monotonic() - st["started"] > P2C_DETAIL_BUDGET_SEC:
                return
            page = get_text(page_url, opener=op, headers=HDRS, timeout=45)
            f = {n: unescape(v) for n, v in re.findall(r'<input type="hidden" name="([^"]+)" id="[^"]*" value="([^"]*)"', page)}
            hf = re.search(r'name="([^"]*hfRecordIndex)"', page)
            btn = re.search(r'name="([^"]*btnInmateDetail)"', page)
            if not hf or not btn:
                return
            f[hf.group(1)] = str(ex["my_num"])
            f[btn.group(1)] = ""
            body, _ = http_request(page_url, data=urllib.parse.urlencode(f).encode(), opener=op, timeout=60,
                                   headers={"User-Agent": BROWSER_UA, "Referer": page_url, "Content-Type": "application/x-www-form-urlencoded"})
            dh = body.decode("utf-8", "replace")
            nm = re.search(r'(?s)<span[^>]*id="[^"]*lblName"[^>]*>(.*?)</span>', dh)
            if not nm or normalize_name(re.sub(r"\s*\([^)]*\)\s*$", "", txt(nm.group(1)))) != item["name"]:
                item["detail_mismatch"] = True  # row index moved; keep list data, placeholder photo
                return
            charges, hold_txt = [], []
            for t in re.findall(r"(?s)<table.*?</table>", dh):
                rows = [[txt(c) for c in re.findall(r"(?s)<t[hd][^>]*>(.*?)</t[hd]>", tr)] for tr in re.findall(r"(?s)<tr[^>]*>(.*?)</tr>", t)]
                rows = [r for r in rows if any(r)]
                if rows and rows[0][:1] == ["Charge"]:
                    hdr = rows[0]
                    for r in rows[1:]:
                        d = dict(zip(hdr, r))
                        if d.get("Charge"):
                            b = money(d.get("Bond Amount"))
                            charges.append(d["Charge"].upper()[:140] + (f" — Bond {b}" if b else ""))
                            hold_txt += [d.get("Charge", ""), d.get("Agency", ""), d.get("Bond Type", "")]
            if charges:
                item["charges"], item["charge_note"] = charges, None
                note = hold_flag(*hold_txt)
                if note and note not in item["status"]:
                    item["status"] = with_hold(re.sub(r" · ⚠️.*$", "", item["status"]), note)
            try:
                img, _ = http_request(base + "/Mug.aspx", opener=op, timeout=30,
                                      headers={"User-Agent": BROWSER_UA, "Accept": "image/*", "Referer": base + "/InmateDetail.aspx"})
                item["image_b64"] = image_b64_from_bytes(img)
            except Exception as exc:  # noqa: BLE001 — placeholder fallback
                item["photo_error"] = str(exc)

    def fetch(now: datetime, hours: int, known: set[str]) -> list[dict[str, Any]]:
        st["started"] = None
        op = cookie_opener()
        get_text(page_url, opener=op, headers=HDRS, timeout=60)
        body = urllib.parse.urlencode({"t": "ii", "_search": "false", "nd": int(time.time() * 1000), "rows": P2C_ROWS, "page": 1,
                                       "sidx": "date_arr", "sord": "desc"}).encode()
        d = http_json(base + "/jqHandler.ashx?op=s", data=body, opener=op, timeout=90,
                      headers={"User-Agent": BROWSER_UA, "X-Requested-With": "XMLHttpRequest", "Referer": page_url,
                               "Content-Type": "application/x-www-form-urlencoded"})
        rows = d.get("rows") if isinstance(d, dict) else None
        if not isinstance(rows, list):
            raise CountyError("unexpected P2C jqGrid payload")
        items: dict[str, dict[str, Any]] = {}
        for r in rows:
            day = parse_d(str(r.get("date_arr") or r.get("disp_arrest_date") or "").split(" ")[0])
            bid = str(r.get("book_id") or "").strip()
            if not bid or not date_in_window(day, now, hours):
                continue
            name = re.sub(r"\s*\([^)]*\)\s*$", "", str(r.get("disp_name") or "")).strip()  # '(race/sex/age)' token dropped
            ch = str(r.get("chrgdesc") or r.get("disp_charge") or "").strip().upper()
            agency = str(r.get("disp_agency") or "")
            if bid in items:
                it = items[bid]
                if ch and ch not in it["charges"]:
                    it["charges"].append(ch)
                note = hold_flag(" ".join(it["charges"]), agency)
                if note and note not in it["status"]:
                    it["status"] = with_hold("In Custody", note)
                continue
            items[bid] = make_item(
                county=slug, county_label=label, source_label=source, raw_id=bid, name=normalize_name(name),
                age=int_age(r.get("age")), sex=sex_key(r.get("sex")), booked=None, booked_text=date_only_text(day),
                status=with_hold("In Custody", hold_flag(ch, agency)), charges=[ch] if ch else [],
                charge_note=None if ch else "Charges not yet posted", hydrate=hydrate,
                extra={"my_num": r.get("my_num"), "_opener": op, "sort_dt": sort_iso(day)},
            )
        return sorted(items.values(), key=lambda i: i["extra"]["sort_dt"], reverse=True)

    return fetch


# --------------------------------------------------------------------------- Alachua FL (custom ASP.NET)

ALACHUA_BASE = "https://asosite.alachuasheriff.org"
ALACHUA_LIST = ALACHUA_BASE + "/ASOInmateViewAll.aspx"
ALACHUA_LABEL = "Alachua County, FL"
ALACHUA_SOURCE = "Alachua County Sheriff Inmate Lookup"
_ALACHUA_ICE = {"ICE", "BICE", "DHS", "IMM", "INS", "CBP", "ERO"}
_ALACHUA_USMS = {"USM", "USMS", "USMSH", "DUSM"}


def _alachua_code_note(codes: list[str], texts: list[str]) -> str | None:
    found = []
    up = {c.strip().upper() for c in codes if c}
    if up & _ALACHUA_ICE:
        found.append("ICE")
    if up & _ALACHUA_USMS:
        found.append("USMS")
    if found:
        return "⚠️ Hold: " + "/".join(found)
    return hold_flag(*texts)


def _alachua_hydrate(item: dict[str, Any]) -> None:
    ex = item["extra"]
    html = get_text(ex["detail_url"], headers=HDRS, timeout=45)
    # One block per person: split on the per-person case panel; cells are read in order.
    blocks = re.split(r'<div id="GridView1_pnlCase_\d+"', html)[1:]
    for blk in blocks:
        cells = [txt(c) for c in re.findall(r"(?s)<td[^>]*>(.*?)</td>", blk)]
        mni_i = next((i for i, c in enumerate(cells) if re.fullmatch(r"[A-Z]{2,5}\d*MNI\d+", c)), None)
        if mni_i is None or mni_i + 9 >= len(cells):
            continue
        booked_txt = cells[mni_i + 4]
        if booked_txt != ex["book_text"]:
            continue  # same name, different booking
        charges, codes, texts, bonds = [], [], [], []
        i = 0
        while i < mni_i:
            c = cells[i]
            if re.fullmatch(r"CHRG\d+", c) and i + 2 < mni_i:
                desc = cells[i + 2].upper().strip()
                if desc:
                    charges.append(desc[:140])
                    texts.append(desc)
                i += 3
                continue
            if re.fullmatch(r"CASE\d+", c) and i + 4 < mni_i:
                codes.append(cells[i + 2])
                bonds.append(cells[i + 3])
                texts.append(cells[i + 4])
                i += 5
                continue
            i += 1
        codes.append(cells[mni_i + 9] if mni_i + 9 < len(cells) else "")
        ex["display_id"] = cells[mni_i]
        if charges:
            item["charges"], item["charge_note"] = charges, None
        bond = bond_sum(bonds)
        base = f"In Custody / Bond {bond}" if bond else "In Custody"
        item["status"] = with_hold(base, _alachua_code_note(codes + [ex.get("agency", "")], texts))
        m = re.search(r'src="([^"]*ASOInmateImageHandler\.aspx\?PicNo=[^"]+)"', blk)
        if m:
            ex["photo_url"] = urllib.parse.urljoin(ALACHUA_BASE + "/", unescape(m.group(1)))
            download_photo(item)
        return


def fetch_alachua(now: datetime, hours: int, known: set[str]) -> list[dict[str, Any]]:
    html = get_text(ALACHUA_LIST, headers=HDRS, timeout=90)
    if "GridView1" not in html:
        raise CountyError("Alachua inmate list markup not found")
    items: dict[str, dict[str, Any]] = {}
    for tr in re.findall(r"(?s)<tr>(.*?)</tr>", html):
        cells = re.findall(r"(?s)<td>(.*?)</td>", tr)
        if len(cells) != 9:
            continue
        href = re.search(r'href="([^"]+ASOInmateLookup\.aspx[^"]*)"', cells[0])
        full, book_text, sex, age, agency = txt(cells[2]), txt(cells[3]), txt(cells[5]), txt(cells[6]), txt(cells[8])
        booked = parse_dt(book_text, ("%m/%d/%Y %H:%M",), EASTERN)  # cells[4] (race) and cells[7] (housing POD) are never read
        if not href or not full or not in_window(booked, now, hours):
            continue
        rid = "A" + sid(full, book_text)
        if rid in items:
            continue
        detail_url = unescape(href.group(1)).replace(" ", "%20")
        items[rid] = make_item(
            county="alachua_fl", county_label=ALACHUA_LABEL, source_label=ALACHUA_SOURCE, raw_id=rid,
            name=normalize_name(full), age=int_age(age), sex=sex_key(sex), booked=booked, booked_text=None,
            status=with_hold("In Custody", _alachua_code_note([agency], [])), charges=[],
            charge_note="Charges not yet posted", hydrate=_alachua_hydrate,
            extra={"detail_url": detail_url, "book_text": book_text, "agency": agency,
                   "display_id": f"{booked.strftime('%Y%m%d')}-{rid[1:7].upper()}"},
        )
    return sorted(items.values(), key=lambda i: i["booked"], reverse=True)


# --------------------------------------------------------------------------- registry

FETCHERS: dict[str, Callable[..., list[dict[str, Any]]]] = {}
for _s, _l, _b, _tz, _p in NW_TABLE:
    FETCHERS[_s] = make_newworld_fetcher(_s, _l, _b, _tz, f"{_l.split(',')[0]} Sheriff Inmate Inquiry", flag_holds=True)
FETCHERS.update({_s: _rp_fetcher(_s, _l, _b, "v1") for _s, _l, _b in RP_TABLE})
FETCHERS.update({_s: _p2c_fetcher(_s, _l, _b, detail=_s not in P2C_NO_DETAIL) for _s, _l, _b in P2C_TABLE})
FETCHERS["alachua_fl"] = fetch_alachua

NEW_COUNTIES = list(FETCHERS)
TIMEOUTS = {slug: 100 for slug in FETCHERS}
TIMEOUTS.update({s: 150 for s, _l, _b in P2C_TABLE})  # list + up to P2C_DETAIL_BUDGET_SEC of postbacks happen in hydrate, not here
TIMEOUTS["alachua_fl"] = 120  # ~580 KB list page

INFO: dict[str, dict[str, str]] = {}
for _s, _l, _b, _tz, _p in NW_TABLE:
    INFO[_s] = {"label": _l, "source": f"{_l.split(',')[0]} Sheriff Inmate Inquiry", "photos": _p, "age": "age field"}
for _s, _l, _b in RP_TABLE:
    INFO[_s] = {"label": _l, "source": f"{_l.split(',')[0]} Sheriff Inmate Roster", "photos": "mugshot when posted, else placeholder", "age": "when listed"}
for _s, _l, _b in P2C_TABLE:
    INFO[_s] = {"label": _l, "source": f"{_l.split(',')[0]} Sheriff P2C Inmate Inquiry",
                "photos": "placeholder only" if _s in P2C_NO_DETAIL else "mugshot (session JPEG)", "age": "age field (date only)"}
INFO["alachua_fl"] = {"label": ALACHUA_LABEL, "source": ALACHUA_SOURCE, "photos": "mugshot (JPEG handler)", "age": "age field"}
