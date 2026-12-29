#!/usr/bin/env python3
"""Checks for Away mode (away.py, /away, the loop, the reminder text, the phone menu) against stand-in relays.
No real Shelly, no real Messages:
    python3 tests/test_away.py   (needs the packages tvserver.py needs, plus httpx; node is optional)"""
import asyncio
import datetime
import importlib.util
import json
import logging
import os
import random
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

ROOT = Path(__file__).resolve().parent.parent
TMP = Path(tempfile.mkdtemp(prefix="rvtv-away-"))
os.environ.update(TV_RUN_DIR=str(TMP), TV_DISPLAY_FILE=str(TMP / "display.json"))   # never the live files
os.environ.update(TV_TOKEN="t", TV_ENV_FILE=str(TMP / "none.env"), TV_TOKENS_FILE=str(TMP / "tokens.json"),
                  TV_LOCATION_FILE=str(TMP / "location.raw"), TV_ITINERARY="", SHELLY_PLUG_HOST="", RV_LIGHTS="",
                  TV_TEXT_TO="")
sys.path.insert(0, str(ROOT))
import away as am

fails = []


def check(name, ok, extra=""):
    print(("ok   " if ok else "FAIL ") + name + ("" if ok else "  " + str(extra)))
    if not ok:
        fails.append(name)


def at(day, hh, mm=0, days=0):
    return datetime.datetime.combine(day + datetime.timedelta(days=days), datetime.time(hh, mm)).timestamp()


# ---- the plan, over many random nights ---------------------------------------------------------------------------
ALL = [am.LIVING, am.BEDROOM, am.OUTSIDE]
night = datetime.date(2026, 12, 1)
sunset = at(night, 16, 50)
bad, counts, handoffs, outside_n, blinks, night_blinks = [], {k: [] for k in ALL}, 0, 0, 0, 0
for seed in range(2000):
    cloudy = seed % 2 == 1
    p = am.make_plan(night, sunset, cloudy, ALL, random.Random(seed))
    ss = p["sessions"]
    by = {k: sorted([s for s in ss if s["light"] == k], key=lambda s: s["start"]) for k in ALL}
    for k in ALL:
        counts[k].append(len([s for s in by[k] if s["why"] == "evening" or s["why"].startswith("after")]))
        for a, b in zip(by[k], by[k][1:]):
            if b["start"] < a["end"] + am.GAP - 0.2:
                bad.append((seed, k, "overlap"))
    ev = [s for s in by[am.LIVING] if s["why"] == "evening"]
    lo = sunset - (3 if cloudy else 1) * 3600
    for s in ev:
        d = s["end"] - s["start"]
        if s["start"] < lo - 0.2 or s["end"] > at(night, 22, 30) + 0.2 or not 30 * 60 - 1 <= d <= 120 * 60 + 1:
            bad.append((seed, "living", s))
    if not 1 <= len(ev) <= 6:
        bad.append((seed, "living count", len(ev)))
    if ev:
        last_dark = ev[-1]["end"]
        hand = [s for s in by[am.BEDROOM] if s["why"] == "after the living room"]
        if len(hand) == 1 and 3 <= hand[0]["start"] - last_dark <= 10.2:
            handoffs += 1
    for s in by[am.BEDROOM]:
        early_ok = s["why"] == "after the living room"          # the last handoff may come before sunset on a dark day
        if (s["start"] < sunset - 0.2 and not early_ok) or s["end"] > at(night, 0, days=1) + 0.2:
            bad.append((seed, "bedroom window", s))
        d = s["end"] - s["start"]
        if s["why"] == "blink":
            blinks += 1
            if not 10 - 1 <= d <= 180 + 1 or (ev and s["start"] < ev[-1]["end"]):
                bad.append((seed, "blink", s))
        elif s["why"] == "evening" and not 15 * 60 - 1 <= d <= 60 * 60 + 1:
            bad.append((seed, "bedroom length", d))
    for s in by[am.OUTSIDE]:
        outside_n += 1
        d = s["end"] - s["start"]
        if s["start"] < sunset + 3600 - 0.2 or s["end"] > at(night, 21, 30) + 0.2 or not 59 <= d <= 601:
            bad.append((seed, "outside", s))
    if len(by[am.OUTSIDE]) > 1:
        bad.append((seed, "outside twice"))
    for s in by[am.LIVING]:
        if s["why"] == "night blink":
            night_blinks += 1
            if s["start"] < at(night, 23) or s["end"] > at(night, 5, days=1) or not 59 <= s["end"] - s["start"] <= 301:
                bad.append((seed, "night blink", s))
check("2000 random nights: every session inside its window, length and count, no overlap per light", not bad, bad[:5])
check("the last living room session hands off to the bedroom 3-10 s after dark, every night", handoffs == 2000, handoffs)
check("outside: on about half the nights, never twice", 800 < outside_n < 1200, outside_n)
check("night blink: about 1 night in 5", 300 < night_blinks < 500, night_blinks)
check("bedroom blinks after the living room goes dark: 1-3 most nights", blinks > 2000, blinks)
mx = max(counts[am.LIVING])
check("living room: several sessions on most nights, up to what fits", 3 <= mx <= 6 and sum(counts[am.LIVING]) / 2000 > 2.5,
      (mx, sum(counts[am.LIVING]) / 2000))
sunny = [s for s in am.make_plan(night, sunset, False, ALL, random.Random(1))["sessions"] if s["light"] == am.LIVING]
cl = [min(s["start"] for s in am.make_plan(night, sunset, True, ALL, random.Random(i))["sessions"] if s["light"] == am.LIVING)
      for i in range(200)]
check("not sunny: the living room can start up to 3 h before sunset", min(cl) < sunset - 2 * 3600 and min(cl) >= sunset - 3 * 3600 - 1)
check("sunny: never before 1 h before sunset", all(s["start"] >= sunset - 3600 - 0.2 for s in sunny))
only = am.make_plan(night, sunset, False, [am.BEDROOM], random.Random(3))["sessions"]
check("a missing light is left out (bedroom only: no handoff, still 1+ sessions)", only and all(s["light"] == am.BEDROOM for s in only))
check("not_sunny: overcast, fog, rain, snow; clear and partly cloudy are sunny",
      [am.not_sunny(c) for c in (0, 1, 2, 3, 45, 61, 95, None)] == [False, False, False, True, True, True, True, False])
check("night_of: 01:00 belongs to the evening before, 07:00 to today",
      am.night_of(datetime.datetime(2026, 12, 2, 1)) == night and am.night_of(datetime.datetime(2026, 12, 1, 7)) == night)

# ---- due(): what to switch, when -----------------------------------------------------------------------------------
S = [{"light": "bedroom", "start": 100, "end": 200}, {"light": "bedroom", "start": 200, "end": 300},
     {"light": "outside_sides", "start": 50, "end": 60}]
check("nothing before the start", am.due(S, 40) == [])
check("on at the start, with the time left", am.due(S, 100) == [(0, "on", 100)])
check("a session missed while the Mac slept (under a minute left) is skipped, not flashed",
      S[2]["state"] == "skipped")
r = am.due(S, 200)
check("a handoff on the same light: no off in between", r == [(1, "on", 100)] and S[0]["state"] == "done", r)
check("the last one goes off at its end", am.due(S, 300) == [(1, "off", 0)])
L = [{"light": "living_room", "start": 0, "end": 1000}]
check("late by more than a minute but 15 min left: still comes on", am.due(L, 100) == [(0, "on", 900)])

# ---- late_start(): Away came on after the evening began --------------------------------------------------------------
P = {"sessions": [{"light": "living_room", "start": 0, "end": 100}, {"light": "bedroom", "start": 50, "end": 500},
                  {"light": "bedroom", "start": 600, "end": 700}]}
am.late_start(P, 200)
check("late start: sessions already over are left out, running and later ones stay",
      [s["start"] for s in P["sessions"]] == [50, 600] and P["late"] == {"at": 200, "dropped": 1}, P)
P = {"sessions": [{"light": "bedroom", "start": 0, "end": 100}]}
am.late_start(P, 1000)
check("late start after the last session: an empty plan, noted", P["sessions"] == [] and P["late"]["dropped"] == 1, P)
P = {"sessions": [{"light": "bedroom", "start": 500, "end": 600}]}
check("on time: nothing dropped, no note", "late" not in am.late_start(P, 100) and len(P["sessions"]) == 1)

# ---- the server ----------------------------------------------------------------------------------------------------
class Relay(BaseHTTPRequestHandler):
    on = {}
    sets = []

    def log_message(self, *a):
        pass

    def do_GET(self):
        u = urlparse(self.path)
        q = {k: v[0] for k, v in parse_qs(u.query).items()}
        port = self.server.server_address[1]
        if u.path == "/rpc/Switch.GetStatus":
            body = {"id": 0, "output": Relay.on.get(port, False)}
        elif u.path == "/rpc/Switch.Set":
            body = {"was_on": Relay.on.get(port, False)}
            Relay.on[port] = q.get("on") == "true"
            Relay.sets.append((port, q))
        else:
            self.send_response(404)
            self.end_headers()
            return
        data = json.dumps(body).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


def serve():
    srv = HTTPServer(("127.0.0.1", 0), Relay)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv.server_address[1]


ports = {n: serve() for n in ALL}
os.environ["RV_LIGHTS"] = ",".join("%s=127.0.0.1:%d" % (n, p) for n, p in ports.items())
spec = importlib.util.spec_from_file_location("tvserver", ROOT / "tvserver.py")
tv = importlib.util.module_from_spec(spec)
spec.loader.exec_module(tv)
logging.getLogger("uvicorn.error").setLevel(logging.ERROR)
tv.AWAY_FILE = TMP / "away.json"
(TMP / "tokens.json").write_text(json.dumps({
    "batbelt": {"token": "b", "actions": ["stops", "location"]},
    "nooff": {"token": "n", "actions": [a for a in tv.GUEST_ACTIONS if a != "power_off"]}}))


async def tv_off(timeout=2.0):
    return "off", "test"
tv.tv_probe = tv_off

from fastapi.testclient import TestClient
H = {"Authorization": "Bearer t"}
with TestClient(tv.app) as c:
    r = c.get("/away", headers=H)
    check("GET /away: off at first, no plan", r.status_code == 200 and r.json()["on"] is False and r.json()["sessions"] == [], r.text)
    check("switching needs power_off", c.post("/away/on", headers={"Authorization": "Bearer n"}).status_code == 403)
    r = c.post("/away/on", headers=H)
    check("POST /away/on: on, saved", r.json()["on"] is True and json.loads(tv.AWAY_FILE.read_text())["on"] is True, r.text)
    check("/status says away", c.get("/status", headers=H).json().get("away") is True)

    # a plan made with a known sunset; weather is stubbed
    today = datetime.date.today()

    async def weather():
        return {"data": {"days": [{"date": today.isoformat(), "set": "%sT16:50" % today.isoformat(), "code": 61}]}}
    tv.get_weather = weather
    p = asyncio.run(tv._away_plan(today))
    check("plan: sunset from the weather, rain = not sunny", p["not_sunny"] is True and not p["sunset_guessed"]
          and time.strftime("%H:%M", time.localtime(p["sunset"])) == "16:50", p)

    async def no_weather():
        raise RuntimeError("offline")
    tv.get_weather = no_weather
    p2 = asyncio.run(tv._away_plan(today))
    check("plan without weather: sunset guessed at 17:00", p2["sunset_guessed"] is True)

    v = tv._away_view({"plan": dict(p, late={"at": p["sunset"], "dropped": 2})})
    check("the view gives sunset and the late start in RV time, with the zone",
          v["sunset_text"] == "16:50" and v["late_text"] == "16:50" and v["tz"] == time.strftime("%Z", time.localtime(p["sunset"])), v)

    # the light test switches each light with the relay's own off timer
    Relay.sets = []
    r = c.post("/away/test", headers=H)
    check("POST /away/test: test running", r.json()["test"] is True)
    t = tv._away["test"]["sessions"]
    for s in t:                                             # squeeze two minutes into a moment
        s["start"] -= 1000 if s["light"] == "living_room" and s["why"] == "test" else 0
    deadline = time.time() + 8
    while time.time() < deadline and not any(q.get("on") == "true" for _, q in Relay.sets):
        time.sleep(0.3)
    ons = [q for _, q in Relay.sets if q.get("on") == "true"]
    check("the loop switches a due light on, with toggle_after as a backstop", ons and "toggle_after" in ons[0], Relay.sets)

    # phone time zone from BatBelt's upload
    body = [{"event": "park", "at": "2026-12-01T08:00:00-05:00", "lat": 42.0, "lon": -83.6}]
    r = c.post("/display/stop", headers={"Authorization": "Bearer b"}, json=body)
    tz = json.loads(tv.AWAY_FILE.read_text()).get("phone_tz") or {}
    check("BatBelt's upload notes the phone's UTC offset (-05:00)", r.status_code == 200 and tz.get("offset_min") == -300, (r.text, tz))

    # off: every light off, plan gone
    Relay.on = {p: True for p in ports.values()}
    tv._away["test"] = None
    r = c.post("/away/off", headers=H)
    check("POST /away/off: off, every light switched off", r.json()["on"] is False and not any(Relay.on.values()), Relay.on)

# ---- the 8:30 reminder (phone time) --------------------------------------------------------------------------------
sent = []
tv.send_imessage = lambda to, body: sent.append((to, body))
tv.TEXT_TO = ["+15550000000"]
tv.ITIN_SOURCES = ["x"]
tv.reminder_today = lambda day: {"text": "Propane check", "date": day.isoformat()}
utc = datetime.datetime(2026, 12, 1, 13, 29, tzinfo=datetime.timezone.utc).timestamp()   # 8:29 in Michigan (-05:00)
d = {"on": True, "phone_tz": {"offset_min": -300, "at": utc}}
check("8:29 phone time: not yet", asyncio.run(tv._away_remind(d, utc)) is False and not sent)
check("8:30 phone time: sent once", asyncio.run(tv._away_remind(d, utc + 60)) is True and len(sent) == 1
      and "Propane check" in sent[0][1] and sent[0][1].startswith("Reminder (Tue Dec 1)"), sent)
check("not again the same day", asyncio.run(tv._away_remind(d, utc + 3600)) is False and len(sent) == 1)
d2 = {"on": True, "phone_tz": {"offset_min": -300, "at": utc - 5 * 86400}}
mac_830 = datetime.datetime.combine(datetime.date(2026, 12, 1), datetime.time(8, 31)).timestamp()
check("a stale phone offset falls back to the Mac's clock", asyncio.run(tv._away_remind(d2, mac_830)) is True
      and d2["reminder_last"]["clock"] == "mac", d2)
d3 = {"on": True}
tv.reminder_today = lambda day: None
check("nothing on the sheet: no text, noted", asyncio.run(tv._away_remind(d3, mac_830)) is True and len(sent) == 2
      and d3["reminder_last"]["why"] == "nothing on the sheet today", d3)


def boom(to, body):
    raise RuntimeError("Messages did not answer")
tv.send_imessage = boom
tv.reminder_today = lambda day: {"text": "x", "date": day.isoformat()}
d4 = {"on": True}
asyncio.run(tv._away_remind(d4, mac_830))
check("a failed send retries in 10 min, the day stays open", d4.get("reminded") is None and d4["remind_retry"] == mac_830 + 600, d4)

# ---- modes and AUTO ---------------------------------------------------------------------------------------------------
RV = {"lat": 40.4557, "lon": -124.0559, "label": "Scotia", "source": "pin"}
loc_now = dict(RV)


async def cur_loc():
    return dict(loc_now)
tv.current_location = cur_loc
pushes = []


async def fake_push(title, body):
    pushes.append((title, body))
    return {"sent": 1}
tv.push_all = fake_push
offs = []


async def fake_off():
    offs.append(1)
tv._away_lights_off = fake_off
tv.AWAY_FILE.write_text("{}")
with TestClient(tv.app) as c:
    tv._away["task"].cancel()                           # drive the ticks by hand
    check("no mode saved: AUTO", c.get("/away", headers=H).json()["mode"] == "auto")
    now = time.time()
    r = c.post("/phone/where", headers={"Authorization": "Bearer b"},
               json={"lat": 42.28, "lon": -83.74, "at": datetime.datetime.fromtimestamp(now).astimezone().isoformat()})
    d = json.loads(tv.AWAY_FILE.read_text())
    check("BatBelt check-in stores the phone position", r.json()["used"] is True and abs(d["phone"]["lat"] - 42.28) < 1e-9, (r.text, d))
    check("a check-in with poor accuracy is not used", c.post("/phone/where", headers={"Authorization": "Bearer b"},
          json={"lat": 1, "lon": 1, "at": "2026-12-01T08:00:00-05:00", "acc": 9000}).json()["used"] is False)
    check("check-in needs the location permission", c.post("/phone/where", headers={"Authorization": "Bearer n"},
          json={"lat": 1, "lon": 1}).status_code == 403)
    asyncio.run(tv.away_tick())
    v = c.get("/away", headers=H).json()
    check("AUTO: phone ~1900 mi away turns Away on, with a push", v["on"] is True and v["by"] == "auto"
          and 1700 < v["auto"]["mi"] < 2100 and pushes and pushes[-1][0] == "Away mode on", (v, pushes))
    check("/status reports the mode", c.get("/status", headers=H).json().get("away_mode") == "auto")
    # 100 mi away: between the limits, nothing changes
    d = json.loads(tv.AWAY_FILE.read_text())
    d["phone"] = {"lat": RV["lat"] + 1.3, "lon": RV["lon"], "at": now + 10, "got": now + 10}
    tv.AWAY_FILE.write_text(json.dumps(d))
    asyncio.run(tv.away_tick())
    v = c.get("/away", headers=H).json()
    check("AUTO: 90 mi away keeps Away on (no flapping)", v["on"] is True and 80 < v["auto"]["mi"] < 100, v["auto"])
    d = json.loads(tv.AWAY_FILE.read_text())
    d["phone"] = {"lat": RV["lat"] + 0.02, "lon": RV["lon"], "at": now + 20, "got": now + 20}
    tv.AWAY_FILE.write_text(json.dumps(d))
    n = len(pushes)
    asyncio.run(tv.away_tick())
    v = c.get("/away", headers=H).json()
    check("AUTO: back within 5 mi turns Away off, lights off, with a push", v["on"] is False and offs
          and len(pushes) == n + 1 and pushes[-1][0] == "Away mode off", (v, pushes))
    # move day: far away but the RV is moving, so no switch on
    loc_now = dict(RV, schedule={"city": "Elsewhere"})
    d = json.loads(tv.AWAY_FILE.read_text())
    d["phone"] = {"lat": 38.0, "lon": -122.0, "at": now + 30, "got": now + 30}
    d["auto_checked"] = 0
    tv.AWAY_FILE.write_text(json.dumps(d))
    asyncio.run(tv.away_tick())
    v = c.get("/away", headers=H).json()
    check("AUTO: a move day is no exception (on past 200 mi)", v["on"] is True, v["auto"])
    loc_now = dict(RV)
    c.post("/away/home", headers=H)
    # HOME and AWAY override AUTO
    r = c.post("/away/away", headers=H).json()
    check("AWAY: on whatever the distance", r["on"] is True and r["mode"] == "away")
    d = json.loads(tv.AWAY_FILE.read_text())
    d["phone"] = {"lat": RV["lat"], "lon": RV["lon"], "at": now + 40, "got": now + 40}
    tv.AWAY_FILE.write_text(json.dumps(d))
    asyncio.run(tv.away_tick())
    check("AWAY: phone at the RV does not switch it off", c.get("/away", headers=H).json()["on"] is True)
    offs.clear()
    r = c.post("/away/home", headers=H).json()
    check("HOME: off, lights off", r["on"] is False and r["mode"] == "home" and offs)
    d = json.loads(tv.AWAY_FILE.read_text())
    d["phone"] = {"lat": 42.28, "lon": -83.74, "at": now + 50, "got": now + 50}
    tv.AWAY_FILE.write_text(json.dumps(d))
    asyncio.run(tv.away_tick())
    check("HOME: phone far away does not switch it on", c.get("/away", headers=H).json()["on"] is False)
    r = c.post("/away/auto", headers=H).json()
    asyncio.run(tv.away_tick())
    check("back to AUTO: decides at once (far away: on)", c.get("/away", headers=H).json()["on"] is True)
    check("old names still work: off = HOME", c.post("/away/off", headers=H).json()["mode"] == "home")
    body = [{"event": "park", "at": datetime.datetime.fromtimestamp(now + 60).astimezone().isoformat(), "lat": 40.0, "lon": -124.0}]
    c.post("/display/stop", headers={"Authorization": "Bearer b"}, json=body)
    check("a BatBelt park also updates the phone position", abs(json.loads(tv.AWAY_FILE.read_text())["phone"]["lat"] - 40.0) < 1e-9)

# ---- the phone menu --------------------------------------------------------------------------------------------------
page = tv.GUEST_PAGE
check("Tools has an Away button that opens the Away page", "onclick=\"view('away')\">Away</button>" in page and 'id="v-away"' in page)
check("the status line says AWAY when on", "if(j.away)line='AWAY - '+line;" in page)
js_only = page[page.index("<script>"):page.index("</script>")]
check("no confirm/alert/prompt pop-ups: BatBelt's web view answers them no", not __import__("re").search(r"[^.\w](confirm|alert|prompt)\(", js_only))
check("HOME while away takes a second tap", "Tap HOME again to turn Away off" in page)
check("the Away page has AUTO / HOME / AWAY", all("onclick=\"awayMode('%s')\"" % m in page for m in ("auto", "home", "away")))
node = shutil.which("node")
if not node and shutil.which("osascript"):          # neverland has no node: macOS's own JavaScript checks the syntax
    f = TMP / "page.js"
    f.write_text(page[page.index("<script>") + 8:page.index("</script>")])
    r = subprocess.run(["osascript", "-l", "JavaScript", "-e",
                        'ObjC.import("Foundation"); new Function($.NSString.stringWithContentsOfFileEncodingError("%s", 4, null).js); "ok"' % f],
                       capture_output=True, text=True)
    check("the whole page script still parses (macOS JavaScript)", r.stdout.strip() == "ok", r.stderr[:300])
if node:
    f = TMP / "page.js"
    f.write_text(page[page.index("<script>") + 8:page.index("</script>")])
    r = subprocess.run([node, "--check", str(f)], capture_output=True, text=True)
    check("the whole page script still parses (node --check)", r.returncode == 0, r.stderr[:300])
    # BatBoard's TV strip with a tiny stand-in DOM: the red Away badge comes first when away, not otherwise
    js = """
const mk = () => ({kids: [], className: '', textContent: '', appendChild(c) { this.kids.push(c) },
  replaceChildren() { this.kids = [] }});
globalThis.document = {createElement: () => mk(), createTextNode: t => ({textContent: t})};
const w = (await import(process.argv[1])).default;
const el = mk();
w.render(el, {tv: {power: 'off', away: true, lights: []}});
const a = el.kids[0] && el.kids[0].className === 'away-badge' && /Away/.test(el.kids[0].textContent);
w.render(el, {tv: {power: 'off', away: false, lights: []}});
console.log(a && !el.kids.some(k => k.className === 'away-badge') ? 'ok' : 'bad');
"""
    r = subprocess.run([node, "--input-type=module", "-e", js, str(ROOT / "display" / "widgets" / "tv.js")],
                       capture_output=True, text=True)
    check("BatBoard shows the red Away badge first when away, and not when home", r.stdout.strip() == "ok",
          r.stdout + r.stderr[:300])

shutil.rmtree(TMP, ignore_errors=True)
print("\n%d failed" % len(fails) if fails else "\nall passed")
sys.exit(1 if fails else 0)
