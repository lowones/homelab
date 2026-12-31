#!/usr/bin/env python3
"""Car alerts: drive.low-ones.com alerts pushed to BatBelt. No network, no real push:
    python3 tests/test_car_alerts.py   (needs the packages tvserver.py needs)"""
import asyncio
import json
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TMP = Path(tempfile.mkdtemp(prefix="rvtv-caralerts-"))
os.environ.update(TV_RUN_DIR=str(TMP), TV_DISPLAY_FILE=str(TMP / "display.json"))   # never the live files
os.environ.update(TV_TOKEN="t", TV_ENV_FILE=str(TMP / "none.env"), TV_TOKENS_FILE=str(TMP / "tokens.json"),
                  TV_LOCATION_FILE=str(TMP / "location.raw"), TV_ITINERARY="", SHELLY_PLUG_HOST="", RV_LIGHTS="",
                  TV_TEXT_TO="", APNS_KEY_ID="", DRIVE_TOKEN="")
sys.path.insert(0, str(ROOT))
import tvserver as tv

fails = []


def check(name, ok, extra=""):
    print(("ok   " if ok else "FAIL ") + name + ("" if ok else "  " + str(extra)))
    if not ok:
        fails.append(name)


server = {"alerts": [], "last": 0}
asked, pushed = [], []


def fetch(after):
    asked.append(after)
    al = [a for a in server["alerts"] if a["seq"] > after]
    return {"alerts": al, "last": server["last"]}


async def push(title, body, names=None):
    pushed.append((title, body, names))
    return {"sent": 1}


def tick():
    return asyncio.run(tv.car_alerts_tick(fetch=fetch, push=push))


check("loop not started without DRIVE_TOKEN", tv.DRIVE_TOKEN == "")
server.update(alerts=[{"seq": 4, "rule": "v12_low", "message": "old", "car": "Volt"}], last=4)
check("first poll: no push, cursor set", (tick(), pushed) == (0, []))
check("cursor saved at last", json.loads(tv.CAR_ALERTS_FILE.read_text()) == {"after": 4})
check("nothing new: no push", (tick(), pushed) == (0, []))
server["alerts"].append({"seq": 6, "rule": "check_engine", "message": "Check-engine light ON (P0AFA)", "car": "Volt"})
server["alerts"].append({"seq": 7, "rule": "cell", "message": "Cell 40 at 3.10 V", "car": None})
server["last"] = 7
check("two new pushed", tick() == 2)
check("push text", pushed == [("Volt alert", "Check-engine light ON (P0AFA)", ["batbelt"]),
                              ("Car alert", "Cell 40 at 3.10 V", ["batbelt"])], pushed)
check("asked after the cursor", asked[-1] == 4)
check("cursor moved", json.loads(tv.CAR_ALERTS_FILE.read_text()) == {"after": 7})
check("no repeat", (tick(), len(pushed)) == (0, 2))


def boom(after):
    raise OSError("offline")


try:
    asyncio.run(tv.car_alerts_tick(fetch=boom, push=push))
    check("offline raises for the loop to log", False)
except OSError:
    check("offline raises for the loop to log", True)
check("cursor kept when offline", json.loads(tv.CAR_ALERTS_FILE.read_text()) == {"after": 7})

print("\n%d failed" % len(fails) if fails else "\nall passed")
sys.exit(1 if fails else 0)
