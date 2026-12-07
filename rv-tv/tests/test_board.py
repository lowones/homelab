#!/usr/bin/env python3
"""Checks for the remote BatBoard (/board): who may read it, and the Tools button. No network, no tailscale:
    python3 tests/test_board.py   (needs the packages tvserver.py needs, plus httpx)"""
import asyncio
import importlib.util
import json
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TMP = Path(tempfile.mkdtemp(prefix="rvtv-board-"))
os.environ.update(TV_RUN_DIR=str(TMP), TV_DISPLAY_FILE=str(TMP / "display.json"))   # never the live files
os.environ.update(TV_TOKEN="t", TV_ENV_FILE=str(TMP / "none.env"), TV_TOKENS_FILE=str(TMP / "tokens.json"),
                  TV_LOCATION_FILE=str(TMP / "location.raw"), TV_ITINERARY="", SHELLY_PLUG_HOST="", RV_LIGHTS="",
                  TV_TEXT_TO="", TV_BOARD_LOGINS="me@example.com")
spec = importlib.util.spec_from_file_location("tvserver", ROOT / "tvserver.py")
tv = importlib.util.module_from_spec(spec)
spec.loader.exec_module(tv)
tv.RUN_DIR = TMP                                        # never the live .run (poi.json)

fails = []


def check(name, ok, extra=""):
    print(("ok   " if ok else "FAIL ") + name + ("" if ok else "  " + str(extra)))
    if not ok:
        fails.append(name)


(TMP / "tokens.json").write_text(json.dumps({
    "phone": {"token": "p", "actions": ["status", "display"]},
    "viewer": {"token": "v", "actions": ["display_data"]},
    "guest": {"token": "g", "actions": ["status", "power_on"]},
}))


async def payload(who):
    return {"who": who.name}
tv.board_payload = payload

check("tailnet addresses", tv._tailnet_ip("100.74.199.18") and tv._tailnet_ip("fd7a:115c:a1e0::1")
      and not tv._tailnet_ip("192.168.1.5") and not tv._tailnet_ip("testclient"))

from fastapi.testclient import TestClient
with TestClient(tv.app) as c:
    r = c.get("/board")
    check("/board serves the dashboard page without a token", r.status_code == 200 and "display.js" in r.text)
    check("admin token reads the board", c.get("/board/data", headers={"Authorization": "Bearer t"}).json() == {"who": "admin"})
    check("a token with 'display' reads it (BatBelt)", c.get("/board/data", headers={"Authorization": "Bearer p"}).status_code == 200)
    check("a token with 'display_data' reads it", c.get("/board/data", headers={"Authorization": "Bearer v"}).status_code == 200)
    check("a plain guest token may not", c.get("/board/data", headers={"Authorization": "Bearer g"}).status_code == 403)
    check("a bad token is refused, not passed to tailscale", c.get("/board/data", headers={"Authorization": "Bearer x"}).status_code == 401)
    check("no token, not on the tailnet: refused", c.get("/board/data").status_code == 401)

    # no token, from the tailnet: who it is decides
    tv._tailnet_ip = lambda ip: True
    tv._ts_whois = lambda ip: ("me@example.com", "batphone")
    r = c.get("/board/data")
    check("no token, my Tailscale login: allowed, view only", r.status_code == 200 and r.json() == {"who": "tailnet:batphone"}, r.text)
    tv._ts_whois = lambda ip: ("someone@example.com", "their-laptop")
    check("no token, another login (a shared-in device): refused", c.get("/board/data").status_code == 401)
    tv._ts_whois = lambda ip: (None, None)
    check("no token, whois fails: refused", c.get("/board/data").status_code == 401)
    tv._ts_whois = lambda ip: ("me@example.com", "batphone")
    check("tailnet identity does not open other routes", c.get("/display/data").status_code == 401
          and c.post("/power/off").status_code == 401)
    tv.BOARD_TS_ON = False
    check("TV_BOARD_TAILSCALE=off: no token-free board", c.get("/board/data").status_code == 401)
    tv.BOARD_TS_ON = True

page = tv.GUEST_PAGE if hasattr(tv, "GUEST_PAGE") else ""
check("Tools has a Remote BatBoard button", "location.href='/board?from=guest#'+T" in page)
for f in ("display.js", "display.css"):
    check(f + " knows the board", "board" in (ROOT / "display" / f).read_text())
m = (ROOT / "display" / "widgets" / "map.js").read_text()
check("map: a stop on a drawn post office/library/Costco rings it (300 m)", "export function ringedPoi" in m
      and "S.poiShown, POI_OVERLAP_M" in m and "const POI_OVERLAP_M = 300" in m)

# store pins: a failed refresh falls back to any other box for the same place, wider ones too
tv.NAV_ON = tv.POI_ON = True


async def here():
    return {"lat": 37.65, "lon": -122.49}
tv.current_location = here
tv.get_map = lambda: {"miles": 15, "default": 25}
tv._poi_bg.get = lambda key, fn: (None, "timed out", 0)
seen = []
tv._poi_bg.peek = lambda key: (seen.append(key[2]), [{"t": "post", "lat": 37.6, "lon": -122.4}] if key[2] == 100 else None)[1]
r = asyncio.run(tv.get_poi())
check("15 mi with the 25 mi box failed: uses the 100 mi box", r and r["items"][0]["t"] == "post" and seen == [50, 100], (r, seen))
check("map: pinch and drag only on /board", "touchZoom: BOARD" in m and "dragging: BOARD" in m)

# Regal cinemas: a fourth pin kind, 50 mi limit, drawn and ringed like the others
check("Regal: a cinema with a Regal brand or name", tv.poi_kind({"amenity": "cinema", "brand": "Regal"}) == "regal"
      and tv.poi_kind({"amenity": "cinema", "name": "Regal Stonestown Galleria"}) == "regal"
      and tv.poi_kind({"amenity": "cinema", "name": "AMC Metreon 16"}) is None
      and tv.poi_kind({"shop": "mall", "name": "Regal Plaza"}) is None)
check("Regal: in the Overpass query", '"amenity"="cinema"' in tv.poi_query(37.6, -122.5, 25))
q = tv.poi_query(37.6, -122.5, 50)
check("store query: no name regexes (they time out on a 50 mi box)", "~" not in q, q)
check("store query: wholesale stores and every cinema, sorted locally", '"shop"="wholesale"' in q and 'nwr["amenity"="cinema"](' in q, q)
check("Costco by name only, from the wholesale list", tv.poi_kind({"shop": "wholesale", "name": "Costco Wholesale"}) == "costco"
      and tv.poi_kind({"shop": "wholesale", "name": "Smart Foodservice"}) is None)
parsed = tv.poi_parse([{"type": "node", "lat": 37.7, "lon": -122.4, "tags": {"amenity": "cinema", "brand": "Regal"}}], 37.6, -122.5)
check("Regal: parsed as kind 'regal'", parsed == [{"t": "regal", "lat": 37.7, "lon": -122.4}], parsed)
check("Regal: drawn within 50 mi", r["max_miles_by_kind"].get("regal") == 50.0, r)
check("Regal: the map has a pin for it (bright orange)", "regal:" in m and "#ff7a00" in m)

# the phone: the board centres on BatBelt's last position when it is over 5 mi from the RV and under 24 h old
NOW = 1_800_000_000
RV = {"lat": 37.65, "lon": -122.49}
def phone_at(lat, lon, age):
    tv.away_write({"phone": {"lat": lat, "lon": lon, "at": NOW - age}})
tv.AWAY_FILE = TMP / "away.json"
phone_at(37.75, -122.49, 600)                       # ~6.9 mi north, 10 min old
ph = tv.board_phone(RV, NOW)
check("phone 7 mi away, fresh: sent", ph and ph["lat"] == 37.75 and 6.5 < ph["miles"] < 7.5, ph)
phone_at(37.69, -122.49, 600)                       # ~2.8 mi
check("phone within 5 mi: not sent", tv.board_phone(RV, NOW) is None)
phone_at(37.75, -122.49, 25 * 3600)
check("phone fix over 24 h old: not sent", tv.board_phone(RV, NOW) is None)
tv.AWAY_FILE.unlink()
check("no phone fix yet: not sent", tv.board_phone(RV, NOW) is None)
check("no RV fix: not sent", tv.board_phone(None, NOW) is None)
phone_at(37.75, -122.49, 0)
tv.board_payload = lambda who: asyncio.sleep(0, {"nav": {"here": RV}})
with TestClient(tv.app) as c:
    _t0 = tv.time.time
    tv.time.time = lambda: NOW
    try:
        r = c.get("/board/data", headers={"Authorization": "Bearer t"}).json()
    finally:
        tv.time.time = _t0
check("/board/data carries the phone", (r.get("phone") or {}).get("lat") == 37.75, r)
check("the kiosk route does not add it", "phone" not in __import__("inspect").getsource(tv.display_data))
check("map: white star centred on the phone, board only", "PHONE_STAR" in m and "BOARD && data.phone" in m
      and "const c = ph || h" in m)

print("\n%d failed" % len(fails) if fails else "\nall passed")
sys.exit(1 if fails else 0)
