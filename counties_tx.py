#!/usr/bin/env python3
"""Fetchers for County Scout's 12 Texas counties (BM-5).

Self-contained: the roster.php / Zuercher / P2C / Midland / Jefferson parsing was adapted from
/workspace/county-scout/adapters and samples (copied in; no runtime dependency). Bell's missing
Let's Encrypt intermediate is shipped in ./certs (verification stays strict).

Privacy: DOB, home address, attorney, race, height/weight are never stored or printed.
Midland's page shows Address + Attorney rows: they are never parsed. Sex is internal only (placeholder).
All Texas times are Central (CT label).
"""

from __future__ import annotations

import base64
import hashlib
import json
import re
import subprocess
import tempfile
import threading
import time
import urllib.parse
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable

from counties import CountyError, http_json, http_request, image_b64_from_bytes, make_item, money, normalize_name, sex_key
from counties_more import (
    BROWSER_UA, CENTRAL, cookie_opener, date_in_window, date_only_text, download_photo, get_text, in_window,
    int_age, make_newworld_fetcher, parse_d, parse_dt, txt,
)

HERE = Path(__file__).resolve().parent
HOLD_RX = re.compile(r"\b(ICE|IMMIGRATION|U\.?S\.? ?MARSHALS?|USMS|FEDERAL|BORDER PATROL|DHS|HOMELAND SECURITY|DETAINER|PAROLE|CDCR)\b", re.I)


def sid(*parts: str) -> str:
    return hashlib.sha1("|".join(p.upper().strip() for p in parts).encode()).hexdigest()[:10]


def sort_iso(d) -> str:
    return datetime(d.year, d.month, d.day, tzinfo=CENTRAL).isoformat()


def hold_note(text: str) -> str | None:
    found = []
    for m in HOLD_RX.finditer(text or ""):
        k = m.group(1).upper().replace(".", "").replace(" ", "")
        k = {"USMARSHAL": "USMS", "USMARSHALS": "USMS", "IMMIGRATION": "ICE", "HOMELANDSECURITY": "DHS"}.get(k, k)
        if k not in found:
            found.append(k)
    return "⚠️ Hold: " + "/".join(found[:3]) if found else None


# --------------------------------------------------------------------------- Bell (Tyler New World + extra intermediate CA)

fetch_bell = make_newworld_fetcher(
    "bell", "Bell County, TX", "https://nwweb.bellcounty.texas.gov/NewWorld.InmateInquiry/TX0140000", CENTRAL,
    "Bell County Sheriff Inmate Inquiry", cafile=str(HERE / "certs" / "letsencrypt-int-YR2.pem"),
)


# --------------------------------------------------------------------------- roster.php platform (v1) and inmate-roster (v2)

ROSTER: dict[str, tuple[str, str, str]] = {
    "tom_green": ("Tom Green County, TX", "https://www.tomgreencountysheriff.org", "v2"),
    "burleson": ("Burleson County, TX", "https://www.burlesoncountysherifftx.org", "v2"),
    "kendall": ("Kendall County, TX", "https://www.kendallcountysheriff.com", "v1"),
    "kleberg": ("Kleberg County, TX", "https://www.klebergcoso.org", "v1"),
    "milam": ("Milam County, TX", "https://www.milamcountysherifftx.org", "v1"),
    "terry": ("Terry County, TX", "https://www.terrycountysherifftx.org", "v1"),
}
_RP_LABELS = ["SO #", "Booking #", "Booking Date", "Booking Time", "Release Time", "Charge", "Arrest Agency", "Holding Agency",
              "Age", "Gender", "Race", "Arresting Agency", "Charges", "Bond", "Release Date", "Released"]


def _rp_txt(s: str) -> str:
    return re.sub(r"\s+", " ", txt(re.sub(r"<br\s*/?>", " | ", s)) if False else
                  re.sub(r"\s+", " ", __import__("html").unescape(re.sub(r"<[^>]+>", " ", re.sub(r"<br\s*/?>", " | ", s))))).strip(" |")


def rp_parse_v1(html: str, base: str) -> list[dict[str, Any]]:
    out = []
    for card in re.split(r'<div class="(?:column medium-6 )?inmate_div">', html)[1:]:
        card = re.split(r"<hr>|<!-- end inmate", card)[0]
        r: dict[str, Any] = {}
        m = re.search(r"<img src=['\"]([^'\"]+)['\"][^>]*alt=['\"]Mugshot", card)
        r["image_url"] = urllib.parse.urljoin(base + "/", m.group(1)) if m else None
        t = _rp_txt(re.sub(r'\s(?:aria-label|title|alt)="[^"]*"', "", card))
        pos = sorted((t.find(l + ":"), l) for l in _RP_LABELS if t.find(l + ":") >= 0)
        r["name"] = t[: pos[0][0]].strip(" |") if pos else t[:60]
        for i, (p0, l) in enumerate(pos):
            end = pos[i + 1][0] if i + 1 < len(pos) else len(t)
            r[l.lower().replace(" #", "_num").replace(" ", "_")] = t[p0 + len(l) + 1: end].replace("View Profile", "").strip(" |>")
        for k in ("charges", "charge"):
            if isinstance(r.get(k), str):
                r["charges"] = [c.strip() for c in r.pop(k).split("|") if c.strip()]
        if isinstance(r.get("bond"), str):
            r["bond"] = [b.strip() for b in r["bond"].split("|") if b.strip()]
        for drop in ("race",):
            r.pop(drop, None)
        if r.get("booking_num"):
            out.append(r)
    return out


def rp_parse_v2(html: str) -> list[dict[str, Any]]:
    out = []
    for card in re.split(r'<div class="col-lg-6">\s*<div class="row">', html)[1:]:
        r: dict[str, Any] = {}
        m = re.search(r'<div class="col-lg-4 inmate_mugshot[^"]*">\s*<img[^>]*src="([^"]+)"', card)
        r["image_url"] = __import__("html").unescape(m.group(1)) if m else None
        m = re.search(r'class="roster_name">(.*?)</div>', card, re.S)
        r["name"] = _rp_txt(m.group(1)) if m else None
        for k, v in re.findall(r'(?s)<div class="inmate_data_bold"><strong>(.*?)</strong></div>\s*<div class="inmate_data_content">(.*?)</div>', card):
            k = _rp_txt(k).rstrip(":").strip().lower().replace(" #", "_num").replace(" ", "_")
            if not re.search(r"dob|birth|address|height|weight|race|attorney", k):
                r[k] = _rp_txt(v)
        for key in ("charges", "charge"):
            if key in r:
                r["charges"] = [c.strip() for c in re.split(r"\s*\|\s*", r.pop(key)) if c.strip()]
        if r.get("name") and r.get("booking_num"):
            out.append(r)
    return out


def _rp_bond(bond: Any) -> str | None:
    vals = bond if isinstance(bond, list) else [bond] if bond else []
    total, texts = 0.0, []
    for v in vals:
        nums = re.findall(r"\$?\s*([\d,]+\.\d{2})", str(v))
        if nums:
            total += sum(float(n.replace(",", "")) for n in nums)
        elif str(v).strip():
            t = str(v).split(" - ")[0].strip()
            if t and t not in texts:
                texts.append(t)
    if total > 0:
        return money(total)
    return texts[0].title() if texts else None


def _roster_fetcher(slug: str) -> Callable[..., list[dict[str, Any]]]:
    label, base, variant = ROSTER[slug]
    source = f"{label.split(',')[0]} Sheriff Inmate Roster"

    def fetch(now: datetime, hours: int, known: set[str]) -> list[dict[str, Any]]:
        recs: list[dict[str, Any]] = []
        for page in (1, 2):  # 20 newest per page; page 2 only if page 1 is entirely new + in window
            if variant == "v2":
                html = get_text(f"{base}/inmate-roster/filters/current/booking_time=desc/{page}", timeout=40)
                if page == 1 and "roster_name" not in html:
                    raise CountyError("inmate-roster markup not found")
                got = rp_parse_v2(html)
            else:
                html = get_text(f"{base}/roster.php" + (f"?&grp={page * 20}" if page > 1 else ""), timeout=40)
                if page == 1 and "inmate_div" not in html:
                    raise CountyError("roster.php markup not found")
                got = rp_parse_v1(html, base)
            recs += got
            if not got or any(r.get("booking_num") in known for r in got):
                break
            last = got[-1].get("booking_time") or got[-1].get("booking_date") or ""
            lb = parse_dt(last, ("%m-%d-%Y %I:%M %p", "%m-%d-%Y - %I:%M %p"), CENTRAL)
            if lb is None or not in_window(lb, now, hours):
                break
        items, seen_ids = [], set()
        for r in recs:
            bno = str(r.get("booking_num") or "").strip()
            when = r.get("booking_time") or r.get("booking_date") or ""
            if r.get("booking_date") and r.get("booking_time") and not re.search(r"\d{1,2}:\d{2}", r["booking_date"]):
                when = f"{r['booking_date']} {r['booking_time']}"
            booked = parse_dt(when, ("%m-%d-%Y %I:%M %p", "%m-%d-%Y - %I:%M %p", "%m/%d/%Y %I:%M %p", "%m/%d/%Y - %I:%M %p"), CENTRAL)
            if not bno or bno in seen_ids or not in_window(booked, now, hours):
                continue
            seen_ids.add(bno)
            charges = [re.sub(r"^\d{6,}\s+", "", c).upper() for c in r.get("charges", []) if c]
            img = r.get("image_url") or ""
            photo = img if img.startswith("http") and not re.search(r"pna\.gif|no[-_]?photo|placeholder", img, re.I) else None
            bond = _rp_bond(r.get("bond"))
            items.append(make_item(
                county=slug, county_label=label, source_label=source, raw_id=bno,
                name=normalize_name(r.get("name")), age=int_age(r.get("age")), sex=sex_key(r.get("gender")),
                booked=booked, booked_text=None, status=f"In Custody / Bond {bond}" if bond else "In Custody",
                charges=charges, charge_note=None if charges else "Charges not yet posted",
                hydrate=download_photo, extra={"photo_url": photo},
            ))
        return sorted(items, key=lambda i: i["booked"], reverse=True)

    return fetch


# --------------------------------------------------------------------------- Zuercher portals (Washington, Upshur)

ZUERCHER = {
    "washington": ("Washington County, TX", "https://washington-911-tx.zuercherportal.com"),
    "upshur": ("Upshur County, TX", "https://upshur-so-tx.zuercherportal.com"),
    "eddy": ("Eddy County, NM", "https://eddy-dc-nm.zuercherportal.com"),
    "sutter": ("Sutter County, CA", "https://sutter-so-ca.zuercherportal.com"),  # used by counties_wc (not in FETCHERS here)
}


def _zp_parts(hold_reasons: str) -> list[dict[str, Any]]:
    out = []
    for part in re.split(r"<br\s*/?>", hold_reasons or ""):
        part = __import__("html").unescape(part).strip()
        if not part:
            continue
        m = re.search(r"Charge:\s*(.*?)(?:;\s*Arrest Date|;\s*Bond|;|$)", part)
        charge = m.group(1).strip() if m else part.split(";")[0].strip()
        b = re.search(r"Bond - ([^;]*)", part)
        ad = re.search(r"Arrest Date ([\d/]+)", part)
        out.append({"charge": charge, "bond": b.group(1).strip() if b else None, "arrest_date": ad.group(1) if ad else None,
                    "is_hold": part.lower().startswith(("additional hold", "wanted by", "hold for")), "raw": part})
    return out


def _zp_charge_text(c: str) -> str:
    """'Felony - Criminal warrant W1 (PC 42.072(b) - STALKING)' -> 'STALKING'."""
    desc = re.sub(r"^(Felony|Misdemeanor)\s*-\s*", "", c.strip())
    i = c.find("(")
    if i >= 0:
        inner = c[i + 1:]
        inner = inner[:-1] if inner.endswith(")") else inner
        if " - " in inner:
            desc = inner.split(" - ", 1)[1]
    desc = re.sub(r"\s*-\s*\d{6,}\s*$", "", re.sub(r"\s+", " ", desc)).strip()
    desc = re.sub(r"^[A-Z]{2,4}\s+[\w.()]+\s+-\s+", "", desc)  # leading statute, e.g. 'TC 521.457 - '
    if desc.count("(") > desc.count(")"):
        desc += ")"
    return desc.upper()[:140]


ICE_RX = re.compile(r"(\bICE\b|IMMIGRATION|CUSTOMS|\bDHS\b|HOMELAND SECURITY|BORDER PATROL|\bERO\b)", re.I)
# 'United States Marshall Service' / 'US MARSHALS' / 'FEDERAL MARSHALS' / USMS / DUSM — but NOT 'Marshall County Sheriff'
USMS_RX = re.compile(r"((\bU\.?\s?S\.?\s+|UNITED STATES\s+|FEDERAL\s+)MARSHALL?S?\b|\bUSMS\b|\bDUSM\b)", re.I)


def zp_age(v: Any) -> int | None:
    """'dob' is an AGE on most Zuercher portals but a real DOB (YYYY-MM-DD) on some: convert to age, never keep/print the date."""
    if v in (None, ""):
        return None
    if isinstance(v, int):
        return v if 0 < v < 120 else None
    s = str(v).strip()
    m = re.match(r"(\d{4})-(\d{2})-(\d{2})", s)
    if m:
        y, mo, d = map(int, m.groups())
        t = datetime.now()
        a = t.year - y - ((t.month, t.day) < (mo, d))
        return a if 0 < a < 120 else None
    return int(s) if s.isdigit() and 0 < int(s) < 120 else None


def zp_hold_note(held_for: str, parts: list[dict[str, Any]]) -> str | None:
    """Concise hold note. ICE / USMS / FEDERAL are flagged separately (agency field + hold lines; marshal/immigration wording
    anywhere), DETAINER/CDCR anywhere, PAROLE only when it is a hold line (not a 'parole violation' charge)."""
    hold_txt = " ".join([held_for or ""] + [p["raw"] for p in parts if p["is_hold"]])
    whole = " ".join([held_for or ""] + [p["raw"] for p in parts])
    found = []
    if ICE_RX.search(hold_txt) or re.search(r"IMMIGRATION|CUSTOMS ENFORCEMENT|BORDER PATROL|HOMELAND SECURITY|\bDHS\b", whole, re.I):
        found.append("ICE")
    if USMS_RX.search(whole):
        found.append("USMS")
    if re.search(r"\bFEDERAL\b", hold_txt, re.I) and "USMS" not in found:
        found.append("FEDERAL")
    if re.search(r"\bDETAINER\b", whole, re.I):
        found.append("DETAINER")
    if re.search(r"\bCDCR\b", whole, re.I):
        found.append("CDCR")
    if re.search(r"\bPAROLE\b", hold_txt, re.I):
        found.append("PAROLE")
    if found:
        return "⚠️ Hold: " + "/".join(found[:3])
    return "⚠️ Hold on file" if any(p["is_hold"] for p in parts) else None


def _zuercher_pages(base: str, now: datetime, hours: int, page: int = 250, max_pages: int = 6) -> list[dict[str, Any]]:
    """Newest-first pages; stop once a page holds no in-window arrest dates but does hold older ones (undated rows can be interleaved)."""
    out: list[dict[str, Any]] = []
    stamp = datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%S.000Z")
    for n in range(max_pages):
        body = {"name": "", "race": "all", "sex": "all", "cell_block": "all", "held_for_agency": "any", "in_custody": stamp,
                "paging": {"count": page, "start": n * page}, "sorting": {"sort_by_column_tag": "arrest_date", "sort_descending": True}}
        d = http_json(base + "/api/portal/inmates/load", data=json.dumps(body).encode(),
                      headers={"Content-Type": "application/json", "Accept": "application/json"}, timeout=20)
        recs = d.get("records") if isinstance(d, dict) else None
        if not isinstance(recs, list):
            raise CountyError("unexpected Zuercher payload")
        out.extend(recs)
        total = int(d.get("total_record_count") or 0)
        if len(recs) < page or (total and len(out) >= total):
            break
        dates = [parse_d(str(r.get("arrest_date") or "")[:10], ("%Y-%m-%d", "%m/%d/%Y")) for r in recs]
        dates = [x for x in dates if x]
        if dates and not any(date_in_window(x, now, hours) for x in dates):
            break
    return out


def _zuercher_fetcher(slug: str, label: str | None = None, base: str | None = None, first_seen: bool = False) -> Callable[..., list[dict[str, Any]]]:
    """first_seen=True: portals whose rows often have no arrest date. An undated row is only emitted as a booking when it is NEW to
    the monitor (id not in `known`) — the county's first run auto-seeds, so only rows that appear later are ever posted — and is
    labelled 'first listed' rather than given an invented booking date."""
    if label is None or base is None:
        label, base = ZUERCHER[slug]

    def fetch(now: datetime, hours: int, known: set[str]) -> list[dict[str, Any]]:
        recs = _zuercher_pages(base, now, hours)
        items = []
        for r in recs:
            parts = _zp_parts(r.get("hold_reasons") or "")
            ad = parse_d(str(r.get("arrest_date") or "")[:10], ("%Y-%m-%d", "%m/%d/%Y"))
            if ad is None:  # fall back to the newest per-charge arrest date
                ds = [parse_d(p["arrest_date"]) for p in parts if p.get("arrest_date")]
                ds = [x for x in ds if x]
                ad = max(ds) if ds else None
            name = str(r.get("name") or "").strip()
            first_charge = next((p["charge"] for p in parts if not p["is_hold"]), "")
            undated = ad is None
            if undated:
                if not first_seen or not name:
                    continue
                rid = sid(name, "nodate", first_charge)
                if rid in known:
                    continue  # already announced/seeded; only rows new to the monitor can be new bookings
            else:
                if not date_in_window(ad, now, hours):
                    continue
                rid = sid(name, ad.isoformat(), first_charge)
            charges = []
            for p in parts:
                if p["is_hold"]:
                    continue
                b = money(re.sub(r"[^\d.]", "", (p.get("bond") or "").split(",")[-1])) if p.get("bond") and "$" in p["bond"] else None
                charges.append(_zp_charge_text(p["charge"]) + (f" — Bond {b}" if b else ""))
            note = zp_hold_note(r.get("held_for_agency") or "", parts)
            status = "Released" if r.get("release_date") else "In Custody"
            if note:
                status += f" · {note}"
            img = None
            if r.get("mugshot"):
                try:
                    img = image_b64_from_bytes(base64.b64decode(r["mugshot"]))
                except Exception:  # noqa: BLE001
                    img = None
            if undated:
                when = f"{now.strftime('%a, %b %-d, %Y')} · first listed (booking date not published)"
                extra = {"display_id": f"{now.strftime('%Y%m%d')}-{rid[:6].upper()}", "sort_dt": now.isoformat()}
            else:
                when = date_only_text(ad)
                extra = {"display_id": f"{ad.strftime('%Y%m%d')}-{rid[:6].upper()}", "sort_dt": sort_iso(ad)}
            items.append(make_item(
                county=slug, county_label=label, source_label=f"{label.split(',')[0]} Sheriff Inmate Portal",
                raw_id=rid, name=normalize_name(re.sub(r"\s*\b\d{5,}\b", "", name)), age=zp_age(r.get("dob")),  # never keeps the DOB itself
                sex=sex_key(r.get("sex")), booked=None, booked_text=when, status=status,
                charges=charges, charge_note=None if charges else "Charges not listed", image_b64=img, extra=extra,
            ))
        return items

    return fetch


# --------------------------------------------------------------------------- Midland (custom HTML, address/attorney never parsed)

MIDLAND_URL = "https://www2.co.midland.tx.us/apps/inmates/list/"


def fetch_midland(now: datetime, hours: int, known: set[str]) -> list[dict[str, Any]]:
    html = get_text(MIDLAND_URL, timeout=60)
    if "Current detainees as of" not in html:
        raise CountyError("Midland detainee list not found")
    items = []
    for blk in re.split(r"Name:\s*<b>", html)[1:]:
        name = txt(blk.split("</b>", 1)[0])
        rows = []
        for tr in re.findall(r"<tr[^>]*>\s*(<td align=\"center\" width=\"35%\">.*?)</tr>", blk, re.S):
            cells = [txt(c) for c in re.findall(r"<td[^>]*>(.*?)</td>", tr, re.S)]
            if len(cells) >= 7:
                rows.append({"offense": cells[0], "cls": cells[1], "warrant": cells[4], "arrest_date": parse_d(cells[5], ("%m/%d/%y", "%m/%d/%Y")), "bond": cells[6]})
        dated = [r for r in rows if r["arrest_date"]]
        if not name or not dated:
            continue
        latest = max(r["arrest_date"] for r in dated)
        if not date_in_window(latest, now, hours):
            continue
        current = [r for r in dated if r["arrest_date"] == latest]
        holds = [r for r in current if r["offense"].upper().startswith("HOLD")]
        charges = []
        for r in current:
            if r in holds:
                continue
            b = money(r["bond"])
            charges.append(r["offense"].upper() + (f" ({r['cls']})" if r["cls"] else "") + (f" — Bond {b}" if b else ""))
        rid = sid(name, latest.isoformat(), (current[0]["warrant"] if current else ""))
        status = "In Custody"
        note = hold_note(" ".join(r["offense"] for r in holds)) if holds else None
        if holds and not note:
            note = "⚠️ Hold: " + holds[0]["offense"].upper().replace("HOLD FOR ", "")[:30]
        if note:
            status += f" · {note}"
        items.append(make_item(
            county="midland", county_label="Midland County, TX", source_label="Midland County Sheriff Current Detainees",
            raw_id=rid, name=normalize_name(name), age=None, sex="unknown", booked=None, booked_text=date_only_text(latest),
            status=status, charges=charges, charge_note=None if charges else "Charges not listed",
            extra={"display_id": f"{latest.strftime('%Y%m%d')}-{rid[:6].upper()}", "sort_dt": sort_iso(latest)},
        ))
    return items


# --------------------------------------------------------------------------- Jefferson (daily 24h arrests PDF)

JEFF_PDF = "https://jeffersoncountytx.gov/blobs/Sheriff/content/documents/inmate/CURRENTARRESTS.PDF"
_JEFF_START = re.compile(r"^(?P<name>\S.*?)\s+(?P<race>Black|White|Hispanic|Asian|Unknown|Other|American Indian|Indian|Pacific Islander|Native \w+)\s+"
                         r"(?P<dt>\d{2}/\d{2}/\d{4} \d{1,2}:\d{2})\s*(?P<agency>.*)$")
_DEGREE = re.compile(r"^(F[1-3S]?|SJF|CF|M[A-C]|MT|CO|FS|F|M|J)$")


def parse_jefferson(text: str) -> list[dict[str, Any]]:
    recs: list[dict[str, Any]] = []
    cur: dict[str, Any] | None = None
    for line in text.splitlines():
        if not line.strip() or line.startswith(("Name ", "Age ")) or "Jail Arrests For Past" in line or "Subjects Booked" in line:
            continue
        m = _JEFF_START.match(line)
        if m:
            cur = {"name": m.group("name").strip(), "dt": m.group("dt"), "agency": m.group("agency").strip(),
                   "age": None, "sex": "", "charges": []}
            recs.append(cur)
            continue
        if cur is None:
            continue
        left = line[:25].strip()
        mid = line[25:34].strip()
        right = line[34:].rstrip()
        if left:
            if left.isdigit():
                cur["age"] = int(left)
            elif re.match(r"^[A-Za-z' .-]+$", left) and len(left) < 25:
                cur["name"] += " " + left
        if mid in ("Male", "Female"):
            cur["sex"] = mid
        if right.strip():
            pieces = [p for p in re.split(r"\s{2,}", right.strip()) if p]
            if not pieces:
                continue
            degree = pieces[-1] if len(pieces) > 1 and _DEGREE.match(pieces[-1]) else None
            desc = pieces[0]
            if degree or not cur["charges"]:
                cur["charges"].append({"desc": desc, "degree": degree or ""})
            else:
                cur["charges"][-1]["desc"] += " " + desc
    return recs


def fetch_jefferson(now: datetime, hours: int, known: set[str]) -> list[dict[str, Any]]:
    try:
        body, _ = http_request(JEFF_PDF, timeout=45)
    except CountyError as exc:
        if re.search(r"HTTP 40[34]", str(exc)):
            return []  # not published yet today: empty, not an error
        raise
    if not body.startswith(b"%PDF"):
        return []
    with tempfile.NamedTemporaryFile(suffix=".pdf") as f:
        f.write(body)
        f.flush()
        try:
            out = subprocess.run(["pdftotext", "-layout", f.name, "-"], capture_output=True, text=True, timeout=30)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise CountyError(f"pdftotext failed: {exc}") from exc
    items = []
    for r in parse_jefferson(out.stdout):
        booked = parse_dt(r["dt"], ("%m/%d/%Y %H:%M",), CENTRAL)
        if not in_window(booked, now, hours):
            continue
        charges = [c["desc"].upper() + (f" ({c['degree']})" if c["degree"] else "") for c in r["charges"] if c["desc"].strip()]
        agency = re.sub(r"\s+", " ", r["agency"]).strip()
        items.append(make_item(
            county="jefferson", county_label="Jefferson County, TX", source_label="Jefferson County Sheriff 24-Hour Arrests",
            raw_id=sid(r["name"], r["dt"]), name=normalize_name(r["name"]), age=int_age(r["age"]), sex=sex_key(r["sex"]),
            booked=booked, booked_text=None, status=f"Booked · {agency.title()}" if agency else "Booked",
            charges=charges, charge_note=None if charges else "Charges not listed",
            extra={"display_id": f"{booked.strftime('%Y%m%d')}-{sid(r['name'], r['dt'])[:6].upper()}"},
        ))
    return sorted(items, key=lambda i: i["booked"], reverse=True)


# --------------------------------------------------------------------------- Galveston (CentralSquare P2C)

GALV_BASE = "https://p2c.galvestoncountytx.gov"
GALV_ROWS = 100  # newest-first slice only (~27 bookings per 48h), not the ~650-person custody dump
GALV_DETAIL_BUDGET_SEC = 60  # total per run for detail+mugshot fetches; beyond it posts use list data + placeholder
_galv_lock = threading.Lock()
_galv_state = {"started": None}


def _galv_hydrate(item: dict[str, Any]) -> None:
    ex = item["extra"]
    op = ex.get("_opener")
    with _galv_lock:  # the P2C session is stateful: one detail postback at a time
        if _galv_state["started"] is None:
            _galv_state["started"] = time.monotonic()
        if time.monotonic() - _galv_state["started"] > GALV_DETAIL_BUDGET_SEC:
            return
        page = get_text(GALV_BASE + "/jailinmates.aspx", opener=op, headers={"User-Agent": BROWSER_UA}, timeout=45)
        f = {n: __import__("html").unescape(v) for n, v in re.findall(r'<input type="hidden" name="([^"]+)" id="[^"]*" value="([^"]*)"', page)}
        hf = re.search(r'name="([^"]*hfRecordIndex)"', page)
        btn = re.search(r'name="([^"]*btnInmateDetail)"', page)
        if not hf or not btn:
            return
        f[hf.group(1)] = str(ex["my_num"])
        f[btn.group(1)] = ""
        dh = get_text(GALV_BASE + "/jailinmates.aspx", data=urllib.parse.urlencode(f).encode(), opener=op,
                      headers={"User-Agent": BROWSER_UA, "Referer": GALV_BASE + "/jailinmates.aspx",
                               "Content-Type": "application/x-www-form-urlencoded"}, timeout=60)
        nm = re.search(r'(?s)<span[^>]*id="[^"]*lblName"[^>]*>(.*?)</span>', dh)
        if not nm or normalize_name(txt(nm.group(1))) != item["name"]:
            item["detail_mismatch"] = True  # row index moved; keep list data, no photo
            return
        charges = []
        for t in re.findall(r"(?s)<table.*?</table>", dh):
            rows = [[txt(c) for c in re.findall(r"(?s)<t[hd][^>]*>(.*?)</t[hd]>", tr)] for tr in re.findall(r"(?s)<tr[^>]*>(.*?)</tr>", t)]
            rows = [r for r in rows if any(r)]
            if rows and rows[0][:1] == ["Charge"]:
                hdr = rows[0]
                for r in rows[1:]:
                    d = dict(zip(hdr, r))
                    if d.get("Charge"):
                        b = money(d.get("Bond Amount"))
                        charges.append(d["Charge"].upper() + (f" — Bond {b}" if b else ""))
        if charges:
            item["charges"], item["charge_note"] = charges, None
        try:
            img, _ = http_request(GALV_BASE + "/Mug.aspx", opener=op,
                                  headers={"User-Agent": BROWSER_UA, "Accept": "image/*", "Referer": GALV_BASE + "/InmateDetail.aspx"}, timeout=30)
            item["image_b64"] = image_b64_from_bytes(img)
        except Exception as exc:  # noqa: BLE001 — placeholder fallback
            item["photo_error"] = str(exc)


def fetch_galveston(now: datetime, hours: int, known: set[str]) -> list[dict[str, Any]]:
    _galv_state["started"] = None
    op = cookie_opener()
    get_text(GALV_BASE + "/jailinmates.aspx", opener=op, headers={"User-Agent": BROWSER_UA}, timeout=60)
    body = urllib.parse.urlencode({"t": "ii", "_search": "false", "nd": int(time.time() * 1000), "rows": GALV_ROWS, "page": 1,
                                   "sidx": "date_arr", "sord": "desc"}).encode()
    d = http_json(GALV_BASE + "/jqHandler.ashx?op=s", data=body, opener=op, timeout=90,
                  headers={"User-Agent": BROWSER_UA, "X-Requested-With": "XMLHttpRequest", "Referer": GALV_BASE + "/jailinmates.aspx",
                           "Content-Type": "application/x-www-form-urlencoded"})
    rows = d.get("rows") if isinstance(d, dict) else None
    if not isinstance(rows, list):
        raise CountyError("unexpected Galveston jqGrid payload")
    items: dict[str, dict[str, Any]] = {}
    for r in rows:
        booked = parse_dt(str(r.get("date_arr") or ""), ("%m/%d/%Y %I:%M:%S %p", "%m/%d/%Y %I:%M %p"), CENTRAL)
        bid = str(r.get("book_id") or "").strip()
        if not bid or not in_window(booked, now, hours):
            continue
        name = re.sub(r"\s*\([^)]*\)\s*$", "", str(r.get("disp_name") or "")).strip()
        ch = str(r.get("chrgdesc") or r.get("disp_charge") or "").strip().upper()
        if bid in items:
            if ch and ch not in items[bid]["charges"]:
                items[bid]["charges"].append(ch)
            continue
        items[bid] = make_item(
            county="galveston", county_label="Galveston County, TX", source_label="Galveston County Sheriff P2C Inmate Inquiry",
            raw_id=bid, name=normalize_name(name), age=int_age(r.get("age")), sex=sex_key(r.get("sex")),
            booked=booked, booked_text=None, status="In Custody", charges=[ch] if ch else [],
            charge_note=None if ch else "Charges not yet posted", hydrate=_galv_hydrate,
            extra={"my_num": r.get("my_num"), "_opener": op, "photo_url": GALV_BASE + "/Mug.aspx"},  # fetched in _galv_hydrate
        )
    return sorted(items.values(), key=lambda i: i["booked"], reverse=True)


# --------------------------------------------------------------------------- registry

FETCHERS: dict[str, Callable[..., list[dict[str, Any]]]] = {
    "bell": fetch_bell, "galveston": fetch_galveston, "midland": fetch_midland, "jefferson": fetch_jefferson,
    "washington": _zuercher_fetcher("washington"), "upshur": _zuercher_fetcher("upshur"),
}
FETCHERS.update({s: _roster_fetcher(s) for s in ROSTER})
NEW_COUNTIES = list(FETCHERS)
TIMEOUTS = {"galveston": 60, "jefferson": 90, "midland": 90}  # Galveston P2C is sometimes 60-90s cold; skip that run rather than stall

INFO: dict[str, dict[str, str]] = {
    "bell": {"label": "Bell County, TX", "source": "Bell County Sheriff Inmate Inquiry", "photos": "mugshot (JPEG)", "age": "age field"},
    "galveston": {"label": "Galveston County, TX", "source": "Galveston County Sheriff P2C Inmate Inquiry", "photos": "mugshot (session JPEG)", "age": "age field"},
    "midland": {"label": "Midland County, TX", "source": "Midland County Sheriff Current Detainees", "photos": "placeholder only", "age": "not published (date only)"},
    "jefferson": {"label": "Jefferson County, TX", "source": "Jefferson County Sheriff 24-Hour Arrests", "photos": "placeholder only", "age": "age field"},
    "washington": {"label": "Washington County, TX", "source": "Washington County Sheriff Inmate Portal", "photos": "mugshot (inline JPEG)", "age": "age field (date only)"},
    "upshur": {"label": "Upshur County, TX", "source": "Upshur County Sheriff Inmate Portal", "photos": "mugshot (inline JPEG)", "age": "age field (date only)"},
}
for _s, (_label, _base, _v) in ROSTER.items():
    INFO[_s] = {"label": _label, "source": f"{_label.split(',')[0]} Sheriff Inmate Roster", "photos": "mugshot (JPEG)", "age": "when listed"}
