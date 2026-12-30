#!/usr/bin/env python3
"""Starlink dish stats, read from the dish's local gRPC API (192.168.100.1:9200, no sign-in) with grpcurl.

    python3 starlink.py status        what the dish says now (view blocked, alerts, alignment, delay to Starlink)
    python3 starlink.py events [H]    outages and other events of the last H hours (default 24), from the saved log
    python3 starlink.py poll          read the dish's event log once and add new events to the saved log

Used by tvserver.py (Tools > Network test > Dish, and a poll every 10 minutes) and by nettest.py (the dish's own
view of a test run). Standard library only; needs `brew install grpcurl` (the dish answers gRPC reflection, so no
.proto files are needed).

Config (environment or tv.env, like nettest.py):
  TV_DISH_ADDR      host:port of the dish (default 192.168.100.1:9200)
  TV_DISH_GRPCURL   path to grpcurl (default: on PATH, else /opt/homebrew/bin/grpcurl; launchd's PATH lacks Homebrew)
  TV_DISH_LOG       the saved event log (default .run/dish_events.jsonl next to this file), kept TV_DISH_KEEP_DAYS (30)

Times: history samples are one per second, newest last; the dish's `outages` use GPS time in ns (converted here);
its event log uses Unix time in ns. Checked 2026-12-30: the two agree for the same outage.
"""
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

BASE = Path(__file__).resolve().parent
ADDR = os.environ.get("TV_DISH_ADDR", "192.168.100.1:9200")
LOG_FILE = Path(os.environ.get("TV_DISH_LOG") or (BASE / ".run" / "dish_events.jsonl"))
KEEP_DAYS = int(os.environ.get("TV_DISH_KEEP_DAYS", "30"))
GPS_UNIX_OFFSET_S = 315964800 - 18       # GPS epoch (1980-01-06) minus the 18 leap seconds since
METHOD = "SpaceX.API.Device.Device/Handle"

# what the dish's outage causes mean, in words for the page
CAUSES = {
    "OBSTRUCTED": "view blocked",
    "NO_SCHEDULE": "no satellite scheduled",
    "NO_SATS": "no satellites in view",
    "NO_DOWNLINK": "lost the satellite signal",
    "NO_PINGS": "Starlink stopped answering",
    "BOOTING": "dish restarting",
    "STOWED": "dish stowed",
    "THERMAL_SHUTDOWN": "too hot",
    "SLEEPING": "sleep schedule",
    "MOVING_WHILE_NOT_ALLOWED": "moving",
    "SKY_SEARCH": "searching the sky",
    "UNKNOWN": "unknown cause",
}
EVENT_WORDS = {
    "HIGH_DOWNLINK_PACKET_LOSS": "packet loss",
    "UT_ALERT_RAIN_SNR_PERSISTENTLY_LOW": "weak signal (rain?)",
}


class DishError(RuntimeError):
    pass


def grpcurl_bin():
    return (os.environ.get("TV_DISH_GRPCURL") or shutil.which("grpcurl")
            or ("/opt/homebrew/bin/grpcurl" if os.path.exists("/opt/homebrew/bin/grpcurl") else None))


def call(request, timeout=10):
    """One Handle request ({"get_status": {}} etc.) -> the reply as a dict. Raises DishError."""
    binary = grpcurl_bin()
    if not binary:
        raise DishError("grpcurl is not installed (brew install grpcurl)")
    try:
        p = subprocess.run([binary, "-plaintext", "-max-time", str(timeout), "-d", json.dumps(request), ADDR, METHOD],
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True, timeout=timeout + 5)
    except (OSError, subprocess.SubprocessError) as e:
        raise DishError("grpcurl did not run (%s)" % e)
    if p.returncode != 0:
        err = (p.stderr or p.stdout or "").strip().splitlines()
        msg = err[-1] if err else "exit %d" % p.returncode
        if "connection refused" in msg.lower() or "deadline" in msg.lower() or "no route" in msg.lower():
            msg = "no Starlink dish at %s (%s)" % (ADDR, msg[:120])
        raise DishError(msg[:200])
    try:
        return json.loads(p.stdout)
    except ValueError:
        raise DishError("the dish's reply was not JSON")


def num(v, default=None):
    """grpcurl prints 64-bit numbers as strings and odd floats as "NaN"."""
    try:
        f = float(v)
    except (TypeError, ValueError):
        return default
    return default if f != f else f


def gps_ns_to_unix(ns):
    return num(ns, 0) / 1e9 + GPS_UNIX_OFFSET_S


# ---- status ----------------------------------------------------------------------------------------------------
def parse_status(reply, now=None):
    """The dish's get_status reply -> the numbers the page shows."""
    s = reply.get("dishGetStatus") or {}
    info, obs, al = s.get("deviceInfo") or {}, s.get("obstructionStats") or {}, s.get("alignmentStats") or {}
    ready = s.get("readyStates") or {}
    alerts = sorted(k for k, v in (s.get("alerts") or {}).items() if v is True)
    out = {
        "at": now or time.time(),
        "software": info.get("softwareVersion"), "hardware": info.get("hardwareVersion"),
        "uptime_s": num((s.get("deviceState") or {}).get("uptimeS")),
        "ready": bool(ready) and all(v is True for v in ready.values()),
        "obstructed_pct": round(100 * num(obs.get("fractionObstructed"), 0.0), 2),
        "obstruction_valid_s": num(obs.get("validS")),
        "alerts": alerts,
        "pop_rtt_ms": round(num(s.get("popPingLatencyMs"), 0.0), 1) if s.get("popPingLatencyMs") is not None else None,
        "pop_drop_pct": round(100 * num(s.get("popPingDropRate"), 0.0), 1),
        "down_mbps": round(num(s.get("downlinkThroughputBps"), 0.0) / 1e6, 2),
        "up_mbps": round(num(s.get("uplinkThroughputBps"), 0.0) / 1e6, 2),
        "snr_ok": s.get("isSnrAboveNoiseFloor"),
        "gps_sats": (s.get("gpsStats") or {}).get("gpsSats"),
        "tilt_deg": num(al.get("tiltAngleDeg")),
        "azimuth_deg": num(al.get("boresightAzimuthDeg", s.get("boresightAzimuthDeg"))),
        "elevation_deg": num(al.get("boresightElevationDeg", s.get("boresightElevationDeg"))),
        "want_azimuth_deg": num(al.get("desiredBoresightAzimuthDeg")),
        "want_elevation_deg": num(al.get("desiredBoresightElevationDeg")),
        "disabled": s.get("disablementCode") not in (None, "OKAY"),
        "service": s.get("classOfService"),
    }
    if out["azimuth_deg"] is not None and out["want_azimuth_deg"] is not None:
        d = (out["want_azimuth_deg"] - out["azimuth_deg"] + 180) % 360 - 180
        out["azimuth_off_deg"] = round(d, 1)
    return out


def alert_words(name):
    """'lowerSignalThanPredicted' -> 'lower signal than predicted'."""
    out = ""
    for ch in name:
        out += (" " + ch.lower()) if ch.isupper() else ch
    return out.strip()


def status(timeout=10):
    return parse_status(call({"get_status": {}}, timeout))


# ---- history ---------------------------------------------------------------------------------------------------
def parse_history(reply, fetched_at=None):
    """get_history -> {'end': unix time of the newest second, 'pop_rtt': [...], 'pop_drop': [...], 'outages': [...],
    'events': [...]}; the per-second lists are oldest first (the dish keeps them in a 900 s ring)."""
    h = reply.get("dishGetHistory") or {}
    fetched_at = fetched_at or time.time()
    cur = int(num(h.get("current"), 0))

    def ordered(key):
        ring = h.get(key) or []
        n = len(ring)
        if not n:
            return []
        have = min(cur, n)
        start = cur % n
        seq = ring[start:] + ring[:start]          # oldest .. newest
        return [num(v) for v in seq[n - have:]]
    outages = []
    for o in h.get("outages") or []:
        t = gps_ns_to_unix(o.get("startTimestampNs"))
        outages.append({"start": round(t, 1), "seconds": round(num(o.get("durationNs"), 0) / 1e9, 1),
                        "cause": o.get("cause") or "UNKNOWN", "switched": bool(o.get("didSwitch"))})
    return {"end": fetched_at, "pop_rtt": ordered("popPingLatencyMs"), "pop_drop": ordered("popPingDropRate"),
            "outages": outages, "events": parse_events(h.get("eventLog") or {})}


def parse_events(log):
    out = []
    for e in log.get("events") or []:
        reason = (e.get("reason") or "").replace("EVENT_REASON_", "")
        out.append({"start": round(num(e.get("startTimestampNs"), 0) / 1e9, 1),
                    "seconds": round(num(e.get("durationNs"), 0) / 1e9, 1), "reason": reason,
                    "severity": (e.get("severity") or "").replace("EVENT_SEVERITY_", "").lower()})
    return out


def history(timeout=15):
    t = time.time()
    return parse_history(call({"get_history": {}}, timeout), t)


def event_words(reason):
    if reason.startswith("OUTAGE_"):
        c = reason[len("OUTAGE_"):]
        return "outage: " + CAUSES.get(c, c.lower().replace("_", " "))
    return EVENT_WORDS.get(reason, reason.lower().replace("_", " "))


def window(hist, start, end):
    """The dish's view of [start, end] (unix seconds): delay to Starlink's ground station, drops, outages in it."""
    n = len(hist["pop_rtt"])
    if not n:
        return {"covered_s": 0, "outages": []}
    first = hist["end"] - (n - 1)
    lo, hi = max(0, int(round(start - first))), min(n, int(round(end - first)) + 1)
    rtts = sorted(v for v in hist["pop_rtt"][lo:hi] if v is not None and v > 0)
    drops = [v for v in hist["pop_drop"][lo:hi] if v is not None]
    outs = [dict(o, offset_s=round(o["start"] - start, 1)) for o in hist["outages"]
            if o["start"] + o["seconds"] >= start and o["start"] <= end]

    def pct(p):
        if not rtts:
            return None
        k = (len(rtts) - 1) * p / 100.0
        return round(rtts[int(k)], 1)
    return {"covered_s": max(0, hi - lo), "wanted_s": int(round(end - start)) + 1,
            "pop_rtt_avg": round(sum(rtts) / len(rtts), 1) if rtts else None, "pop_rtt_p95": pct(95),
            "pop_drop_pct": round(100.0 * sum(drops) / len(drops), 2) if drops else None,
            "drop_seconds": sum(1 for v in drops if v and v >= 0.5), "outages": outs}


# ---- the saved event log (the dish forgets on reboot) ------------------------------------------------------------
def read_log(path=None):
    path = Path(path or LOG_FILE)
    out = []
    try:
        for line in path.read_text().splitlines():
            try:
                out.append(json.loads(line))
            except ValueError:
                pass
    except OSError:
        pass
    return out


def merge_events(events, path=None, now=None):
    """Add events not yet saved (same start and reason = same event); drop those older than KEEP_DAYS.
    -> how many were new."""
    path = Path(path or LOG_FILE)
    now = now or time.time()
    old = read_log(path)
    seen = {(round(e["start"]), e["reason"]) for e in old}
    new = [e for e in events if (round(e["start"]), e["reason"]) not in seen]
    keep = [e for e in old + new if e["start"] >= now - KEEP_DAYS * 86400]
    keep.sort(key=lambda e: e["start"])
    if new or len(keep) != len(old):
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text("".join(json.dumps(e) + "\n" for e in keep))
        tmp.replace(path)
    return len(new)


def poll(path=None):
    """Read the dish's event log once and save what is new. -> number of new events."""
    return merge_events(history()["events"], path)


def recent(hours=24, path=None, now=None):
    """Saved events of the last `hours`, newest first, plus counts of the outages by cause."""
    now = now or time.time()
    ev = [e for e in read_log(path) if e["start"] + e["seconds"] >= now - hours * 3600]
    ev.sort(key=lambda e: -e["start"])
    counts = {}
    for e in ev:
        if e["reason"].startswith("OUTAGE_"):
            w = event_words(e["reason"])[len("outage: "):]
            counts[w] = counts.get(w, 0) + 1
    return {"hours": hours, "events": ev, "outages": sum(counts.values()), "by_cause": counts,
            "outage_seconds": round(sum(e["seconds"] for e in ev if e["reason"].startswith("OUTAGE_")), 1)}


# ---- command line -----------------------------------------------------------------------------------------------
def load_env():
    f = Path(os.environ.get("TV_ENV_FILE", str(BASE / "tv.env")))
    if f.exists():
        for line in f.read_text().splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                v = v.strip()
                if len(v) > 1 and v[0] == v[-1] and v[0] in "\"'":
                    v = v[1:-1]
                os.environ.setdefault(k.strip(), v)


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    cmd = argv[0] if argv else "status"
    try:
        if cmd == "status":
            print(json.dumps(status(), indent=1))
        elif cmd == "poll":
            print("%d new event(s) saved to %s" % (poll(), LOG_FILE))
        elif cmd == "events":
            r = recent(float(argv[1]) if len(argv) > 1 else 24)
            for e in r["events"]:
                print("%s  %6.1f s  %s" % (time.strftime("%a %H:%M:%S", time.localtime(e["start"])), e["seconds"],
                                           event_words(e["reason"])))
            print("%d outage(s), %.1f s in all, in the last %g h" % (r["outages"], r["outage_seconds"], r["hours"]))
        else:
            print(__doc__)
            return 2
    except DishError as e:
        print("dish: %s" % e)
        return 1
    return 0


if __name__ == "__main__":
    load_env()
    sys.exit(main())
