#!/usr/bin/env python3
"""Store pins (post office / library / Costco / Regal) kept on disk, so a restart while every
Overpass server is down still shows them. Plain python, no network:
    python3 tests/test_poi_cache.py          (needs the same packages as tvserver.py)"""
import importlib.util
import json
import os
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TMP = Path(tempfile.mkdtemp(prefix="rvtv-poi-"))
os.environ.update(TV_RUN_DIR=str(TMP), TV_DISPLAY_FILE=str(TMP / "display.json"))   # never the live files
os.environ.update(TV_TOKEN="t", TV_ENV_FILE=str(TMP / "none.env"), TV_LOCATION_FILE=str(TMP / "location.raw"),
                  TV_TOKENS_FILE=str(TMP / "tokens.json"), TV_ITINERARY="")


def load():
    spec = importlib.util.spec_from_file_location("tvserver", ROOT / "tvserver.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    m.RUN_DIR = TMP                                   # never the live .run
    return m


fails = []


def check(name, ok, extra=""):
    print(("ok   " if ok else "FAIL ") + name + ("" if ok else "  " + str(extra)))
    if not ok:
        fails.append(name)


def settle(cache, key, fn):
    """get() starts a refresh thread; wait for it to end."""
    cache.get(key, fn)
    for _ in range(200):
        with cache._lock:
            if not cache._items[key]["busy"]:
                return
        time.sleep(0.01)


KEY = (40.8, -124.1, 50)
PINS = [{"t": "costco", "lat": 40.78, "lon": -124.15}, {"t": "regal", "lat": 40.8, "lon": -124.16}]


def down():
    raise RuntimeError("overpass: all 4 servers failed")


tv = load()
check("poi cache saves to poi.json", tv._poi_bg.file == "poi.json")
settle(tv._poi_bg, KEY, lambda: PINS)
saved = json.loads((TMP / "poi.json").read_text())
check("a good answer is written to disk", saved and saved[0]["key"] == list(KEY) and saved[0]["value"] == PINS, saved)
check("no stray tmp file", not (TMP / "poi.tmp").exists())

# restart: a fresh module reads the file; Overpass is down
tv = load()
check("after a restart the pins are there before any fetch", tv._poi_bg.peek(KEY) == PINS)
v, err, at = tv._poi_bg.get(KEY, down)
check("get() returns the saved pins straight away", v == PINS, v)
check("a saved entry younger than a day is not refetched", not tv._poi_bg._items[KEY]["busy"])

# stale (2 days): refresh runs, fails, pins stay, file unchanged
rows = json.loads((TMP / "poi.json").read_text())
rows[0]["at"] = time.time() - 2 * 86400
(TMP / "poi.json").write_text(json.dumps(rows))
tv = load()
settle(tv._poi_bg, KEY, down)
v, err, at = tv._poi_bg.get(KEY, down)
check("a failed refresh keeps the old pins", v == PINS, v)
check("the failure is reported", err and "failed" in err, err)
check("the failure does not touch the file", json.loads((TMP / "poi.json").read_text())[0]["at"] == rows[0]["at"])

# other bucket for the same place: the board's fallback (peek) sees it after a restart
check("fallback peek finds the saved box", tv._poi_bg.peek((40.8, -124.1, 50)) == PINS)

# too old (31 days): dropped on load
rows[0]["at"] = time.time() - 31 * 86400
(TMP / "poi.json").write_text(json.dumps(rows))
tv = load()
check("pins older than 30 days are dropped", tv._poi_bg.peek(KEY) is None)

# a broken file does not stop the server
(TMP / "poi.json").write_text("{not json")
tv = load()
check("a broken file is skipped", tv._poi_bg.peek(KEY) is None)
settle(tv._poi_bg, KEY, lambda: PINS)
check("and is replaced by the next good answer", json.loads((TMP / "poi.json").read_text())[0]["value"] == PINS)

# caches without a file never write
c = tv.BgCache("plain", ok_ttl=60, fail_ttl=60)
settle(c, ("x",), lambda: [1])
check("a cache without a file writes nothing", sorted(p.name for p in TMP.iterdir() if p.suffix == ".json") == ["poi.json"],
      sorted(p.name for p in TMP.iterdir()))

print("\n%d failed" % len(fails) if fails else "\nall ok")
sys.exit(1 if fails else 0)
