#!/usr/bin/env python3
"""Fetchers for County Scout's Push-to-300 Batch 2 (#155-#189) plus 4 optional Georgia Zuercher counties.

  * roster.php v1 / inmate-roster v2 (sheriff-website platform), 33 counties in AL, AR, MO, MS, LA, IN - shared
    counties_mne parser (hold flags from charges / holding + arresting agency; pna.gif -> placeholder; relative mugshot
    paths are resolved against the site).
      - Morgan AL lists charges under a "Charge Details:" label; the label is stripped from the charge text.
      - Washington County, IN is on Eastern time; the shared parser assumes Central, so its booking times are re-zoned.
  * Zuercher: St. John the Baptist LA and Cass MO (inline base64 mugshots; ICE / USMS holds flagged by the shared parser),
    plus Houston, Douglas, Lumpkin and Toombs GA (charges + bond, no mugshots under GA HB 845 -> sex-matched placeholder).

Slugs carry the state suffix so they never collide with older counties (jackson, dekalb, franklin, washington, ...).
Privacy: DOB, race, address, physical descriptors are never parsed into items, stored or printed.
"""

from __future__ import annotations

import re
from datetime import datetime
from typing import Any, Callable
from zoneinfo import ZoneInfo

from counties_mne import _rp_fetcher
from counties_tx import _zuercher_fetcher

CENTRAL = ZoneInfo("America/Chicago")
EASTERN = ZoneInfo("America/New_York")

# (slug, label, site base, variant)
RP_TABLE: list[tuple[str, str, str, str]] = [
    ("st_clair_al", "St. Clair County, AL", "https://www.stclairsheriff.org", "v2"),
    ("elmore_al", "Elmore County, AL", "https://www.elmoreso.com", "v2"),
    ("jackson_al", "Jackson County, AL", "https://www.jacksoncountysheriffal.org", "v2"),
    ("st_mary_la", "St. Mary Parish, LA", "https://www.stmaryso.com", "v2"),
    ("morgan_al", "Morgan County, AL", "https://www.morgancountysheriffal.gov", "v1"),
    ("kemper_ms", "Kemper County, MS", "https://www.kempercountysheriff.com", "v1"),
    ("blount_al", "Blount County, AL", "https://www.blountalsheriff.org", "v1"),
    ("johnson_mo", "Johnson County, MO", "https://jocomosheriff.org", "v1"),
    ("callaway_mo", "Callaway County, MO", "https://www.callawaysheriff.org", "v1"),
    ("marshall_al", "Marshall County, AL", "https://www.marshallso.org", "v2"),
    ("dekalb_al", "DeKalb County, AL", "https://www.dekalbcountysheriff.org", "v2"),
    ("greene_ar", "Greene County, AR", "https://www.greenesoar.gov", "v2"),
    ("jones_ms", "Jones County, MS", "https://www.jonesso.com", "v2"),
    ("baxter_ar", "Baxter County, AR", "https://www.baxtercountysheriff.com", "v2"),
    ("franklin_al", "Franklin County, AL", "https://www.franklinsheriff.org", "v1"),
    ("randolph_ar", "Randolph County, AR", "https://www.randolphcountysheriff.org", "v1"),
    ("saline_mo", "Saline County, MO", "https://www.salinecountysheriff.com", "v1"),
    ("crawford_mo", "Crawford County, MO", "https://www.crawfordcountyso.org", "v1"),
    ("washington_in", "Washington County, IN", "https://www.washingtoncountyinsheriff.org", "v1"),
    ("carroll_ar", "Carroll County, AR", "https://www.carrollcountysheriffar.gov", "v2"),
    ("cross_ar", "Cross County, AR", "https://www.crosscountysheriff.org", "v2"),
    ("poinsett_ar", "Poinsett County, AR", "https://www.poinsettsheriffar.gov", "v2"),
    ("arkansas_ar", "Arkansas County, AR", "https://www.arcosheriff.org", "v1"),
    ("camden_mo", "Camden County, MO", "https://www.camdencountymosheriff.org", "v1"),
    ("lawrence_mo", "Lawrence County, MO", "https://www.lawrencecosheriff.com", "v1"),
    ("st_francis_ar", "St. Francis County, AR", "https://www.stfranciscountysheriff.org", "v2"),
    ("stone_mo", "Stone County, MO", "https://www.stonecountymosheriff.com", "v1"),
    ("logan_ar", "Logan County, AR", "https://www.loganso.com", "v1"),
    ("miller_mo", "Miller County, MO", "https://www.millercountysheriff.org", "v1"),
    ("cleburne_ar", "Cleburne County, AR", "https://www.cleburnearso.gov", "v2"),
    ("cherokee_al", "Cherokee County, AL", "https://www.cherokeecountyalsheriff.com", "v1"),
    ("lincoln_ms", "Lincoln County, MS", "https://www.lincolncountysheriffms.org", "v2"),
    ("harrison_mo", "Harrison County, MO", "https://www.harrisoncountysheriffmo.org", "v1"),
]
EASTERN_RP = {"washington_in"}

ZUERCHER_TABLE: list[tuple[str, str, str]] = [
    ("st_john_la", "St. John the Baptist Parish, LA", "https://stjohn-so-la.zuercherportal.com"),
    ("cass_mo", "Cass County, MO", "https://cass-911-mo.zuercherportal.com"),
    ("houston_ga", "Houston County, GA", "https://houston-so-ga.zuercherportal.com"),
    ("douglas_ga", "Douglas County, GA", "https://douglas-so-ga.zuercherportal.com"),
    ("lumpkin_ga", "Lumpkin County, GA", "https://lumpkin-so-ga.zuercherportal.com"),
    ("toombs_ga", "Toombs County, GA", "https://toombs-so-ga.zuercherportal.com"),
]

_DETAILS = re.compile(r"\s*\bCHARGE DETAILS\s*:\s*", re.I)


def clean_charge(c: str) -> str:
    """'Charge Details: POCS' -> 'POCS'; 'PUBLIC INTOXICATION CHARGE DETAILS:' -> 'PUBLIC INTOXICATION'."""
    return re.sub(r"\s+", " ", _DETAILS.sub(" ", c)).strip(" -:")


def _wrap_rp(slug: str, label: str, base: str, variant: str) -> Callable[..., list[dict[str, Any]]]:
    inner = _rp_fetcher(slug, label, base, variant)
    eastern = slug in EASTERN_RP

    def fetch(now: datetime, hours: int, known: set[str]) -> list[dict[str, Any]]:
        items = inner(now, hours, known)
        out = []
        for it in items:
            cleaned = [clean_charge(c) for c in it.get("charges") or []]
            it["charges"] = [c for c in cleaned if c]
            if not it["charges"]:
                it["charge_note"] = it.get("charge_note") or "Charges not yet posted"
            if eastern and isinstance(it.get("booked"), datetime):
                # parsed as Central wall-clock; the same wall-clock in Indiana (Eastern) is one hour earlier in absolute time
                it["booked"] = it["booked"].replace(tzinfo=EASTERN)
                if it["booked"] > now.replace(tzinfo=now.tzinfo) and (it["booked"] - now).total_seconds() > 3 * 3600:
                    continue
            out.append(it)
        return out

    return fetch


FETCHERS: dict[str, Callable[..., list[dict[str, Any]]]] = {
    slug: _wrap_rp(slug, label, base, variant) for slug, label, base, variant in RP_TABLE
}
for _s, _l, _b in ZUERCHER_TABLE:
    FETCHERS[_s] = _zuercher_fetcher(_s, _l, _b, first_seen=True)

NEW_COUNTIES = list(FETCHERS)
TIMEOUTS = {slug: 100 for slug in FETCHERS}
TIMEOUTS.update({s: 120 for s, _l, _b in ZUERCHER_TABLE})

INFO: dict[str, dict[str, str]] = {}
for _s, _l, _b, _v in RP_TABLE:
    INFO[_s] = {"label": _l, "source": f"{_l.split(',')[0]} Sheriff Inmate Roster", "photos": "mugshot when posted, else placeholder", "age": "when listed"}
for _s, _l, _b in ZUERCHER_TABLE:
    INFO[_s] = {"label": _l, "source": f"{_l.split(',')[0]} Sheriff Inmate Portal",
                "photos": "placeholder only (GA HB 845)" if _s.endswith("_ga") else "mugshot (inline JPEG) when portal lists one, else placeholder",
                "age": "age field or DOB->age (never printed)"}
