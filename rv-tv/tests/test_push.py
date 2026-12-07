#!/usr/bin/env python3
"""Checks for push to BatBelt (push.py, /push/*, the Away reminder's push) with a throwaway key and a stand-in curl.
Nothing reaches Apple:
    python3 tests/test_push.py   (needs openssl, the packages tvserver.py needs, plus httpx)"""
import asyncio
import base64
import datetime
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
TMP = Path(tempfile.mkdtemp(prefix="rvtv-push-"))
KEY = TMP / "AuthKey_TESTKEY123.p8"
subprocess.run(["openssl", "ecparam", "-name", "prime256v1", "-genkey", "-noout", "-out", str(TMP / "ec.pem")], check=True)
subprocess.run(["openssl", "pkcs8", "-topk8", "-nocrypt", "-in", str(TMP / "ec.pem"), "-out", str(KEY)], check=True)
subprocess.run(["openssl", "ec", "-in", str(KEY), "-pubout", "-out", str(TMP / "pub.pem")], check=True, capture_output=True)
os.environ.update(TV_RUN_DIR=str(TMP), TV_DISPLAY_FILE=str(TMP / "display.json"))   # never the live files
os.environ.update(TV_TOKEN="t", TV_ENV_FILE=str(TMP / "none.env"), TV_TOKENS_FILE=str(TMP / "tokens.json"),
                  TV_LOCATION_FILE=str(TMP / "location.raw"), TV_ITINERARY="", SHELLY_PLUG_HOST="", RV_LIGHTS="",
                  TV_TEXT_TO="", APNS_KEY_ID="TESTKEY123", APNS_KEY_FILE=str(KEY))
sys.path.insert(0, str(ROOT))
import push as pm

fails = []


def check(name, ok, extra=""):
    print(("ok   " if ok else "FAIL ") + name + ("" if ok else "  " + str(extra)))
    if not ok:
        fails.append(name)


def unb64(s):
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


# ---- the JWT ---------------------------------------------------------------------------------------------------------
jwt = pm.make_jwt(KEY, "TESTKEY123", "TEAM123456", now=1700000000)
h, c, sig = jwt.split(".")
check("JWT header and claims are what Apple wants",
      json.loads(unb64(h)) == {"alg": "ES256", "kid": "TESTKEY123"} and json.loads(unb64(c)) == {"iss": "TEAM123456", "iat": 1700000000})
raw = unb64(sig)
check("signature is 64 bytes r || s", len(raw) == 64, len(raw))


def to_der(raw):                                   # back to DER so openssl can verify it
    def integer(b):
        b = b.lstrip(b"\x00") or b"\x00"
        if b[0] & 0x80:
            b = b"\x00" + b
        return b"\x02" + bytes([len(b)]) + b
    body = integer(raw[:32]) + integer(raw[32:])
    return b"\x30" + bytes([len(body)]) + body


(TMP / "sig.der").write_bytes(to_der(raw))
v = subprocess.run(["openssl", "dgst", "-sha256", "-verify", str(TMP / "pub.pem"), "-signature", str(TMP / "sig.der")],
                   input=("%s.%s" % (h, c)).encode(), capture_output=True)
check("the signature verifies with the key's public half", v.returncode == 0, v.stdout + v.stderr)
check("der_to_raw: short r and s are padded to 32 bytes",
      pm.der_to_raw(b"\x30\x08\x02\x02\x00\x81\x02\x02\x01\x02") == b"\x00" * 31 + b"\x81" + b"\x00" * 30 + b"\x01\x02")
try:
    pm.make_jwt(TMP / "missing.p8", "K", "T")
    check("a missing key file: PushError", False)
except pm.PushError:
    check("a missing key file: PushError", True)

# ---- send() through a stand-in curl ------------------------------------------------------------------------------------
fake = TMP / "curl"
fake.write_text("""#!/bin/sh
cfg=$(cat)
url=""; for a in "$@"; do url="$a"; done
printf '%s\\n%s\\n' "$*" "$cfg" > "$(dirname "$0")/curl.last"
case "$url" in
  */3/device/dead*) printf '{"reason":"BadDeviceToken"}\\n400' ;;
  *) printf '\\n200' ;;
esac
""")
fake.chmod(0o755)
GOOD = "ab" * 32
code, reason = pm.send(GOOD, pm.payload("T", "B"), "JWT.X.Y", "com.lowone.BatBelt", "sandbox", curl=str(fake))
last = (TMP / "curl.last").read_text()
check("send: 200 from Apple", (code, reason) == (200, None), (code, reason))
check("send: sandbox host, HTTP/2, the topic and push type", "api.sandbox.push.apple.com/3/device/" + GOOD in last
      and "--http2" in last and "apns-topic: com.lowone.BatBelt" in last and "apns-push-type: alert" in last, last)
check("send: the JWT goes in on stdin, not the command line", "JWT.X.Y" not in last.splitlines()[0]
      and 'authorization: bearer JWT.X.Y' in last, last)
check("send: a bad token is refused before calling Apple", pm.send("xyz", {}, "j", "t", "sandbox", curl=str(fake)) == (400, "BadDeviceToken"))

# ---- the server ----------------------------------------------------------------------------------------------------
spec = importlib.util.spec_from_file_location("tvserver", ROOT / "tvserver.py")
tv = importlib.util.module_from_spec(spec)
spec.loader.exec_module(tv)
logging.getLogger("uvicorn.error").setLevel(logging.ERROR)
tv.PUSH_FILE = TMP / "push.json"
tv.AWAY_FILE = TMP / "away.json"
(TMP / "tokens.json").write_text(json.dumps({
    "batbelt": {"token": "b", "actions": ["stops", "location", "display"]},
    "guest": {"token": "g"}}))
calls = []
real_send = pm.send


def stub_send(dev, data, jwt, topic, env, **k):
    calls.append((dev, data, env))
    return (400, "BadDeviceToken") if dev.startswith("dead") else (200, None)


async def tv_off(timeout=2.0):
    return "off", "test"
tv.tv_probe = tv_off

from fastapi.testclient import TestClient
B, A = {"Authorization": "Bearer b"}, {"Authorization": "Bearer t"}
with TestClient(tv.app) as c:
    check("push is configured from APNS_KEY_ID and the key file", c.get("/push", headers=A).json()["configured"] is True)
    r = c.post("/push/test", headers=B)
    check("test with no phone registered: says so", r.json()["sent"] == 0 and "open BatBelt" in r.json()["why"], r.text)
    check("register needs the location permission (guest cannot)",
          c.post("/push/register", headers={"Authorization": "Bearer g"}, json={"token": GOOD, "env": "sandbox"}).status_code == 403)
    check("register refuses a token that is not hex", c.post("/push/register", headers=B, json={"token": "nope"}).status_code == 400)
    r = c.post("/push/register", headers=B, json={"token": GOOD.upper(), "env": "sandbox"})
    devs = json.loads(tv.PUSH_FILE.read_text())["devices"]
    check("BatBelt registers (token stored lower case, with env and name)", r.status_code == 200
          and devs == {GOOD: {"env": "sandbox", "name": "batbelt", "at": devs[GOOD]["at"], "topic": "com.lowone.BatBelt"}}, (r.text, devs))
    c.post("/push/register", headers=B, json={"token": "dead" + "0" * 60, "env": "sandbox"})
    pm.send = stub_send
    r = c.post("/push/test", headers=B)
    devs = json.loads(tv.PUSH_FILE.read_text())["devices"]
    check("test push: sent to the good phone, the dead token forgotten", r.json()["sent"] == 1 and list(devs) == [GOOD], (r.text, devs))
    check("the payload is an alert with a title, body and sound", calls[-1][1]["aps"]["alert"]["title"] == "RV TV test"
          and calls[-1][1]["aps"]["sound"] == "default", calls[-1])
    st = c.get("/push", headers=A).json()
    check("GET /push: one sandbox device and the last result", len(st["devices"]) == 1 and st["devices"][0]["env"] == "sandbox"
          and st["last"]["sent"] == 1, st)

# ---- the Away reminder pushes once a day, even when the text fails and retries -------------------------------------------
calls.clear()
tv.ITIN_SOURCES = ["x"]
tv.reminder_today = lambda day: {"text": "Propane check", "date": day.isoformat()}
mac_830 = datetime.datetime.combine(datetime.date(2026, 12, 1), datetime.time(8, 31)).timestamp()
d = {"on": True}
asyncio.run(tv._away_remind(d, mac_830))
check("no TV_TEXT_TO: pushed, counts as sent", len(calls) == 1 and calls[0][1]["aps"]["alert"]["body"] == "Propane check"
      and d["reminder_last"]["sent"] is True and d["reminded"] == "2026-12-01", d)


def boom(to, body):
    raise RuntimeError("Messages did not answer")
tv.send_imessage = boom
tv.TEXT_TO = ["+15550000000"]
calls.clear()
d = {"on": True}
asyncio.run(tv._away_remind(d, mac_830))
asyncio.run(tv._away_remind(d, mac_830 + 601))
check("text fails twice: pushed once, the text still retries", len(calls) == 1 and d.get("reminded") is None
      and d["pushed"] == "2026-12-01", (calls, d))
sent = []
tv.send_imessage = lambda to, body: sent.append(body)
asyncio.run(tv._away_remind(d, mac_830 + 1202))
check("text works on the third try: day done, no second push", len(sent) == 1 and len(calls) == 1
      and d["reminder_last"]["pushed"] is True, d)

page = tv.GUEST_PAGE
check("Check/Debug has Send test push", 'onclick="pushTest()">Send test push</button>' in page)
if shutil.which("osascript"):
    f = TMP / "page.js"
    f.write_text(page[page.index("<script>") + 8:page.index("</script>")])
    r = subprocess.run(["osascript", "-l", "JavaScript", "-e",
                        'ObjC.import("Foundation"); new Function($.NSString.stringWithContentsOfFileEncodingError("%s", 4, null).js); "ok"' % f],
                       capture_output=True, text=True)
    check("the whole page script still parses (macOS JavaScript)", r.stdout.strip() == "ok", r.stderr[:300])

shutil.rmtree(TMP, ignore_errors=True)
print("\n%d failed" % len(fails) if fails else "\nall passed")
sys.exit(1 if fails else 0)
