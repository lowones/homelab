#!/usr/bin/env python3
"""Checks for the guest role (2026-12-29): what a default guest token may and may not reach, what an owner token
(token add --full) adds, the Away state kept out of /status, BatBoard opened by a guest without copying or texting the
move-day destination, and the page buttons tagged with the matching permissions.
No real TV:   python3 tests/test_guest.py   (needs the packages tvserver.py needs + httpx)"""
import contextlib
import importlib.util
import io
import json
import logging
import os
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TMP = Path(tempfile.mkdtemp(prefix="rvtv-guest-"))
os.environ.update(TV_RUN_DIR=str(TMP), TV_DISPLAY_FILE=str(TMP / "display.json"))   # never the live files
os.environ.update(TV_TOKEN="t", TV_ENV_FILE=str(TMP / "none.env"), TV_TOKENS_FILE=str(TMP / "tokens.json"),
                  TV_LOCATION_FILE=str(TMP / "location.raw"), TV_ITINERARY="", SHELLY_PLUG_HOST="", RV_LIGHTS="")
sys.path.insert(0, str(ROOT))

fails = []


def check(name, ok, extra=""):
    print(("ok   " if ok else "FAIL ") + name + ("" if ok else "  " + str(extra)))
    if not ok:
        fails.append(name)


spec = importlib.util.spec_from_file_location("tvserver", ROOT / "tvserver.py")
tv = importlib.util.module_from_spec(spec)
spec.loader.exec_module(tv)
logging.getLogger("uvicorn.error").setLevel(logging.ERROR)
(TMP / "tokens.json").write_text(json.dumps({"guest": {"token": "g"}}))
with contextlib.redirect_stdout(io.StringIO()):
    tv.token_cmd(["add", "owner", "--full", "--location"])
data = json.loads((TMP / "tokens.json").read_text())
OWNER_TOK = data["owner"]["token"]

check("token add --full: guest set + owner set (+ location), no admin",
      set(data["owner"]["actions"]) == set(tv.GUEST_ACTIONS + tv.OWNER_ACTIONS + ["stops", "location"])
      and "admin" not in data["owner"]["actions"], data["owner"])
check("guest set: no input, message, display, site, away, debug",
      not {"input", "message", "display", "site", "away", "debug"} & set(tv.GUEST_ACTIONS), tv.GUEST_ACTIONS)


async def tv_on(timeout=2.0):
    return "on", None


async def fake_call(uri, payload=None, expect_close=False):
    if uri.endswith("getVolume"):
        return {"volumeStatus": {"volume": 9, "muteStatus": False}}
    return {"appId": "netflix", "returnValue": True}


async def no_lights():
    return []


opened, side = [], []


async def fake_open(tvflag, page="dashboard"):
    opened.append(page)
    return {"open": True, "page": page}


async def fake_copy():
    side.append("copy")
    return {"copied": True}


async def fake_text():
    side.append("text")
    return {"sent": 1}


tv.tv_probe, tv.call, tv.light_states = tv_on, fake_call, no_lights
tv._display_open, tv.copy_destination, tv.text_destination = fake_open, fake_copy, fake_text
tv.batcam_close = lambda: None


# The owner checks below call real owner routes (Prep for move, UPS arm/test, BatCam, ...). They must never reach the
# Mac: on 2026-12-30 this test started a real Prep for move, which stopped the live tvserver, location agent and
# camera tunnel a minute later. So no launchd jobs, AppleScript or app launching from here; attempts are recorded.
blocked = []


class NoMacSideEffects:
    BLOCK = {"launchctl", "osascript", "open", "killall", "pkill", "shortcuts", "shutdown", "pmset"}

    def __getattr__(self, name):
        return getattr(_real_subprocess, name)

    def _blocked(self, args):
        """True (and recorded) for a command that would touch the Mac; it then runs `false` instead."""
        argv = args if isinstance(args, (list, tuple)) else str(args).split()
        if argv and os.path.basename(str(argv[0])) in self.BLOCK:
            blocked.append(" ".join(map(str, argv))[:120])
            return True
        return False

    def run(self, args, *a, **k):
        return _real_subprocess.run(["false"] if self._blocked(args) else args, *a, **k)

    def Popen(self, args, *a, **k):
        return _real_subprocess.Popen(["false"] if self._blocked(args) else args, *a, **k)


_real_subprocess = tv.subprocess
tv.subprocess = NoMacSideEffects()
tv.prep_spawn = lambda plan: blocked.append("prep_spawn") or "stub"
tv.oneshot_job = lambda label, *a, **k: blocked.append("oneshot " + label) or "stub"
tv.COPY_ON_OPEN, tv.TEXT_TO = True, ["+15550000000"]
tv.SHEET_URL = "https://example.invalid/sheet"

from fastapi.testclient import TestClient
with TestClient(tv.app) as cl:
    G = {"Authorization": "Bearer g"}
    O = {"Authorization": "Bearer " + OWNER_TOK}

    j = cl.get("/status", headers=G).json()
    check("/status for a guest: no Away state", j.get("power") == "on" and "away" not in j and "away_mode" not in j, j)
    j = cl.get("/status", headers=O).json()
    check("/status for the owner: Away state included", "away" in j and "away_mode" in j, j)

    denied = [("POST", "/input/HDMI_1"), ("POST", "/message"), ("GET", "/message"), ("GET", "/away"),
              ("POST", "/away/home"), ("POST", "/tools/fixip?apply=0"), ("GET", "/tools/plug"), ("GET", "/tools/lights"),
              ("GET", "/tools/cams"), ("GET", "/push"), ("GET", "/ups/log"), ("GET", "/ups/stays"),
              ("GET", "/tools/site/candidates"), ("POST", "/tools/site/set"), ("POST", "/display/batcam?tv=false"),
              ("POST", "/batcam/link"), ("POST", "/display/batcam/do?action=top"), ("POST", "/tools/prepmove/start"),
              ("GET", "/tools/prepmove/status"), ("POST", "/push/test"), ("POST", "/ups/arm"), ("POST", "/ups/test"),
              ("POST", "/ups/disarm"), ("GET", "/tools/stops/status"), ("POST", "/display/cams"),
              ("POST", "/display/open?page=sheet&tv=false")]
    got = {(m, p): cl.request(m, p, headers=G).status_code for m, p in denied}
    check("guest refused (403) on owner things", all(c == 403 for c in got.values()), {k: v for k, v in got.items() if v != 403})
    got = {(m, p): cl.request(m, p, headers=O).status_code for m, p in denied}
    check("owner not refused on any of them", all(c != 403 for c in got.values()), {k: v for k, v in got.items() if v == 403})
    check("the owner checks' Mac commands (Safari, UPS launchd job) were caught, none ran", len(blocked) >= 1, blocked)

    allowed = [("GET", "/lights"), ("GET", "/ups"), ("GET", "/tools/nettest/status"), ("GET", "/display/state"),
               ("POST", "/display/map?miles=40"), ("GET", "/whoami")]
    got = {(m, p): cl.request(m, p, headers=G).status_code for m, p in allowed}
    check("guest allowed: lights list, UPS state (beeper), network test, BatBoard state and width",
          all(c != 403 and c != 401 for c in got.values()), got)

    opened.clear(), side.clear()
    r = cl.post("/display/open?tv=false", headers=G)
    check("guest opens BatBoard", r.status_code == 200 and opened == ["dashboard"], (r.status_code, r.text))
    check("... without copying or texting the move-day destination", side == [], side)
    opened.clear(), side.clear()
    r = cl.post("/display/open?tv=false", headers=O)
    check("owner opening BatBoard still copies and texts", r.status_code == 200 and side == ["copy", "text"], side)
    w = cl.get("/whoami", headers=G).json()
    check("whoami lists the guest set", sorted(w["actions"]) == sorted(tv.GUEST_ACTIONS), w)

page = tv.GUEST_PAGE
want = {"onclick=\"view('tools')\">Tools": "tools", "onclick=\"view('nettest')\">Network test": "nettest",
        "onclick=\"view('check')\">Check/Debug": "debug", "onclick=\"pcTap()\"": "powercycle",
        "onclick=\"view('lights')\">Lights": "lights", "onclick=\"view('away')\">Away": "away",
        "onclick=\"upsBeeper()\"": "ups_beeper", "onclick=\"pmTap()\"": "display",
        "onclick=\"siteOpen()\">Set location": "site", "onclick=\"batboard()\"": "board",
        "onclick=\"go('/display/close'": "board", "onclick=\"go('/input/HDMI_1'": "input",
        "onclick=\"go('/display/open?page=sheet'": "display", "onclick=\"view('cam')\">BatCam": "display",
        "onclick=\"view('msg')\">Message on the TV": "message", "onclick=\"view('remote')\">Remote": "remote",
        "data-light=\"bedroom\"": "lights", "location.href='/board?from=guest#'": "display"}
bad = {}
for frag, act in want.items():
    i = page.find(frag)
    tag = page[page.rfind("<", 0, i):i] if i >= 0 else ""
    if 'data-act="%s"' % act not in tag:
        bad[frag] = tag[-90:]
check("page buttons carry the permission their routes check", not bad, bad)
check("BatBoard slider state loads for board holders", "if(can('display')||can('board')){" in page)

print("\n%d failed" % len(fails) if fails else "\nall ok")
sys.exit(1 if fails else 0)
