#!/usr/bin/env python3
"""Checks for the Remote page (POST /remote/{key}, /screen/{state}), YouTube search (POST /youtube/search) and the
button socket in press_button(). No real TV:   python3 tests/test_remote.py   (needs the packages tvserver.py needs + httpx)"""
import asyncio
import importlib.util
import json
import logging
import os
import socket
import sys
import tempfile
import threading
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TMP = Path(tempfile.mkdtemp(prefix="rvtv-remote-"))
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
(TMP / "tokens.json").write_text(json.dumps({
    "guest": {"token": "g"},
    "remote": {"token": "r", "actions": ["remote"]},
    "noremote": {"token": "x", "actions": ["status", "app"]}}))

check("new pairing list has the button, screen and close permissions",
      {"CONTROL_INPUT_JOYSTICK", "CONTROL_TV_SCREEN", "CLOSE", "CONTROL_INPUT_MEDIA_PLAYBACK"} <= set(tv.PERMS))
check("remote is a guest action (guest role, 12-29)", "remote" in tv.GUEST_ACTIONS and "remote" in tv.ALL_ACTIONS)

page = tv.GUEST_PAGE
apps = page[page.index('<div id="v-apps"'):page.index('<div id="v-remote"')]
home = page[page.index('<div id="v-main"'):page.index('<div id="v-msg"')]
check("TV apps has the Remote button (on the remote permission), home does not",
      'data-act="remote" onclick="view(\'remote\')">Remote</button>' in apps and "view('remote')" not in home
      and 'id="v-remote"' in page)
check("TV apps: one search field, its button says YouTube; no separate YouTube button",
      'onsubmit="ytSearch(event)"' in apps and 'id="ytq"' in apps and "<button>YouTube</button>" in apps
      and "/app/youtube.leanback.v4','Opening YouTube" not in apps)
check("home: Bedroom and TV apps share a row", 'onclick="lightTap(\'bedroom\')">Bedroom</button>\n <button data-act="app" onclick="view(\'apps\')">TV apps</button>' in home)
check("an empty search just opens YouTube", "if(!q){go('/app/youtube.leanback.v4'" in page)
check("view() knows the remote page", "remote:'Remote'" in page)

calls, presses = [], []


async def fake_call(uri, payload=None, expect_close=False):
    calls.append((uri, payload))
    if uri.endswith("/close") and fake_call.not_running:
        raise tv.TVError("app is not running")
    return {"returnValue": True}
fake_call.not_running = False


async def fake_press(name):
    presses.append(name)


real_press = tv.press_button
tv.call, tv.press_button = fake_call, fake_press
real_sleep = asyncio.sleep


async def no_sleep(s):
    await real_sleep(0)


from fastapi.testclient import TestClient
with TestClient(tv.app) as cl:
    H = lambda tok: {"Authorization": "Bearer " + tok}
    r = cl.post("/remote/up", headers=H("x"))
    check("a token without remote may not use the remote", r.status_code == 403, r.status_code)
    r = cl.post("/screen/off", headers=H("x"))
    check("a token without remote may not turn the screen off", r.status_code == 403, r.status_code)

    for k, b in [("up", "UP"), ("ok", "ENTER"), ("back", "BACK"), ("home", "HOME")]:
        presses.clear()
        r = cl.post("/remote/" + k, headers=H("r"))
        check("remote %s presses %s" % (k, b), r.status_code == 200 and presses == [b], (r.status_code, presses))
    calls.clear()
    r = cl.post("/remote/pause", headers=H("r"))
    check("pause goes to media.controls", r.status_code == 200 and calls == [("ssap://media.controls/pause", None)], calls)
    r = cl.post("/remote/power", headers=H("t"))
    check("an unknown key is refused", r.status_code == 400, r.status_code)

    calls.clear()
    r = cl.post("/screen/off", headers=H("r"))
    check("screen off", r.status_code == 200 and calls[0][0].endswith("/power/turnOffScreen")
          and calls[0][1] == {"standbyMode": "active"}, calls)
    r = cl.post("/screen/dim", headers=H("t"))
    check("screen takes on or off only", r.status_code == 400, r.status_code)

    tv.asyncio.sleep = no_sleep
    try:
        calls.clear()
        r = cl.post("/youtube/search", params={"q": "lofi music & rain"}, headers=H("g"))
        check("a guest with app may search YouTube", r.status_code == 200, r.status_code)
        check("search closes YouTube, then opens it on the results",
              [c[0] for c in calls] == ["ssap://system.launcher/close", "ssap://system.launcher/launch"], calls)
        check("the search words are URL-encoded",
              calls[-1][1] == {"id": "youtube.leanback.v4", "params": {
                  "contentTarget": "https://www.youtube.com/tv#/search?q=lofi%20music%20%26%20rain"}}, calls[-1])
        fake_call.not_running = True
        calls.clear()
        r = cl.post("/youtube/search", params={"q": "jazz"}, headers=H("t"))
        check("YouTube not running: still opens it", r.status_code == 200 and calls[-1][0].endswith("/launch"), calls)
        r = cl.post("/youtube/search", params={"q": ""}, headers=H("t"))
        check("an empty search is refused", r.status_code == 422, r.status_code)
        r = cl.post("/youtube/search", params={"q": "x" * 101}, headers=H("t"))
        check("a search over 100 characters is refused", r.status_code == 422, r.status_code)
    finally:
        tv.asyncio.sleep = real_sleep

# ---- press_button against a stand-in button socket ------------------------------------------------------------------
import websockets
from websockets.asyncio.server import serve

got = []


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


class FakeTVws:
    """The main TV socket: answers getPointerInputSocket with the stand-in's address."""
    def __init__(self, path, error=False):
        self.path, self.error, self.out = path, error, []
        self.closed = False

    async def send(self, raw):
        self.out.append(json.loads(raw))

    async def recv(self):
        m = self.out.pop(0)
        if self.error:
            return json.dumps({"type": "error", "id": m["id"], "error": "401 insufficient permissions"})
        return json.dumps({"type": "response", "id": m["id"], "payload": {"socketPath": self.path, "returnValue": True}})

    async def close(self):
        self.closed = True


async def sock_handler(ws):
    async for raw in ws:
        got.append(raw)


async def run_socket_checks():
    port = free_port()
    async with serve(sock_handler, "127.0.0.1", port):
        fake = FakeTVws("ws://127.0.0.1:%d/resources/x/netinput.pointer.sock" % port)

        async def fake_connect(*a, **k):
            return fake
        tv.tv_connect = fake_connect
        await real_press("HOME")
        await real_sleep(0.2)
        check("press_button sends the button over the socket", got == ["type:button\nname:HOME\n\n"], got)
        check("press_button closes the TV connection", fake.closed)

        bad = FakeTVws("", error=True)

        async def bad_connect(*a, **k):
            return bad
        tv.tv_connect = bad_connect
        try:
            await real_press("UP")
            check("no button socket raises TVError", False, "no error")
        except tv.TVError as e:
            check("no button socket raises TVError", "insufficient" in str(e), e)
        check("the TV connection is closed after an error too", bad.closed)

asyncio.run(run_socket_checks())

# ---- token allow / add --remote ----------------------------------------------------------------------------------
import contextlib
import io
with contextlib.redirect_stdout(io.StringIO()):
    tv.token_cmd(["allow", "guest", "message", "away"])
d = json.loads((TMP / "tokens.json").read_text())
check("token allow adds several to a default guest and keeps the link",
      d["guest"]["token"] == "g" and d["guest"]["actions"] == tv.GUEST_ACTIONS + ["message", "away"], d["guest"])
with contextlib.redirect_stdout(io.StringIO()):
    tv.token_cmd(["allow", "guest", "message"])
check("token allow twice adds it once", json.loads((TMP / "tokens.json").read_text())["guest"]["actions"].count("message") == 1)
try:
    tv.token_cmd(["allow", "guest", "admin"])
    check("token allow refuses admin", False)
except SystemExit as e:
    check("token allow refuses admin", "action:" in str(e), e)
with contextlib.redirect_stdout(io.StringIO()):
    tv.token_cmd(["add", "newphone", "--display", "--remote"])
d = json.loads((TMP / "tokens.json").read_text())
check("token add --remote", "remote" in d["newphone"]["actions"] and "display" in d["newphone"]["actions"], d["newphone"])

print("\n%d failed" % len(fails) if fails else "\nall ok")
sys.exit(1 if fails else 0)
