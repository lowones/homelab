#!/usr/bin/env python3
"""Checks for Message on the TV (POST/GET /message): checks on the input, the pop-up sent to the TV, the answer read from
the marker app that opens, putting the old app back, the push to the sender only, no answer, TV errors, a new message
replacing a waiting one. No real TV:   python3 tests/test_message.py   (needs the packages tvserver.py needs + httpx)"""
import asyncio
import importlib.util
import json
import logging
import os
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TMP = Path(tempfile.mkdtemp(prefix="rvtv-msg-"))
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
    "goat": {"token": "m", "actions": ["status", "message"]}}))

check("message is not a default guest action", "message" not in tv.GUEST_ACTIONS and "message" in tv.ALL_ACTIONS)
page = tv.GUEST_PAGE
apps = page[page.index('<div id="v-apps"'):page.index('<div id="v-remote"')]
check("TV apps has the Message button on the message permission, home does not",
      'data-act="message" onclick="view(\'msg\')">Message on the TV</button>' in apps and 'id="v-msg"' in page
      and "view('msg')" not in page[page.index('<div id="v-main"'):page.index('<div id="v-msg"')])
check("view() knows the message page", "msg:'Message'" in page)


class FakeTV:
    """One TV connection: answers the app watch with `prev`, the pop-up with an alert id (or an error), then plays
    `script`: a list of (delay s, app id) foreground changes."""
    def __init__(self, prev="netflix", script=(), alert_error=None):
        self.prev, self.script, self.alert_error = prev, list(script), alert_error
        self.sent, self._q, self.closed = [], None, False

    @property
    def q(self):
        if self._q is None:                 # made inside the server's loop (Python 3.9 ties a Queue to a loop)
            self._q = asyncio.Queue()
        return self._q

    async def send(self, raw):
        m = json.loads(raw)
        self.sent.append(m)
        if m["id"] == "fg":
            await self.q.put({"type": "response", "id": "fg", "payload": {"subscribed": True, "appId": self.prev}})
        elif m["id"] == "al":
            if self.alert_error:
                await self.q.put({"type": "error", "id": "al", "error": self.alert_error})
                return
            await self.q.put({"type": "response", "id": "al", "payload": {"returnValue": True, "alertId": "A1"}})
            asyncio.get_running_loop().create_task(self.play())
        elif m["id"] == "back":
            await self.q.put({"type": "response", "id": "fg", "payload": {"appId": m["payload"]["id"]}})

    async def play(self):
        for delay, app_id in self.script:
            await asyncio.sleep(delay)
            await self.q.put({"type": "response", "id": "fg", "payload": {"appId": app_id}})

    async def recv(self):
        return json.dumps(await self.q.get())

    async def close(self):
        self.closed = True

    def uris(self):
        return [m.get("uri") for m in self.sent]


conn = {"tv": None}


async def fake_connect(*a, **k):
    return conn["tv"]
tv.tv_connect = fake_connect
calls, pushes = [], []


async def fake_call(uri, payload=None, expect_close=False):
    calls.append((uri, payload))
    return {"returnValue": True}
tv.call = fake_call


async def fake_push(title, body, names=None):
    pushes.append((title, body, names))
    return {"sent": 1}
tv.push_all = fake_push


def wait_state(cl, want, secs=5):
    end = time.time() + secs
    while time.time() < end:
        j = cl.get("/message", headers={"Authorization": "Bearer m"}).json()
        if j["state"] in want:
            return j
        time.sleep(0.05)
    return j


from fastapi.testclient import TestClient
with TestClient(tv.app) as cl:
    H = lambda tok: {"Authorization": "Bearer " + tok}
    r = cl.post("/message", json={"text": "hi"}, headers=H("g"))
    check("a default guest may not send a message", r.status_code == 403, r.status_code)
    j = cl.get("/message", headers=H("m")).json()
    check("before any message: state none", j["state"] == "none" and j["id"] == 0, j)
    for body, why in [({"text": ""}, "empty"), ({"text": "x" * 201}, "too long"), ({"text": "a", "options": ["one"]}, "one choice"),
                      ({"text": "a", "options": list("abcde")}, "five choices"), ({"text": "a", "options": ["Yes", "yes"]}, "same twice"),
                      ({"text": "a", "options": ["x" * 21, "b"]}, "long choice"), ({"text": "a", "options": "Yes,No"}, "not a list")]:
        r = cl.post("/message", json=body, headers=H("m"))
        check("refused: " + why, r.status_code == 400, (r.status_code, r.text))

    # Yes/No, answered No after a while; the viewer was in Netflix
    conn["tv"] = t = FakeTV(prev="netflix", script=[(0.1, "com.webos.app.storagemanager")])
    r = cl.post("/message", json={"text": "  Dinner   in 10?  ", "options": ["Yes", "No"]}, headers=H("m"))
    check("send: 200, sending, spaces tidied", r.status_code == 200 and r.json()["text"] == "Dinner in 10?", r.text)
    j = wait_state(cl, ("answered", "error"))
    check("answer No read from the second marker", j["state"] == "answered" and j["answer"] == "No", j)
    al = [m for m in t.sent if m["id"] == "al"][0]["payload"]
    check("pop-up: the text and one button per choice, first focused",
          al["message"] == "Dinner in 10?" and [b["label"] for b in al["buttons"]] == ["Yes", "No"]
          and al["buttons"][0].get("focus") and al["buttons"][1]["params"]["id"] == tv.MESSAGE_MARKERS[1], al)
    time.sleep(2.5)
    back = [m for m in t.sent if m["id"] == "back"]
    check("Netflix put back after the answer", back and back[0]["payload"] == {"id": "netflix"}, t.sent)
    check("push to the sender only", pushes and pushes[-1][0] == "TV answer: No" and pushes[-1][2] == ["goat"], pushes)
    check("the TV connection is closed", t.closed)

    # the viewer switches app before answering: that app is put back
    pushes.clear()
    conn["tv"] = t = FakeTV(prev="netflix", script=[(0.05, "com.webos.app.hdmi1"), (0.1, "com.webos.app.mediadiscovery")])
    cl.post("/message", json={"text": "Coffee?", "options": ["Now", "Later", "No"]}, headers=H("m"))
    j = wait_state(cl, ("answered", "error"))
    time.sleep(1.5)
    back = [m for m in t.sent if m["id"] == "back"]
    check("three choices: first one picked", j["answer"] == "Now", j)
    check("the app on screen when they answered is put back (Mac, not Netflix)", back and back[0]["payload"]["id"] == "com.webos.app.hdmi1", back)

    # a marker app for a choice that was not offered does not count
    conn["tv"] = t = FakeTV(prev="com.webos.app.hdmi1", script=[(0.05, "com.webos.app.lifeonscreen"), (0.05, "com.webos.app.mediadiscovery")])
    cl.post("/message", json={"text": "Ok?", "options": ["Yes", "No"]}, headers=H("m"))
    j = wait_state(cl, ("answered", "error"))
    check("a marker past the offered choices is ignored", j["answer"] == "Yes", j)

    # no answer wanted: one OK button, state shown, no watch afterwards
    conn["tv"] = t = FakeTV()
    cl.post("/message", json={"text": "Leaving in 5"}, headers=H("m"))
    j = wait_state(cl, ("shown", "error"))
    al = [m for m in t.sent if m["id"] == "al"][0]["payload"]
    check("no answer: shown, one OK button", j["state"] == "shown" and al["buttons"] == [{"label": "OK", "focus": True}], (j, al))

    # no answer in time: the pop-up is closed
    tv.MESSAGE_WAIT = 0.3
    conn["tv"] = t = FakeTV()
    cl.post("/message", json={"text": "Still up?", "options": ["Yes", "No"]}, headers=H("m"))
    j = wait_state(cl, ("noanswer", "error"))
    check("no answer in time: noanswer", j["state"] == "noanswer", j)
    check("no answer in time: the pop-up is closed",
          any(m.get("uri") == "ssap://system.notifications/closeAlert" and m["payload"] == {"alertId": "A1"} for m in t.sent), t.sent)
    tv.MESSAGE_WAIT = 600

    # TV refuses the pop-up
    conn["tv"] = FakeTV(alert_error="401 insufficient permissions")
    cl.post("/message", json={"text": "x", "options": ["Yes", "No"]}, headers=H("m"))
    j = wait_state(cl, ("error",))
    check("TV refuses: state error with the reason", j["state"] == "error" and "insufficient" in j["error"], j)

    # TV off
    async def off_connect(*a, **k):
        raise tv.TVUnreachable("no route")
    tv.tv_connect = off_connect
    cl.post("/message", json={"text": "x"}, headers=H("m"))
    j = wait_state(cl, ("error",))
    check("TV off: state error", j["state"] == "error" and "no route" in j["error"], j)
    tv.tv_connect = fake_connect

    # a new message replaces one still waiting, and closes its pop-up
    conn["tv"] = FakeTV()
    cl.post("/message", json={"text": "first", "options": ["Yes", "No"]}, headers=H("m"))
    wait_state(cl, ("waiting",))
    calls.clear()
    conn["tv"] = FakeTV(script=[(0.05, "com.webos.app.mediadiscovery")])
    j = cl.post("/message", json={"text": "second", "options": ["Yes", "No"]}, headers=H("m")).json()
    check("the old pop-up is closed", ("ssap://system.notifications/closeAlert", {"alertId": "A1"}) in calls, calls)
    j = wait_state(cl, ("answered", "error"))
    check("the new message gets the answer", j["text"] == "second" and j["answer"] == "Yes", j)

# ---- push to named tokens only -------------------------------------------------------------------------------------
sentto = []


class PM:
    class PushError(Exception):
        pass
    GONE = ()

    @staticmethod
    def payload(t, b):
        return {}

    @staticmethod
    def send(dev, data, jwt, topic, env):
        sentto.append(dev)
        return 200, ""
tv.push_mod = lambda: PM
tv.push_configured = lambda: True
tv._push_jwt = lambda fresh=False: "j"
tv.push_write({"devices": {"aa": {"name": "batbelt"}, "bb": {"name": "goat"}}})
tv.push_all_blocking("t", "b", names=["goat"])
check("push_all_blocking with names sends to those only", sentto == ["bb"], sentto)
sentto.clear()
tv.push_all_blocking("t", "b")
check("push_all_blocking without names sends to all", sorted(sentto) == ["aa", "bb"], sentto)

print("\n%d failed" % len(fails) if fails else "\nall ok")
sys.exit(1 if fails else 0)
