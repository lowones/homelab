#!/usr/bin/env python3
"""Move power-down for the Starlink UPS (armed by Tools > Prep for move).

Prep for move stops tvserver, so this runs on its own as a one-shot launchd job (com.lowone.upswatch) and outlives it:
  1. at start (still on park power): set the UPS's off delay (TV_UPS_DELAY_OFF, in MINUTES on this UPS), so it is ready.
  2. watch the UPS every few seconds. Once it has been on battery (OB) for TV_UPS_MOVE_TRIGGER seconds in a row
     (the pedestal breaker is cut), send shutdown.stayoff: the UPS switches its outlets off about a minute later,
     Starlink goes dark, and the outlets STAY off, also on shore power, until someone presses the UPS power button.
  3. push "Move power-down" to the phones while Starlink still has internet, then stop.
Why stayoff and not shutdown.return (tested 2026-12-16 on the CyberPower GX1500U through esp32-nut 1.19.0): the UPS
counts ups.delay.shutdown / ups.delay.start in minutes, and after shutdown.return it switches the outlets back on when
the start delay ends even with no shore power, so Starlink would run on battery for the whole drive.
It stops without doing anything after TV_UPS_ARM_HOURS (24) or when tvserver / prepmove --resume cancels it.

    upswatch.py --plan .run/upswatch-plan.json      (written by tvserver; read once, then deleted: it holds the password)
State for tvserver and the phone page: .run/upswatch.json. Standard library only (plus push.py next to it for the push).
"""
import argparse
import json
import os
import sys
import time
from pathlib import Path

BASE = Path(__file__).resolve().parent
sys.path.insert(0, str(BASE))
import nut  # noqa: E402

RUN_DIR = Path(os.environ.get("TV_RUN_DIR") or BASE / ".run")
STATE = RUN_DIR / "upswatch.json"
POLL = 3.0
CMD = "shutdown.stayoff"          # outlets off and they stay off; see the note at the top


def log(msg):
    print("%s  %s" % (time.strftime("%H:%M:%S"), msg), flush=True)


def write_state(d):
    RUN_DIR.mkdir(parents=True, exist_ok=True)
    tmp = STATE.with_suffix(".tmp")
    tmp.write_text(json.dumps(d, indent=1))
    tmp.replace(STATE)


def push(plan, title, body):
    """Best effort, same devices as tvserver (push.json); never raises."""
    p = plan.get("push") or {}
    if not p.get("key_file") or not p.get("key_id") or not p.get("team_id"):
        return "push not set up"
    try:
        import push as pm
        devs = (json.loads((RUN_DIR / "push.json").read_text()).get("devices") or {})
        jwt = pm.make_jwt(p["key_file"], p["key_id"], p["team_id"], time.time())
        data, sent = pm.payload(title, body), 0
        for dev, info in devs.items():
            try:
                code, _ = pm.send(dev, data, jwt, info.get("topic") or p.get("topic"), info.get("env", "sandbox"))
                sent += code == 200
            except Exception as e:
                log("push to one device failed: %s" % e)
        return "sent to %d" % sent
    except Exception as e:
        return "push failed: %s" % e


def run(plan, now=time.time, sleep=time.sleep, nutmod=nut):
    host, ups = plan["host"], plan.get("ups") or "ups"
    auth = dict(user=plan["user"], password=plan["password"], ups=ups)
    trigger, until = float(plan.get("trigger_s", 30)), float(plan["until"])
    state = {"armed_at": now(), "until": until, "state": "armed", "note": None, "pid": os.getpid()}
    write_state(state)
    try:
        nutmod.set_var(host, "ups.delay.shutdown", str(int(plan.get("delay_off", 1))), **auth)
    except nutmod.NutError as e:
        log("could not set ups.delay.shutdown: %s (the UPS keeps its own value)" % e)
    log("armed until %s: %s after %ds on battery" % (time.strftime("%a %H:%M", time.localtime(until)), CMD, trigger))
    ob_since, misses = None, 0
    while now() < until:
        try:
            st = nutmod.flags(nutmod.read_vars(host, ups).get("ups.status"))
            misses = 0
        except nutmod.NutError as e:
            misses += 1
            if misses in (1, 20):
                log("UPS not answering: %s" % e)
            sleep(POLL)
            continue
        if "OB" in st:
            ob_since = ob_since or now()
            if now() - ob_since >= trigger:
                try:
                    nutmod.command(host, CMD, **auth)
                except nutmod.NutError as e:
                    state.update(state="error", note="%s refused: %s" % (CMD, e))
                    write_state(state)
                    log(state["note"])
                    sleep(10)                    # try again while it is still on battery
                    continue
                state.update(state="fired", fired_at=now())
                write_state(state)
                log("on battery %ds: %s sent; Starlink goes dark and stays off until the UPS power button is pressed"
                    % (trigger, CMD))
                state["note"] = push(plan, "Move power-down",
                                     "Starlink is switching off. Press the UPS power button at the next site.")
                write_state(state)
                return "fired"
        elif ob_since:
            log("back on line after %ds on battery: still armed" % (now() - ob_since))
            ob_since = None
        sleep(POLL)
    state.update(state="expired")
    write_state(state)
    log("not fired within the armed time: stopping")
    return "expired"


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--plan", required=True)
    a = ap.parse_args()
    f = Path(a.plan)
    plan = json.loads(f.read_text())
    try:
        f.unlink()
    except OSError:
        pass
    try:
        run(plan)
    finally:
        if plan.get("job"):                 # a one-shot launchd job: remove its entry so it does not run again
            import subprocess
            subprocess.run(["launchctl", "bootout", "gui/%d/%s" % (os.getuid(), plan["job"])], capture_output=True)


if __name__ == "__main__":
    main()
