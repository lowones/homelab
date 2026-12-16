#!/usr/bin/env python3
"""Checks for PiCam (BatCam > PiCam, GET /display/picam/{cam}/photo) with a stand-in for ssh. No real Pi, no real TV:
    python3 tests/test_picam.py   (needs the packages tvserver.py needs; node is optional)"""
import importlib.util
import json
import logging
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TMP = Path(tempfile.mkdtemp(prefix="rvtv-picam-"))
os.environ.update(TV_RUN_DIR=str(TMP), TV_DISPLAY_FILE=str(TMP / "display.json"))   # never the live files
os.environ.update(TV_TOKEN="t", TV_ENV_FILE=str(TMP / "none.env"), TV_TOKENS_FILE=str(TMP / "tokens.json"),
                  TV_LOCATION_FILE=str(TMP / "location.raw"), TV_ITINERARY="", SHELLY_PLUG_HOST="", RV_LIGHTS="",
                  TV_PICAMS="zero|Pi Zero (bathub-6ff4)|lowone@pi.test, bad id|x|y, opt|Opt|-oProxyCommand=x")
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
    "phone": {"token": "p", "actions": ["status", "display"]},
    "carphone": {"token": "c", "actions": ["stops"]}}))

JPEG = b"\xff\xd8\xff\xe0" + b"x" * 64 + b"\xff\xd9"
calls = []
answer = {"rc": 0, "out": JPEG, "err": b"", "raise": None}
real_run = subprocess.run


def fake_run(cmd, *a, **kw):
    if not (isinstance(cmd, list) and cmd and cmd[0] == "ssh"):
        return real_run(cmd, *a, **kw)
    calls.append(cmd)
    if answer["raise"]:
        raise answer["raise"]
    return subprocess.CompletedProcess(cmd, answer["rc"], answer["out"], answer["err"])


tv.subprocess.run = fake_run


def H(tok):
    return {"Authorization": "Bearer " + tok}


# ---- the page ----------------------------------------------------------------------------------------------------
page = tv.GUEST_PAGE
cam_view = page[page.index('<div id="v-cam"'):page.index('<div id="v-canny"')]
check("BatCam has Canny (live) and PiCam side by side, neither wide",
      "<button data-act=\"display\" onclick=\"view('canny')\">Canny (live)</button>\n"
      " <button data-act=\"display\" onclick=\"view('picam')\">PiCam</button>" in cam_view)
pv = page[page.index('<div id="v-picam"'):page.index('<div id="v-tools"')]
check("the PiCam menu has its buttons box, the picture, Back and Home",
      'id="picam-btns"' in pv and 'id="picam-img"' in pv and "view('cam')\">Back" in pv and "home()\">Home" in pv)
check("the picture starts hidden and a tap takes a new one", 'hidden onclick="picamAgain()"' in pv)
check("view() knows the picam view and hides the TV panel on it", "picam:'PiCam'" in page and "'away','picam'].indexOf(v)" in page)
shot = page[page.index("async function picamShot"):page.index("function camGo")]
check("the photo is fetched with the token (an <img src> could not send it)", "Authorization:'Bearer '+T" in shot and "createObjectURL" in shot)
check("a second tap while one is running does nothing", "if(PICAM.busy)return;" in shot)
node = shutil.which("node")
if node:
    f = TMP / "page.js"
    f.write_text(page[page.index("<script>") + 8:page.rindex("</script>")])
    r = real_run([node, "--check", str(f)], capture_output=True, text=True)
    check("the whole page script still parses (node --check)", r.returncode == 0, r.stderr[:300])
else:
    print("skip script syntax check (node not installed)")

# ---- the server --------------------------------------------------------------------------------------------------
check("TV_PICAMS: bad ids and ssh targets that look like options are dropped", list(tv.PICAMS) == ["zero"], tv.PICAMS)
from fastapi.testclient import TestClient
with TestClient(tv.app) as cl:
    j = cl.get("/display/state", headers=H("p")).json()
    check("state lists the Pi cameras, without their ssh target", j.get("picams") == [{"id": "zero", "label": "Pi Zero (bathub-6ff4)"}], j.get("picams"))
    r = cl.get("/display/picam/zero/photo", headers=H("p"))
    check("a photo comes back as a JPEG, not cached", r.status_code == 200 and r.content == JPEG
          and r.headers["content-type"] == "image/jpeg" and r.headers.get("cache-control") == "no-store", r.status_code)
    cmd = calls[-1]
    check("ssh runs without a password prompt, to the configured Pi", "BatchMode=yes" in cmd and cmd[-2] == "lowone@pi.test", cmd)
    check("full resolution: rpicam-still gets no size, writes to stdout", cmd[-1].startswith("rpicam-still")
          and "--width" not in cmd[-1] and "--height" not in cmd[-1] and cmd[-1].endswith("-o -"), cmd[-1])
    check("no token: 401", cl.get("/display/picam/zero/photo").status_code == 401)
    check("a plain guest link (no 'display') may not take a photo", cl.get("/display/picam/zero/photo", headers=H("g")).status_code == 403)
    check("a stops-only token may not take a photo", cl.get("/display/picam/zero/photo", headers=H("c")).status_code == 403)
    check("an unknown Pi: 404", cl.get("/display/picam/nope/photo", headers=H("t")).status_code == 404)
    n = len(calls)
    check("a bad id never reaches ssh", cl.get("/display/picam/a;b/photo", headers=H("t")).status_code == 422 and len(calls) == n)

    answer.update(rc=255, out=b"", err=b"ssh: connect to host pi.test port 22: Operation timed out\n")
    r = cl.get("/display/picam/zero/photo", headers=H("p"))
    check("Pi not reachable: 502 with a plain message", r.status_code == 502 and "Cannot reach Pi Zero" in r.json()["detail"], r.text)
    answer.update(rc=1, out=b"", err=b"No cameras available!\n")
    r = cl.get("/display/picam/zero/photo", headers=H("p"))
    check("no camera on the Pi: says to check the cable", r.status_code == 502 and "ribbon cable" in r.json()["detail"], r.text)
    answer.update(rc=1, out=b"", err=b"[0:01] INFO something\nERROR: *** failed to allocate buffers ***\n")
    r = cl.get("/display/picam/zero/photo", headers=H("p"))
    check("another failure: the last error line is passed on", r.status_code == 502 and "failed to allocate buffers" in r.json()["detail"], r.text)
    answer.update(rc=0, out=b"not a jpeg", err=b"")
    check("output that is no JPEG is refused", cl.get("/display/picam/zero/photo", headers=H("p")).status_code == 502)
    answer["raise"] = subprocess.TimeoutExpired("ssh", 45)
    r = cl.get("/display/picam/zero/photo", headers=H("p"))
    check("a hung shot: 502, says it timed out", r.status_code == 502 and "did not send a picture" in r.json()["detail"], r.text)
    answer["raise"] = None
    answer.update(rc=0, out=JPEG, err=b"")
    check("and it works again afterwards", cl.get("/display/picam/zero/photo", headers=H("p")).status_code == 200)

shutil.rmtree(TMP, ignore_errors=True)
print("all passed" if not fails else "%d FAILED: %s" % (len(fails), "; ".join(fails)))
sys.exit(1 if fails else 0)
