#!/usr/bin/env python3
"""Fetchers for County Scout's Push-to-300 Batch 4 (#205-#225).

  * CentralSquare cloud portals (portal-<st>-<agency>.centralsquarecloud[gov].com, Zuercher's successor): East Baton Rouge LA,
    Cleveland OK, Terrebonne LA, Marshall IN, Cerro Gordo IA, Williams ND, Assumption LA, Clinton IA, Lincoln MT.
    Ported from county-scout adapters/centralsquare_cloud.py: GET /api/portal/config/xsrf_token (sets the XSRF-TOKEN cookie) ->
    GET /api/portal/inmates/init (page_config: columns/filters) -> POST /api/portal/inmates/load with X-CSRF-TOKEN + Referer/Origin.
    Records use the Zuercher schema, so charges / bonds / ICE-USMS flags reuse the counties_tx Zuercher helpers.
    arrest_date is an RFC-1123 UTC timestamp ("Wed, 16 Dec 2026 19:05:00 GMT"); a local-midnight value is date-only.
    Juvenile rows (is_juvenile) are never emitted. 'dob' (age or real date) is converted to an age and never kept.
  * Zuercher: Limestone AL, Buffalo NE (kearney-pd-ne portal is the one buffalocounty.ne.gov links as the county's P2C /
    jail roster; ~119 in custody at the Buffalo County jail).
  * inmate-roster v2: Faulkner AR, Taney MO, Livingston MO, Hot Spring AR; roster.php v1: Morgan MO, Colbert AL, Jefferson AR.
  * Tyler New World: Ascension LA, Sebastian AR, Macon IL (plain-HTTP IP host;
    scout listed no mugshots, but the live Photo endpoint serves them - placeholder when missing).

Privacy: DOB, race, address, physical descriptors are never parsed into items, stored or printed.
"""

from __future__ import annotations

import base64
import json
import re
import ssl
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from http.cookiejar import CookieJar
from typing import Any, Callable
from zoneinfo import ZoneInfo

from counties import CountyError, http_request, image_b64_from_bytes, make_item, money, normalize_name, sex_key
from counties_more import BROWSER_UA, CENTRAL, date_in_window, date_only_text, in_window, make_newworld_fetcher, parse_d
from counties_p300b2 import _wrap_rp
from counties_tx import _zp_charge_text, _zp_parts, _zuercher_fetcher, sid, sort_iso, zp_age, zp_hold_note

EASTERN = ZoneInfo("America/New_York")
MOUNTAIN = ZoneInfo("America/Denver")

# --------------------------------------------------------------------------- CentralSquare cloud

CSC_TABLE: list[tuple[str, str, str, ZoneInfo]] = [
    ("east_baton_rouge_la", "East Baton Rouge Parish, LA", "https://portal-la-ebr-so.centralsquarecloudgov.com", CENTRAL),
    ("cleveland_ok", "Cleveland County, OK", "https://portal-ok-cleveland-so.centralsquarecloud.com", CENTRAL),
    ("terrebonne_la", "Terrebonne Parish, LA", "https://portal-la-terrebonne-911.centralsquarecloud.com", CENTRAL),
    ("marshall_in", "Marshall County, IN", "https://portal-in-marshall-so.centralsquarecloudgov.com", EASTERN),
    ("cerro_gordo_ia", "Cerro Gordo County, IA", "https://portal-ia-cerrogordo-so.centralsquarecloud.com", CENTRAL),
    ("williams_nd", "Williams County, ND", "https://portal-nd-williams-so.centralsquarecloudgov.com", CENTRAL),
    ("assumption_la", "Assumption Parish, LA", "https://portal.la-assumption-so.centralsquarecloud.com", CENTRAL),
    ("clinton_ia", "Clinton County, IA", "https://portal.ia-clinton-so.centralsquarecloud.com", CENTRAL),
    ("lincoln_mt", "Lincoln County, MT", "https://portal-mt-lincoln-so.centralsquarecloud.com", MOUNTAIN),
]
CSC_PAGE = 250
CSC_MAX_PAGES = 4


def _csc_session(base: str) -> tuple[urllib.request.OpenerDirector, dict[str, str], dict[str, Any]]:
    jar = CookieJar()
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar),
                                         urllib.request.HTTPSHandler(context=ssl.create_default_context()))
    hdrs = {"User-Agent": BROWSER_UA, "Accept": "application/json", "Referer": base + "/", "Origin": base}
    http_request(base + "/api/portal/config/xsrf_token", headers=hdrs, opener=opener, timeout=30)
    body, _ = http_request(base + "/api/portal/inmates/init", headers=hdrs, opener=opener, timeout=30)
    try:
        init = json.loads(body.decode("utf-8-sig"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise CountyError("CentralSquare init: non-JSON response") from exc
    tok = next((c.value for c in jar if c.name == "XSRF-TOKEN"), "")
    if not tok:
        raise CountyError("CentralSquare portal did not issue an XSRF token")
    post = dict(hdrs, **{"Content-Type": "application/json", "X-CSRF-TOKEN": urllib.parse.unquote(tok)})
    return opener, post, (init.get("page_config") or {})


def csc_dt(v: Any) -> datetime | None:
    s = str(v or "").strip()
    if not s:
        return None
    try:
        d = parsedate_to_datetime(s)
    except (TypeError, ValueError):
        d = None
    if d is None:
        try:
            d = datetime.fromisoformat(s.replace("Z", "+00:00"))
        except ValueError:
            return None
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


_STATUTE = re.compile(r"^\d+[:.][\w.():-]*\s+-\s+")
_LEAD = re.compile(r"^(PRIOR|PROBABLE CAUSE|ONSITE CHARGE)\s*:\s*", re.I)


def csc_charge(c: str) -> str:
    """'PRIOR: 14:95.E - Illegal Carrying...' -> 'ILLEGAL CARRYING...'; '14:42 - 14:42 - FIRST DEGREE RAPE' -> 'FIRST DEGREE RAPE'."""
    t = _zp_charge_text(_LEAD.sub("", c.strip()))
    for _ in range(2):
        t = _STATUTE.sub("", t)
    return t


def csc_age(v: Any, tz: ZoneInfo) -> int | None:
    """'dob' is an age (int) or an RFC-1123 birth date depending on the portal's dob_format: return an age, never the date."""
    if isinstance(v, str) and re.match(r"^[A-Z][a-z]{2}, \d", v.strip()):
        d = csc_dt(v)
        if d is None:
            return None
        b, t = d.date(), datetime.now(tz).date()
        a = t.year - b.year - ((t.month, t.day) < (b.month, b.day))
        return a if 0 < a < 120 else None
    return zp_age(v)


def _csc_pages(base: str, now: datetime, hours: int, tz: ZoneInfo) -> list[dict[str, Any]]:
    opener, post, pc = _csc_session(base)
    cols, filters = pc.get("available_columns") or [], pc.get("available_filters") or []
    dated = "arrest_date" in cols
    defaults = {"name": "", "race": "all", "sex": "all", "cell_block": "all", "held_for_agency": "any",
                "in_custody": now.astimezone(tz).strftime("%Y-%m-%d")}
    out: list[dict[str, Any]] = []
    for n in range(CSC_MAX_PAGES):
        body: dict[str, Any] = {"paging": {"start": n * CSC_PAGE, "count": CSC_PAGE},
                                "sorting": {"sort_by_column_tag": "arrest_date" if dated else "name", "sort_descending": dated}}
        body.update({k: v for k, v in defaults.items() if k in filters})
        raw, _ = http_request(base + "/api/portal/inmates/load", data=json.dumps(body).encode(), headers=post, opener=opener, timeout=60)
        try:
            d = json.loads(raw.decode("utf-8-sig"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise CountyError("CentralSquare load: non-JSON response") from exc
        recs = d.get("records") if isinstance(d, dict) else None
        if not isinstance(recs, list):
            raise CountyError("unexpected CentralSquare payload")
        out.extend(recs)
        total = int(d.get("total_record_count") or 0)
        if len(recs) < CSC_PAGE or (total and len(out) >= total) or not dated:
            break
        ds = [csc_dt(r.get("arrest_date")) for r in recs]
        ds = [x for x in ds if x]
        if ds and not any(in_window(x, now, hours + 24) for x in ds):
            break
    return out


def _csc_fetcher(slug: str, label: str, base: str, tz: ZoneInfo) -> Callable[..., list[dict[str, Any]]]:
    source = f"{label.split(',')[0]} Sheriff Inmate Portal"

    def fetch(now: datetime, hours: int, known: set[str]) -> list[dict[str, Any]]:
        items, ids = [], set()
        for r in _csc_pages(base, now, hours, tz):
            if str(r.get("is_juvenile") or "").strip().lower() in ("true", "1", "yes"):
                continue  # never post juveniles
            name = re.sub(r"\s*\b\d{5,}\b", "", str(r.get("name") or "")).strip()
            if not name:
                continue
            parts = [p for p in _zp_parts(r.get("hold_reasons") or "") if not re.match(r"\s*Mugshot for\b", p["raw"], re.I)]
            first_charge = next((p["charge"] for p in parts if not p["is_hold"]), "")
            dt = csc_dt(r.get("arrest_date"))
            local = dt.astimezone(tz) if dt else None
            day = local.date() if local else None
            if day is None:  # fall back to the newest per-charge arrest date
                ds = [parse_d(p["arrest_date"]) for p in parts if p.get("arrest_date")]
                ds = [x for x in ds if x]
                day = max(ds) if ds else None
            timed = local is not None and (local.hour, local.minute) != (0, 0)
            if day is None:
                rid = sid(name, "nodate", first_charge)
                if rid in known:
                    continue  # undated rows only count as bookings when new to the monitor (first run seeds them)
            else:
                if not (in_window(local, now, hours) if timed else date_in_window(day, now, hours)):
                    continue
                rid = sid(name, day.isoformat(), first_charge)
            if rid in ids:
                continue
            ids.add(rid)
            charges = []
            for p in parts:
                if p["is_hold"]:
                    continue
                b = money(re.sub(r"[^\d.]", "", (p.get("bond") or "").split(",")[-1])) if p.get("bond") and "$" in p["bond"] else None
                charges.append(csc_charge(p["charge"]) + (f" — Bond {b}" if b else ""))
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
            if day is None:
                when = f"{now.astimezone(tz).strftime('%a, %b %-d, %Y')} · first listed (booking date not published)"
                extra = {"display_id": f"{now.strftime('%Y%m%d')}-{rid[:6].upper()}", "sort_dt": now.isoformat()}
            else:
                when = None if timed else date_only_text(day)
                extra = {"display_id": f"{day.strftime('%Y%m%d')}-{rid[:6].upper()}",
                         "sort_dt": local.isoformat() if timed else sort_iso(day)}
            items.append(make_item(
                county=slug, county_label=label, source_label=source, raw_id=rid, name=normalize_name(name),
                age=csc_age(r.get("dob"), tz),  # never keeps the DOB itself
                sex=sex_key(r.get("sex")), booked=local if timed else None, booked_text=when, status=status,
                charges=charges, charge_note=None if charges else "Charges not listed", image_b64=img, extra=extra,
            ))
        return items

    return fetch


# --------------------------------------------------------------------------- other platforms

RP_TABLE: list[tuple[str, str, str, str]] = [
    ("faulkner_ar", "Faulkner County, AR", "https://www.fcso.ar.gov", "v2"),
    ("taney_mo", "Taney County, MO", "https://www.taneymosheriff.gov", "v2"),
    ("livingston_mo", "Livingston County, MO", "https://www.livcoso.org", "v2"),
    ("hot_spring_ar", "Hot Spring County, AR", "https://www.hotspringcountysoar.gov", "v2"),
    ("morgan_mo", "Morgan County, MO", "https://www.morgancountymoso.org", "v1"),
    ("colbert_al", "Colbert County, AL", "https://www.colbertsheriff.net", "v1"),
    ("jefferson_ar", "Jefferson County, AR", "https://www.jeffcoso.org", "v1"),
]
ZUERCHER_TABLE: list[tuple[str, str, str]] = [
    ("limestone_al", "Limestone County, AL", "https://limestone-al-911.zuercherportal.com"),
    ("buffalo_ne", "Buffalo County, NE", "https://kearney-pd-ne.zuercherportal.com"),
]
NW_TABLE: list[tuple[str, str, str]] = [
    ("ascension_la", "Ascension Parish, LA", "https://inmate-inquiry.ascensionsheriff.com/NewWorld.InmateInquiry/AscensionParish"),
    ("sebastian_ar", "Sebastian County, AR", "https://inmate.sebastiancountyar.gov/NewWorld.InmateInquiry/AR0660000"),
    ("macon_il", "Macon County, IL", "http://50.77.170.147/NewWorld.InmateInquiry/IL0580000"),
]

FETCHERS: dict[str, Callable[..., list[dict[str, Any]]]] = {s: _csc_fetcher(s, l, b, tz) for s, l, b, tz in CSC_TABLE}
FETCHERS.update({s: _wrap_rp(s, l, b, v) for s, l, b, v in RP_TABLE})
for _s, _l, _b in ZUERCHER_TABLE:
    FETCHERS[_s] = _zuercher_fetcher(_s, _l, _b, first_seen=True)
for _s, _l, _b in NW_TABLE:
    FETCHERS[_s] = make_newworld_fetcher(_s, _l, _b, CENTRAL, f"{_l.split(',')[0]} Sheriff Inmate Inquiry", flag_holds=True)

NEW_COUNTIES = list(FETCHERS)
TIMEOUTS = {slug: 120 for slug in FETCHERS}

INFO: dict[str, dict[str, str]] = {}
for _s, _l, _b, _tz in CSC_TABLE:
    INFO[_s] = {"label": _l, "source": f"{_l.split(',')[0]} Sheriff Inmate Portal (CentralSquare)",
                "photos": "mugshot (inline JPEG) when portal lists one, else placeholder", "age": "age field or DOB->age (never printed)"}
for _s, _l, _b, _v in RP_TABLE:
    INFO[_s] = {"label": _l, "source": f"{_l.split(',')[0]} Sheriff Inmate Roster", "photos": "mugshot when posted, else placeholder", "age": "when listed"}
for _s, _l, _b in ZUERCHER_TABLE:
    INFO[_s] = {"label": _l, "source": f"{_l.split(',')[0]} Sheriff Inmate Portal",
                "photos": "mugshot (inline JPEG) when portal lists one, else placeholder", "age": "age field or DOB->age (never printed)"}
for _s, _l, _b in NW_TABLE:
    INFO[_s] = {"label": _l, "source": f"{_l.split(',')[0]} Sheriff Inmate Inquiry", "photos": "mugshot when posted, else placeholder",
                "age": "when listed"}
