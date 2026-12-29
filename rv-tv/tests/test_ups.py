#!/usr/bin/env python3
"""Checks for the Starlink UPS: the NUT client against a fake NUT server, the alert pushes, the move power-down
watcher (upswatch.py) with a fake clock, and push topics for a second app. No network:
    python3 tests/test_ups.py   (needs the packages tvserver.py needs, plus httpx)"""
import importlib.util
import json
import os
import socketserver
import sys
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TMP = Path(tempfile.mkdtemp(prefix="rvtv-ups-"))
os.environ.update(TV_RUN_DIR=str(TMP), TV_DISPLAY_FILE=str(TMP / "display.json"))   # never the live files
os.environ.update(TV_TOKEN="t", TV_ENV_FILE=str(TMP / "none.env"), TV_TOKENS_FILE=str(TMP / "tokens.json"),
                  TV_LOCATION_FILE=str(TMP / "location.raw"), TV_ITINERARY="", SHELLY_PLUG_HOST="", RV_LIGHTS="",
                  TV_TEXT_TO="", TV_UPS_HOST="", TV_UPS_USER="CHANGE_ME", TV_UPS_PASSWORD="CHANGE_ME",
                  TV_RUN_DIR=str(TMP / "run"))
sys.path.insert(0, str(ROOT))
import nut  # noqa: E402
import upswatch  # noqa: E402

fails = []


def check(name, ok, extra=""):
    print(("ok   " if ok else "FAIL ") + name + ("" if ok else "  " + str(extra)))
    if not ok:
        fails.append(name)


# ---- a fake NUT server ----
UPS = {"ups.status": "OL", "battery.charge": "100", "battery.runtime": "5150", "ups.load": "8"}
SEEN = []


class Fake(socketserver.StreamRequestHandler):
    def handle(self):
        user = pw = None
        for raw in self.rfile:
            line = raw.decode().strip()
            SEEN.append(line)
            w = line.split(" ")
            if line == "LIST VAR ups":
                out = ["BEGIN LIST VAR ups"] + ['VAR ups %s "%s"' % kv for kv in UPS.items()] + ["END LIST VAR ups"]
            elif w[0] == "USERNAME":
                user, out = w[1].strip('"'), ["OK"]
            elif w[0] == "PASSWORD":
                pw = w[1].strip('"')
                out = ["OK"] if (user, pw) == ("u", "p") else ["ERR ACCESS-DENIED"]
            elif w[0] == "LOGIN":
                out = ["OK"]
            elif w[0] in ("INSTCMD", "SET"):
                out = ["OK"] if (user, pw) == ("u", "p") else ["ERR ACCESS-DENIED"]
            elif w[0] == "LOGOUT":
                self.wfile.write(b"OK Goodbye\n")
                return
            else:
                out = ["ERR UNKNOWN-COMMAND"]
            self.wfile.write(("\n".join(out) + "\n").encode())


srv = socketserver.ThreadingTCPServer(("127.0.0.1", 0), Fake)
srv.daemon_threads = True
threading.Thread(target=srv.serve_forever, daemon=True).start()
PORT = srv.server_address[1]

v = nut.read_vars("127.0.0.1", port=PORT)
check("nut: reads the variables", v.get("ups.status") == "OL" and v.get("battery.runtime") == "5150", v)
check("nut: a command with the login", nut.command("127.0.0.1", "shutdown.return", "u", "p", port=PORT) == "OK"
      and "INSTCMD ups shutdown.return" in SEEN)
try:
    nut.command("127.0.0.1", "shutdown.return", "u", "wrong", port=PORT)
    check("nut: a wrong password raises", False)
except nut.NutError as e:
    check("nut: a wrong password raises", "ACCESS-DENIED" in str(e), e)
check("nut: set_var", nut.set_var("127.0.0.1", "ups.delay.shutdown", "20", "u", "p", port=PORT) == "OK"
      and 'SET VAR ups ups.delay.shutdown "20"' in SEEN)
try:
    nut.command("127.0.0.1", "load.off; rm", "u", "p", port=PORT)
    check("nut: refuses odd command names", False)
except nut.NutError:
    check("nut: refuses odd command names", True)
try:
    nut.read_vars("127.0.0.1", port=1, timeout=1)
    check("nut: unreachable raises NutError", False)
except nut.NutError:
    check("nut: unreachable raises NutError", True)

# ---- the watcher, with a fake clock and a fake UPS ----


class Clock:
    def __init__(self):
        self.t = 1000.0

    def now(self):
        return self.t

    def sleep(self, s):
        self.t += s


class FakeNut:
    NutError = nut.NutError
    flags = staticmethod(nut.flags)

    def __init__(self, status_at):
        self.status_at, self.cmds, self.sets = status_at, [], []

    def read_vars(self, host, ups="ups"):
        return {"ups.status": self.status_at(clock.t)}

    def command(self, host, cmd, **kw):
        self.cmds.append((cmd, clock.t))
        return "OK"

    def set_var(self, host, var, val, **kw):
        self.sets.append((var, val))
        return "OK"


upswatch.RUN_DIR = TMP / "run"
upswatch.STATE = upswatch.RUN_DIR / "upswatch.json"
plan = {"host": "h", "user": "u", "password": "p", "until": 1000 + 24 * 3600, "trigger_s": 30, "delay_off": 1}

clock = Clock()
fake = FakeNut(lambda t: "OL" if t < 2000 else "OB DISCHRG")      # breaker cut at t=2000
r = upswatch.run(plan, clock.now, clock.sleep, fake)
check("watch: sets only the off delay when armed (minutes on this UPS)", fake.sets == [("ups.delay.shutdown", "1")], fake.sets)
check("watch: fires shutdown.stayoff (not .return: that one comes back on battery) after 30 s on battery",
      r == "fired" and fake.cmds and fake.cmds[0][0] == "shutdown.stayoff"
      and 2030 <= fake.cmds[0][1] <= 2036, fake.cmds)
check("watch: state says fired", json.loads(upswatch.STATE.read_text())["state"] == "fired")

clock = Clock()
fake = FakeNut(lambda t: "OB" if 2000 <= t < 2015 else "OL")       # a 15 s blip, then never again
plan2 = dict(plan, until=1000 + 3600)
r = upswatch.run(plan2, clock.now, clock.sleep, fake)
check("watch: a short blip does not fire; expires at the end", r == "expired" and not fake.cmds, (r, fake.cmds))

# 2026-12-16: the bridge stalled part-way through a reply; the timeout was not a NutError and ended the watcher


class Stall(socketserver.BaseRequestHandler):
    def handle(self):
        self.request.recv(200)
        self.request.sendall(b'BEGIN LIST VAR ups\nVAR ups ups.status "OL"\n')
        time.sleep(1.5)


stall = socketserver.ThreadingTCPServer(("127.0.0.1", 0), Stall)
stall.daemon_threads = True
threading.Thread(target=stall.serve_forever, daemon=True).start()
try:
    nut.read_vars("127.0.0.1", port=stall.server_address[1], timeout=0.3)
    check("nut: a reply that stalls half-way raises NutError", False)
except Exception as e:
    check("nut: a reply that stalls half-way raises NutError", isinstance(e, nut.NutError), repr(e))


class Flaky(FakeNut):
    """Every error here is a plain one, not NutError: readings fail for a while after the breaker is cut, and so does
    the first command."""
    def read_vars(self, host, ups="ups"):
        if 1500 <= clock.t < 1600 or 2005 <= clock.t < 2020:
            raise TimeoutError("timed out")
        return super().read_vars(host, ups)

    def command(self, host, cmd, **kw):
        super().command(host, cmd, **kw)
        if len(self.cmds) == 1:
            raise ValueError("odd")
        return "OK"


clock = Clock()
plan3 = dict(plan, until=1000 + 7200)
fake = Flaky(lambda t: "OL" if t < 2000 else "OB DISCHRG")
r = upswatch.run(plan3, clock.now, clock.sleep, fake)
check("watch: errors of any kind do not end it; the command is sent again", r == "fired" and len(fake.cmds) == 2, (r, fake.cmds))
fake = FakeNut(lambda t: "OB")
check("watch: started again after firing, it does not fire twice",
      upswatch.run(plan3, clock.now, clock.sleep, fake) == "fired" and not fake.cmds, fake.cmds)
upswatch.STATE.unlink()

# main(): an unexpected error leaves it watching, and the plan file stays until it is done
pf, calls = TMP / "plan.json", []
pf.write_text(json.dumps(dict(plan, job=None)))


def bad_then_good(p):
    calls.append(pf.exists())
    if len(calls) == 1:
        raise RuntimeError("boom")


real_run, real_sleep, real_argv = upswatch.run, time.sleep, sys.argv
upswatch.run, time.sleep, sys.argv = bad_then_good, lambda s: None, ["upswatch.py", "--plan", str(pf)]
upswatch.main()
upswatch.run, time.sleep, sys.argv = real_run, real_sleep, real_argv
check("watch: main tries again after an error; plan deleted only at the end", calls == [True, True] and not pf.exists(), calls)

# ---- tvserver: alerts, view, arm, push topics ----
spec = importlib.util.spec_from_file_location("tvserver", ROOT / "tvserver.py")
tv = importlib.util.module_from_spec(spec)
spec.loader.exec_module(tv)
# never touch the live .run: tvserver's RUN_DIR is next to the code
tv.RUN_DIR = TMP / "run"
tv.PUSH_FILE = tv.RUN_DIR / "push.json"
tv.UPS_WATCH_FILE = tv.RUN_DIR / "upswatch.json"
tv.UPS_LOG_PORT = 0                                     # never bind the live server's syslog port
check("CHANGE_ME placeholders count as no login", tv.ups_creds() is False)
tv.UPS_HOST = ""
check("no TV_UPS_HOST: nothing on the board", tv.ups_view() is None)
check("arm without a host says why", "TV_UPS_HOST" in (tv.ups_arm() or ""))
tv.UPS_HOST = "starlink-ups.lan"
check("arm with placeholders says why", "TV_UPS_USER" in (tv.ups_arm() or ""))


def reset():
    tv._ups.update(vars=None, at=0.0, error=None, ob_since=None, alerted=False, low_alerted=False)


reset()
OL = {"ups.status": "OL", "battery.charge": "100", "battery.runtime": "5150"}
OB = {"ups.status": "OB DISCHRG", "battery.charge": "97", "battery.runtime": "4800"}
check("on battery 30 s: no push yet", tv.ups_step(OB, 100) == [] and tv.ups_step(OB, 130) == [])
p = tv.ups_step(OB, 161)
check("on battery 60 s: 'Park power lost' once", len(p) == 1 and p[0][0] == "Park power lost" and "80 min" in p[0][1], p)
check("not again while still on battery", tv.ups_step(OB, 200) == [])
p = tv.ups_step(dict(OB, **{"battery.runtime": "500"}), 3000)
check("runtime under 10 min: 'Starlink UPS low' once", [x[0] for x in p] == ["Starlink UPS low"], p)
p = tv.ups_step(OL, 3100)
check("back on line: 'Power back' with minutes", len(p) == 1 and p[0][0] == "Power back" and "50 min" in p[0][1], p)
reset()
tv.ups_step(OB, 100)
check("a 20 s blip sends nothing", tv.ups_step(OL, 120) == [])
reset()
tv.ups_step(OB, 100, armed=True)
check("armed for a move: no outage pushes", tv.ups_step(OB, 400, armed=True) == [] and tv.ups_step(OL, 500, armed=True) == [])

reset()
tv._ups.update(vars=OB, at=1000.0, ob_since=900.0)
v = tv.ups_view(1005)
check("board view: on battery, charge, minutes", v["on_battery"] and v["charge"] == 97 and v["runtime_min"] == 80
      and not v["stale"], v)
check("board view: old reading = stale, not 'on battery'", tv.ups_view(1200)["stale"] and not tv.ups_view(1200)["on_battery"])

# arming writes a 0600 plan and starts the job (job start faked)
tv.UPS_USER, tv.UPS_PASSWORD = "u", "p"
started = []
tv.oneshot_job = lambda label, args, logf, restart=False: started.append((label, args)) or "launchd"
check("arm with a login: armed", tv.ups_arm(now=1000) is None and started and started[0][0] == "com.lowone.upswatch")
pf = Path(started[0][1][-1])
check("the plan file is 0600 and holds the 24 h limit", oct(pf.stat().st_mode & 0o777) == "0o600"
      and json.loads(pf.read_text())["until"] == 1000 + 24 * 3600)

# push topics: GoatOverlord may register; others may not; pushes go out under the device's own topic
(TMP / "tokens.json").write_text(json.dumps({"goat": {"token": "g", "actions": ["location", "display"]}}))
from fastapi.testclient import TestClient  # noqa: E402
tv.push_configured = lambda: True
with TestClient(tv.app) as c:
    h = {"Authorization": "Bearer g"}
    r1 = c.post("/push/register", headers=h, json={"token": "a" * 64, "env": "sandbox", "topic": "com.lowone.GoatOverlord"})
    r2 = c.post("/push/register", headers=h, json={"token": "b" * 64, "env": "sandbox", "topic": "com.example.Other"})
    r3 = c.post("/push/register", headers=h, json={"token": "c" * 64, "env": "sandbox"})
check("GoatOverlord can register for pushes", r1.status_code == 200, r1.text)
check("an unknown app cannot", r2.status_code == 400)
devs = tv.push_read()["devices"]
check("topics stored (BatBelt default when none sent)", devs["a" * 64]["topic"] == "com.lowone.GoatOverlord"
      and devs["c" * 64]["topic"] == "com.lowone.BatBelt", devs)
sent = []
pm = tv.push_mod()
pm.send = lambda dev, data, jwt, topic, env, **k: sent.append((dev[:1], topic)) or (200, "")
tv._push_jwt = lambda fresh=False: "jwt"
tv.push_all_blocking("t", "b")
check("each push uses its device's app", ("a", "com.lowone.GoatOverlord") in sent and ("c", "com.lowone.BatBelt") in sent, sent)

# ---- pedestal voltage ----
reset()
tv._ups.update(volt_bad_since=None, volt_ok_since=None, volt_alerted=None)
LOWV = dict(OL, **{"input.voltage": "104.0"})
check("voltage low 1 min: nothing yet", tv.ups_step(LOWV, 5000) == [] and tv.ups_step(LOWV, 5060) == [])
p = tv.ups_step(LOWV, 5121)
check("voltage low 2 min: one push", len(p) == 1 and p[0][0] == "Pedestal voltage low: 104 V", p)
check("not repeated", tv.ups_step(LOWV, 5300) == [])
GOODV = dict(OL, **{"input.voltage": "118.0"})
check("back in range under 5 min: still quiet", tv.ups_step(GOODV, 5400) == [] and tv.ups_step(GOODV, 5600) == [])
p = tv.ups_step(GOODV, 5701)
check("back in range 5 min: 'normal again'", [x[0] for x in p] == ["Pedestal voltage normal again"], p)
tv._ups.update(volt_bad_since=None, volt_ok_since=None, volt_alerted=None)
HIGHV = dict(OL, **{"input.voltage": "133"})
tv.ups_step(HIGHV, 6000)
check("voltage high: push says high", tv.ups_step(HIGHV, 6125)[0][0] == "Pedestal voltage high: 133 V")
tv._ups.update(vars=dict(OL, **{"input.voltage": "104"}), at=7000.0)
v = tv.ups_view(7001)
check("board: park voltage and out-of-range flag", v["input_v"] == 104 and v["volt_bad"], v)

# ---- monthly battery test ----
tv.UPS_TEST_FILE = tv.RUN_DIR / "ups_test.json"
import time as _time  # noqa: E402
def at(h, m, day=10):
    return _time.mktime((2026, 12, day, h, m, 0, 0, 0, -1))
FULL = dict(OL, **{"battery.charge": "100"})
check("test: not before 14:15", not tv.ups_test_due(FULL, at(14, 10)))
check("test: due at 14:15 the first time", tv.ups_test_due(FULL, at(14, 15)))
check("test: not after 18:00", not tv.ups_test_due(FULL, at(18, 5)))
check("test: not on battery / not under 95 % / not armed", not tv.ups_test_due(OB, at(15, 0))
      and not tv.ups_test_due(dict(OL, **{"battery.charge": "90"}), at(15, 0)) and not tv.ups_test_due(FULL, at(15, 0), armed=True))
cmds = []
tv.nut_mod().command = lambda host, cmd, *a, **k: cmds.append(cmd) or "OK"
t0 = at(14, 15)
check("test: starts the quick test", tv.ups_test_start(t0) is None and cmds == ["test.battery.start.quick"])
check("test: not due again the next day", not tv.ups_test_due(FULL, at(14, 15, 11)))
check("test: due again 30 days later", tv.ups_test_due(FULL, t0 + 30 * 86400))
reset()
tv.ups_step(OB, t0 + 5)
check("test: its seconds on battery send nothing", tv.ups_step(dict(OB, **{"battery.runtime": "100"}), t0 + 70) == [])
check("test: board does not show 'on battery' during it", (tv._ups.update(vars=OB, at=t0 + 6) or True)
      and tv.ups_view(t0 + 7)["on_battery"] is False and tv.ups_view(t0 + 7)["testing"])
reset()
check("test: result read after 2 min; passed = no push", tv.ups_test_check(dict(OL, **{"ups.test.result": "Done and passed"}), t0 + 60) == []
      and tv.ups_test_check(dict(OL, **{"ups.test.result": "Done and passed"}), t0 + 121) == []
      and tv.ups_test_read()["result"] == "Done and passed")
tv.ups_test_start(t0 + 40 * 86400)
p = tv.ups_test_check(dict(OL, **{"ups.test.result": "Done and error"}), t0 + 40 * 86400 + 125)
check("test: failed = push", len(p) == 1 and p[0][0] == "UPS battery test failed", p)

# ---- beeper ----
tv.ups_creds = lambda: True
tv.UPS_USER, tv.UPS_PASSWORD = "u", "p"
(TMP / "tokens.json").write_text(json.dumps({"phone": {"token": "ph", "actions": ["display", "status", "ups_beeper"]}}))
async def _nop():
    return None
tv.ups_poll_once = _nop
cmds.clear()
with TestClient(tv.app) as c:
    r = c.post("/ups/beeper/off", headers={"Authorization": "Bearer ph"})
    c.post("/ups/beeper/on", headers={"Authorization": "Bearer ph"})
    bad = c.post("/ups/beeper/loud", headers={"Authorization": "Bearer ph"})
check("beeper off / on send the commands", r.status_code == 200 and cmds == ["beeper.disable", "beeper.enable"], (r.text, cmds))
check("beeper: only on / off", bad.status_code in (404, 422))
page = tv.GUEST_PAGE
check("Tools: beeper button, battery test button", 'onclick="upsBeeper()"' in page and "/ups/test" in page)

check("prepmove --resume cancels the move power-down", "com.lowone.upswatch" in (ROOT / "prepmove.py").read_text())
check("prep arms it (real runs only)", "if not dry_run and UPS_HOST:" in (ROOT / "tvserver.py").read_text())
j = (ROOT / "display" / "widgets" / "tv.js").read_text()
check("BatBoard: Starlink badge when on battery", "ups-badge" in j and "data.ups" in j)

# ---- bridge not reporting -------------------------------------------------------------
tv._ups.update(down_since=None, down_alerted=False)
check("stale: no push in the first 10 min", tv.ups_stale_step("ERR DATA-STALE", 1000) == []
      and tv.ups_stale_step("ERR DATA-STALE", 1599) == [])
p = tv.ups_stale_step("ERR DATA-STALE", 1600)
check("stale 10 min, no UPS: 'not reporting' says press RST", len(p) == 1 and p[0][0] == "Starlink UPS not reporting"
      and "RST" in p[0][1] and "lost the UPS" in p[0][1], p)
check("stale: only once", tv.ups_stale_step("ERR DATA-STALE", 2500) == [])
p = tv.ups_stale_step(None, 2800)
check("good reading after an alert: 'reporting again' with minutes", len(p) == 1 and "again" in p[0][0] and "30 min" in p[0][1], p)
check("then quiet", tv.ups_stale_step(None, 2810) == [] and tv._ups["down_since"] is None)
p = (tv.ups_stale_step("timed out", 5000), tv.ups_stale_step("timed out", 5700))[1]
check("bridge not answering: says check power and Wi-Fi", len(p) == 1 and "power and Wi-Fi" in p[0][1] and "timed out" in p[0][1], p)
tv.ups_stale_step(None, 5710)
check("a short outage sends nothing", tv.ups_stale_step("x", 6000) == [] and tv.ups_stale_step(None, 6300) == [])
tv.ups_stale_step("x", 7000, armed=True)
check("armed for a move: no 'not reporting'", tv.ups_stale_step("x", 9000, armed=True) == []
      and tv.ups_stale_step(None, 9100, armed=True) == [])

# ---- bridge syslog ------------------------------------------------------------------------
tv._ups_log.update(ip="192.168.1.172", dropped=0, last_at=None)
check("log: line from another host is dropped", tv.ups_log_receive(b"<134>hi", ("192.168.1.50", 514), 1000) is False
      and tv._ups_log["dropped"] == 1 and not tv.ups_log_file().exists())
ok = tv.ups_log_receive(b"<134>Dec  4 06:30:01 starlink-ups esp32-nut: [MAIN] Restart #1\x1b[0m\n", ("192.168.1.172", 4000), 1000)
lines = tv.ups_log_file().read_text().splitlines()
check("log: bridge line written without <PRI> or control chars", ok and len(lines) == 1 and "<134>" not in lines[0]
      and "\x1b" not in lines[0] and lines[0].endswith("[MAIN] Restart #1 [0m"), lines)
check("log: stamped with neverland's time", lines[0].startswith(time.strftime("%Y-%m-%d", time.localtime(1000))), lines)
check("log: a long line is capped", len(tv.ups_log_line(b"x" * 5000, 1000)) < 1100)
for i in range(60):
    tv.ups_log_receive(b"line %d" % i, ("192.168.1.172", 4000), 1001 + i)
t40 = tv.ups_log_tail(40)
check("log: tail gives the last 40", len(t40) == 40 and t40[-1].endswith("line 59") and t40[0].endswith("line 20"), t40[:2])
n0 = len(tv.ups_log_file().read_text().splitlines())
D = b"<134>Dec  4 06:49:5%d starlink-ups esp32-nut: [DIAG] UPS Info: Battery = 100%% | Status = %s | Output = 121.0 V"
for k, st in enumerate(["OL", "OL", "OL", "OB DISCHRG", "OB DISCHRG", "OL"]):
    tv.ups_log_receive(D % (k, st.encode()), ("192.168.1.172", 4000), 1100 + k)
got = tv.ups_log_file().read_text().splitlines()[n0:]
check("log: repeated DIAG readings kept only when they change", [("OB" in x) for x in got] == [False, True, False]
      and tv._ups_log["repeats"] == 3 and tv._ups_log["last_at"] == 1105, got)
n0 = len(tv.ups_log_file().read_text().splitlines())
for k in range(5):                                  # every minute for 5 min, then one an hour later
    tv.ups_log_receive(b"<134>x esp32-nut: [DIAG] Heap: free %d, min free 85708" % (120000 + k), ("192.168.1.172", 1), 5000 + 60 * k)
    tv.ups_log_receive(b"<134>x esp32-nut: [USB] Last 60 s: 80 INPUT reports", ("192.168.1.172", 1), 5001 + 60 * k)
tv.ups_log_receive(b"<134>x esp32-nut: [DIAG] Heap: free 99999", ("192.168.1.172", 1), 5000 + 3600)
got = tv.ups_log_file().read_text().splitlines()[n0:]
check("log: memory lines once an hour, others every time", sum("Heap" in x for x in got) == 2
      and sum("[USB]" in x for x in got) == 5 and got[-1].endswith("free 99999"), got)
check("log: cap is 40 MB per stay", tv.UPS_LOG_MAX == 40_000_000)
tv.UPS_LOG_MAX = 500
tv.ups_log_receive(b"after rotate", ("192.168.1.172", 4000), 2000)
check("log: rotates past the size cap", tv.ups_log_file().with_name("bridge.log.1").exists()
      and tv.ups_log_file().read_text().strip().endswith("after rotate"))
(TMP / "tokens.json").write_text(json.dumps({"ph": {"token": "ph", "actions": ["status", "display", "debug"]}}))
with TestClient(tv.app) as c:
    r = c.get("/ups/log?n=5", headers={"Authorization": "Bearer ph"})
j = r.json()
check("route /ups/log: last lines, not listening in tests", r.status_code == 200 and len(j["lines"]) == 1
      and not j["listening"] and j["lines"][-1].endswith("after rotate"), r.text[:300])

# ---- stays: one folder per RV stay, closed by Prep for move --------------------------------------------------------
import gzip, shutil  # noqa: E401,E402
check("log: the bridge log lives in the open stay", tv.ups_log_file().parent.parent == tv.RUN_DIR / "ups-stays")
shutil.rmtree(tv.RUN_DIR / "ups-stays", ignore_errors=True)
tv._stay.update(id=None, meta=None, last_sample=0.0)
(tv.RUN_DIR / "ups-bridge.log").write_text("old line\n")
T0 = time.mktime((2026, 12, 4, 9, 0, 0, 0, 0, -1))
OL = {"ups.status": "OL", "input.voltage": "119", "ups.load": "6", "ups.realpower": "68", "battery.charge": "100",
      "battery.runtime": "5150", "battery.voltage": "27.4"}
OB = dict(OL, **{"ups.status": "OB DISCHRG", "input.voltage": "0", "battery.charge": "90"})
OB2 = dict(OB, **{"battery.charge": "71"})
tv.ups_stay_record(OL, None, T0)
sdir, meta = tv.ups_stay_current()
check("stay: first one starts by itself and takes the old log", (sdir / "bridge.log").read_text() == "old line\n"
      and not (tv.RUN_DIR / "ups-bridge.log").exists() and meta["started_by"] == "first", list(sdir.iterdir()))
t = T0
for k in range(1, 30):
    t = T0 + 10 * k
    tv.ups_stay_record(OL, None, t)
rows = (sdir / "readings.csv").read_text().splitlines()
check("stay: one reading a minute", rows[0].startswith("t,status,input_v") and len(rows) == 1 + 5
      and rows[1].split(",")[1:] == ["OL", "119", "6", "68", "100", "5150", "27.4"], rows)
tv.ups_stay_record(OB, None, T0 + 400)
tv.ups_stay_record(OB2, None, T0 + 700)
tv.ups_stay_record(OL, None, T0 + 1000)
tv.ups_stay_record(OB, None, T0 + 2000, testing=True)
tv.ups_stay_record(OL, None, T0 + 2010)
tv.ups_stay_record(None, "timed out", T0 + 3000)
tv.ups_stay_record(None, "timed out", T0 + 3100)
tv.ups_stay_record(OL, None, T0 + 3600)
dict(OL, **{"input.voltage": "104"})
for k in range(5):
    tv.ups_stay_record(dict(OL, **{"input.voltage": "104"}), None, T0 + 4000 + 60 * k)
tv.ups_stay_event("test", T0 + 4500, result="Done and passed", by="schedule")
ev = [json.loads(x) for x in (sdir / "events.jsonl").read_text().splitlines()]
kinds = [e["kind"] for e in ev]
check("stay: events for outage, test, bridge silent", kinds == ["stay_start", "ob_start", "ob_end", "ob_start", "ob_end",
      "bridge_down", "bridge_up", "test"], kinds)
check("stay: outage keeps its length and lowest charge", ev[2]["secs"] == 600 and ev[2]["min_charge"] == 71
      and not ev[2]["armed"] and ev[4]["test"], ev[2])
tv.ups_stay_record(OL, None, T0 + 4 * 3600, place="Pacifica, CA")
check("stay: place stored once it is a few hours old", tv.ups_stay_current()[1]["place"] == "Pacifica, CA")
tv.ups_stay_record(OL, None, T0 + 5 * 3600, place="Somewhere Else")
check("stay: place not replaced", tv.ups_stay_current()[1]["place"] == "Pacifica, CA")
rep = tv.ups_stay_summary(now=T0 + 5 * 3600)
txt = "\n".join(rep["lines"])
check("summary: title has the place and 'now'", rep["current"] and rep["title"].startswith("Pacifica, CA: ")
      and rep["title"].endswith("to now"), rep["title"])
check("summary: one outage (the test is not one), its length and charge", "Park power lost 1 time, 10 min in all; longest 10 min"
      in txt and "battery down to 71%" in txt, txt)
check("summary: volts range and time out of range", "Pedestal: 104-119 V" in txt and "outside 108-130 V for about 5 min" in txt, txt)
check("summary: Starlink draw", "Starlink draw: average 68 W, peak 68 W." in txt, txt)
check("summary: battery test and bridge gap", "Done and passed" in txt and "Bridge silent 1 time, 10 min in all" in txt, txt)
check("summary: a line per day", "By day:" in txt and "Fri 12/4 · 104-119 V · peak 68 W · 1 outage 10 min" in txt, txt)
check("stay: a prep within 6 h keeps the stay", tv.ups_stay_new(T0 + 3 * 3600) is None and tv.ups_stay_current()[0] == sdir)
tv.ups_stay_record(OB, None, T0 + 6 * 3600)                 # breaker cut while open: carried to the close
new = tv.ups_stay_new(T0 + 6 * 3600 + 30)
s2, m2 = tv.ups_stay_current()
m1 = json.loads((sdir / "meta.json").read_text())
check("stay: prep closes it and opens the next", new and s2 != sdir and m1["end"] == T0 + 6 * 3600 + 30
      and m2["started_by"] == "prep", (new, m1.get("end")))
check("stay: closed files are gzipped", (sdir / "readings.csv.gz").exists() and not (sdir / "readings.csv").exists()
      and gzip.open(sdir / "events.jsonl.gz", "rt").read().count("stay_end") == 1)
old = tv.ups_stay_summary(sdir.name, now=T0 + 7 * 3600)
check("summary: a closed stay reads from the gzip files", not old["current"] and "Park power lost" in "\n".join(old["lines"])
      and not old["title"].endswith("now"), old)
check("summary: a bad id is refused", tv.ups_stay_summary("../x") is None and tv.ups_stay_summary("nope") is None)
tv.ups_stay_record(OB, None, T0 + 6 * 3600 + 60, armed=True)
tv.ups_stay_record(OL, None, T0 + 7 * 3600, armed=False)
txt2 = "\n".join(tv.ups_stay_summary(now=T0 + 8 * 3600)["lines"])
check("summary: the move power-down is not an outage", "Park power never lost." in txt2 and "Move power-down:" in txt2, txt2)
tv.UPS_STAY_KEEP = 2
for k in range(4):
    tv.ups_stay_new(T0 + (8 + 7 * (k + 1)) * 3600)
check("stay: only the newest closed stays are kept", len([x for x in tv.ups_stay_list() if x["end"]]) == 2
      and len(tv.ups_stay_list()) == 3, tv.ups_stay_list())
check("prep starts a new stay (real runs only)", "await loop.run_in_executor(None, ups_stay_new)" in (ROOT / "tvserver.py").read_text())
tv.UPS_HOST = "starlink-ups.lan"
with TestClient(tv.app) as c:
    r = c.get("/ups/stays", headers={"Authorization": "Bearer ph"})
    r2 = c.get("/ups/stays?id=nope", headers={"Authorization": "Bearer ph"})
j = r.json()
check("route /ups/stays: report and list", r.status_code == 200 and j["report"]["current"] and len(j["stays"]) == 3
      and all("label" in x for x in j["stays"]) and r2.status_code == 404, r.text[:300])
print("\n%d failed" % len(fails) if fails else "\nall passed")
sys.exit(1 if fails else 0)
