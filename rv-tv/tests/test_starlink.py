#!/usr/bin/env python3
"""Checks for starlink.py (dish stats), the dish part of nettest.py and Tools > Network test > Dish in tvserver.py.
Uses saved dish replies through a stand-in grpcurl, so no dish is needed:
    python3 tests/test_starlink.py          (tvserver part needs the same packages as tvserver.py)"""
import importlib.util
import json
import os
import shutil
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TESTS = ROOT / "tests"
TMP = Path(tempfile.mkdtemp(prefix="rvtv-dish-"))
(TESTS / "fakegrpcurl.py").chmod(0o755)
os.environ.update(TV_DISH_GRPCURL=str(TESTS / "fakegrpcurl.py"), TV_DISH_LOG=str(TMP / "events.jsonl"),
                  TV_ENV_FILE=str(TMP / "none.env"), TV_NETTEST_DIR=str(TMP / "runs"), TV_NETTEST_SPEED="off",
                  TV_LOCATION_FILE=str(TMP / "location.raw"))
os.environ.pop("FAKE_DISH", None)
sys.path.insert(0, str(ROOT))
import starlink as sl      # noqa: E402
import nettest as nt       # noqa: E402

fails = []


def check(name, ok, extra=""):
    print(("ok   " if ok else "FAIL ") + name + ("" if ok else "  " + str(extra)))
    if not ok:
        fails.append(name)


fx = TESTS / "fixtures"
STATUS = json.loads((fx / "dish-status.json").read_text())
HIST = json.loads((fx / "dish-history.json").read_text())

# ---- status -------------------------------------------------------------------------------------------------------
st = sl.parse_status(STATUS)
check("status: view blocked in percent", st["obstructed_pct"] == 0.04, st["obstructed_pct"])
check("status: alerts that are on", st["alerts"] == ["lowerSignalThanPredicted"], st["alerts"])
check("status: alert in words", sl.alert_words("lowerSignalThanPredicted") == "lower signal than predicted")
check("status: ready, not disabled, uptime", st["ready"] and not st["disabled"] and st["uptime_s"] == 620831, st)
check("status: pointing 13 degrees off where it wants", -14 < st["azimuth_off_deg"] < -12, st.get("azimuth_off_deg"))
check("status: NaN numbers do not break it", sl.num("NaN") is None and sl.num("12") == 12.0)
check("status: azimuth difference wraps around north", sl.parse_status({"dishGetStatus": {"alignmentStats": {
    "boresightAzimuthDeg": 175, "desiredBoresightAzimuthDeg": -175}}})["azimuth_off_deg"] == 10.0)

# ---- history ------------------------------------------------------------------------------------------------------
h = sl.parse_history(HIST, fetched_at=2000000000.0)
ring, cur = HIST["dishGetHistory"]["popPingLatencyMs"], int(HIST["dishGetHistory"]["current"])
check("history: 900 seconds, oldest first", len(h["pop_rtt"]) == 900 and h["pop_rtt"][-1] == ring[(cur - 1) % 900]
      and h["pop_rtt"][0] == ring[cur % 900], (len(h["pop_rtt"]), cur % 900))
short = sl.parse_history({"dishGetHistory": {"current": "3", "popPingLatencyMs": [1, 2, 3, 0, 0], "popPingDropRate": []}})
check("history: a freshly booted dish has only `current` seconds", short["pop_rtt"] == [1, 2, 3], short["pop_rtt"])
nd = [o for o in h["outages"] if o["cause"] == "NO_DOWNLINK"][0]
ev = [e for e in h["events"] if e["reason"] == "OUTAGE_NO_DOWNLINK" and abs(e["start"] - nd["start"]) < 600]
check("history: outage times (GPS) agree with the event log (Unix) for the same outage",
      ev and abs(ev[0]["start"] - nd["start"]) < 1.0 and abs(ev[0]["seconds"] - nd["seconds"]) < 0.2, (nd, ev[:1]))
check("history: every event of the log is read", len(h["events"]) == 74, len(h["events"]))
check("event words", sl.event_words("OUTAGE_NO_DOWNLINK") == "outage: lost the satellite signal" and
      sl.event_words("HIGH_DOWNLINK_PACKET_LOSS") == "packet loss" and sl.event_words("OUTAGE_NEW_THING") == "outage: new thing")

# window: put the newest second 100 s after the NO_DOWNLINK outage
h2 = dict(h, end=nd["start"] + 100)
w = sl.window(h2, nd["start"] - 50, nd["start"] + 50)
check("window: covered seconds and the outage with its offset", w["covered_s"] == 101 and len(w["outages"]) == 1
      and abs(w["outages"][0]["offset_s"] - 50) < 0.5, w)
check("window: delay to Starlink", w["pop_rtt_avg"] and 10 < w["pop_rtt_avg"] < 60, w.get("pop_rtt_avg"))
w = sl.window(h2, nd["start"] - 5000, nd["start"] - 4000)
check("window: a run older than the 15 min the dish keeps has no coverage", w["covered_s"] == 0, w)

# ---- saved event log ------------------------------------------------------------------------------------------------
now = max(e["start"] for e in h["events"]) + 3600
log = TMP / "log.jsonl"
check("log: first poll saves all events", sl.merge_events(h["events"], log, now) == 74 and len(sl.read_log(log)) == 74)
check("log: the same events again are not added twice", sl.merge_events(h["events"], log, now) == 0)
r = sl.recent(24, log, now)
check("log: last 24 h counts outages by cause", r["outages"] == sum(r["by_cause"].values()) and r["outages"] >= 2
      and "lost the satellite signal" in r["by_cause"], r["by_cause"])
check("log: newest first", r["events"][0]["start"] >= r["events"][-1]["start"])
sl.merge_events([], log, now + 40 * 86400)
check("log: events older than the keep time are dropped", sl.read_log(log) == [])

# ---- through the stand-in grpcurl ------------------------------------------------------------------------------------
check("grpcurl: status", sl.status()["obstructed_pct"] == 0.04)
check("grpcurl: poll saves to TV_DISH_LOG", sl.poll() > 0 and (TMP / "events.jsonl").exists())
os.environ["FAKE_DISH"] = "down"
try:
    sl.status()
    check("grpcurl: no dish is a DishError", False)
except sl.DishError as e:
    check("grpcurl: no dish is a DishError that says so", "no Starlink dish" in str(e), str(e))
d, hh = nt.dish_read(time.time() - 60, 60)
check("nettest: no dish is noted, not a crash", d and d.get("error") and hh is None, d)
check("nettest: ... and says so in the notes", nt.dish_notes(d, time.time())[0].startswith("Dish stats not read"))
del os.environ["FAKE_DISH"]
os.environ["TV_NETTEST_DISH"] = "off"
check("nettest: TV_NETTEST_DISH=off skips the dish", nt.dish_read(time.time(), 60) == (None, None))
del os.environ["TV_NETTEST_DISH"]
saved = os.environ.pop("TV_DISH_GRPCURL")
os.environ["TV_DISH_GRPCURL"] = str(TMP / "nope")
d, _ = nt.dish_read(time.time(), 60)
check("nettest: grpcurl missing is an error note", d and d.get("error"), d)
os.environ["TV_DISH_GRPCURL"] = saved

# ---- the dish in a run's verdict -------------------------------------------------------------------------------------
def synth(name, series):
    return nt.score_target({"name": name, "host": name, "port": 443, "slot": 0, "far": False, "rtt": nt.rtt_stats(series, "ping"),
                            "udp": None, "errors": [], "no_data": False})


base = [40.0 + (i % 10) * 5 for i in range(120)]
gap = list(base)
for i in range(60, 66):
    gap[i] = None
targets = [synth(n, gap) for n in ("cloudflare", "meet", "zoom")]
dish_out = {"covered_s": 120, "wanted_s": 120, "pop_rtt_avg": 20, "outages": [
    {"start": 0, "seconds": 5.5, "cause": "OBSTRUCTED", "offset_s": 60.5}], "alerts": [], "obstructed_pct": 2.5}
o, _ = nt.judge(targets, 120, [], 1790000000, dish_out)
check("why: a dropout the dish also saw is blamed on the dish", "The dish reported it: view blocked" in o["why"], o["why"])
dish_ok = dict(dish_out, outages=[])
o, _ = nt.judge(targets, 120, [], 1790000000, dish_ok)
check("why: a dropout while the dish stayed up points past the dish", "dish stayed connected" in o["why"], o["why"])
o, _ = nt.judge(targets, 120, [], 1790000000, dict(dish_ok, covered_s=30))
check("why: no claim when the dish's history did not hold the run", "dish" not in o["why"].lower(), o["why"])
notes = nt.dish_notes(dict(dish_out, alerts=["lowerSignalThanPredicted"]), 1790000000)
check("notes: the dish's outages, blocked view and alerts", len(notes) == 3 and "view blocked 5.5 s" in notes[0]
      and "2.5% blocked" in notes[1] and notes[2] == "Dish alert: lower signal than predicted.", notes)
r0 = {"id": "x", "started": 1790000000, "duration_s": 120, "sent": 120, "targets": targets, "notes": notes, "dish": dish_out}
r0 = nt.rescore(r0)
check("rescore keeps the dish notes once and still blames the dish", sum(n.startswith("The dish had") for n in r0["notes"]) == 1
      and "dish reported" in r0["overall"]["why"], (r0["notes"], r0["overall"]["why"]))

# ---- tvserver: GET /tools/dish ---------------------------------------------------------------------------------------
try:
    import fastapi  # noqa: F401
    have_server = True
except ImportError:
    have_server = False
    print("skip tvserver checks (fastapi not installed)")
if have_server:
    os.environ.update(TV_RUN_DIR=str(TMP / "run"), TV_DISPLAY_FILE=str(TMP / "display.json"), TV_TOKEN="t",
                      TV_TOKENS_FILE=str(TMP / "tokens.json"), TV_ITINERARY="", TV_DISH="off")
    (TMP / "run").mkdir(exist_ok=True)
    spec = importlib.util.spec_from_file_location("tvserver", ROOT / "tvserver.py")
    tv = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(tv)
    tv.RUN_DIR = TMP / "run"
    check("tvserver: TV_DISH=off leaves the poll loop out", tv.DISH_ON is False)
    sl.merge_events(h["events"], tv.dish_log_path(), max(e["start"] for e in h["events"]) + 60)
    real_time = sl.time.time
    sl.time.time = lambda: max(e["start"] for e in h["events"]) + 3600
    from fastapi.testclient import TestClient
    with TestClient(tv.app) as cl:
        j = cl.get("/tools/dish", headers={"Authorization": "Bearer t"}).json()
        check("route: status and the last 24 h", j["status"]["obstructed_pct"] == 0.04 and j["outages"] >= 2
              and j["events"] and j["events"][0]["words"], {k: j.get(k) for k in ("error", "outages", "by_cause")})
        check("route: alerts in words", j["alert_words"] == ["lower signal than predicted"], j.get("alert_words"))
        os.environ["FAKE_DISH"] = "down"
        j = cl.get("/tools/dish", headers={"Authorization": "Bearer t"}).json()
        check("route: no dish -> error, the saved log still shows", j["status"] is None and "no Starlink dish" in j["error"]
              and j["outages"] >= 2, j.get("error"))
        del os.environ["FAKE_DISH"]
        check("route: needs a token", cl.get("/tools/dish").status_code == 401)
    sl.time.time = real_time
    check("page: Dish button carries the nettest permission", 'data-act="nettest" onclick="dishShow()"' in tv.GUEST_PAGE)

shutil.rmtree(TMP, ignore_errors=True)
print()
if fails:
    print("%d FAILED: %s" % (len(fails), ", ".join(fails)))
    sys.exit(1)
print("ALL PASSED")
