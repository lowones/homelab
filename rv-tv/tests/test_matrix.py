#!/usr/bin/env python3
"""Checks for BatCam's one-time sign-in to the cameras site (POST /batcam/link, Load on the TV) against a stand-in
for the site's POST /handoff/new. No real site, no real TV, no Safari:
    python3 tests/test_matrix.py   (needs the packages tvserver.py needs, plus httpx)"""
import http.server
import importlib.util
import json
import logging
import os
import sys
import tempfile
import threading
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TMP = Path(tempfile.mkdtemp(prefix="rvtv-matrix-"))


class Site(http.server.BaseHTTPRequestHandler):
    """The cameras site's /handoff/new: 'k.good' is the only key; answer['code'] forces a status."""
    seen = []
    answer = {"code": None}

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
        Site.seen.append({"path": self.path, "auth": self.headers.get("Authorization"), "body": body})
        code = Site.answer["code"] or (200 if self.headers.get("Authorization") == "Bearer k.good" else 401)
        out = json.dumps({"path": "/handoff#CODE123", "expires_in": 60} if code == 200 else {"error": "x"}).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(out)))
        self.end_headers()
        self.wfile.write(out)

    def log_message(self, *a):
        pass


srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Site)
threading.Thread(target=srv.serve_forever, daemon=True).start()
SITE = "http://127.0.0.1:%d" % srv.server_address[1]

os.environ.update(TV_RUN_DIR=str(TMP), TV_DISPLAY_FILE=str(TMP / "display.json"))   # never the live files
os.environ.update(TV_TOKEN="t", TV_ENV_FILE=str(TMP / "none.env"), TV_TOKENS_FILE=str(TMP / "tokens.json"),
                  TV_LOCATION_FILE=str(TMP / "location.raw"), TV_ITINERARY="", SHELLY_PLUG_HOST="", RV_LIGHTS="",
                  TV_BATCAM_URL=SITE, TV_MATRIX_KEY="k.good")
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
    "batbelt": {"token": "p", "actions": ["status", "display"]}}))

shown = []
tv._safari_show = lambda url: shown.append(url) or True
tv.wake_tv = None   # the TV is never touched: the tests pass tv=false


def H(tok):
    return {"Authorization": "Bearer " + tok}


from fastapi.testclient import TestClient
with TestClient(tv.app) as cl:
    r = cl.post("/batcam/link", headers=H("g"))
    check("a token without display: 403", r.status_code == 403, r.status_code)
    check("and the site was not asked", Site.seen == [], Site.seen)

    r = cl.post("/batcam/link", headers=H("p"))
    j = r.json()
    check("Matrix link: 200 with the site's one-time URL", r.status_code == 200 and j.get("url") == SITE + "/handoff#CODE123", j)
    s = Site.seen[-1] if Site.seen else {}
    check("asked /handoff/new with the key", s.get("path") == "/handoff/new" and s.get("auth") == "Bearer k.good", s)
    b = s.get("body", {})
    check("via names the phone's token, next is /watch",
          b.get("via") == "phone:batbelt" and b.get("next") == "/watch", b)
    check("back points at this server's /guest", (b.get("back") or "").endswith("/guest")
          and b["back"].startswith("http"), b)

    Site.answer["code"] = 401
    r = cl.post("/batcam/link", headers=H("p"))
    check("site refuses the key: 502 that says so", r.status_code == 502 and "TV_MATRIX_KEY" in r.json().get("detail", ""), r.text)
    Site.answer["code"] = 429
    r = cl.post("/batcam/link", headers=H("p"))
    check("site rate limits: 502, wait", r.status_code == 502 and "wait" in r.json().get("detail", ""), r.text)
    Site.answer["code"] = None

    r = cl.post("/display/batcam?page=watch&tv=false", headers=H("p"))
    j = r.json()
    check("Load on the TV opens Safari at the one-time URL", shown[-1:] == [SITE + "/handoff#CODE123"], shown)
    check("Load says it signed in, and returns no code", j.get("signin") == "handoff" and "CODE123" not in r.text, j)
    check("Load's via names the TV and the token", Site.seen[-1]["body"].get("via") == "tv:batbelt"
          and "back" not in Site.seen[-1]["body"], Site.seen[-1])

    Site.answer["code"] = 500
    r = cl.post("/display/batcam?page=watch&tv=false", headers=H("p"))
    j = r.json()
    check("site down: Load still opens /watch plainly", r.status_code == 200 and shown[-1] == SITE + "/watch"
          and j.get("signin", "").startswith("failed"), (r.status_code, j, shown[-1:]))
    Site.answer["code"] = None

    n = len(Site.seen)
    r = cl.post("/display/batcam?page=login&tv=false", headers=H("p"))
    check("Login page: no handoff", shown[-1] == SITE + "/login" and len(Site.seen) == n, shown[-1:])

    tv.MATRIX_KEY = ""
    r = cl.post("/batcam/link", headers=H("p"))
    check("no key on the server: 503 that says Matrix is not set up", r.status_code == 503
          and "not set up" in r.json().get("detail", ""), r.text)
    r = cl.post("/display/batcam?page=watch&tv=false", headers=H("p"))
    check("no key: Load opens /watch plainly, as before", shown[-1] == SITE + "/watch" and "signin" not in r.json(), r.json())

    page = cl.get("/guest").text
    check("phone page has the Matrix button", 'onclick="matrix()"' in page and "/batcam/link" in page)
    camv = page[page.index('<div id="v-cam"'):page.index('<div id="v-canny"')]
    check("BatCam: no Login or Load button", ">Login</button>" not in camv and ">Load</button>" not in camv, camv)
    check("BatCam: Matrix with a TV box, then Top/Bottom/PAST/NEW greyed out until it is ticked",
          'id="mx-tv" onchange="mxTv()"' in camv and camv.count('class="mx-ctl"') == 4 and camv.count(" disabled>") == 4
          and camv.index("matrix()") < camv.index("cam('top')"), camv)
    check("BatCam: Canny/PiCam above the Matrix group", camv.index("view('canny')") < camv.index('id="mx-panel"'))
    check("Matrix with TV ticked opens it on the TV", "if(document.getElementById('mx-tv').checked){matrixTv();return}" in page
          and "api('POST','/display/batcam?page=watch')" in page)

srv.shutdown()
print("all passed" if not fails else "%d failed" % len(fails))
sys.exit(1 if fails else 0)
