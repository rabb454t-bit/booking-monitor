#!/usr/bin/env python3
"""Offline test: InterOp Web rows that print a home address (Burke GA does, unredacted) never leak it into a post.

Run: python3 test_no_address.py   (no network; exits non-zero on failure)
"""

import sys
from datetime import datetime

sys.argv = sys.argv[:1]
import check_bookings as cb  # noqa: E402
import counties_p300b5 as b5  # noqa: E402
from counties import make_item  # noqa: E402

ADDR = "4821 PINEHURST MILL ROAD, WAYNESBORO, GA"
ADDR2 = "77 OAKDALE AVE, WAYNESBORO, GA 30830"


def row(name: str, address: str, desc: str) -> str:
    cells = "".join(f'<td class="dxgv">{c}</td>' for c in ("W123", "1", "16-13-30", desc, "F", "SUPERIOR"))
    return (f'<tr><td>Name: <b>{name}</b> Status: CURRENTLY BOOKED Sex: M Height: 5\'10" Weight: 180 '
            f'Address: {address} Arrest Date: 12/16/2026 -- BURKE CO SO Days In Jail: 0 Total Bond: 2500.00 '
            f'Warrant# Counts Statute Description</td></tr><table>{cells}</table>')


html = row("DOE, JOHN", ADDR, "POSSESSION OF METHAMPHETAMINE") + row("ROE, RICHARD", ADDR, ADDR2)
recs = b5.interop_parse(html)
assert [r["name"] for r in recs] == ["DOE, JOHN", "ROE, RICHARD"], recs
assert recs[0]["charges"] == ["POSSESSION OF METHAMPHETAMINE"], recs[0]
assert recs[1]["charges"] == [], recs[1]  # an address-shaped charge cell is scrubbed
for r in recs:
    assert "address" not in {k.lower() for k in r}, r
    blob = repr(r).upper()
    for bad in ("PINEHURST", "OAKDALE", "WAYNESBORO", "4821", "30830"):
        assert bad not in blob, (bad, r)
for t in ("123 MAIN ST", "4821 PINEHURST MILL ROAD", "PO BOX 12", "P.O. BOX 9", "WAYNESBORO, GA 30830", "1200 N HWY 25 BYPASS"):
    assert b5.scrub_address(t) == "", t
for t in ("POSSESSION OF METHAMPHETAMINE", "DUI 1ST", "THEFT BY TAKING (FELONY)", "PROBATION VIOLATION - 2 COUNTS"):
    assert b5.scrub_address(t) == t, t

now = cb.now_eastern()
for r in recs:
    item = make_item(county="burke_ga", county_label="Burke County, GA", source_label="Burke County Sheriff Jail Population",
                     raw_id=r["name"], name=r["name"], age=None, sex="male", booked=None, booked_text="Wed, Dec 16, 2026",
                     status="In Custody", charges=r["charges"], charge_note=None if r["charges"] else "Charges not yet posted",
                     extra={})
    post = cb.build_post(item, placeholder=True).upper()
    for bad in ("PINEHURST", "OAKDALE", "WAYNESBORO", "4821", "30830", "ADDRESS"):
        assert bad not in post, (bad, post)
print("test_no_address: OK", datetime.now().isoformat(timespec="seconds"))
