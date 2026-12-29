#!/usr/bin/env python3
"""Checks for the Tailscale Serve listener (TV_LOCAL_PORT): the server, started for real, answers on both sockets;
X-Forwarded-For / -Proto are believed on the 127.0.0.1 listener only (so /board's whois sees the real device there)
and ignored on the main one; without TV_LOCAL_PORT there is no second listener.
No real TV:   python3 tests/test_https_proxy.py   (needs the packages tvserver.py needs)"""
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TMP = Path(tempfile.mkdtemp(prefix="rvtv-https-"))
fails = []


def check(name, ok, extra=""):
    print(("ok   " if ok else "FAIL ") + name + ("" if ok else "  " + str(extra)))
    if not ok:
        fails.append(name)


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


def has_ipv6_loopback():
    try:
        s = socket.socket(socket.AF_INET6)
        s.bind(("::1", 0))
        s.close()
        return True
    except OSError:
        return False


def get(url, headers=None):
    req = urllib.request.Request(url, headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.status
    except urllib.error.HTTPError as e:
        return e.code
    except OSError:
        return None


def start(env_extra):
    env = dict(os.environ, TV_RUN_DIR=str(TMP), TV_DISPLAY_FILE=str(TMP / "display.json"), TV_TOKEN="t",
               TV_ENV_FILE=str(TMP / "none.env"), TV_TOKENS_FILE=str(TMP / "tokens.json"), TV_KEYFILE=str(TMP / "key"),
               TV_LOCATION_FILE=str(TMP / "location.raw"), TV_ITINERARY="", SHELLY_PLUG_HOST="", RV_LIGHTS="",
               TV_TAILSCALE_BIN="/usr/bin/false", TV_IP="192.0.2.1", FORWARDED_ALLOW_IPS="*", **env_extra)
    log = open(TMP / ("log-%s.txt" % env_extra.get("TV_SERVER_PORT")), "w+")
    p = subprocess.Popen([sys.executable, str(ROOT / "tvserver.py")], env=env, stdout=log, stderr=subprocess.STDOUT)
    return p, log


def wait_up(url):
    end = time.time() + 30
    while time.time() < end:
        if get(url) is not None:
            return True
        time.sleep(0.3)
    return False


main_host = "::1" if has_ipv6_loopback() else None
if not main_host:
    print("skip: no IPv6 loopback, so the main listener cannot be told apart from 127.0.0.1")
    sys.exit(0)

mport, lport = free_port(), free_port()
proc, log = start({"TV_BIND": main_host, "TV_SERVER_PORT": str(mport), "TV_LOCAL_PORT": str(lport)})
try:
    up = wait_up("http://[::1]:%d/guest" % mport)
    check("server starts with two listeners", up and get("http://127.0.0.1:%d/guest" % lport) == 200,
          (TMP / ("log-%d.txt" % mport)).read_text()[-800:])
    fwd = {"X-Forwarded-For": "100.101.102.103", "X-Forwarded-Proto": "https"}
    get("http://127.0.0.1:%d/guest?mark=local" % lport, fwd)
    get("http://[::1]:%d/guest?mark=main" % mport, fwd)
    r = get("http://127.0.0.1:%d/board/data" % lport, fwd)
    check("/board via Serve from an unknown device: refused", r in (401, 403, 404), r)
    r = get("http://127.0.0.1:%d/board/data" % lport)
    check("/board on the local listener without Serve's header: refused", r in (401, 403, 404), r)
    time.sleep(0.5)
    text = (TMP / ("log-%d.txt" % mport)).read_text()
    local_line = [l for l in text.splitlines() if "mark=local" in l]
    main_line = [l for l in text.splitlines() if "mark=main" in l]
    check("127.0.0.1 listener believes X-Forwarded-For (log shows the real device)",
          local_line and "100.101.102.103" in local_line[0], local_line)
    check("main listener ignores X-Forwarded-For even with FORWARDED_ALLOW_IPS=* in the environment",
          main_line and "100.101.102.103" not in main_line[0] and "::1" in main_line[0], main_line)
finally:
    proc.terminate()
    proc.wait(10)

mport = free_port()
lport = free_port()
proc, log = start({"TV_BIND": main_host, "TV_SERVER_PORT": str(mport)})
try:
    up = wait_up("http://[::1]:%d/guest" % mport)
    check("no TV_LOCAL_PORT: main listener only", up and get("http://127.0.0.1:%d/guest" % lport) is None)
finally:
    proc.terminate()
    proc.wait(10)

print("\n%d failed" % len(fails) if fails else "\nall ok")
sys.exit(1 if fails else 0)
