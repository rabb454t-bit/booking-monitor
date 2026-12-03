#!/usr/bin/env python3
"""Fetchers for County Scout's 19 West Coast counties (BM-6): OR 8, WA 9, CA 2.

Self-contained: parsers were adapted from /workspace/county-scout/adapters (no runtime dependency).
None of these sources publish mugshots (OR HB 3273; WA/CA feeds have photos off) -> anonymous placeholders;
sex is read only for the placeholder choice. DOB, home/arrest address, race, height/weight, hair/eyes, SID
are never stored or printed. Pacific-time sources label times `PT`.
"""

from __future__ import annotations

import json
import re
import threading
import time
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from html import unescape
from pathlib import Path
from typing import Any, Callable
from zoneinfo import ZoneInfo

from counties import CountyError, http_json, make_item, money, normalize_name, sex_key
from counties_more import (
    BROWSER_UA, cookie_opener, date_in_window, date_only_text, get_text, in_window, int_age, make_newworld_fetcher,
    parse_d, parse_dt,
)
from counties_tx import HOLD_RX, _zuercher_fetcher, hold_note  # noqa: F401

PT = ZoneInfo("America/Los_Angeles")
CACHE = Path(__file__).resolve().parent / "wc_cache" / "stale_ids.json"
_cache_lock = threading.Lock()
STALE_TTL_SEC = 6 * 3600


def txt(h: str | None) -> str:
    h = re.sub(r"(?s)<(style|script|noscript)\b.*?</\1>", " ", h or "")
    return re.sub(r"\s+", " ", unescape(re.sub(r"<[^>]+>", " ", h))).strip()


def trow(row: str) -> list[str]:
    return [txt(c) for c in re.findall(r"(?s)<t[dh][^>]*>(.*?)</t[dh]>", row)]


def trows(h: str) -> list[list[str]]:
    return [trow(r) for r in re.findall(r"(?s)<tr[^>]*>(.*?)</tr>", h)]


def sort_iso(d) -> str:
    return datetime(d.year, d.month, d.day, tzinfo=PT).isoformat()


def bond_text(v: Any) -> str | None:
    s = str(v or "")
    m = re.search(r"\$\s*([\d,]+(?:\.\d+)?)", s) or re.fullmatch(r"\s*([\d,]+(?:\.\d+)?)\s*", s)
    return money(m.group(1)) if m else None


def charge(desc: str, bond: Any = None) -> str:
    desc = re.sub(r"\s+", " ", (desc or "")).strip(" -:;,")
    desc = re.sub(r"^[0-9][\w.()/]*\s*[:-]\s+", "", desc)  # leading statute number
    b = bond_text(bond)
    return (desc.upper()[:140] + (f" — Bond {b}" if b else "")) if desc else ""


def wc_status(base: str, charges: list[str], extra_text: str = "") -> str:
    """Status line plus a concise hold note (USMS / ICE / FEDERAL / CDCR / generic)."""
    blob = re.sub(r"\bPAROLE\b(?! HOLD)", "", " ".join(charges) + " " + extra_text)  # a parole-violation charge is not a hold
    note = hold_note(blob)
    if not note and re.search(r"\bHOLD\b", blob, re.I):
        note = "⚠️ Hold on file"
    return f"{base} · {note}" if note else base


def pt(text: str, *fmts: str) -> datetime | None:
    return parse_dt(text, fmts, PT)


def dated_item(slug, label, source, rid, name, age, sex, d, status, charges, display_id=None):
    return make_item(
        county=slug, county_label=label, source_label=source, raw_id=rid, name=normalize_name(name), age=age, sex=sex,
        booked=None, booked_text=date_only_text(d), status=wc_status(status, charges), charges=charges,
        charge_note=None if charges else "Charges not yet posted",
        extra={"sort_dt": sort_iso(d), **({"display_id": display_id} if display_id else {})},
    )


def timed_item(slug, label, source, rid, name, age, sex, booked, status, charges):
    return make_item(
        county=slug, county_label=label, source_label=source, raw_id=rid, name=normalize_name(name), age=age, sex=sex,
        booked=booked, booked_text=None, status=wc_status(status, charges), charges=charges,
        charge_note=None if charges else "Charges not yet posted",
    )


# --------------------------------------------------------------------------- stale-id cache for "all in custody" rosters

def _load_cache() -> dict[str, dict[str, float]]:
    try:
        return json.loads(CACHE.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}


def stale_ids(slug: str) -> set[str]:
    now = time.time()
    return {k for k, t in _load_cache().get(slug, {}).items() if now - float(t) < STALE_TTL_SEC}


def mark_stale(slug: str, ids: set[str]) -> None:
    if not ids:
        return
    with _cache_lock:
        data = _load_cache()
        now = time.time()
        cur = {k: t for k, t in data.get(slug, {}).items() if now - float(t) < STALE_TTL_SEC}
        cur.update({i: now for i in ids})
        data[slug] = cur
        try:
            CACHE.parent.mkdir(parents=True, exist_ok=True)
            tmp = CACHE.with_suffix(".tmp")
            tmp.write_text(json.dumps(data), encoding="utf-8")
            tmp.replace(CACHE)
        except OSError:
            pass


def scan_details(slug: str, ids: list[str], fn: Callable[[str], Any], *, workers: int = 6, budget: float = 90.0) -> list[Any]:
    """Run fn(id) for ids not in the stale cache; ids whose fn returns None (out of window) become stale."""
    skip = stale_ids(slug)
    todo = [i for i in ids if i not in skip]
    t0 = time.monotonic()
    results: list[Any] = []
    stale: set[str] = set()

    def one(i: str):
        if time.monotonic() - t0 > budget:
            return i, "skip"
        try:
            return i, fn(i)
        except CountyError:
            return i, "skip"

    with ThreadPoolExecutor(max_workers=workers) as pool:
        for i, r in pool.map(one, todo):
            if r == "skip":
                continue
            if r is None:
                stale.add(i)
            else:
                results.append(r)
    mark_stale(slug, stale)
    return results


# --------------------------------------------------------------------------- EIS Web Jail Viewer (Marion OR, Lane OR, Kitsap WA)

EIS = {
    "marion": ("Marion County, OR", "https://jailviewer.co.marion.or.us", "Marion County Sheriff Web Jail Viewer"),
    "lane": ("Lane County, OR", "https://inmateinformation.lanecounty.org", "Lane County Sheriff Web Jail Viewer"),
    "kitsap": ("Kitsap County, WA", "https://incustody.kitsap.gov", "Kitsap County Sheriff Web Jail Viewer"),
}


def _lab(s: str, k: str, stop: str) -> str | None:
    m = re.search(re.escape(k) + r":\s*(.*?)\s*(?:" + stop + r"|$)", s)
    return m.group(1).strip() if m else None


def _eis_fetcher(slug: str) -> Callable[..., list[dict[str, Any]]]:
    label, base, source = EIS[slug]

    def fetch(now: datetime, hours: int, known: set[str]) -> list[dict[str, Any]]:
        op = cookie_opener()
        hdr = {"User-Agent": BROWSER_UA}
        q = base + "/Home/BookingSearchQuery"
        get_text(q, opener=op, headers=hdr, timeout=40)
        frm = (now - timedelta(hours=hours)).strftime("%m/%d/%Y")
        to = now.strftime("%m/%d/%Y")
        nums: list[str] = []
        for page in range(1, 21):
            p = {"LastName": "", "FirstName": "", "BookingFrom": frm, "BookingTo": to, "ValidSearch": ""}
            if page > 1:
                p["page"] = page
            h = get_text(base + "/Home/BookingSearchResult?" + urllib.parse.urlencode(p), opener=op, headers=dict(hdr, Referer=q), timeout=40)
            if page == 1 and "Booking" not in h:
                raise CountyError("EIS result page not recognised")
            found = re.findall(r"View\s*</a>\s*</td>\s*<td[^>]*>\s*(\d{6,})", h) or re.findall(r"View (\d{6,}) ", txt(h))
            new = [n for n in found if n not in nums]
            nums += new
            total = re.search(r"Total Candidates:\s*(\d+)", txt(h))
            if not new or (total and len(nums) >= int(total.group(1))):
                break

        def one(n: str):
            if n in known:
                return None
            s = txt(get_text(f"{base}/Home/BookingSearchDetail?BookingNumber={n}", opener=op,
                             headers=dict(hdr, Referer=base + "/Home/BookingSearchResult"), timeout=40))
            head = re.search(r"Booking Search Detail Booking Search Detail (.*?) (IN CUSTODY|RELEASED|OUT OF CUSTODY)", s)
            bd = parse_d(_lab(s, "Booking Date", "Location|Sched") or "")
            if not head or not date_in_window(bd, now, hours):
                return None
            age = int_age(_lab(s, "Age", "Sex"))
            sx = re.search(r"\bSex:\s*([MF])\b", s)
            charges = []
            for blk in re.split(r" \d+ Violation: ", " " + s.split("Personal Description", 1)[-1])[1:]:
                viol = blk.split(" Level:")[0]
                charges.append(charge(viol, _lab(blk, "Req. Bond Amt", "Req. Cash")))
            charges = [c for c in charges if c]
            custody = "Released" if head.group(2) in ("RELEASED", "OUT OF CUSTODY") else "In Custody"
            return dated_item(slug, label, source, n, head.group(1), age, sex_key(sx.group(1) if sx else ""), bd, custody, charges)

        with ThreadPoolExecutor(max_workers=4) as pool:
            items = [i for i in pool.map(one, nums) if i]
        return items

    return fetch


# --------------------------------------------------------------------------- Whatcom WA (JSON)

def fetch_whatcom(now: datetime, hours: int, known: set[str]) -> list[dict[str, Any]]:
    items: dict[str, dict[str, Any]] = {}
    days = {(now - timedelta(hours=h)).date() for h in range(0, hours + 24, 12)} | {now.date()}
    for d in sorted(days, reverse=True):
        data = http_json("https://apps1.whatcomcounty.us/jaildata/api/bookings.jsp?" + urllib.parse.urlencode({"bookingsDate": d.isoformat()}), timeout=30)
        if not isinstance(data, dict):
            raise CountyError("unexpected Whatcom payload")
        for b in data.get("bookings", []):
            booked = pt(str(b.get("booking_date") or "").split(".")[0], "%Y-%m-%d %H:%M:%S")
            bid = str(b.get("booking_num") or "")
            if not bid or not in_window(booked, now, hours):
                continue
            ch = [charge(o.get("offense_description"), o.get("bail_amount")) for o in b.get("offenses", [])]
            items[bid] = timed_item("whatcom", "Whatcom County, WA", "Whatcom County Sheriff Jail Bookings", bid, b.get("fullname"), None, "unknown",
                                    booked, "Released" if b.get("release_date") else "In Custody", [c for c in ch if c])
    return sorted(items.values(), key=lambda i: i["booked"], reverse=True)


# --------------------------------------------------------------------------- Cowlitz WA (static exports)

COWLITZ = "https://apps.co.cowlitz.wa.us/CCCD/Custody/default/"


def fetch_cowlitz(now: datetime, hours: int, known: set[str]) -> list[dict[str, Any]]:
    bk = [r for r in trows(get_text(COWLITZ + "Bookings.html", timeout=30)) if len(r) == 4 and r[1].isdigit()]
    chg: dict[str, list[str]] = {}
    for r in trows(get_text(COWLITZ + "Charges.html", timeout=40)):
        if len(r) >= 9 and r[0] and r[0] != "Name":
            amt = r[-1] if len(r) >= 11 else ""
            c = charge(r[1], amt)
            if c:
                chg.setdefault(r[0], []).append(c)
    items = []
    for name, num, booked_s, loc in bk:
        booked = pt(booked_s, "%Y-%m-%d %H:%M:%S")
        if not in_window(booked, now, hours):
            continue
        items.append(timed_item("cowlitz", "Cowlitz County, WA", "Cowlitz County Corrections Bookings", num, name, None, "unknown",
                                booked, "Released" if "Released" in loc else "In Custody", chg.get(name, [])))
    return sorted(items, key=lambda i: i["booked"], reverse=True)


# --------------------------------------------------------------------------- WA static roster layout (Lewis, Pacific)

def _static_fetcher(slug: str, label: str, url: str, source: str) -> Callable[..., list[dict[str, Any]]]:
    def fetch(now: datetime, hours: int, known: set[str]) -> list[dict[str, Any]]:
        try:
            html = get_text(url, timeout=30)
        except CountyError as exc:
            if "HTTP 404" in str(exc):
                return []  # recent-bookings page not published / empty
            raise
        recs, cur = [], None
        for r in trows(html):
            if len(r) >= 3 and re.fullmatch(r"\d+", r[1] or "") and re.match(r"\d\d:\d\d:\d\d \d\d/\d\d/\d{4}", r[2] or ""):
                cur = {"id": r[1], "name": r[0], "booked": pt(r[2], "%H:%M:%S %m/%d/%Y"), "charges": []}
                recs.append(cur)
            elif cur and len(r) == 8 and re.match(r"\d\d:\d\d:\d\d", r[0]):
                c = charge(r[7], r[5])
                if c:
                    cur["charges"].append(c)
        items = [timed_item(slug, label, source, r["id"], r["name"], None, "unknown", r["booked"], "In Custody", r["charges"])
                 for r in recs if in_window(r["booked"], now, hours)]
        return sorted(items, key=lambda i: i["booked"], reverse=True)

    return fetch


# --------------------------------------------------------------------------- Yamhill OR

YAMHILL = "https://ext-web.yamhillcounty.gov/AIC/"


def fetch_yamhill(now: datetime, hours: int, known: set[str]) -> list[dict[str, Any]]:
    op = cookie_opener()
    get_text(YAMHILL, opener=op, headers={"User-Agent": BROWSER_UA})
    s = txt(get_text(YAMHILL, data=b"agree=Agree", opener=op, timeout=40,
                     headers={"User-Agent": BROWSER_UA, "Referer": YAMHILL, "Content-Type": "application/x-www-form-urlencoded"}))
    if "Booking No" not in s:
        raise CountyError("Yamhill roster not returned after agreement")
    items = []
    for m in re.finditer(r"([A-Z][A-Z' .-]+, [A-Z][A-Z' .-]+) (\d{1,2}-[A-Za-z]{3}-\d{4}) (.*?) (NO BAIL|\$[\d,.]+) \1 Offense: (.*?) Age: (\d+) .*? Arrest Date: (\S+) .*? Book Date: (\S+) Booking No: (\d+)", s):
        name, _bd, _chg, bail, off, age, _ad, bdate, num = m.groups()
        d = parse_d(bdate, ("%d-%b-%Y",))
        if not date_in_window(d, now, hours):
            continue
        ch = [charge(off, bail if bail != "NO BAIL" else None)]
        items.append(dated_item("yamhill", "Yamhill County, OR", "Yamhill County Sheriff Adults in Custody", num, name, int_age(age), "unknown",
                                d, "In Custody", [c for c in ch if c]))
    return sorted(items, key=lambda i: i["extra"]["sort_dt"], reverse=True)


# --------------------------------------------------------------------------- Benton OR

BENTON = "https://sheriff.bentoncountyor.gov/adult-in-custody-roster/"


def fetch_benton(now: datetime, hours: int, known: set[str]) -> list[dict[str, Any]]:
    s = txt(get_text(BENTON, timeout=40))
    if "Booking No." not in s:
        raise CountyError("Benton roster markup not found")
    items = []
    for m in re.finditer(r"\[[A-Z ]+\] ([A-Z][A-Z' .,-]+?) Booking No\.: (\d+) File No\.: \d+ Arrested On: (\w{3} \d\d, \d{4}) Incident No\.: \S* Arresting Agy\.: (.*?) Arrest Case No\.: \S* Location: (.*?) Age: (\d+) .*? Total Bail: (\$[\d,.]+)? ?Charge Information Charge Disposition Sentence (.*?)(?= \w{3} \d\d, \d{4} - |$)", s):
        name, num, ad, _ag, _loc, age, bail, chs = m.groups()
        d = parse_d(ad, ("%b %d, %Y",))
        if not date_in_window(d, now, hours):
            continue
        ch = []
        for c in re.split(r" \d+(?: |$)", chs):
            c = re.sub(r"\s*\($", "", c.strip())
            if len(c) > 3 and not c.isdigit() and not re.fullmatch(r"\d+ .*", c):
                ch.append(charge(re.sub(r"\s*\(\d+\)\s*$", "", c)))
        ch = [c for c in dict.fromkeys(ch) if c][:12]
        items.append(dated_item("benton", "Benton County, OR", "Benton County Sheriff Adults in Custody", num, name.strip(), int_age(age), "unknown", d, "In Custody", ch))
    return sorted(items, key=lambda i: i["extra"]["sort_dt"], reverse=True)


# --------------------------------------------------------------------------- Skagit WA (26h booking report; Arrest Location dropped)

SKAGIT = "https://www.skagitcounty.net/Reporting/JailRoster?P=book"


def fetch_skagit(now: datetime, hours: int, known: set[str]) -> list[dict[str, Any]]:
    h = get_text(SKAGIT, timeout=45)
    if "Name" not in h:
        raise CountyError("Skagit report markup not found")
    items = []
    for num, namerow in re.findall(r'(?s)<tr[^>]*id="(\d+)Name"[^>]*>(.*?)</tr>', h):
        nm = [txt(c) for c in re.findall(r"(?s)<td[^>]*>(.*?)</td>", namerow)]
        det = re.search(r'(?s)<tr id="%s" class="Detail.*?(?=<tr[^>]*id="\d+Name"|</body>)' % num, h)
        det = det.group(0) if det else ""
        s = txt(det)
        m = re.search(r"Incarceration Date\s*:\s*(\d\d:\d\d:\d\d \d\d/\d\d/\d\d)", s)
        booked = pt(m.group(1), "%H:%M:%S %m/%d/%y") if m else None
        if not nm or not in_window(booked, now, hours):
            continue
        ch = []
        for r in re.findall(r"(?s)<tr[^>]*>(.*?)</tr>", det):
            c = [txt(x) for x in re.findall(r"(?s)<td[^>]*>(.*?)</td>", r)]
            c = c[1:] if len(c) == 9 and c[0] == "" else c
            if len(c) == 8 and re.match(r"\d\d:\d\d:\d\d", c[0]):
                ch.append(charge(c[1], c[5]))
        name = f"{nm[0]}, {' '.join(x for x in nm[1:4] if x)}"
        items.append(timed_item("skagit", "Skagit County, WA", "Skagit County Jail Booking Report", num, name, None, "unknown", booked, "Booked", [c for c in ch if c]))
    return sorted(items, key=lambda i: i["booked"], reverse=True)


# --------------------------------------------------------------------------- Clackamas OR (OCV Next.js payload)

CLACK = "https://www.clackcosheriff.us/adultsincustody"


def _ocv_rsc(page: str) -> tuple[str, dict[str, str]]:
    chunks = re.findall(r'self\.__next_f\.push\(\[1,"(.*?)"\]\)</script>', page, re.S)
    st = "".join(json.loads('"' + c + '"') for c in chunks)
    refs = {}
    for m in re.finditer(r'(?:^|\n)([0-9a-f]+):T([0-9a-f]+),', st):
        refs[m.group(1)] = st[m.end(): m.end() + int(m.group(2), 16)]
    return st, refs


KEEP = re.compile(r"^(Booking Number|Booking Date|Age)$")


def _ocv_parse(page: str) -> list[dict[str, Any]]:
    st, refs = _ocv_rsc(page)
    out = []
    for m in re.finditer(r'"_id":\{"\$id":"([0-9a-f]+)"\},"creator":"[^"]*","date":\{"sec":(\d+)[^}]*\},"title":"([^"]+)","content":"((?:[^"\\]|\\.)*)","images":\[(.*?)\]', st):
        _oid, _sec, title, content, _imgs = m.groups()
        content = refs.get(content[1:], "") if re.fullmatch(r"\$[0-9a-f]+", content) else json.loads('"' + content + '"')
        lines = [unescape(re.sub(r"<[^>]+>", "", x)).strip() for x in re.split(r"<br\s*/?>", content)]
        kv: dict[str, str] = {}
        for ln in lines:
            if ":" in ln:
                k, v = ln.split(":", 1)
                if KEEP.match(k.strip()):
                    kv.setdefault(k.strip(), v.strip())
        body = "\n".join(lines)
        ch = []
        for blk in re.findall(r"Statute:(.*?)(?=Statute:|$)", body, re.S):
            g = lambda k: (re.search(k + r":[ \t]*([^\n]*)", blk) or [None, ""])[1].strip()  # noqa: E731
            ch.append(charge(g("Description"), g("Bail")))
        out.append({"id": kv.get("Booking Number"), "name": title.strip(), "age": int_age(kv.get("Age")), "date": kv.get("Booking Date"), "charges": [c for c in ch if c]})
    return out


def fetch_clackamas(now: datetime, hours: int, known: set[str]) -> list[dict[str, Any]]:
    items: dict[str, dict[str, Any]] = {}
    for page in range(1, 6):  # 4 per page, newest first
        html = get_text(CLACK + (f"?page={page}" if page > 1 else ""), timeout=40)
        if page == 1 and "__next_f" not in html:
            raise CountyError("Clackamas OCV payload not found")
        recs = _ocv_parse(html)
        stop = not recs
        for r in recs:
            d = parse_d(r["date"] or "")
            if not r["id"] or not date_in_window(d, now, hours):
                stop = True
                continue
            if r["id"] in known:
                stop = True
            items[r["id"]] = dated_item("clackamas", "Clackamas County, OR", "Clackamas County Sheriff Adults in Custody", r["id"], r["name"], r["age"], "unknown", d, "In Custody", r["charges"])
        if stop and page >= 3:
            break
    return sorted(items.values(), key=lambda i: i["extra"]["sort_dt"], reverse=True)


# --------------------------------------------------------------------------- Linn OR

LINN = "https://www.linnsheriff.org/jail/adults-in-custody/"
LINN_TOP = 45


def fetch_linn(now: datetime, hours: int, known: set[str]) -> list[dict[str, Any]]:
    h = get_text(LINN, timeout=40)
    ids = list(dict.fromkeys(re.findall(r"view/\?id=(\d+)", h)))
    if not ids:
        raise CountyError("Linn roster markup not found")
    top = sorted(ids, key=int, reverse=True)[:LINN_TOP]

    def one(pid: str):
        d = get_text(LINN + "view/?id=" + pid, timeout=45)
        li = {txt(k).rstrip(":"): txt(v) for k, v in re.findall(r"(?s)<li><strong>(.*?)</strong>(.*?)</li>", d)}
        hd = re.search(r"(?s)<h[12][^>]*>\s*([A-Z][^<(]+?)\s*\((\d+)\)", d)
        dl = parse_d(li.get("Date Lodged", ""))
        if not hd or not date_in_window(dl, now, hours):
            return None
        tb = re.search(r'(?s)<table class="inmate-charges.*?</table>', d)
        ch = [charge(r[0]) for r in trows(tb.group(0) if tb else "") if len(r) == 6 and r[0] != "Charges"]
        return dated_item("linn", "Linn County, OR", "Linn County Sheriff Adults in Custody", f"{pid}-{dl.strftime('%Y%m%d')}", hd.group(1).strip(),
                          int_age(li.get("Age")), "unknown", dl, "In Custody", [c for c in ch if c], display_id=pid)

    return sorted(scan_details("linn", top, one, workers=6, budget=80), key=lambda i: i["extra"]["sort_dt"], reverse=True)


# --------------------------------------------------------------------------- Jackson OR

JACKSON = "https://aic.jacksoncountyor.gov/"


def fetch_jackson(now: datetime, hours: int, known: set[str]) -> list[dict[str, Any]]:
    ids = list(dict.fromkeys(re.findall(r'href="aic/(\d+)"', get_text(JACKSON, timeout=40))))
    if not ids:
        raise CountyError("Jackson roster markup not found")

    def one(so: str):
        d = get_text(JACKSON + "aic/" + so, timeout=40)
        info = re.search(r'(?s)<div class="aic-detailed-info">(.*?)</div>', d)
        info = info.group(1) if info else ""
        name = re.search(r"<p>Name: (.*?)</p>", info)
        age = re.search(r"<p>Age: (\d+)</p>", info)
        sx = re.search(r"<p>Sex: (\w+)</p>", info)  # internal placeholder choice only
        cs = []
        for sec in re.findall(r'(?s)<section class="charge-section">(.*?)</section>', d):
            ps = [txt(x) for x in re.findall(r"(?s)<p>(.*?)</p>", sec)]
            kv = {x.split(":", 1)[0]: x.split(":", 1)[1].strip() for x in ps[1:] if ":" in x}
            cs.append((ps[0] if ps else "", kv.get("Bail Amount"), kv.get("Lodging Date"), kv.get("Release Date")))
        dates = [x for x in (parse_d(c[2] or "") for c in cs) if x]
        if not name or not dates:
            return None
        dl = max(dates)
        if not date_in_window(dl, now, hours):
            return None
        ch = [charge(c[0], c[1]) for c in cs if parse_d(c[2] or "") == dl]
        return dated_item("jackson", "Jackson County, OR", "Jackson County Sheriff Adults in Custody", f"{so}-{dl.strftime('%Y%m%d')}", name.group(1),
                          int_age(age.group(1)) if age else None, sex_key(sx.group(1) if sx else ""), dl, "In Custody", [c for c in ch if c], display_id=so)

    return sorted(scan_details("jackson", ids, one, workers=6, budget=110), key=lambda i: i["extra"]["sort_dt"], reverse=True)


# --------------------------------------------------------------------------- Spokane WA

SPOKANE = "https://cp.spokanecounty.gov/detentionservices/"
SPOKANE_TOP = 60


def fetch_spokane(now: datetime, hours: int, known: set[str]) -> list[dict[str, Any]]:
    h = get_text(SPOKANE + "inmateroster.aspx", timeout=60)
    rows = re.findall(r"(?s)data-linkdata='detail2\.aspx\?sysid=(\d+)'\"?>\s*(.*?)\s*</a>\s*</td>\s*<td>(\d+)</td>\s*<td>(.*?)</td>\s*<td>(.*?)</td>\s*<td[^>]*>(.*?)</td>", h)
    if not rows:
        raise CountyError("Spokane roster markup not found")
    meta = {num: (txt(name), txt(status), txt(bond)) for _sys, name, num, status, _b, bond in rows}
    top = sorted(meta, key=int, reverse=True)[:SPOKANE_TOP]

    def one(num: str):
        s = txt(get_text(SPOKANE + "detail2.aspx?sysid=" + num, timeout=45))
        m = re.search(r"Intake Date:\s*(\S+ at \S+ [AP]M)", s)
        booked = pt(m.group(1), "%m/%d/%Y at %I:%M %p") if m else None
        if not in_window(booked, now, hours):
            return None
        ch = [charge(b) for _a, b in re.findall(r"RCW:\s*([^:]+?)\s*:\s*(.*?)\s*Report Number", s)]
        name, status, bond = meta[num]
        it = timed_item("spokane", "Spokane County, WA", "Spokane County Detention Services Roster", num, name, None, "unknown", booked, "In Custody", [c for c in ch if c])
        return it

    return sorted(scan_details("spokane", top, one, workers=6, budget=80), key=lambda i: i["booked"], reverse=True)


# --------------------------------------------------------------------------- registry

NW = {
    "josephine": ("Josephine County, OR", "https://jailviewer.josephinecounty.gov/NewWorld.InmateInquiry/OR0170000", "Josephine County Sheriff Inmate Inquiry"),
    "clallam": ("Clallam County, WA", "https://jailroster.clallamcountywa.gov/NewWorld.InmateInquiry/WA0050000", "Clallam County Sheriff Inmate Inquiry"),
    "franklin": ("Franklin County, WA", "https://inmateroster.bipintc.org/NewWorld.InmateInquiry/WA0110000", "Franklin County Corrections Inmate Inquiry"),
    "merced": ("Merced County, CA", "https://inmateinquiry.co.merced.ca.us/NewWorld.InmateInquiry/merced", "Merced County Sheriff Inmate Inquiry"),
}

FETCHERS: dict[str, Callable[..., list[dict[str, Any]]]] = {}
for _s, (_l, _u, _src) in NW.items():
    FETCHERS[_s] = make_newworld_fetcher(_s, _l, _u, PT, _src)
FETCHERS.update({s: _eis_fetcher(s) for s in EIS})
FETCHERS.update({
    "whatcom": fetch_whatcom, "cowlitz": fetch_cowlitz,
    "lewis": _static_fetcher("lewis", "Lewis County, WA", "https://jail.lewiscountywa.gov/bookings.html", "Lewis County Sheriff Recent Bookings"),
    "pacific": _static_fetcher("pacific", "Pacific County, WA", "https://co.pacific.wa.us/jail/roster/bookings.html", "Pacific County Sheriff Recent Bookings"),
    "yamhill": fetch_yamhill, "benton": fetch_benton, "skagit": fetch_skagit, "clackamas": fetch_clackamas,
    "linn": fetch_linn, "jackson": fetch_jackson, "spokane": fetch_spokane,
    "sutter": _zuercher_fetcher("sutter"),
})
NEW_COUNTIES = list(FETCHERS)
TIMEOUTS = {"jackson": 140, "linn": 110, "spokane": 110, "yamhill": 90, "marion": 90, "lane": 90, "kitsap": 90}

_PH = "placeholder only (no public photos)"
INFO: dict[str, dict[str, str]] = {
    "josephine": {"label": NW["josephine"][0], "source": NW["josephine"][2], "photos": _PH, "age": "age field"},
    "clallam": {"label": NW["clallam"][0], "source": NW["clallam"][2], "photos": _PH, "age": "age field"},
    "franklin": {"label": NW["franklin"][0], "source": NW["franklin"][2], "photos": _PH, "age": "age field"},
    "merced": {"label": NW["merced"][0], "source": NW["merced"][2], "photos": _PH, "age": "age field"},
    "marion": {"label": EIS["marion"][0], "source": EIS["marion"][2], "photos": _PH, "age": "age field (date only)"},
    "lane": {"label": EIS["lane"][0], "source": EIS["lane"][2], "photos": _PH, "age": "age field (date only)"},
    "kitsap": {"label": EIS["kitsap"][0], "source": EIS["kitsap"][2], "photos": _PH, "age": "age field (date only)"},
    "whatcom": {"label": "Whatcom County, WA", "source": "Whatcom County Sheriff Jail Bookings", "photos": _PH, "age": "not published"},
    "cowlitz": {"label": "Cowlitz County, WA", "source": "Cowlitz County Corrections Bookings", "photos": _PH, "age": "not published"},
    "lewis": {"label": "Lewis County, WA", "source": "Lewis County Sheriff Recent Bookings", "photos": _PH, "age": "not published"},
    "pacific": {"label": "Pacific County, WA", "source": "Pacific County Sheriff Recent Bookings", "photos": _PH, "age": "not published"},
    "yamhill": {"label": "Yamhill County, OR", "source": "Yamhill County Sheriff Adults in Custody", "photos": _PH, "age": "age field (date only)"},
    "benton": {"label": "Benton County, OR", "source": "Benton County Sheriff Adults in Custody", "photos": _PH, "age": "age field (date only)"},
    "skagit": {"label": "Skagit County, WA", "source": "Skagit County Jail Booking Report", "photos": _PH, "age": "not published"},
    "clackamas": {"label": "Clackamas County, OR", "source": "Clackamas County Sheriff Adults in Custody", "photos": _PH, "age": "age field (date only)"},
    "linn": {"label": "Linn County, OR", "source": "Linn County Sheriff Adults in Custody", "photos": _PH, "age": "age field (date only)"},
    "jackson": {"label": "Jackson County, OR", "source": "Jackson County Sheriff Adults in Custody", "photos": _PH, "age": "age field (date only)"},
    "spokane": {"label": "Spokane County, WA", "source": "Spokane County Detention Services Roster", "photos": _PH, "age": "not published"},
    "sutter": {"label": "Sutter County, CA", "source": "Sutter County Sheriff Inmate Portal", "photos": _PH, "age": "age field (date only)"},
}
