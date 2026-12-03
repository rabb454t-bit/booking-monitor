#!/usr/bin/env python3
"""Fetchers for County Scout's 50 Midwest/Southeast counties (BM-8): 48 Zuercher portals + Jefferson AL and Madison IN (Tyler New World).

Data-driven: the Zuercher table below feeds the shared parser in counties_tx (`_zuercher_fetcher`), which does
  * DOB -> age conversion (some portals put a real DOB in `dob`; it is converted and never stored or printed),
  * separate ICE / USMS / FEDERAL / DETAINER hold notes (agency field + hold lines), a generic "Hold on file" otherwise,
  * newest-first paging that stops once rows fall out of the 24-48h window,
  * first-seen handling for portals that leave arrest_date empty (such rows are only posted when they newly appear).
Zuercher rosters publish dates only ("time not listed"). Slugs are `<county>_<st>` so they never collide with older counties.
Nothing here is imported from /workspace/county-scout at runtime.
"""

from __future__ import annotations

from typing import Any, Callable
from zoneinfo import ZoneInfo

from counties_more import make_newworld_fetcher
from counties_tx import _zuercher_fetcher

ZUERCHER_TABLE: list[tuple[str, str, str]] = [
    ("benton_ar", "Benton County, AR", "https://benton-so-ar.zuercherportal.com"),
    ("pulaski_ar", "Pulaski County, AR", "https://pulaski-so-ar.zuercherportal.com"),
    ("acadia_la", "Acadia Parish, LA", "https://acadia-so-la.zuercherportal.com"),
    ("iberville_la", "Iberville Parish, LA", "https://iberville-911-la.zuercherportal.com"),
    ("lafourche_la", "Lafourche Parish, LA", "https://lafourche-so-la.zuercherportal.com"),
    ("st_charles_la", "St. Charles Parish, LA", "https://stcharles-so-la.zuercherportal.com"),
    ("st_james_la", "St. James Parish, LA", "https://stjames-so-la.zuercherportal.com"),
    ("brunswick_nc", "Brunswick County, NC", "https://brunswick-so-nc.zuercherportal.com"),
    ("davie_nc", "Davie County, NC", "https://davie-so-nc.zuercherportal.com"),
    ("hoke_nc", "Hoke County, NC", "https://hoke-so-nc.zuercherportal.com"),
    ("nash_nc", "Nash County, NC", "https://nash-911-nc.zuercherportal.com"),
    ("pasquotank_nc", "Pasquotank County, NC", "https://pasquotank-911-nc.zuercherportal.com"),
    ("pender_nc", "Pender County, NC", "https://pender-so-nc.zuercherportal.com"),
    ("anderson_sc", "Anderson County, SC", "https://anderson-so-sc.zuercherportal.com"),
    ("cherokee_sc", "Cherokee County, SC", "https://cherokee-so-sc.zuercherportal.com"),
    ("colleton_sc", "Colleton County, SC", "https://colleton-so-sc.zuercherportal.com"),
    ("kershaw_sc", "Kershaw County, SC", "https://kershaw-so-sc.zuercherportal.com"),
    ("laurens_sc", "Laurens County, SC", "https://laurens-911-sc.zuercherportal.com"),
    ("oconee_sc", "Oconee County, SC", "https://oconee-so-sc.zuercherportal.com"),
    ("pickens_sc", "Pickens County, SC", "https://pickens-so-sc.zuercherportal.com"),
    ("union_sc", "Union County, SC", "https://union-so-sc.zuercherportal.com"),
    ("carter_tn", "Carter County, TN", "https://carter-911-tn.zuercherportal.com"),
    ("fayette_tn", "Fayette County, TN", "https://fayette-911-tn.zuercherportal.com"),
    ("sullivan_tn", "Sullivan County, TN", "https://sullivan-so-tn.zuercherportal.com"),
    ("marshall_ia", "Marshall County, IA", "https://marshall-so-ia.zuercherportal.com"),
    ("wapello_ia", "Wapello County, IA", "https://wapello-so-ia.zuercherportal.com"),
    ("mcdonough_il", "McDonough County, IL", "https://mcdonough-911-il.zuercherportal.com"),
    ("menard_il", "Menard County, IL", "https://menard-911-il.zuercherportal.com"),
    ("rock_island_il", "Rock Island County, IL", "https://rockisland-911-il.zuercherportal.com"),
    ("stephenson_il", "Stephenson County, IL", "https://stephenson-so-il.zuercherportal.com"),
    ("whiteside_il", "Whiteside County, IL", "https://whiteside-so-il.zuercherportal.com"),
    ("jefferson_in", "Jefferson County, IN", "https://jefferson-911-in.zuercherportal.com"),
    ("wayne_in", "Wayne County, IN", "https://wayne-so-in.zuercherportal.com"),
    ("atchison_ks", "Atchison County, KS", "https://atchison-so-ks.zuercherportal.com"),
    ("monroe_mi", "Monroe County, MI", "https://monroe-so-mi.zuercherportal.com"),
    ("winona_mn", "Winona County, MN", "https://winona-so-mn.zuercherportal.com"),
    ("dunklin_mo", "Dunklin County, MO", "https://dunklin-911-mo.zuercherportal.com"),
    ("jackson_mo", "Jackson County, MO", "https://jackson-so-mo.zuercherportal.com"),
    ("seward_ne", "Seward County, NE", "https://seward-911-ne.zuercherportal.com"),
    ("ashland_oh", "Ashland County, OH", "https://ashland-so-oh.zuercherportal.com"),
    ("paulding_oh", "Paulding County, OH", "https://paulding-so-oh.zuercherportal.com"),
    ("preble_oh", "Preble County, OH", "https://preble-so-oh.zuercherportal.com"),
    ("ross_oh", "Ross County, OH", "https://ross-so-oh.zuercherportal.com"),
    ("shelby_oh", "Shelby County, OH", "https://shelby-so-oh.zuercherportal.com"),
    ("lincoln_sd", "Lincoln County, SD", "https://lincoln-so-sd.zuercherportal.com"),
    ("meade_sd", "Meade County, SD", "https://meade-so-sd.zuercherportal.com"),
    ("roberts_sd", "Roberts County, SD", "https://roberts-so-sd.zuercherportal.com"),
    ("grant_wi", "Grant County, WI", "https://grant-so-wi.zuercherportal.com"),
]

FETCHERS: dict[str, Callable[..., list[dict[str, Any]]]] = {
    slug: _zuercher_fetcher(slug, label, base, first_seen=True) for slug, label, base in ZUERCHER_TABLE
}
FETCHERS["jefferson_al"] = make_newworld_fetcher(
    "jefferson_al", "Jefferson County, AL", "https://sheriff.jccal.org/NewWorld.InmateInquiry/AL0010000",
    ZoneInfo("America/Chicago"), "Jefferson County Sheriff Inmate Inquiry",
)
FETCHERS["madison_in"] = make_newworld_fetcher(
    "madison_in", "Madison County, IN", "https://webportal.mcits.site/NewWorld.InmateInquiry/MadisonCountyJail",
    ZoneInfo("America/New_York"), "Madison County Jail Inmate Inquiry",
)
NEW_COUNTIES = list(FETCHERS)
TIMEOUTS = {slug: 100 for slug in FETCHERS}  # a few portals (Anderson SC, Jackson MO) stall intermittently; errors stay isolated per county

INFO: dict[str, dict[str, str]] = {
    slug: {"label": label, "source": f"{label.split(',')[0]} Sheriff Inmate Portal", "photos": "mugshot when portal lists one, else placeholder",
            "age": "age field or DOB->age (never printed)"}
    for slug, label, _ in ZUERCHER_TABLE
}
INFO["jefferson_al"] = {"label": "Jefferson County, AL", "source": "Jefferson County Sheriff Inmate Inquiry", "photos": "mugshot (JPEG)", "age": "age field"}
INFO["madison_in"] = {"label": "Madison County, IN", "source": "Madison County Jail Inmate Inquiry", "photos": "mugshot (JPEG)", "age": "age field"}
