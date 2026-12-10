#!/usr/bin/env python3
"""Checks for the bat icon: served at the root without a token, and linked from every page. No network:
    python3 tests/test_icons.py   (needs the packages tvserver.py needs, plus httpx)"""
import importlib.util
import os
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TMP = Path(tempfile.mkdtemp(prefix="rvtv-icons-"))
os.environ.update(TV_RUN_DIR=str(TMP), TV_DISPLAY_FILE=str(TMP / "display.json"))   # never the live files
os.environ.update(TV_TOKEN="t", TV_ENV_FILE=str(TMP / "none.env"), TV_TOKENS_FILE=str(TMP / "tokens.json"),
                  TV_LOCATION_FILE=str(TMP / "location.raw"), TV_ITINERARY="", SHELLY_PLUG_HOST="", RV_LIGHTS="",
                  TV_TEXT_TO="")
spec = importlib.util.spec_from_file_location("tvserver", ROOT / "tvserver.py")
tv = importlib.util.module_from_spec(spec)
spec.loader.exec_module(tv)
tv.RUN_DIR = TMP

fails = []


def check(name, ok, extra=""):
    print(("ok   " if ok else "FAIL ") + name + ("" if ok else "  " + str(extra)))
    if not ok:
        fails.append(name)


from fastapi.testclient import TestClient
with TestClient(tv.app) as c:
    for path, kind in [("/favicon.ico", b"\x00\x00\x01\x00"), ("/apple-touch-icon.png", b"\x89PNG"),
                       ("/apple-touch-icon-precomposed.png", b"\x89PNG"),
                       ("/display/static/icons/icon-32.png", b"\x89PNG")]:
        r = c.get(path)
        check(f"{path} served without a token", r.status_code == 200 and r.content.startswith(kind), r.status_code)
    for path in ["/guest", "/display", "/board", "/display/cams"]:
        r = c.get(path)
        check(f"{path} links the icons", r.status_code == 200 and 'href="/favicon.ico"' in r.text
              and 'rel="apple-touch-icon"' in r.text, r.status_code)

print("all good" if not fails else f"{len(fails)} failed")
raise SystemExit(1 if fails else 0)
