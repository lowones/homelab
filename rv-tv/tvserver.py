#!/usr/bin/env python3
"""RV TV control service for an LG webOS TV.

Run:   python tvserver.py          start the API
       python tvserver.py pair     one-time pairing (accept the prompt on the TV)

Config comes from tv.env next to this file (KEY=VALUE lines) or the environment:
  TV_IP, TV_MAC, TV_TOKEN (required), TV_BIND, TV_SERVER_PORT, TV_WS_PORT, TV_KEYFILE
Every API endpoint except /health needs:  Authorization: Bearer <token>
(the admin TV_TOKEN, or a guest token from tokens.json). /guest and /display serve pages
that hold no secrets; they read the token from the URL fragment (#token).

Display feature: POST /display/open puts a fullscreen dashboard on the Mac's screen (which
is the TV when the TV is on HDMI_1); POST /display/close removes it.
  TV_DISPLAY_BROWSER  path to a Chrome/Brave/Edge/Firefox binary (default: first one found)
  TV_MAC_INPUT        the TV input the Mac is on (default HDMI_1)
  SHELLY_PLUG_HOST    host name or IP of the smart plug the TV is plugged into (Tools > Power cycle TV)
  RV_LIGHTS           the light relays, name=host in phone order: bedroom=shelly1g4-e83dc1a4c394.local,... (Tools > Lights)
  APNS_KEY_ID         Key ID of the team's APNs key (push to BatBelt); the key file defaults to
                      ~/.config/rv-tv/AuthKey_<id>.p8 (APNS_KEY_FILE), team APNS_TEAM_ID, app APNS_TOPIC
  DRIVE_TOKEN         reader token for drive.low-ones.com (DRIVE_URL): new car alerts are pushed to BatBelt
  TV_WEATHER_URL      weather API base (default Open-Meteo, no key needed)
"""
import asyncio
import base64
import bisect
import csv
import datetime
import io
import json
import logging
import math
import os
import re
import secrets
import shutil
import socket
import signal
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from contextlib import asynccontextmanager
from pathlib import Path

import websockets
import websockets.exceptions        # a submodule: not always loaded by `import websockets`
from fastapi import Depends, FastAPI, Header, HTTPException, Path as PathParam, Query, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
try:  # newer wakeonlan releases renamed the function
    from wakeonlan import wake as send_magic_packet
except ImportError:
    from wakeonlan import send_magic_packet

BASE = Path(__file__).resolve().parent
log = logging.getLogger("uvicorn.error")


def load_env():
    f = Path(os.environ.get("TV_ENV_FILE", str(BASE / "tv.env")))
    if f.exists():
        for line in f.read_text().splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                v = v.strip()
                if len(v) > 1 and v[0] == v[-1] and v[0] in "\"'":
                    v = v[1:-1]           # tv.env is also sourced by the shell, so URLs with & need quotes
                os.environ.setdefault(k.strip(), v)


load_env()
TV_IP = os.environ.get("TV_IP", "192.168.1.201")
TV_MAC = os.environ.get("TV_MAC", "ec:31:11:a2:e5:16")
TV_TOKEN = os.environ.get("TV_TOKEN", "")
TV_WS_PORT = int(os.environ.get("TV_WS_PORT", "3001"))
KEYFILE = Path(os.environ.get("TV_KEYFILE", str(BASE / "tv_key.txt")))
BIND = os.environ.get("TV_BIND", "127.0.0.1")
SERVER_PORT = int(os.environ.get("TV_SERVER_PORT", "8780"))
# Optional second listener on 127.0.0.1 for Tailscale Serve (https://<name>.ts.net -> http://127.0.0.1:LOCAL_PORT).
# Requests that arrive there carry X-Forwarded-For / -Proto from Serve; uvicorn trusts those from 127.0.0.1 only,
# so request.client is the real tailnet device (the /board whois check) and the scheme is https.
LOCAL_PORT = int(os.environ.get("TV_LOCAL_PORT", "0") or 0)
MAC_INPUT = os.environ.get("TV_MAC_INPUT", "HDMI_1")
PLUG_HOST = os.environ.get("SHELLY_PLUG_HOST", "").strip()
LIGHTS_SPEC = os.environ.get("RV_LIGHTS", "")
PC_OFF_S = 10                # how long the plug holds the TV's power off (the plug turns itself back on)
PC_SETTLE = PC_OFF_S + 2     # seconds before the first wake packet: the TV must have lost power and the plug restored it
PC_WAIT = 120                # then wait this long for the TV to answer ...
PC_RETRY_WAIT = 45           # ... and this long again after Check TV address when it did not
PC_COOLDOWN = 300            # seconds between power cycles: a mashed button must not cycle the TV over and over
DISPLAY_DIR = BASE / "display"
RUN_DIR = Path(os.environ.get("TV_RUN_DIR") or BASE / ".run")
# A test that loads this module without its own folders writes into the live server's files (fake stops did, 12-03).
if "/tests/" in Path(sys.argv[0]).resolve().as_posix() and not (os.environ.get("TV_RUN_DIR") and os.environ.get("TV_DISPLAY_FILE")):
    raise SystemExit("tests must set TV_RUN_DIR and TV_DISPLAY_FILE to a temporary folder before loading tvserver")
STATE_FILE = Path(os.environ.get("TV_DISPLAY_FILE", str(BASE / "display.json")))
WEATHER_URL = os.environ.get("TV_WEATHER_URL", "https://api.open-meteo.com/v1/forecast")
GEOCODE_URL = os.environ.get("TV_GEOCODE_URL", "https://geocoding-api.open-meteo.com/v1/search")
DEFAULT_LOC = {"lat": 42.7325, "lon": -84.5555, "label": "Lansing, MI"}
# Optional: where the weather looks follows the trip schedule. Comma-separated CSV sources
# (a Google Sheets export URL per tab, or a path to a saved .csv). Column 2 is the date
# (m/d/yyyy), column 4 the city ("Moab, UT"); blank cities mean "still there".
ITIN_SOURCES = [x.strip() for x in os.environ.get("TV_ITINERARY", "").split(",") if x.strip()]
# How often the trip tabs are fetched again (seconds, at least 60). Short on purpose: column G
# holds reminders, and a note typed into the sheet should show up on the TV within minutes.
ITIN_REFRESH = max(60, int(os.environ.get("TV_ITINERARY_REFRESH", "900")))
REMINDER_COL = 6             # column G (0-based) of today's row is the reminder
CITY_COL, CAMP_COL, TERMS_COL = 3, 4, 7   # columns D (city), E (campground), H (terms confirmation) of a dated row
INFO_COL = 11                # column L (INFO): any text there also puts today's row on the reminder card
REMINDER_MAX = 300           # characters kept; the dashboard shows about three lines

# The Mac's own position, refreshed by locationagent.sh (see install-tvserver.sh).
LOCATION_FILE = Path(os.environ.get("TV_LOCATION_FILE") or Path(__file__).resolve().parent / ".run" / "location.raw")
DEVICE_MAX_AGE = 30 * 60     # seconds: an older fix is ignored
DEVICE_MAX_ACC = 5000        # meters: coarser than this is probably an IP-based guess
# The Mac has no GPS: its fix comes from Apple's database of Wi-Fi networks, which now and then files a router under
# a town it was once seen in (a Bend fix while parked at South Beach). A fix far from the last good one is therefore
# held back, not shown, unless something else backs it up (see judge_fix). Held fixes are logged, not lost.
LOC_JUMP_KM = float(os.environ.get("TV_LOC_JUMP_KM", "30"))     # farther than this from the last good fix is suspect
LOC_SHEET_KM = 50.0          # "at today's sheet city": the same 50 km that decides MOVE DAY
LOC_PARK_KM = 1.5            # a phone park (true GPS) this close backs a far fix up ...
LOC_PARK_AGE = 3 * 3600      # ... when it is no older than this
LOC_RUN_KM = 5.0             # held fixes this close to each other count as one steady run
LOC_SUSTAIN = max(10, int(os.environ.get("TV_LOC_SUSTAIN_MIN", "120"))) * 60   # a run this long is believed
LOC_TRUSTED_MAX_AGE = 6 * 3600   # a last good fix older than this no longer vetoes anything
LOC_PIN_MAX_AGE = float(os.environ.get("TV_LOC_PIN_DAYS", "14")) * 86400   # an "RV is here" pin from the phone lasts this long
SETLOC_MAX_AGE = max(1.0, float(os.environ.get("TV_SETLOC_MAX_AGE_H", "48"))) * 3600   # how long a Set location stays good
# Optional: the page the "Open sheet" button shows on the Mac's screen.
SHEET_URL = os.environ.get("TV_SHEET_URL", "").strip()
US_STATES = {"AL": "Alabama", "AK": "Alaska", "AZ": "Arizona", "AR": "Arkansas", "CA": "California",
             "CO": "Colorado", "CT": "Connecticut", "DE": "Delaware", "FL": "Florida", "GA": "Georgia",
             "HI": "Hawaii", "ID": "Idaho", "IL": "Illinois", "IN": "Indiana", "IA": "Iowa", "KS": "Kansas",
             "KY": "Kentucky", "LA": "Louisiana", "ME": "Maine", "MD": "Maryland", "MA": "Massachusetts",
             "MI": "Michigan", "MN": "Minnesota", "MS": "Mississippi", "MO": "Missouri", "MT": "Montana",
             "NE": "Nebraska", "NV": "Nevada", "NH": "New Hampshire", "NJ": "New Jersey", "NM": "New Mexico",
             "NY": "New York", "NC": "North Carolina", "ND": "North Dakota", "OH": "Ohio", "OK": "Oklahoma",
             "OR": "Oregon", "PA": "Pennsylvania", "RI": "Rhode Island", "SC": "South Carolina",
             "SD": "South Dakota", "TN": "Tennessee", "TX": "Texas", "UT": "Utah", "VT": "Vermont",
             "VA": "Virginia", "WA": "Washington", "WV": "West Virginia", "WI": "Wisconsin", "WY": "Wyoming"}

# Keep this list identical to the one used when the TV was paired. Permissions are
# fixed at pairing time, so changing it means pairing again.
# Paired 2026-12-29 with this wide list (Remote page, screen off/on, YouTube search). Still refused under it:
# the firmware version (update service and systemproperty), and IME insertText outside the TV's own keyboard.
PERMS = ["LAUNCH", "LAUNCH_WEBAPP", "APP_TO_APP", "CLOSE", "CONTROL_AUDIO", "CONTROL_DISPLAY",
         "CONTROL_INPUT_JOYSTICK", "CONTROL_INPUT_MEDIA_PLAYBACK", "CONTROL_INPUT_TEXT", "CONTROL_INPUT_TV",
         "CONTROL_MOUSE_AND_KEYBOARD", "CONTROL_POWER", "CONTROL_TV_SCREEN", "CONTROL_TV_STANBY",
         "CONTROL_TV_POWER", "CONTROL_BLUETOOTH", "CHECK_BLUETOOTH_DEVICE", "READ_APP_STATUS",
         "READ_COUNTRY_INFO", "READ_CURRENT_CHANNEL", "READ_INPUT_DEVICE_LIST", "READ_INSTALLED_APPS",
         "READ_LGE_SDX", "READ_NETWORK_STATE", "READ_NOTIFICATIONS", "READ_POWER_STATE", "READ_RUNNING_APPS",
         "READ_SETTINGS", "READ_TV_CHANNEL_LIST", "READ_TV_CONTENT_STATE", "READ_TV_CURRENT_TIME",
         "READ_TV_PROGRAM_INFO", "READ_UPDATE_INFO", "SEARCH", "WRITE_NOTIFICATION_ALERT",
         "WRITE_NOTIFICATION_TOAST", "WRITE_SETTINGS"]


class TVUnreachable(Exception):
    pass


class TVError(Exception):
    pass


_locks = {}


def get_lock(name):
    """One asyncio.Lock per purpose, created on first use inside the running loop.
    (On Python 3.9 a Lock made at import time is tied to the wrong event loop and raises
    "attached to a different loop" as soon as two requests collide.)"""
    if name not in _locks:
        _locks[name] = asyncio.Lock()
    return _locks[name]


def load_key():
    try:
        return KEYFILE.read_text().strip() or None
    except FileNotFoundError:
        return None


def save_key(key):
    fd = os.open(str(KEYFILE), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(key)


async def tv_connect(connect_timeout=5.0, register_timeout=15.0):
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    try:
        ws = await asyncio.wait_for(
            websockets.connect(f"wss://{TV_IP}:{TV_WS_PORT}", ssl=ctx), connect_timeout)
    except (OSError, asyncio.TimeoutError, websockets.exceptions.WebSocketException) as e:
        raise TVUnreachable(str(e) or type(e).__name__)
    key = load_key()
    if not key and register_timeout < 60:
        await ws.close()
        raise TVError("not paired yet: run 'python tvserver.py pair' on the mini")
    payload = {"forcePairing": False, "pairingType": "PROMPT",
               "manifest": {"manifestVersion": 1, "permissions": PERMS}}
    if key:
        payload["client-key"] = key
    try:
        await ws.send(json.dumps({"type": "register", "id": "register_0", "payload": payload}))
        while True:
            msg = json.loads(await asyncio.wait_for(ws.recv(), register_timeout))
            if msg.get("type") == "registered":
                new = msg.get("payload", {}).get("client-key")
                if new and new != key:
                    save_key(new)
                return ws
            if msg.get("type") == "error":
                raise TVError(f"TV refused registration: {msg.get('error')}")
    except asyncio.TimeoutError:
        await ws.close()
        raise TVError("TV did not answer the registration (re-pair?)")
    except websockets.exceptions.WebSocketException as e:
        raise TVUnreachable(str(e) or type(e).__name__)


async def call(uri, payload=None, expect_close=False):
    async with get_lock("tv"):
        ws = await tv_connect()
        try:
            await ws.send(json.dumps(
                {"type": "request", "id": "req", "uri": uri, "payload": payload or {}}))
            while True:
                try:
                    msg = json.loads(await asyncio.wait_for(ws.recv(), 10))
                except websockets.exceptions.ConnectionClosed:
                    if expect_close:
                        return {"returnValue": True}
                    raise TVUnreachable("TV closed the connection")
                except asyncio.TimeoutError:
                    raise TVError("TV did not answer the request")
                if msg.get("id") == "req":
                    break
        finally:
            try:
                await ws.close()
            except Exception:
                pass
    if msg.get("type") == "error":
        raise TVError(msg.get("error", "unknown TV error"))
    return msg.get("payload", {})


async def tv_probe(timeout=2.0):
    """Returns (state, detail): ('on', None), ('off', why we could not connect),
    or ('on', note) when the TV answers but registration has a problem."""
    try:
        ws = await tv_connect(connect_timeout=timeout)
    except TVUnreachable as e:
        return "off", str(e)
    except TVError as e:
        return "on", str(e)
    await ws.close()
    return "on", None


async def tv_is_up(timeout=2.0):
    state, _ = await tv_probe(timeout)
    return state == "on"


# ---- access control -------------------------------------------------------
# TV_TOKEN is the admin token (everything). Guests live in tokens.json next to this
# file, one token per person, so one can be revoked without touching the others:
#   {"kevin": {"token": "...", "actions": ["status","power_on", ...]}}
# "actions" is optional; without it a guest gets GUEST_ACTIONS. The file is re-read
# whenever it changes, so add/revoke needs no restart.
TOKENS_FILE = Path(os.environ.get("TV_TOKENS_FILE", str(BASE / "tokens.json")))
# The guest role (2026-12-29): the TV, BatBoard on the TV, the bedroom light, the Remote, and on Tools the network test,
# lights, UPS beeper and TV power cycle. Not: the Mac screen button, SNOW, BatCam, messages, Away, Check/Debug, Prep
# for move, set location, the remote board, or the Away state in /status. Also the default for a token with no "actions".
GUEST_ACTIONS = ["status", "power_on", "power_off", "volume", "mute", "app", "remote",
                 "board", "lights", "tools", "nettest", "ups_beeper", "powercycle"]
# What the owner's tokens get on top (token add --full; `token allow` to add to existing ones).
OWNER_ACTIONS = ["input", "message", "display", "site", "away", "debug"]
GUEST_INPUTS = {"HDMI_1"}                      # guests may only switch to the Mac
GUEST_APPS = {"netflix", "amazon", "youtube.leanback.v4"}
_tok_cache = {"mtime": None, "data": {}}
ALL_ACTIONS = GUEST_ACTIONS + OWNER_ACTIONS + ["display_data", "stops", "location", "admin"]
_display = {"token": None, "proc": None, "browser": None, "page": None,   # the running kiosk, if any
            "batcam": None}                                                # id of the Safari window BatCam opened


def load_tokens():
    try:
        st = TOKENS_FILE.stat()
    except FileNotFoundError:
        return {}
    if _tok_cache["mtime"] != st.st_mtime_ns:
        try:
            data = json.loads(TOKENS_FILE.read_text())
        except ValueError:
            log.error("tokens.json is not valid JSON; guest tokens disabled")
            data = {}
        _tok_cache.update(mtime=st.st_mtime_ns, data=data)
    return _tok_cache["data"]


def save_tokens(data):
    tmp = TOKENS_FILE.with_suffix(".tmp")
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(data, f, indent=2)
    os.replace(tmp, TOKENS_FILE)


class Who:
    def __init__(self, name, admin, actions):
        self.name, self.admin, self.actions = name, admin, actions


def identify(authorization):
    scheme, _, tok = authorization.partition(" ")
    if scheme.lower() != "bearer" or not tok:
        raise HTTPException(401, "bad or missing token")
    tb = tok.encode()
    if secrets.compare_digest(tb, TV_TOKEN.encode()):
        return Who("admin", True, None)
    dt = _display["token"]
    if dt and secrets.compare_digest(tb, dt.encode()):
        return Who("display", False, {"display_data"})   # the kiosk page: may read /display/data only
    for name, rec in load_tokens().items():
        if secrets.compare_digest(tb, str(rec.get("token", "")).encode()):
            return Who(name, False, set(rec.get("actions", GUEST_ACTIONS)))
    raise HTTPException(401, "bad or missing token")


def need(action):
    """action: one permission, a tuple of permissions (any one is enough), or None (any valid token)."""
    acts = action if isinstance(action, tuple) else (action,)

    def dep(authorization: str = Header(default=""), stoptoken: str = Query(default="")):
        if not TV_TOKEN:
            raise HTTPException(500, "server has no TV_TOKEN configured")
        via_url = False
        if not authorization and stoptoken and action == "stops":
            authorization, via_url = "Bearer " + stoptoken, True    # the iPhone Shortcut can't always send headers
        who = identify(authorization)
        if via_url and (who.admin or who.actions != {"stops"}):
            log.warning("denied: %s sent a token in the URL that can do more than report parking", who.name)
            raise HTTPException(403, "only a --stops token may be sent in the URL")
        if action and not who.admin and not any(a in who.actions for a in acts):
            log.warning("denied: %s tried %s", who.name, acts[0])
            raise HTTPException(403, f"not allowed: {acts[0]}")
        if action:
            log.info("%s: %s", who.name, acts[0])
        return who
    return dep


@asynccontextmanager
async def lifespan(_app):
    _away["task"] = asyncio.get_running_loop().create_task(away_loop())
    if DISH_ON:
        _dish["task"] = asyncio.get_running_loop().create_task(dish_loop())
    if DRIVE_TOKEN:
        _car_alerts["task"] = asyncio.get_running_loop().create_task(car_alerts_loop())
    if UPS_HOST:
        _ups["task"] = asyncio.get_running_loop().create_task(ups_loop())
        await ups_log_start()
    yield
    if _ups_log["transport"]:
        _ups_log["transport"].close()
    _away["task"].cancel()
    if _dish.get("task"):
        _dish["task"].cancel()
    if _ups.get("task"):
        _ups["task"].cancel()
    if _car_alerts.get("task"):
        _car_alerts["task"].cancel()
    kiosk_stop()          # closing the service also closes the dashboard it opened


app = FastAPI(title="RV TV control", docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)


@app.exception_handler(TVUnreachable)
async def _unreachable(request, exc):
    return JSONResponse(status_code=503, content={
        "detail": "TV unreachable (off, asleep, or not on the network)", "error": str(exc)})


@app.exception_handler(TVError)
async def _tverror(request, exc):
    return JSONResponse(status_code=502, content={"detail": str(exc)})


@app.get("/health")
async def health():
    return {"ok": True}


@app.get("/status")
async def status(who: Who = Depends(need("status"))):
    state, detail = await tv_probe()
    lights = await light_states()
    see_away = who.admin or "away" in who.actions
    _ad = away_read()
    away = bool(_ad.get("on"))
    if state == "off":
        # "off" can also mean macOS is blocking this process from the LAN
        # (Local Network privacy) or the TV is on a different network.
        log.warning("status: cannot reach TV at %s:%s: %s", TV_IP, TV_WS_PORT, detail)
        out = {"power": "off", "reason": detail, "lights": lights,
               "hint": "If the TV is actually on, check macOS Settings > Privacy & Security > Local Network for python."}
        if see_away:                                  # guests do not learn when the RV is empty
            out.update(away=away, away_mode=away_mode(_ad))
        return out
    out = {"power": "on", "lights": lights}
    if see_away:
        out.update(away=away, away_mode=away_mode(_ad))
    if detail:
        out["note"] = detail
    try:
        vol = await call("ssap://audio/getVolume")
        out["volume"] = vol.get("volumeStatus", {}).get("volume", vol.get("volume"))
        out["muted"] = vol.get("volumeStatus", {}).get("muteStatus", vol.get("muted"))
        app_info = await call("ssap://com.webos.applicationManager/getForegroundAppInfo")
        out["app"] = app_info.get("appId")
    except (TVError, TVUnreachable) as e:
        out["note"] = str(e)
    return out


@app.get("/inputs")
async def inputs(who: Who = Depends(need("admin"))):
    r = await call("ssap://tv/getExternalInputList")
    return [{"id": d.get("id"), "label": d.get("label"), "connected": d.get("connected")}
            for d in r.get("devices", [])]


@app.get("/apps")
async def apps(who: Who = Depends(need("admin"))):
    r = await call("ssap://com.webos.applicationManager/listLaunchPoints")
    return [{"id": a.get("id"), "title": a.get("title")} for a in r.get("launchPoints", [])]


async def wake_tv(wait, check_first=True):
    """Send wake packets until the TV answers or `wait` seconds pass. True if it is up."""
    if check_first and await tv_is_up():
        return True
    waited = 0
    while True:
        try:
            send_magic_packet(TV_MAC)
        except OSError as e:
            raise TVError(f"could not send wake packet: {e}")
        if waited >= wait:
            return False
        for _ in range(3):
            await asyncio.sleep(1)
            waited += 1
        if await tv_is_up():
            return True


@app.post("/power/on")
async def power_on(wait: int = Query(30, ge=0, le=120), who: Who = Depends(need("power_on"))):
    if await tv_is_up():
        return {"power": "on", "note": "already on"}
    if await wake_tv(wait, check_first=False):
        return {"power": "on"}
    return JSONResponse(status_code=202, content={
        "power": "unknown", "detail": "wake packet sent but the TV is not answering yet"})


@app.post("/power/off")
async def power_off(who: Who = Depends(need("power_off"))):
    await call("ssap://system/turnOff", expect_close=True)
    return {"power": "off"}


@app.post("/input/{input_id}")
async def set_input(input_id: str, who: Who = Depends(need("input"))):
    if not who.admin and input_id not in GUEST_INPUTS:
        raise HTTPException(403, "not allowed: that input")
    if not re.fullmatch(r"[A-Za-z0-9_]{1,32}", input_id):
        raise HTTPException(400, "bad input id")
    await call("ssap://tv/switchInput", {"inputId": input_id})
    return {"input": input_id}


@app.post("/volume/up")
async def volume_up(who: Who = Depends(need("volume"))):
    await call("ssap://audio/volumeUp")
    return {"ok": True}


@app.post("/volume/down")
async def volume_down(who: Who = Depends(need("volume"))):
    await call("ssap://audio/volumeDown")
    return {"ok": True}


@app.post("/volume/{level}")
async def set_volume(level: int = PathParam(..., ge=0, le=100), who: Who = Depends(need("volume"))):
    await call("ssap://audio/setVolume", {"volume": level})
    return {"volume": level}


@app.post("/mute/{state}")
async def mute(state: str, who: Who = Depends(need("mute"))):
    if state not in ("on", "off"):
        raise HTTPException(400, "use on or off")
    await call("ssap://audio/setMute", {"mute": state == "on"})
    return {"muted": state == "on"}


@app.post("/app/{app_id}")
async def launch_app(app_id: str, who: Who = Depends(need("app"))):
    if not who.admin and app_id not in GUEST_APPS:
        raise HTTPException(403, "not allowed: that app")
    if not re.fullmatch(r"[A-Za-z0-9_.\-]{1,80}", app_id):
        raise HTTPException(400, "bad app id")
    await call("ssap://system.launcher/launch", {"id": app_id})
    return {"launched": app_id}


# ---- remote: buttons, screen off/on, YouTube search (needs the 2026-12-29 pairing) ----
# Buttons go over the TV's pointer socket (a second websocket the TV hands out); play/pause use media.controls.
REMOTE_BUTTONS = {"up": "UP", "down": "DOWN", "left": "LEFT", "right": "RIGHT", "ok": "ENTER",
                  "back": "BACK", "home": "HOME"}
REMOTE_MEDIA = {"play": "ssap://media.controls/play", "pause": "ssap://media.controls/pause"}
YOUTUBE = "youtube.leanback.v4"


async def press_button(name):
    async with get_lock("tv"):
        ws = await tv_connect()
        try:
            await ws.send(json.dumps({"type": "request", "id": "sock",
                                      "uri": "ssap://com.webos.service.networkinput/getPointerInputSocket"}))
            while True:
                try:
                    msg = json.loads(await asyncio.wait_for(ws.recv(), 10))
                except asyncio.TimeoutError:
                    raise TVError("TV did not hand out its button socket")
                if msg.get("id") == "sock":
                    break
            path = msg.get("payload", {}).get("socketPath")
            if msg.get("type") == "error" or not path:
                raise TVError(msg.get("error") or "no button socket (re-pair with the new permissions?)")
            ctx = None
            if path.startswith("wss"):
                ctx = ssl.create_default_context()
                ctx.check_hostname, ctx.verify_mode = False, ssl.CERT_NONE
            try:
                async with websockets.connect(path, ssl=ctx) as sock:
                    await sock.send("type:button\nname:%s\n\n" % name)
                    await asyncio.sleep(0.3)        # let the TV read it before the socket closes
            except (OSError, websockets.exceptions.WebSocketException) as e:
                raise TVUnreachable(str(e) or type(e).__name__)
        finally:
            try:
                await ws.close()
            except Exception:
                pass


@app.post("/remote/{key}")
async def remote_key(key: str, who: Who = Depends(need("remote"))):
    if key in REMOTE_MEDIA:
        await call(REMOTE_MEDIA[key])
    elif key in REMOTE_BUTTONS:
        await press_button(REMOTE_BUTTONS[key])
    else:
        raise HTTPException(400, "unknown key")
    return {"key": key}


@app.post("/screen/{state}")
async def screen(state: str, who: Who = Depends(need("remote"))):
    """Screen off keeps the TV on and the sound playing (music with a dark screen); any remote press wakes it too."""
    if state not in ("on", "off"):
        raise HTTPException(400, "use on or off")
    verb = "turnOnScreen" if state == "on" else "turnOffScreen"
    await call("ssap://com.webos.service.tvpower/power/" + verb, {"standbyMode": "active"})
    return {"screen": state}


@app.post("/youtube/search")
async def youtube_search(q: str = Query(..., min_length=1, max_length=100), who: Who = Depends(need("app"))):
    """Opens YouTube on its results for q. YouTube ignores the link while it is running, so close it first
    (tested 2026-12-29: /tv#/search?q= works after a close; /results?search_query= hangs on the logo)."""
    try:
        await call("ssap://system.launcher/close", {"id": YOUTUBE})
        await asyncio.sleep(3)
    except TVError:
        pass                                        # not running: nothing to close
    await call("ssap://system.launcher/launch",
               {"id": YOUTUBE, "params": {"contentTarget": "https://www.youtube.com/tv#/search?q=" + urllib.parse.quote(q)}})
    return {"search": q}


# ---- message on the TV, with an optional answer picked with the TV remote ---------------------------------------
# A pop-up (createAlert) stays until a button is pressed. A button can only run something on the TV, so each answer
# opens a different rarely used app (MESSAGE_MARKERS); a second connection watches the foreground app, takes the
# answer from which marker opened, then puts the app that was on before back (YouTube/Netflix restart at home).
# Tested 2026-12-29: 4 buttons fit; "Three" opened Sports.
MESSAGE_MARKERS = ["com.webos.app.mediadiscovery", "com.webos.app.storagemanager",
                   "com.webos.app.sportsteamsettings", "com.webos.app.lifeonscreen"]
MESSAGE_WAIT = 600                      # seconds to wait for an answer
MESSAGE_MAX, OPTION_MAX = 200, 20       # characters
_msg = {"id": 0, "state": "none", "task": None, "alert": None}


def message_public():
    return {k: _msg.get(k) for k in ("id", "state", "text", "options", "by", "sent", "answer", "answered", "error")}


async def _msg_wait_fg(ws, until):
    """Next foreground app id, or None at the deadline."""
    while True:
        left = until - time.time()
        if left <= 0:
            return None
        try:
            m = json.loads(await asyncio.wait_for(ws.recv(), min(left, 30)))
        except asyncio.TimeoutError:
            continue
        if m.get("id") == "fg":
            if m.get("type") == "error":
                raise TVError(m.get("error") or "TV refused the app watch")
            return (m.get("payload") or {}).get("appId") or ""


async def message_run(mid, text, options, by):
    ws = None
    try:
        ws = await tv_connect()
        await ws.send(json.dumps({"type": "subscribe", "id": "fg",
                                  "uri": "ssap://com.webos.applicationManager/getForegroundAppInfo"}))
        prev = await _msg_wait_fg(ws, time.time() + 10)
        L = "luna://com.webos.applicationManager/launch"
        if options:
            buttons = [{"label": o, "onclick": L, "params": {"id": a}} for o, a in zip(options, MESSAGE_MARKERS)]
        else:
            buttons = [{"label": "OK"}]
        buttons[0]["focus"] = True
        await ws.send(json.dumps({"type": "request", "id": "al", "uri": "ssap://system.notifications/createAlert",
                                  "payload": {"message": text, "buttons": buttons}}))
        until = time.time() + (MESSAGE_WAIT if options else 15)
        while True:
            try:
                m = json.loads(await asyncio.wait_for(ws.recv(), max(1, until - time.time())))
            except asyncio.TimeoutError:
                raise TVError("TV did not answer the pop-up")
            if m.get("id") == "al":
                break
            if m.get("id") == "fg":
                prev = (m.get("payload") or {}).get("appId") or prev
        if m.get("type") == "error" or not (m.get("payload") or {}).get("returnValue", True):
            raise TVError(m.get("error") or "TV refused the pop-up")
        _msg["alert"] = (m.get("payload") or {}).get("alertId")
        log.info("message %d: shown on the TV (%s)", mid, "options %s" % options if options else "no answer wanted")
        if not options:
            _msg.update(state="shown")
            return
        _msg.update(state="waiting")
        while True:
            app_id = await _msg_wait_fg(ws, until)
            if app_id is None:
                try:
                    await ws.send(json.dumps({"type": "request", "id": "close", "uri": "ssap://system.notifications/closeAlert",
                                              "payload": {"alertId": _msg["alert"]}}))
                except Exception:
                    pass
                _msg.update(state="noanswer")
                log.info("message %d: no answer in %d min", mid, MESSAGE_WAIT // 60)
                return
            if app_id in MESSAGE_MARKERS[:len(options)]:
                break
            if app_id:
                prev = app_id               # the viewer changed app meanwhile: put that one back
        answer = options[MESSAGE_MARKERS.index(app_id)]
        _msg.update(state="answered", answer=answer, answered=time.time())
        log.info("message %d: answer %r", mid, answer)
        asyncio.create_task(push_all("TV answer: %s" % answer, "\u201c%s\u201d" % text, names=[by]))
        if prev and prev not in MESSAGE_MARKERS:
            await asyncio.sleep(1)
            await ws.send(json.dumps({"type": "request", "id": "back", "uri": "ssap://system.launcher/launch",
                                      "payload": {"id": prev}}))
            await asyncio.sleep(1)
    except asyncio.CancelledError:
        raise
    except (TVError, TVUnreachable, OSError, websockets.exceptions.WebSocketException) as e:
        if _msg["id"] == mid:
            _msg.update(state="error", error=str(e) or type(e).__name__)
        log.warning("message %d: %s", mid, e)
    finally:
        if ws is not None:
            try:
                await ws.close()
            except Exception:
                pass


@app.post("/message")
async def message_send(request: Request, who: Who = Depends(need("message"))):
    """{"text": "...", "options": ["Yes", "No"]} (options: 0 to 4). A new message replaces one still waiting."""
    try:
        b = await request.json()
    except ValueError:
        raise HTTPException(400, "send JSON {text, options}")
    text = " ".join(str((b or {}).get("text") or "").split())
    opts = (b or {}).get("options") or []
    if not isinstance(opts, list):
        raise HTTPException(400, "options: a list")
    opts = [" ".join(str(o).split()) for o in opts]
    opts = [o for o in opts if o]
    if not text or len(text) > MESSAGE_MAX:
        raise HTTPException(400, "message: 1 to %d characters" % MESSAGE_MAX)
    if len(opts) > len(MESSAGE_MARKERS) or len(opts) == 1 or any(len(o) > OPTION_MAX for o in opts) \
            or len(set(o.lower() for o in opts)) != len(opts):
        raise HTTPException(400, "answers: none, or 2 to %d different ones of up to %d characters"
                            % (len(MESSAGE_MARKERS), OPTION_MAX))
    old = _msg.get("task")
    if old and not old.done():
        old.cancel()
        if _msg.get("alert"):
            try:
                await call("ssap://system.notifications/closeAlert", {"alertId": _msg["alert"]})
            except (TVError, TVUnreachable):
                pass
    mid = _msg["id"] + 1
    _msg.clear()
    _msg.update(id=mid, state="sending", text=text, options=opts, by=who.name, sent=time.time(),
                answer=None, answered=None, error=None, alert=None)
    _msg["task"] = asyncio.create_task(message_run(mid, text, opts, who.name))
    log.info("message %d from %s: %d answer(s)", mid, who.name, len(opts))
    return message_public()


@app.get("/message")
async def message_get(who: Who = Depends(need("message"))):
    return message_public()


# ---- display: dashboard shown on the Mac's own screen ---------------------------
CHROMIUM = ["/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
            "/Applications/Brave Browser.app/Contents/MacOS/Brave Browser",
            "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge"]
FIREFOX = "/Applications/Firefox.app/Contents/MacOS/firefox"
_weather = {"data": None, "key": None, "data_key": None, "next": 0.0, "error": None, "at": None, "failed": False}
WEATHER_KEEP_KM = 25         # after a failed fetch, keep showing weather fetched up to this far away


def find_browser():
    override = os.environ.get("TV_DISPLAY_BROWSER")
    for c in ([override] if override else CHROMIUM + [FIREFOX]):
        if c and os.access(c, os.X_OK):
            return c
    return None


def browser_cmd(exe, url):
    firefox = "firefox" in exe.lower()
    prof = RUN_DIR / ("kiosk-firefox" if firefox else "kiosk-profile")
    prof.mkdir(parents=True, exist_ok=True)
    if firefox:
        return [exe, "--kiosk", "--no-remote", "--profile", str(prof), url]
    cache = RUN_DIR / "kiosk-cache"                       # thrown away on every open: never serves stale widgets
    shutil.rmtree(cache, ignore_errors=True)
    return [exe, "--kiosk", f"--user-data-dir={prof}", f"--disk-cache-dir={cache}", "--no-first-run",
            "--no-default-browser-check", "--noerrdialogs", "--disable-infobars", url]


def kiosk_running():
    p = _display["proc"]
    return p is not None and p.poll() is None


def kiosk_stop():
    p = _display["proc"]
    if p is not None and p.poll() is None:
        p.terminate()
        try:
            p.wait(5)
        except subprocess.TimeoutExpired:
            p.kill()
            p.wait()
    _display.update(proc=None, token=None, browser=None, page=None)

# ---- BatCam: the cameras site in Safari, fullscreen on the Mac's screen ------------
# Safari is the Mac's own browser, so its saved login (iCloud Keychain / autofill) applies; the
# kiosk browser has a separate profile and could not use it. The site does not redirect, so
# there are two pages: login, and watch (after logging in you land on /protected; press Load).
BATCAM_BASE = os.environ.get("TV_BATCAM_URL", "https://service.low-ones.com").rstrip("/")
BATCAM_PAGES = {"login": "/login", "watch": "/watch"}
# Handoff: with TV_MATRIX_KEY (made on low-ones by users_admin.py handoff-add) the server asks the site for a
# one-time sign-in code (POST /handoff/new), so Matrix (on the TV or the phone) needs no password.
# The code is good once, for 60 s, and rides in the URL fragment; never log or return the whole URL to anyone
# but the caller. Without a key, Load opens /watch plainly and relies on Safari's saved login, as before.
MATRIX_KEY = os.environ.get("TV_MATRIX_KEY", "").strip()

# ---- Canny cameras: live video from go2rtc (runs on oracle at the house), shown in Safari ------
# go2rtc turns each camera's rotating ONVIF stream URL into a stable stream name. The Mac reaches
# it through an ssh tunnel to oracle (ssh -N -L 1984:127.0.0.1:1984 oracle-r), so from the Mac's
# browser it is http://localhost:1984. Per camera two streams are expected in go2rtc.yaml:
#   <name>      the full-size stream (used when one camera is shown fullscreen)
#   <name>_sub  the small 640x360 stream (used in the grid; far lighter on Starlink)
# TV_CAMS_LIVE lists the cameras that are set up in go2rtc; the others show as "not connected".
GO2RTC_URL = os.environ.get("TV_GO2RTC_URL", "http://localhost:1984").rstrip("/")
CAMS = [("driveway", "Driveway"), ("coop", "Coop"), ("barn", "Barn"),
        ("leanto", "Lean-To"), ("rv", "RV"), ("batcave", "BatCave")]
CAM_LABEL = dict(CAMS)
CAMS_LIVE = [c.strip() for c in os.environ.get("TV_CAMS_LIVE", "driveway").split(",") if c.strip() in CAM_LABEL]


def cam_list():
    return [{"id": c, "label": l, "live": c in CAMS_LIVE} for c, l in CAMS]

# ---- PiCam: one still photo from a Pi's own camera, shown on the phone (not on the TV) -------------
# The server runs rpicam-still on the Pi over ssh and hands the JPEG back. No size is given, so the
# picture is the sensor's full resolution (Camera Module 3: 4608x2592).
# TV_PICAMS = "id|Label|ssh target", comma separated. The ssh target can be a Host from ~/.ssh/config.
PICAM_ID_RE = "^[a-z0-9-]{1,24}$"


def _picams(text):
    out = {}
    for item in text.split(","):
        parts = [x.strip() for x in item.split("|")]
        if len(parts) == 3 and re.match(PICAM_ID_RE, parts[0]) and parts[1] and parts[2] and not parts[2].startswith("-"):
            out[parts[0]] = {"label": parts[1], "ssh": parts[2]}
    return out


PICAMS = _picams(os.environ.get("TV_PICAMS", "zero|Pi Zero (bathub-6ff4)|lowone@bathub-6ff4.local,"
                                              "pi5|Pi 5 (bathub-9e70)|lowone@bathub-9e70.local"))
# -t 2000: two seconds for exposure and white balance to settle; the Camera Module 3 focuses at the shot.
PICAM_CMD = os.environ.get("TV_PICAM_CMD", "rpicam-still -n -t 2000 --autofocus-on-capture -q 92 -o -")
PICAM_TIMEOUT = float(os.environ.get("TV_PICAM_TIMEOUT", "45"))


class PiCamError(Exception):
    """A photo could not be taken; the message is for the phone."""


def picam_list():
    return [{"id": i, "label": c["label"]} for i, c in PICAMS.items()]


def picam_shot(cam_id):
    """One full-resolution JPEG (bytes) from the Pi's camera. Blocking, up to PICAM_TIMEOUT. Raises PiCamError."""
    cam = PICAMS[cam_id]
    cmd = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8", cam["ssh"], PICAM_CMD]
    try:
        r = subprocess.run(cmd, capture_output=True, timeout=PICAM_TIMEOUT)
    except FileNotFoundError:
        raise PiCamError("ssh is not installed on the TV box")
    except subprocess.TimeoutExpired:
        raise PiCamError("%s did not send a picture in %d s" % (cam["label"], PICAM_TIMEOUT))
    err = r.stderr.decode("utf-8", "replace")
    if r.returncode == 255:
        raise PiCamError("Cannot reach %s (is it on and on the RV Wi-Fi?)" % cam["label"])
    if "no cameras available" in err.lower():
        raise PiCamError("%s sees no camera: check the ribbon cable" % cam["label"])
    if r.returncode != 0 or not r.stdout.startswith(b"\xff\xd8"):
        last = [l.strip() for l in err.splitlines() if l.strip()][-1:] or ["no picture came back"]
        log.info("picam %s failed (%s): %s", cam_id, r.returncode, err[-400:])
        raise PiCamError("%s: %s" % (cam["label"], last[0][:160]))
    return r.stdout


SAFARI_OPEN = """on run argv
  set theURL to item 1 of argv
  tell application "Safari"
    activate
    make new document with properties {URL:theURL}
    delay 1
    return (id of front window) as text
  end tell
end run"""
# Fullscreen needs Accessibility (System Settings > Privacy & Security > Accessibility) for the
# process that runs osascript; without it the window is sized to the screen instead.
SAFARI_FULLSCREEN = """tell application "Safari" to activate
delay 1
tell application "System Events" to tell process "Safari" to keystroke "f" using {control down, command down}"""
SAFARI_FILL = """on run argv
  set wid to (item 1 of argv) as integer
  tell application "Finder" to set b to bounds of window of desktop
  tell application "Safari" to set bounds of window id wid to b
end run"""
SAFARI_CLOSE = """on run argv
  set wid to (item 1 of argv) as integer
  tell application "Safari"
    if exists (window id wid) then close (window id wid)
  end tell
end run"""


def _osa(script, *args, timeout=20):
    try:
        r = subprocess.run(["osascript", "-e", script, *args], capture_output=True, text=True, timeout=timeout)
    except FileNotFoundError:
        raise RuntimeError("osascript not found: BatCam only works on the Mac")
    except subprocess.TimeoutExpired:
        raise RuntimeError("Safari did not answer in %d s: is there a permission prompt on the Mac's screen?" % timeout)
    if r.returncode != 0:
        err = (r.stderr or "").strip()
        if "-1743" in err or "not authorized" in err.lower():
            err = "not allowed to control Safari: System Settings > Privacy & Security > Automation, allow it. (%s)" % err[:120]
        raise RuntimeError(err[:300] or "osascript failed")
    return (r.stdout or "").strip()


def batcam_close():
    """Closes the Safari window BatCam opened. A no-op (False) when none is open. Blocking."""
    wid = _display.get("batcam")
    if not wid:
        return False
    _display["batcam"] = None
    try:
        _osa(SAFARI_CLOSE, wid, timeout=10)
    except RuntimeError as e:
        log.info("could not close the BatCam window: %s", e)
    return True


def _safari_show(url):
    """Opens url in a new Safari window and makes it fullscreen. Remembers the window so
    batcam_close() (Home, Close screen, Show dashboard) removes it. Blocking."""
    batcam_close()                                  # one window at a time
    wid = _osa(SAFARI_OPEN, url, timeout=30)
    if not wid.isdigit():
        raise RuntimeError("Safari gave no window id (%r)" % wid[:80])
    _display["batcam"] = wid
    fullscreen = False
    try:
        _osa(SAFARI_FULLSCREEN, timeout=15)
        fullscreen = True
    except RuntimeError as e:
        log.info("Safari fullscreen refused (%s); sizing the window to the screen instead", e)
        try:
            _osa(SAFARI_FILL, wid, timeout=10)
        except RuntimeError as e2:
            log.info("could not size the Safari window: %s", e2)
    return fullscreen


def matrix_handoff(via, back=None, next_path="/watch"):
    """A one-time sign-in URL for the cameras site (BATCAM_BASE/handoff#<code>), good once, for 60 s.
    Blocking (up to 10 s). RuntimeError: no key, or the site refused or did not answer (message is for the phone)."""
    if not MATRIX_KEY:
        raise RuntimeError("Matrix is not set up: no TV_MATRIX_KEY in tv.env")
    body = {"next": next_path, "via": via}
    if back:
        body["back"] = back
    req = urllib.request.Request(BATCAM_BASE + "/handoff/new", data=json.dumps(body).encode(), method="POST",
                                 headers={"Authorization": "Bearer " + MATRIX_KEY, "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            path = json.loads(r.read() or b"{}").get("path") or ""
    except urllib.error.HTTPError as e:
        if e.code == 401:
            raise RuntimeError("the cameras site refused RV TV's key (TV_MATRIX_KEY): make a new one")
        if e.code == 429:
            raise RuntimeError("the cameras site saw too many bad keys: wait 10 minutes")
        raise RuntimeError("the cameras site answered %d" % e.code)
    except (urllib.error.URLError, OSError, ValueError) as e:
        raise RuntimeError("cannot reach the cameras site (%s)" % (getattr(e, "reason", None) or e))
    if not (isinstance(path, str) and path.startswith("/handoff#")):
        raise RuntimeError("the cameras site gave no sign-in code")
    return BATCAM_BASE + path


def batcam_open(page, who_name="admin"):
    """Opens the login or watch page in a new Safari window, fullscreen. With a TV_MATRIX_KEY the watch page
    opens through a one-time sign-in; if that fails it opens plainly (Safari's saved login may still work). Blocking."""
    url = BATCAM_BASE + BATCAM_PAGES[page]
    out = {"batcam": "open", "page": page, "url": url}
    show = url
    if page == "watch" and MATRIX_KEY:
        try:
            show = matrix_handoff("tv:" + who_name)
            out["signin"] = "handoff"
        except RuntimeError as e:
            log.info("BatCam handoff failed, opening the page plainly: %s", e)
            out["signin"] = "failed: %s" % e
    out["fullscreen"] = _safari_show(show)
    return out


def cams_open(cam):
    """Opens one Canny camera (or cam='all', a 2-wide grid) from go2rtc in Safari. Blocking."""
    url = "http://%s:%d/display/cams?src=%s" % (BIND, SERVER_PORT, urllib.parse.quote(cam))
    fullscreen = _safari_show(url)
    return {"cams": "open", "cam": cam, "url": url, "fullscreen": fullscreen}


# JavaScript run inside the Safari window by AppleScript's "do JavaScript". Single quotes only.
BATCAM_JS = {
    "top": "(function(){window.scrollTo({top:0,behavior:'smooth'});return 'ok top';})()",
    "bottom": "(function(){window.scrollTo({top:document.documentElement.scrollHeight,behavior:'smooth'});return 'ok bottom';})()",
}
# PAST / NEW: click the left (25%) or right (75%) of the camera image that is mostly in view. The
# page listens for a click on the <img id="...Image"> and compares clientX with the image's middle.
BATCAM_STEP_JS = ("(function(side){"
                  "var imgs=[].slice.call(document.querySelectorAll('img.image')).filter(function(i){return /Image$/.test(i.id);});"
                  "if(!imgs.length)return 'no-camera';"
                  "var vh=window.innerHeight,best=null,bv=0;"
                  "imgs.forEach(function(i){var r=i.getBoundingClientRect();var v=Math.min(r.bottom,vh)-Math.max(r.top,0);if(v>bv){bv=v;best=i;}});"
                  "if(!best)return 'no-camera-in-view';"
                  "var r=best.getBoundingClientRect();"
                  "var x=r.left+r.width*(side==='past'?0.25:0.75);"
                  "var y=(Math.max(r.top,0)+Math.min(r.bottom,vh))/2;"
                  "best.dispatchEvent(new MouseEvent('click',{bubbles:true,cancelable:true,view:window,clientX:x,clientY:y}));"
                  "return 'ok '+best.id+' '+side;"
                  "})('__SIDE__')")
SAFARI_JS = """on run argv
  set wid to (item 1 of argv) as integer
  set js to item 2 of argv
  tell application "Safari" to return do JavaScript js in current tab of window id wid
end run"""


def batcam_do(action):
    """Scroll or click inside the BatCam Safari window. Blocking.
    LookupError: no BatCam window. RuntimeError: Safari refused (message is for the phone)."""
    wid = _display.get("batcam")
    if not wid:
        raise LookupError("The cameras are not on the TV: tick TV and press Matrix first")
    js = BATCAM_JS.get(action) or BATCAM_STEP_JS.replace("__SIDE__", action)
    try:
        return _osa(SAFARI_JS, wid, js, timeout=15)
    except RuntimeError as e:
        low = str(e).lower()
        if "apple events" in low and "javascript" in low:
            raise RuntimeError("Safari is blocking scripts. On the Mac: Safari > Settings > Advanced > Show features for "
                               "web developers, then Develop > Allow JavaScript from Apple Events.")
        if "can't get window" in low or "-1728" in low:
            _display["batcam"] = None
            raise RuntimeError("The cameras window on the TV is gone: tick TV and press Matrix.")
        raise


def load_location():
    """The saved (manual) place plus the mode: 'auto' follows the itinerary when one is set."""
    try:
        return {**DEFAULT_LOC, **json.loads(STATE_FILE.read_text())}
    except (FileNotFoundError, ValueError):
        return dict(DEFAULT_LOC)


def save_state(**changes):
    cur = load_location()
    cur.update(changes)
    fd = os.open(str(STATE_FILE), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(cur, f)
    return cur


_itin = {"rows": {}, "next": {}, "stops": {}, "reminders": {}, "infos": {}, "details": {}, "error": None}   # per source: parsed rows, when to refetch
_geo = {}                                            # city -> (lat, lon, label)
DATE_RE = re.compile(r"^\s*(\d{1,2})/(\d{1,2})/(\d{4})\s*$")
# a reminder cell that is nothing but a date: m/d/yyyy, m/d/yy or yyyy-mm-dd
NOTE_DATE_RES = (re.compile(r"^(\d{1,2})/(\d{1,2})/(\d{4})$"), re.compile(r"^(\d{1,2})/(\d{1,2})/(\d{2})$"),
                 re.compile(r"^(\d{4})-(\d{1,2})-(\d{1,2})$"))


def parse_itinerary(text):
    """CSV text -> sorted [(date, city, row)]. City is '' on days the sheet leaves blank;
    row is the 1-based sheet row."""
    rows = []
    for n, r in enumerate(csv.reader(io.StringIO(text)), 1):
        m = DATE_RE.match(r[1]) if len(r) > 1 else None
        if m:
            rows.append((datetime.date(int(m[3]), int(m[1]), int(m[2])), r[3].strip() if len(r) > 3 else "", n))
    return sorted(rows, key=lambda x: x[0])


def _column_notes(text, col):
    """CSV text -> {date: text} from one column of every dated row. Whitespace (including line
    breaks inside the cell) is collapsed to single spaces; empty cells are left out."""
    out = {}
    for r in csv.reader(io.StringIO(text)):
        m = DATE_RE.match(r[1]) if len(r) > 1 else None
        if not m or len(r) <= col:
            continue
        note = " ".join(r[col].split())
        if note:
            d = datetime.date(int(m[3]), int(m[1]), int(m[2]))
            out[d] = (out[d] + " / " + note) if d in out else note      # two rows, same date: keep both
    return out


def parse_reminders(text):
    """CSV text -> {date: reminder text} from column G (REMINDER) of every dated row."""
    return _column_notes(text, REMINDER_COL)


def parse_infos(text):
    """CSV text -> {date: info text} from column L (INFO) of every dated row."""
    return _column_notes(text, INFO_COL)


def parse_details(text):
    """CSV text -> {date: {"city", "camp", "confirmed"}} from columns D, E and H of every dated row.
    `confirmed` is True when H has any text. Two rows with the same date are merged (first city and
    campground that are not empty win, any H text confirms)."""
    out = {}
    for r in csv.reader(io.StringIO(text)):
        m = DATE_RE.match(r[1]) if len(r) > 1 else None
        if not m:
            continue
        def cell(i):
            return " ".join(r[i].split()) if len(r) > i else ""
        d = datetime.date(int(m[3]), int(m[1]), int(m[2]))
        cur = out.setdefault(d, {"city": "", "camp": "", "confirmed": False})
        cur["city"] = cur["city"] or cell(CITY_COL)
        cur["camp"] = cur["camp"] or cell(CAMP_COL)
        cur["confirmed"] = cur["confirmed"] or bool(cell(TERMS_COL))
    return out


def note_date(note):
    """The date when the whole cell is one date (m/d/yyyy, m/d/yy or yyyy-mm-dd), else None."""
    note = note.strip()
    for i, rx in enumerate(NOTE_DATE_RES):
        m = rx.match(note)
        if not m:
            continue
        a, b, c = (int(x) for x in m.groups())
        y, mo, d = (a, b, c) if i == 2 else (c + 2000 if i == 1 else c, a, b)
        try:
            return datetime.date(y, mo, d)
        except ValueError:
            return None
    return None


def note_is_past_date(note, today):
    """True only when the whole cell is a date (m/d/yyyy, m/d/yy or yyyy-mm-dd) before `today`.
    The sheet's reminders point at the day a reservation was made; once that day is behind us the
    reminder is done. Anything else in the cell (text, a date plus text, a bare m/d with no year,
    an impossible date) is not treated as a date, so it still shows."""
    d = note_date(note)
    return d is not None and d < today


# ---- Google service account (TV_GOOGLE_KEY) ------------------------------------------------------
# With the trip sheet no longer shared by link, the mini reads it as a Google service account: it signs a
# short JWT with the account's private key (using the system `openssl`, so no extra Python packages),
# trades it for a one-hour access token, and sends that token as a Bearer header, but only to Google
# hosts (also after a redirect). Nothing happens unless TV_GOOGLE_KEY points at the downloaded JSON key.
GOOGLE_KEY_FILE = os.environ.get("TV_GOOGLE_KEY", "").strip()
GOOGLE_SCOPE = "https://www.googleapis.com/auth/drive.readonly"
GOOGLE_HOST_SUFFIXES = (".google.com", ".googleusercontent.com", ".googleapis.com")
_gtoken = {"token": None, "exp": 0.0}
_gtoken_lock = threading.Lock()


def google_host(url):
    host = (urllib.parse.urlparse(url).hostname or "").lower()
    return any(host == suf[1:] or host.endswith(suf) for suf in GOOGLE_HOST_SUFFIXES)


def _b64u(b):
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def google_service_account():
    """The parsed key file, or None when TV_GOOGLE_KEY is not set."""
    if not GOOGLE_KEY_FILE:
        return None
    try:
        info = json.loads(Path(GOOGLE_KEY_FILE).read_text())
        return {"email": info["client_email"], "key": info["private_key"],
                "uri": info.get("token_uri") or "https://oauth2.googleapis.com/token"}
    except Exception as e:
        raise ValueError("cannot read the Google key %s: %s" % (GOOGLE_KEY_FILE, type(e).__name__)) from None


def google_token():
    """Blocking. A valid access token for the service account (cached for most of its hour), or None
    when no key is configured."""
    sa = google_service_account()
    if sa is None:
        return None
    with _gtoken_lock:
        now = time.time()
        if _gtoken["token"] and now < _gtoken["exp"] - 300:
            return _gtoken["token"]
        head = _b64u(json.dumps({"alg": "RS256", "typ": "JWT"}).encode())
        claims = _b64u(json.dumps({"iss": sa["email"], "scope": GOOGLE_SCOPE, "aud": sa["uri"],
                                   "iat": int(now), "exp": int(now) + 3600}).encode())
        signing_input = (head + "." + claims).encode()
        openssl = shutil.which("openssl") or "/usr/bin/openssl"
        with tempfile.NamedTemporaryFile("w", suffix=".pem") as kf:          # created 0600, removed on close
            kf.write(sa["key"])
            kf.flush()
            out = subprocess.run([openssl, "dgst", "-sha256", "-sign", kf.name], input=signing_input,
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=15)
        if out.returncode != 0 or not out.stdout:
            raise ValueError("openssl could not sign the Google login: " + out.stderr.decode("utf-8", "replace").strip()[:150])
        assertion = head + "." + claims + "." + _b64u(out.stdout)
        body = urllib.parse.urlencode({"grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer",
                                       "assertion": assertion}).encode()
        try:
            with urllib.request.urlopen(urllib.request.Request(sa["uri"], data=body, headers={"User-Agent": "rv-tv"}),
                                        timeout=15) as r:
                got = json.loads(r.read().decode("utf-8", "replace"))
        except urllib.error.HTTPError as e:
            raise ValueError("Google refused the service account login (HTTP %d): is the key still valid?" % e.code) from None
        if not got.get("access_token"):
            raise ValueError("Google sent no access token")
        _gtoken["token"] = got["access_token"]
        _gtoken["exp"] = now + float(got.get("expires_in", 3600))
        log.info("google service account token ok (%s)", sa["email"])
        return _gtoken["token"]


class _GoogleOnlyRedirect(urllib.request.HTTPRedirectHandler):
    """Keeps the Bearer header only while the redirect stays on a Google host."""
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        new = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new is not None and not google_host(newurl):
            new.headers.pop("Authorization", None)
            new.unredirected_hdrs.pop("Authorization", None)
        return new


def read_source(src):
    if src.startswith(("http://", "https://")):
        headers = {"User-Agent": "rv-tv"}
        token = google_token() if google_host(src) else None
        if token:
            headers["Authorization"] = "Bearer " + token
        opener = urllib.request.build_opener(_GoogleOnlyRedirect)
        try:
            with opener.open(urllib.request.Request(src, headers=headers), timeout=10) as r:
                text = r.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            if token and e.code in (401, 403, 404):
                sa = google_service_account()
                raise ValueError("Google answered %d for the sheet: share it with %s (Viewer)" % (e.code, sa["email"])) from None
            raise
        if text.lstrip()[:1] == "<":       # an HTML page: Google wants a sign-in
            raise ValueError("got a web page instead of CSV; " + (
                "share the sheet with the service account" if token else
                "share the sheet as 'anyone with the link can view', or set TV_GOOGLE_KEY"))
        return text
    return Path(src).read_text()


def itinerary_city(today):
    """Blocking. The city for `today`: the last city named on or before it, up to 14 days
    after the final dated row (so a stale sheet does not pin the weather forever)."""
    now = time.time()
    for src in ITIN_SOURCES:
        if now >= _itin["next"].get(src, 0):
            try:
                text = read_source(src)
                _itin["rows"][src] = parse_itinerary(text)
                _itin["stops"][src] = parse_stops(text)
                _itin["reminders"][src] = parse_reminders(text)
                _itin["infos"][src] = parse_infos(text)
                _itin["details"][src] = parse_details(text)
                _itin["next"][src] = now + ITIN_REFRESH
                _itin["error"] = None
            except Exception as e:
                _itin["error"] = str(e) or type(e).__name__
                _itin["next"][src] = now + 300
                log.warning("itinerary fetch failed: %s", _itin["error"])
    rows = sorted((r for v in _itin["rows"].values() for r in v), key=lambda x: x[0])
    city = None
    for d, c, _row in rows:
        if d > today:
            break
        city = c or city
    if rows and today > rows[-1][0] + datetime.timedelta(days=14):
        return None
    return city


def sheet_target(today):
    """Blocking. TV_SHEET_URL aimed at today's row, so the kiosk (which is not signed in to
    Google, so no on-open script runs) still opens on the right tab at the right place.
    Falls back to the plain link when the schedule has no row for today."""
    itinerary_city(today)                       # refreshes the cached sources
    base = SHEET_URL.split("#")[0].split("?")[0]
    for src in ITIN_SOURCES:
        g = re.search(r"[?&]gid=(\d+)", src)
        row = next((r for d, _c, r in _itin["rows"].get(src, []) if d == today), None)
        if g and row:
            return f"{base}?gid={g[1]}#gid={g[1]}&range=A{row}"
    return SHEET_URL


def place_for(d):
    """The sheet row for date `d` (looked up in every trip tab; the date carries its year, so only the
    tab for that year has it): {"city", "camp", "confirmed"} or None when no tab has a row with a city."""
    found = None
    for det in _itin.get("details", {}).values():
        row = det.get(d)
        if not row:
            continue
        if found is None:
            found = dict(row)
        else:
            found["city"] = found["city"] or row["city"]
            found["camp"] = found["camp"] or row["camp"]
            found["confirmed"] = found["confirmed"] or row["confirmed"]
    return found if found and found["city"] else None


def carried_reminders(today, skip=()):
    """[(note, place, since)] for column G cells on earlier rows that are only a date, still today or later,
    whose row has a city (column D) but no confirmation yet (column H empty). They keep showing every day
    until H gets text, the G cell is cleared, or the date passes. `since` is the earliest row that asked;
    a date in `skip` (already on today's card) is left out. Oldest row first."""
    first = {}
    for src in ITIN_SOURCES:
        for d, note in _itin["reminders"].get(src, {}).items():
            t = note_date(note) if d < today else None
            if t and t >= today and t not in skip and (t not in first or d < first[t][0]):
                first[t] = (d, note.strip())
    out = []
    for t, (d, note) in sorted(first.items(), key=lambda kv: kv[1][0]):
        pl = place_for(t)
        if pl and not pl["confirmed"]:
            out.append((note, pl, d))
    return out


def reminder_today(today):
    """Blocking. What today's row puts on the reminder card, or None. Two things can fire it:
    column G (REMINDER), unless the cell is just a date that is already past, and column L (INFO),
    whenever it has any text. G comes first, INFO on a second line. The same text on two tabs shows
    once; different text on two tabs is joined with " / ". If a refresh fails the last good copy of
    the sheet keeps being used.
    A G cell that is only a date is looked up in the trip tab for its year: when that row has a city
    (column D), the card shows the city (and under it, smaller, the date and the campground from column E),
    tone "ok" (green) if column H has text, "bad" (red) if not. Without such a row the date shows as
    plain text. Earlier rows whose G date is still ahead and not yet confirmed are added (carried_reminders),
    red, with "since m/d" on the small line. `lines` is in the result only when a place is shown."""
    itinerary_city(today)                       # refreshes the cached sources
    g_parts, i_parts = [], []
    for src in ITIN_SOURCES:
        note = _itin["reminders"].get(src, {}).get(today)
        if note and not note_is_past_date(note, today) and note not in g_parts:
            g_parts.append(note)
        info = _itin["infos"].get(src, {}).get(today)
        if info and info not in i_parts:
            i_parts.append(info)
    plain, places = [], []
    for note in g_parts:
        d = note_date(note)
        pl = place_for(d) if d else None
        if pl:
            places.append((note, pl, None))
        else:
            plain.append(note)
    places += carried_reminders(today, {note_date(n) for n, _pl, _s in places})
    lines = []
    if plain:
        lines.append({"t": " / ".join(plain)})
    for note, pl, since in places:
        sub = [note, pl["camp"]] + (["since %d/%d" % (since.month, since.day)] if since else [])
        lines.append({"t": pl["city"], "sub": " \u00b7 ".join(x for x in sub if x),
                      "tone": "ok" if pl["confirmed"] else "bad", "flat": f"{note} \u00b7 {pl['city']}" + (f" \u00b7 {pl['camp']}" if pl["camp"] else "")})
    if i_parts:
        lines.append({"t": " / ".join(i_parts)})
    if not lines:
        return None
    text = "\n".join(ln.get("flat") or ln["t"] for ln in lines)
    if len(text) > REMINDER_MAX:
        text = text[:REMINDER_MAX - 1].rstrip() + "\u2026"
    out = {"text": text, "date": today.isoformat()}
    if places:
        out["lines"] = [{k: (v[:120] if isinstance(v, str) else v) for k, v in ln.items() if v and k != "flat"} for ln in lines]
    return out


async def get_reminder():
    if not ITIN_SOURCES:
        return None
    return await asyncio.get_running_loop().run_in_executor(None, reminder_today, datetime.date.today())


def itinerary_location(today):
    """Blocking. Location for today from the schedule, or None."""
    city = itinerary_city(today)
    if not city:
        return None
    if city not in _geo:
        found = geocode(city)
        if not found:
            return None
        _geo[city] = found
    lat, lon, label = _geo[city]
    return {"lat": lat, "lon": lon, "label": city, "source": "itinerary"}


def _km(a, b):
    """Great-circle distance in km between two {'lat','lon'} dicts."""
    import math
    p1, p2 = math.radians(a["lat"]), math.radians(b["lat"])
    h = (math.sin((p2 - p1) / 2) ** 2
         + math.cos(p1) * math.cos(p2) * math.sin(math.radians(b["lon"] - a["lon"]) / 2) ** 2)
    return 6371 * 2 * math.asin(math.sqrt(h))


def pin_active(pin, now):
    return pin is not None and 0 <= now - pin["at"] <= LOC_PIN_MAX_AGE


def judge_fix(fix, trusted, held, sheet, parks, pin=None):
    """Decide whether a new location fix is believed. Returns ('accept' | 'hold', reason).

    fix and trusted are {'lat','lon','at'} (at = epoch seconds); trusted is the last fix that was believed, or None.
    held lists the fixes already held back, oldest first, as (at, lat, lon), not including `fix`. sheet is today's
    sheet city ({'lat','lon'}) or None. parks are the phone's parking events ({'lat','lon','at'}): true GPS.

    A fix within LOC_JUMP_KM of the last good one is just the RV (or Wi-Fi jitter). A far one is believed only if
    something else backs it up: it is at today's sheet city (a move day arrival), it matches a recent phone park, or
    it has stayed put for LOC_SUSTAIN. The last of these does not apply while the sheet says the RV is at the last
    good fix: a wrong Wi-Fi database entry can repeat the same wrong place for hours, so then only the age limit on
    the last good fix (LOC_TRUSTED_MAX_AGE) lets a far fix through. A manual pin (tv place) overrides all of it.

    pin is the phone's "RV is here" ({'lat','lon','at'}), true GPS someone stood at. While it is active
    (LOC_PIN_MAX_AGE) a far fix needs real move evidence: a phone park, or today's sheet city when the pin is not
    already there. Neither a steady run nor the age of the last good fix is enough against it."""
    now = fix["at"]
    if pin_active(pin, now):
        if _km(fix, pin) <= LOC_JUMP_KM:
            return "accept", "near the RV location set on the phone"
        if sheet and _km(fix, sheet) <= LOC_SHEET_KM and _km(pin, sheet) > LOC_SHEET_KM:
            return "accept", "at today's sheet city (moved from the phone's RV location)"
        for p in parks:
            try:
                if 0 <= now - float(p["at"]) <= LOC_PARK_AGE and _km(fix, p) <= LOC_PARK_KM:
                    return "accept", "matches a phone park (moved from the phone's RV location)"
            except (KeyError, TypeError, ValueError):
                continue
        return "hold", "%d km from the RV location set on the phone" % round(_km(fix, pin))
    if trusted is None:
        return "accept", "first fix"
    if now - trusted["at"] > LOC_TRUSTED_MAX_AGE:
        return "accept", "the last good fix is more than %d h old" % (LOC_TRUSTED_MAX_AGE // 3600)
    jump = _km(fix, trusted)
    if jump <= LOC_JUMP_KM:
        return "accept", "near the last good fix"
    if sheet and _km(fix, sheet) <= LOC_SHEET_KM:
        return "accept", "at today's sheet city"
    for p in parks:
        try:
            if 0 <= now - float(p["at"]) <= LOC_PARK_AGE and _km(fix, p) <= LOC_PARK_KM:
                return "accept", "matches a phone park"
        except (KeyError, TypeError, ValueError):
            continue
    sheet_here = bool(sheet) and _km(trusted, sheet) <= LOC_SHEET_KM
    if not sheet_here:
        start = fix["at"]
        for at, la, lo in reversed(held):
            if _km(fix, {"lat": la, "lon": lo}) > LOC_RUN_KM:
                break
            start = at
        if now - start >= LOC_SUSTAIN:
            return "accept", "steady for %d min" % round((now - start) / 60)
    return "hold", "%d km from the last good fix, %s" % (
        round(jump), "and the sheet says the RV is there" if sheet_here else "and nothing else backs it up")


_fixstate = {"stamp": None, "trusted": None, "held": [], "loaded": False, "outcome": None, "raw": None, "pin": None}
_itin_seen = {"date": None, "loc": None}      # today's sheet city, remembered for callers that did not look it up


def _trusted_file():
    return LOCATION_FILE.with_name("location_trusted.json")


def _rejected_file():
    return LOCATION_FILE.with_name("location_rejected.log")


def _pin_file():
    return LOCATION_FILE.with_name("location_pin.json")


def _load_pin():
    try:
        d = json.loads(_pin_file().read_text())
        return {"lat": float(d["lat"]), "lon": float(d["lon"]), "acc": float(d.get("acc") or 0),
                "city": str(d.get("city") or ""), "region": str(d.get("region") or ""), "at": float(d["at"]),
                "by": str(d.get("by") or "")}
    except (OSError, ValueError, KeyError, TypeError):
        return None


def _save_pin(pin):
    """None removes the pin."""
    try:
        p = _pin_file()
        if pin is None:
            p.unlink(missing_ok=True)
            return
        tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps(pin))
        os.replace(tmp, p)
    except OSError as e:
        log.warning("could not save the RV location pin: %s", e)


def _load_fixstate(sheet=None):
    s = _fixstate
    if not s["loaded"]:
        s["trusted"] = _load_trusted() or _bootstrap_trusted(sheet)
        s["pin"] = _load_pin()
        s["loaded"] = True
    return s


def _active_pin():
    pin = _fixstate["pin"]
    return pin if pin_active(pin, time.time()) else None


def _load_trusted():
    try:
        d = json.loads(_trusted_file().read_text())
        return {"lat": float(d["lat"]), "lon": float(d["lon"]), "acc": float(d.get("acc") or 0),
                "city": str(d.get("city") or ""), "region": str(d.get("region") or ""), "at": float(d["at"])}
    except (OSError, ValueError, KeyError, TypeError):
        return None


def _save_trusted(t):
    """The last believed fix survives a restart; nettest.py reads this file too."""
    try:
        p = _trusted_file()
        tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps(t))
        os.replace(tmp, p)
    except OSError as e:
        log.warning("could not save the trusted location: %s", e)


def _bootstrap_trusted(sheet=None):
    """No saved good fix (the first run after an upgrade): the biggest group of fixes in the last 12 history
    entries, about two hours. A few wrong ones among them do not outvote the right place. When the sheet city is
    known and any of those fixes are near it, only those are considered: a wrong place that has repeated for hours
    must not beat the place the sheet says the RV is."""
    try:
        lines = LOCATION_HISTORY_FILE.read_text().splitlines()[-12:]
    except OSError:
        return None
    pts = []
    for ln in lines:
        try:
            p = ln.split("|")
            pts.append({"at": float(p[0]), "lat": float(p[1]), "lon": float(p[2]),
                        "acc": float(p[3]) if len(p) > 3 and p[3] else 0.0})
        except (ValueError, IndexError):
            continue
    if sheet:
        near = [q for q in pts if _km(q, sheet) <= LOC_SHEET_KM]
        pts = near or pts
    best = None
    for p in pts:
        group = [q for q in pts if _km(p, q) <= LOC_RUN_KM]
        key = (len(group), max(q["at"] for q in group))
        if best is None or key > best[0]:
            best = (key, group)
    if not best:
        return None
    newest = max(best[1], key=lambda q: q["at"])
    return {"lat": newest["lat"], "lon": newest["lon"], "acc": newest["acc"], "city": "", "region": "",
            "at": newest["at"]}


def _note_rejected(fix, reason):
    """One line per held-back fix: epoch|lat|lon|accuracy_m|reason. Newest last, about 500 kept."""
    try:
        p = _rejected_file()
        with open(p, "a") as f:
            f.write("%d|%.6f|%.6f|%d|%s\n" % (fix["at"], fix["lat"], fix["lon"], round(fix["acc"]), reason))
        lines = p.read_text().splitlines()
        if len(lines) > 600:
            p.write_text("\n".join(lines[-500:]) + "\n")
    except OSError:
        pass


def _sheet_now(itin=None):
    today = datetime.date.today().isoformat()
    if itin is not None:
        _itin_seen.update(date=today, loc=itin)
        return itin
    return _itin_seen["loc"] if _itin_seen["date"] == today else None


def _judged_fix(itin=None):
    """The Mac's position after judge_fix, exact ({'lat','lon','acc','city','region','at'}), or None when the
    file is missing, unreadable, stale (file age) or too coarse. A fix is judged once, when the agent writes it;
    while a far fix is held back this stays the last good one. An active "RV is here" pin from the phone is
    returned instead of the Mac's fix, and even when the Mac has no fix at all."""
    sheet = _sheet_now(itin)
    s = _load_fixstate(sheet)
    try:
        st = LOCATION_FILE.stat()
        raw = LOCATION_FILE.read_text().strip()
        parts = raw.split("|") + [""] * 5
        lat, lon, acc = float(parts[0]), float(parts[1]), float(parts[2])
    except (OSError, ValueError):
        return _active_pin()
    if (time.time() - st.st_mtime > DEVICE_MAX_AGE or not (-90 <= lat <= 90 and -180 <= lon <= 180)
            or not (0 <= acc <= DEVICE_MAX_ACC)):
        return _active_pin()
    stamp = (st.st_mtime_ns, raw)
    if s["stamp"] != stamp:
        s["stamp"] = stamp
        fix = {"lat": lat, "lon": lon, "acc": acc, "city": parts[3], "region": parts[4], "at": st.st_mtime}
        s["raw"] = fix                                  # what the Mac itself says now, believed or not
        parks = []
        if s["trusted"] is not None and _km(fix, s["trusted"]) > LOC_JUMP_KM:       # only a far fix needs them
            try:
                parks = _stops_read()["parks"]
            except Exception:
                parks = []
        pin = _active_pin()
        if pin and _km(fix, pin) > LOC_JUMP_KM:
            try:
                parks = _stops_read()["parks"]
            except Exception:
                parks = []
        verdict, why = judge_fix(fix, s["trusted"], s["held"], sheet, parks, pin)
        if verdict == "accept":
            if s["held"]:
                log.info("location: believing the new fix again (%s) after %d held back", why, len(s["held"]))
            if pin and _km(fix, pin) > LOC_JUMP_KM:
                log.info("location: the RV moved away from the phone's RV location (%s); pin cleared", why)
                s["pin"] = None
                _save_pin(None)
            s.update(trusted=fix, held=[], outcome="accepted")
            _save_trusted(fix)
        else:
            s["held"] = (s["held"] + [(fix["at"], lat, lon)])[-40:]
            s["outcome"] = "held"
            _note_rejected(fix, why)
            keep = _active_pin() or s["trusted"]
            log.warning("location: held back a fix at %.4f,%.4f (%s); still using %.4f,%.4f",
                        lat, lon, why, keep["lat"], keep["lon"])
    return _active_pin() or s["trusted"]


def set_rv_pin(lat, lon, acc, city, region, by):
    """The phone's "RV is here": believed over the Mac's Wi-Fi fix until real move evidence or LOC_PIN_MAX_AGE.
    Also becomes the last good fix, so nettest.py tags runs with it."""
    s = _load_fixstate()
    pin = {"lat": lat, "lon": lon, "acc": acc, "city": city, "region": region, "at": time.time(), "by": by}
    s.update(pin=pin, trusted={k: pin[k] for k in ("lat", "lon", "acc", "city", "region", "at")}, held=[],
             outcome="accepted")
    _save_pin(pin)
    _save_trusted(s["trusted"])
    log.info("location: %s set the RV location to %.5f,%.5f (+-%d m) %s", by, lat, lon, round(acc),
             ", ".join(x for x in (city, region) if x))
    return pin


def _fix_label(t):
    """'City, ST' from a fix's own town and region ('' when it has none)."""
    def clean(s):
        s = s.strip()
        return "" if s.lower() in ("(null)", "null", "nil") else s
    city, region = clean(t["city"]), clean(t["region"])
    abbr = {v.lower(): k for k, v in US_STATES.items()}.get(region.lower(), region)
    return ", ".join(x for x in (city, abbr) if x)


def _with_mac_says(r):
    """Add r['mac'] (what the Mac itself reports now, as a name or coordinates) when that is a different place
    than the one r shows: the Mac's latest fix is being held back, or a Set location stands in for it."""
    raw = _fixstate.get("raw")
    if raw and _km(raw, r) > LOC_RUN_KM:
        r["mac"] = _fix_label(raw) or f"{raw['lat']:.2f}, {raw['lon']:.2f}"
    return r


def device_location(itin=None):
    """The Mac's own fix (see _judged_fix). Coordinates are rounded to 0.01 degree (~1 km) so Wi-Fi jitter
    does not bust the weather cache. itin is today's sheet city, when the caller has it."""
    t = _judged_fix(itin)
    if t is None:
        return None
    label = _fix_label(t)
    sheet = _sheet_now()
    if not label and sheet and _km(t, sheet) <= LOC_SHEET_KM:       # a fix restored from history has no town name
        label = sheet["label"]
    label = label or f"{t['lat']:.2f}, {t['lon']:.2f}"
    out = {"lat": round(t["lat"], 2), "lon": round(t["lon"], 2), "label": label,
           "source": "phone" if t is _fixstate["pin"] else "device", "accuracy": round(t["acc"])}
    if _fixstate["outcome"] == "held":
        out["held"] = len(_fixstate["held"])
    return out


def newest_set_location(now=None):
    """The newest Set location from the network tool (Tools > Network test > Set location) as
    {'lat','lon','name','at'}, or None when there is none or it is older than SETLOC_MAX_AGE."""
    try:
        d = nettest_mod().read_sites()
        anchors = [a for a in d["anchors"] if isinstance(a.get("at"), (int, float))]
        if not anchors:
            return None
        last = max(anchors, key=lambda a: a["at"])
        if (time.time() if now is None else now) - last["at"] > SETLOC_MAX_AGE:
            return None
        site = next(x for x in d["sites"] if x.get("id") == last.get("site_id"))
        return {"lat": float(site["lat"]), "lon": float(site["lon"]), "name": str(site.get("name") or "Set location"),
                "at": float(last["at"])}
    except Exception:                      # no sites file, a half-written one, a site that was removed
        return None


def _override_file():
    return Path(LOCATION_FILE).with_name("location_override.json")


def _note_override(sl):
    """Tell nettest.py which position a test run should be tagged with while a Set location stands in for the
    Mac's fix (sl), or that none does (None). It ignores the file when it is more than 30 minutes old."""
    try:
        p = _override_file()
        if sl is None:
            p.unlink(missing_ok=True)
            return
        tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps({"lat": sl["lat"], "lon": sl["lon"], "name": sl["name"], "at": time.time()}))
        os.replace(str(tmp), str(p))
    except OSError as e:
        log.warning("could not write the Set location override: %s", e)


async def current_location():
    """manual pin > device fix > trip schedule > saved default. When the Mac's fix is more than 50 km from today's
    sheet city but the newest Set location (not older than SETLOC_MAX_AGE) is within 50 km of it, the Set location
    stands in for the Mac ("setloc"): Wi-Fi positioning can be wrong for days, a Set location is a point you chose."""
    loc = load_location()
    if loc.get("mode", "auto") != "manual":
        itin = None
        if ITIN_SOURCES:
            try:
                itin = await asyncio.get_running_loop().run_in_executor(
                    None, itinerary_location, datetime.date.today())
            except Exception as e:
                log.warning("itinerary location failed: %s", e)
        dev = device_location(itin)
        if dev:
            if itin and _km(dev, itin) > LOC_SHEET_KM:          # the sheet and where the RV is disagree: move day
                sl = newest_set_location() if dev["source"] != "phone" else None   # a Set location never beats the pin
                if sl and _km(sl, itin) <= LOC_SHEET_KM:
                    _note_override(sl)
                    return _with_mac_says({"lat": round(sl["lat"], 2), "lon": round(sl["lon"], 2),
                                           "label": sl["name"], "source": "setloc"})
                dev["schedule"] = itin["label"]
            _note_override(None)
            return _with_mac_says(dev)
        _note_override(None)
        if itin:
            return itin
    else:
        _note_override(None)
    return {**loc, "source": "manual"}


def fetch_weather(loc):
    """Blocking; run in a thread. Returns a compact dict for the weather widget."""
    q = urllib.parse.urlencode({
        "latitude": loc["lat"], "longitude": loc["lon"], "timezone": "auto", "forecast_days": 3, "past_days": 1,
        "current": "temperature_2m,apparent_temperature,weather_code,wind_speed_10m",
        "daily": "temperature_2m_max,temperature_2m_min,weather_code,sunrise,sunset,"
                 "wind_speed_10m_max,relative_humidity_2m_mean",
        "temperature_unit": "fahrenheit", "wind_speed_unit": "mph"})
    with urllib.request.urlopen(f"{WEATHER_URL}?{q}", timeout=8) as r:
        j = json.load(r)
    cur, d = j["current"], j["daily"]
    n = len(d["time"])

    def col(name):                       # an optional daily column: a rounded number, None where missing
        vals = d.get(name) or [None] * n
        return [None if v is None else round(v) for v in vals] + [None] * n

    wind, hum = col("wind_speed_10m_max"), col("relative_humidity_2m_mean")
    rows = [{"date": d["time"][i], "hi": d["temperature_2m_max"][i],
             "lo": d["temperature_2m_min"][i], "code": d["weather_code"][i],
             "rise": (d.get("sunrise") or [None] * n)[i],
             "set": (d.get("sunset") or [None] * n)[i],
             "wind": wind[i], "hum": hum[i]}
            for i in range(n)]
    # past_days=1 puts yesterday first. It is sent on its own so that days[0] stays today
    # (sunrise/sunset and the widget's "Today" row depend on that).
    yesterday = None
    if len(rows) > 1 and rows[0]["date"] < rows[1]["date"] and rows[0]["hi"] is not None and rows[0]["lo"] is not None:
        yesterday, rows = rows[0], rows[1:]
    elif len(rows) > 3:
        rows = rows[-3:]
    return {"temp": cur["temperature_2m"], "feels": cur["apparent_temperature"],
            "code": cur["weather_code"], "wind": cur["wind_speed_10m"],
            "yesterday": yesterday, "days": rows}


async def get_weather():
    """Cached 10 min; a new place fetches at once. After a failure retry in 60 s (even if the place moved again) and
    serve the last good data meanwhile, unless it was for a place more than WEATHER_KEEP_KM away."""
    loc = await current_location()
    key = (loc["lat"], loc["lon"])
    now = time.time()
    if now >= _weather["next"] or (_weather["key"] != key and not _weather["failed"]):
        try:
            data = await asyncio.get_running_loop().run_in_executor(None, fetch_weather, loc)
            _weather.update(data=data, key=key, data_key=key, next=now + 600, error=None, at=now, failed=False)
        except Exception as e:  # network down, bad JSON, API change...
            _weather.update(error=str(e) or type(e).__name__, key=key, next=now + 60, failed=True)
            dk = _weather["data_key"]
            if dk and _km({"lat": dk[0], "lon": dk[1]}, loc) > WEATHER_KEEP_KM:
                _weather.update(data=None, data_key=None, at=None)
            log.warning("weather fetch failed: %s", _weather["error"])
    return {"location": loc["label"], "source": loc["source"], "mac": loc.get("mac"), "data": _weather["data"], "error": _weather["error"],
            "updated": _weather["at"], "schedule": loc.get("schedule")}


# ---- second, fixed weather place (Dundee, MI 48131 by default) ------------------------------
# TV_WEATHER_EXTRA="Label|lat|lon" or "off". Same Open-Meteo call as the main weather, cached
# 10 min; if it fails the widget just leaves the block out.
def _parse_extra(raw):
    raw = (raw or "").strip()
    if raw.lower() in ("off", "0", "no", "false", "none"):
        return None
    try:
        label, lat, lon = [x.strip() for x in raw.split("|")]
        lat, lon = float(lat), float(lon)
        if not (-90 <= lat <= 90 and -180 <= lon <= 180):
            raise ValueError("out of range")
        return {"label": label or "%.2f, %.2f" % (lat, lon), "lat": lat, "lon": lon}
    except Exception:
        log.warning("TV_WEATHER_EXTRA ignored (want 'Label|lat|lon' or 'off'): %r", raw)
        return None


WEATHER_EXTRA = _parse_extra(os.environ.get("TV_WEATHER_EXTRA", "Dundee, MI|41.9570|-83.6561"))
_weather_extra = {"data": None, "next": 0.0, "at": None}


async def get_weather_extra():
    if not WEATHER_EXTRA:
        return None
    now = time.time()
    if now >= _weather_extra["next"]:
        try:
            full = await asyncio.get_running_loop().run_in_executor(None, fetch_weather, WEATHER_EXTRA)
            today = (full.get("days") or [{}])[0]
            _weather_extra.update(
                data={"temp": full["temp"], "code": full["code"], "hi": today.get("hi"), "lo": today.get("lo")},
                next=now + 600, at=now)
        except Exception as e:
            _weather_extra["next"] = now + 60
            log.warning("extra weather fetch failed: %s", str(e) or type(e).__name__)
    if not _weather_extra["data"]:
        return None
    return {"label": WEATHER_EXTRA["label"], "data": _weather_extra["data"], "updated": _weather_extra["at"]}


# ---- moon phase -------------------------------------------------------------------------------
# Computed here from the date (Meeus, "Astronomical Algorithms" ch. 48, with the main correction
# terms), so it needs no network and works during a Starlink outage. TV_MOON=off hides it.
MOON_ON = os.environ.get("TV_MOON", "on").strip().lower() not in ("off", "0", "no", "false")
MOON_ICONS = {"New Moon": "\U0001F311", "Waxing Crescent": "\U0001F312", "First Quarter": "\U0001F313",
              "Waxing Gibbous": "\U0001F314", "Full Moon": "\U0001F315", "Waning Gibbous": "\U0001F316",
              "Last Quarter": "\U0001F317", "Waning Crescent": "\U0001F318"}
MOON_EXACT_DEG = 12.2        # about one day either side of new, quarter and full keeps the principal name


def moon_info(ts=None):
    """{'name', 'icon', 'percent', 'waxing'} for the moment `ts` (unix seconds; default now).
    Illumination is good to about 1 percent."""
    ts = time.time() if ts is None else ts
    T = (ts / 86400.0 + 2440587.5 - 2451545.0) / 36525.0
    rad = math.radians
    D = (297.8501921 + 445267.1114034 * T - 0.0018819 * T ** 2 + T ** 3 / 545868 - T ** 4 / 113065000) % 360
    M = (357.5291092 + 35999.0502909 * T - 0.0001536 * T ** 2 + T ** 3 / 24490000) % 360
    Mp = (134.9633964 + 477198.8675055 * T + 0.0087414 * T ** 2 + T ** 3 / 69699 - T ** 4 / 14712000) % 360
    i = (180 - D - 6.289 * math.sin(rad(Mp)) + 2.100 * math.sin(rad(M)) - 1.274 * math.sin(rad(2 * D - Mp))
         - 0.658 * math.sin(rad(2 * D)) - 0.214 * math.sin(rad(2 * Mp)) - 0.110 * math.sin(rad(D)))
    illum = (1 + math.cos(rad(i))) / 2
    elong = (180 - i) % 360                    # 0 new, 90 first quarter, 180 full, 270 last quarter
    name = None
    for centre, label in ((0, "New Moon"), (90, "First Quarter"), (180, "Full Moon"), (270, "Last Quarter")):
        if abs((elong - centre + 180) % 360 - 180) <= MOON_EXACT_DEG:
            name = label
    if not name:
        name = ("Waxing Crescent" if elong < 90 else "Waxing Gibbous" if elong < 180
                else "Waning Gibbous" if elong < 270 else "Waning Crescent")
    return {"name": name, "icon": MOON_ICONS[name], "percent": int(round(illum * 100)), "waxing": elong < 180}


# ==== NAV: next stop, route, tides (map dashboard) ===================================
# Everything here fetches in a background thread and serves the last good answer, so a slow
# or dead Starlink link never holds up /display/data. All of it is optional: TV_NAV=off
# turns it off and the dashboard falls back to the weather location alone.
import threading

NAV_ON = os.environ.get("TV_NAV", "on").strip().lower() not in ("off", "0", "no", "false")
NOMINATIM_URL = os.environ.get("TV_NOMINATIM_URL", "https://nominatim.openstreetmap.org/search")
OSRM_URL = os.environ.get("TV_OSRM_URL", "https://router.project-osrm.org/route/v1/driving")
TIDE_DATA_URL = os.environ.get("TV_TIDES_URL", "https://api.tidesandcurrents.noaa.gov/api/prod/datagetter")
TIDE_STATIONS_URL = os.environ.get(
    "TV_TIDE_STATIONS_URL",
    "https://api.tidesandcurrents.noaa.gov/mdapi/prod/webapi/stations.json?type=tidepredictions")
TIDE_MAX_KM = float(os.environ.get("TV_TIDE_MAX_KM", "60"))       # farther than this: no tide row
ROUTE_CROP_KM = float(os.environ.get("TV_ROUTE_CROP_KM", "130"))  # keep route points this close to the Mac
HTTP_UA = os.environ.get("TV_HTTP_UA", "rv-tv-dashboard/1.0 (personal use)")
GEOCACHE_FILE = RUN_DIR / "nav_geocache.json"
TIDE_STATIONS_FILE = RUN_DIR / "tide_stations.json"


def http_json(url, timeout=10):
    req = urllib.request.Request(url, headers={"User-Agent": HTTP_UA, "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.load(r)
    except Exception as e:
        # The mini's Python 3.9 (LibreSSL) fails the TLS handshake with some hosts (OSRM);
        # system curl handles them. Only retry on TLS errors.
        import ssl, subprocess
        reason = getattr(e, "reason", e)
        if not isinstance(reason, ssl.SSLError) and "SSL" not in str(e):
            raise
        out = subprocess.run(["curl", "-sS", "-f", "-m", str(timeout), "-A", HTTP_UA,
                              "-H", "Accept: application/json", url],
                             capture_output=True, timeout=timeout + 5)
        if out.returncode != 0:
            raise RuntimeError("curl: " + out.stderr.decode("utf-8", "replace").strip()[:200])
        return json.loads(out.stdout)


class Partial(Exception):
    """Raised by a background job whose result is usable but degraded (e.g. a straight line
    because the routing service is down); the value is kept and the job retries sooner."""
    def __init__(self, value, message):
        super().__init__(message)
        self.value = value


class BgCache:
    """get(key, fn) returns (value, error, fetched_at) straight away and, when the entry is
    stale, refreshes it in a daemon thread. Until the first fetch ends the value is None.
    With `file` (a name in RUN_DIR, looked up on first use) good answers are also kept on disk,
    up to `keep_s` old, so a restart during an outage still has the last good value. A failed
    refresh never drops a value it already holds."""
    def __init__(self, name, ok_ttl, fail_ttl, file=None, keep_s=None):
        self.name, self.ok_ttl, self.fail_ttl = name, ok_ttl, fail_ttl
        self.file, self.keep_s = file, keep_s
        self._lock = threading.Lock()
        self._items = {}
        self._loaded = file is None

    def _path(self):
        return RUN_DIR / self.file

    def _load_locked(self):
        """Read the saved values once. Old ones (past keep_s) and unreadable files are skipped."""
        if self._loaded:
            return
        self._loaded = True
        try:
            rows = json.loads(self._path().read_text())
        except FileNotFoundError:
            return
        except (OSError, ValueError) as ex:
            log.warning("%s: could not read %s: %s", self.name, self._path(), ex)
            return
        now = time.time()
        for r in rows if isinstance(rows, list) else []:
            try:
                key, at, value = tuple(r["key"]), float(r["at"]), r["value"]
            except (KeyError, TypeError, ValueError):
                continue
            if self.keep_s is not None and now - at > self.keep_s:
                continue
            self._items[key] = {"value": value, "error": None, "at": at, "next": at + self.ok_ttl,
                                "busy": False, "touched": at}

    def _save_locked(self):
        if self.file is None:
            return
        rows = [{"key": list(k), "at": e["at"], "value": e["value"]}
                for k, e in self._items.items() if e["value"] is not None and e["at"] is not None]
        try:
            p = self._path()
            p.parent.mkdir(parents=True, exist_ok=True)
            tmp = p.with_suffix(".tmp")
            tmp.write_text(json.dumps(rows))
            os.replace(tmp, p)
        except OSError as ex:
            log.warning("%s: could not save %s: %s", self.name, self.file, ex)

    def get(self, key, fn):
        now = time.time()
        with self._lock:
            self._load_locked()
            e = self._items.get(key)
            if e is None:
                if len(self._items) >= 40:                    # the RV moves; forget old places
                    del self._items[min(self._items, key=lambda k: self._items[k]["touched"])]
                e = self._items[key] = {"value": None, "error": None, "at": None, "next": 0.0,
                                        "busy": False, "touched": now}
            e["touched"] = now
            start = now >= e["next"] and not e["busy"]
            if start:
                e["busy"] = True
            snap = (e["value"], e["error"], e["at"])
        if start:
            threading.Thread(target=self._run, args=(key, fn), daemon=True, name="bg-" + self.name).start()
        return snap

    def peek(self, key):
        """The value stored for `key`, or None. Never starts a refresh."""
        with self._lock:
            self._load_locked()
            e = self._items.get(key)
            return e["value"] if e else None

    def _run(self, key, fn):
        value = error = None
        state = "fail"
        try:
            value, state = fn(), "ok"
        except Partial as p:
            value, error, state = p.value, str(p), "partial"
        except Exception as ex:
            error = str(ex) or type(ex).__name__
            log.warning("%s refresh failed: %s", self.name, error)
        now = time.time()
        with self._lock:
            e = self._items.get(key)
            if e is None:
                return
            e["busy"] = False
            if state == "ok":
                e.update(value=value, error=None, at=now, next=now + self.ok_ttl)
                self._save_locked()
            elif state == "partial":
                e.update(value=value, error=error, at=now, next=now + self.fail_ttl)
            else:
                e.update(error=error, next=now + self.fail_ttl)


_route_bg = BgCache("route", ok_ttl=6 * 3600, fail_ttl=90)
_tide_bg = BgCache("tides", ok_ttl=3 * 3600, fail_ttl=120)


# ---- next stop (column K of the trip sheet) ----------------------------------------
def parse_stops(text):
    """CSV text -> [{'date', 'city', 'address', 'row'}] sorted by date. Column 4 is the city,
    column 11 (K) the street address of that stop. Rows with a blank city are 'still there'."""
    stops = []
    for n, r in enumerate(csv.reader(io.StringIO(text)), 1):
        m = DATE_RE.match(r[1]) if len(r) > 1 else None
        city = r[3].strip() if len(r) > 3 else ""
        if m and city:
            stops.append({"date": datetime.date(int(m[3]), int(m[1]), int(m[2])), "city": city,
                          "address": r[10].strip() if len(r) > 10 else "", "row": n})
    return sorted(stops, key=lambda s: (s["date"], s["row"]))


def pick_target(today, move_day):
    """Blocking. Which stop the map should aim at.
    Move day (the Mac is far from where the sheet says today): today's own stop.
    Otherwise: the first later stop in a different city than today's."""
    today_city = itinerary_city(today)                  # also refreshes the cached sheet
    stops = sorted((s for v in _itin.get("stops", {}).values() for s in v),
                   key=lambda s: (s["date"], s["row"]))
    same = lambda a, b: a.strip().lower() == b.strip().lower()
    if move_day and today_city:
        mine = [s for s in stops if s["date"] <= today and same(s["city"], today_city)]
        return mine[-1] if mine else None
    later = [s for s in stops if s["date"] > today and not (today_city and same(s["city"], today_city))]
    return later[0] if later else None


_geo_lock = threading.Lock()
_nom_lock = threading.Lock()
_nom_last = [0.0]


def _geocache_read():
    try:
        return json.loads(GEOCACHE_FILE.read_text())
    except (OSError, ValueError):
        return {}


def _geocache_put(key, val):
    with _geo_lock:
        data = _geocache_read()
        data[key] = val
        if len(data) > 1500:
            data = dict(list(data.items())[-1500:])
        try:
            RUN_DIR.mkdir(parents=True, exist_ok=True)
            tmp = GEOCACHE_FILE.with_suffix(".tmp")
            tmp.write_text(json.dumps(data))
            os.replace(tmp, GEOCACHE_FILE)
        except OSError:
            pass


def nominatim(query, near=None):
    """OpenStreetMap search, at most one request a second (their usage policy). With near=(lat, lon)
    the search is limited to a box about 90 km wide around it, which finds country roads and
    campgrounds that a free-text 'street, town, state' query misses. Returns (lat, lon, kind)
    where kind is 'address' (a house or business) or 'street' (only the road was found), or None."""
    with _nom_lock:
        wait = 1.1 - (time.time() - _nom_last[0])
        if wait > 0:
            time.sleep(wait)
        _nom_last[0] = time.time()
    params = {"q": query, "format": "jsonv2", "limit": 1}
    if near:
        d = 0.4                                          # degrees, about 44 km each way
        params.update(viewbox=f"{near[1] - d},{near[0] + d},{near[1] + d},{near[0] - d}", bounded=1)
    res = http_json(f"{NOMINATIM_URL}?{urllib.parse.urlencode(params)}")
    if not res:
        return None
    kind = "street" if res[0].get("addresstype") in ("road", "highway", "street") else "address"
    return float(res[0]["lat"]), float(res[0]["lon"]), kind


def _city_point(city):
    if city in _geo:
        return _geo[city][0], _geo[city][1]
    found = geocode(city)                               # Open-Meteo, same lookup the weather uses
    if found:
        _geo[city] = found
        return found[0], found[1]
    got = nominatim(city)
    return (got[0], got[1]) if got else None


def resolve_stop(stop):
    """Blocking. {'lat','lon','precision'}: precision is 'address', 'street' or 'city', the best the
    lookups could do. Tries the address as written, then the street alone inside a box around the
    city (campgrounds and rural roads often are not filed under the town the sheet names), then
    the city centre. A hit more than 80 km from the city is treated as the wrong place."""
    errs = []

    def attempt(key, fn):
        hit = _geocache_read().get(key)
        if hit:
            return hit
        try:
            got = fn()
        except Exception as e:
            errs.append(str(e) or type(e).__name__)
            return None
        if got:
            _geocache_put(key, list(got))
            return list(got)
        return None

    try:
        cpt = _city_point(stop["city"])
    except Exception as e:
        cpt, _ = None, errs.append(str(e) or type(e).__name__)
    addr = stop["address"]
    if addr:
        def as_written():
            got = nominatim(addr)
            if got and cpt and _km({"lat": got[0], "lon": got[1]}, {"lat": cpt[0], "lon": cpt[1]}) > 80:
                return None
            return got

        hit = attempt("addr:" + addr.lower(), as_written)
        if not hit and cpt:
            street = addr.split(",")[0].strip()
            for q in dict.fromkeys([street, re.sub(r"^\d+[a-zA-Z]?\s+", "", street)]):
                hit = attempt("box:%s@%.1f,%.1f" % (q.lower(), cpt[0], cpt[1]), lambda q=q: nominatim(q, near=cpt))
                if hit:
                    break
        if hit:
            return {"lat": hit[0], "lon": hit[1], "precision": hit[2]}
    if cpt:
        return {"lat": cpt[0], "lon": cpt[1], "precision": "city"}
    raise LookupError("could not place " + (addr or stop["city"]) + (" (" + "; ".join(errs) + ")" if errs else ""))


def osrm_route(a, b):
    """Car route a -> b, both (lat, lon). OSRM's public demo server ignores RV height and length
    limits, so treat the miles and minutes as a rough guide."""
    url = (f"{OSRM_URL}/{a[1]:.5f},{a[0]:.5f};{b[1]:.5f},{b[0]:.5f}"
           "?overview=full&geometries=geojson&steps=false")
    j = http_json(url, timeout=20)
    if j.get("code") != "Ok" or not j.get("routes"):
        raise ValueError("routing: " + str(j.get("message") or j.get("code")))
    r = j["routes"][0]
    return {"coords": [[c[1], c[0]] for c in r["geometry"]["coordinates"]],
            "miles": r["distance"] / 1609.344, "minutes": r["duration"] / 60.0}


def crop_route(coords, center, radius_km):
    """Keep only the parts of the route within radius_km of center (plus one point either side,
    so lines still leave the screen). A route that leaves and re-enters comes back as several
    separate segments."""
    pts = [{"lat": c[0], "lon": c[1]} for c in coords]
    near = [_km(center, p) <= radius_km for p in pts]
    n = len(pts)
    segs, cur = [], []
    for i in range(n):
        if near[i] or (i > 0 and near[i - 1]) or (i < n - 1 and near[i + 1]):
            cur.append([round(coords[i][0], 5), round(coords[i][1], 5)])
        elif cur:
            segs.append(cur)
            cur = []
    if cur:
        segs.append(cur)
    return [s for s in segs if len(s) > 1]


def route_job(stop, lat, lon):
    pt = resolve_stop(stop)
    a, b = (lat, lon), (pt["lat"], pt["lon"])
    here = {"lat": lat, "lon": lon}
    try:
        r = osrm_route(a, b)
        return {"point": pt, "route": {
            "segments": crop_route(r["coords"], here, ROUTE_CROP_KM),
            "miles": round(r["miles"], 1), "minutes": round(r["minutes"]), "straight": False}}
    except Exception as e:
        line_mi = round(_km(here, {"lat": b[0], "lon": b[1]}) * 0.621371, 1)
        raise Partial({"point": pt, "route": {
            "segments": [[[a[0], a[1]], [b[0], b[1]]]], "miles": line_mi, "minutes": None,
            "straight": True}}, "route service: " + (str(e) or type(e).__name__))


async def get_nav():
    """Where the Mac is, where it is headed, and the route between them (None when TV_NAV=off)."""
    if not NAV_ON:
        return None
    loc = await current_location()
    loop = asyncio.get_running_loop()
    move_day = bool(loc.get("schedule"))                # the Mac and today's sheet row disagree by > 50 km
    stop = None
    if ITIN_SOURCES:
        stop = await loop.run_in_executor(None, pick_target, datetime.date.today(), move_day)
    out = {"here": {"lat": loc["lat"], "lon": loc["lon"], "label": loc["label"], "source": loc["source"],
                    "mac": loc.get("mac")},
           "move_day": move_day, "target": None, "route": None, "error": None}
    if stop:
        target = {"label": stop["city"], "address": stop["address"], "date": stop["date"].isoformat()}
        key = (round(loc["lat"], 2), round(loc["lon"], 2), stop["city"].lower(), stop["address"].lower())
        value, error, _at = _route_bg.get(key, lambda: route_job(stop, loc["lat"], loc["lon"]))
        if value:
            target.update(lat=value["point"]["lat"], lon=value["point"]["lon"],
                          precision=value["point"]["precision"])
            out["route"] = value["route"]
        out["error"] = error
        out["target"] = target
    return out


# ---- tides: nearest NOAA prediction station ----------------------------------------
def tide_stations():
    try:
        if time.time() - TIDE_STATIONS_FILE.stat().st_mtime < 30 * 86400:
            return json.loads(TIDE_STATIONS_FILE.read_text())
    except (OSError, ValueError):
        pass
    try:
        j = http_json(TIDE_STATIONS_URL, timeout=30)
        out = []
        for s in j.get("stations", []):
            lat, lon = s.get("lat"), s.get("lng", s.get("lon"))
            if lat is not None and lon is not None and s.get("id"):
                out.append({"id": str(s["id"]), "name": s.get("name") or str(s["id"]),
                            "lat": float(lat), "lon": float(lon)})
        RUN_DIR.mkdir(parents=True, exist_ok=True)
        TIDE_STATIONS_FILE.write_text(json.dumps(out, separators=(",", ":")))
        return out
    except Exception:
        try:                                            # an old list beats none
            return json.loads(TIDE_STATIONS_FILE.read_text())
        except (OSError, ValueError):
            raise


def tides_job(lat, lon, today):
    here = {"lat": lat, "lon": lon}
    best, best_km = None, None
    for s in tide_stations():
        d = _km(here, s)
        if best_km is None or d < best_km:
            best, best_km = s, d
    if best is None or best_km > TIDE_MAX_KM:
        return {"station": None}                        # inland: the widget hides the row
    q = urllib.parse.urlencode({
        "product": "predictions", "application": "rv-tv", "datum": "MLLW", "station": best["id"],
        "begin_date": today.strftime("%Y%m%d"),
        "end_date": (today + datetime.timedelta(days=1)).strftime("%Y%m%d"),
        "time_zone": "lst_ldt", "interval": "hilo", "units": "english", "format": "json"})
    j = http_json(f"{TIDE_DATA_URL}?{q}", timeout=15)
    preds = j.get("predictions")
    if not preds:
        raise ValueError("tides: " + str((j.get("error") or {}).get("message", "no predictions")))
    return {"station": best["name"], "id": best["id"], "miles": round(best_km * 0.621371),
            "events": [{"t": p["t"], "v": round(float(p["v"]), 1), "type": p["type"]} for p in preds]}


async def get_tides():
    if not NAV_ON:
        return None
    loc = await current_location()
    today = datetime.date.today()
    key = (round(loc["lat"], 1), round(loc["lon"], 1), today.isoformat())
    value, error, at = _tide_bg.get(key, lambda: tides_job(loc["lat"], loc["lon"], today))
    if value is None:
        return {"station": None, "error": error} if error else None
    return {**value, "error": error, "updated": at}


# ---- map pins: post offices, libraries, Costco, Regal cinemas (OpenStreetMap via Overpass) --------------
# The server asks for every one near the Mac once (cached a day, background thread, last good
# answer kept when Starlink drops). The map page then keeps only the nearest few of each kind
# that are actually inside the picture. TV_POI=off turns it off.
POI_ON = os.environ.get("TV_POI", "on").strip().lower() not in ("off", "0", "no", "false")
POI_COUNT = max(1, min(20, int(os.environ.get("TV_POI_COUNT", "5") or 5)))     # per kind, on screen
POI_MILES = max(0.0, float(os.environ.get("TV_POI_MILES", "15") or 15))        # farther than this from the RV: not drawn (0 = no limit)
POI_LOCAL_MILES = max(0.0, float(os.environ.get("TV_POI_LOCAL_MILES", "10") or 10))   # post offices and libraries: tighter limit
POI_LOCAL_COUNT = max(1, min(20, int(os.environ.get("TV_POI_LOCAL_COUNT", "2") or 2)))   # post offices and libraries: only the nearest few
POI_REGAL_MILES = max(0.0, float(os.environ.get("TV_POI_REGAL_MILES", "50") or 50))   # Regal cinemas are few: a wider limit
# TV_OVERPASS_URL is one URL or a comma-separated list, tried in order: the free public servers
# go down now and then (502, or no answer), so a second one takes over. The server that answered
# last is tried first next time, so a dead one does not cost a timeout on every refresh.
OVERPASS_URLS = [u.strip() for u in os.environ.get(
    "TV_OVERPASS_URL", "https://overpass.openstreetmap.fr/api/interpreter,https://overpass-api.de/api/interpreter"
).split(",") if u.strip()]
OVERPASS_URL = OVERPASS_URLS[0]                      # kept for older callers
_overpass_last_ok = {"i": 0}
_layer_errors = {}                                   # layer -> last refresh error, shown in /display/data
POI_KINDS = ("post", "library", "costco", "regal")
POI_KEEP = 40                       # per kind, nearest to the Mac, sent to the page
_poi_bg = BgCache("poi", ok_ttl=24 * 3600, fail_ttl=300, file="poi.json", keep_s=30 * 86400)   # stores rarely move


def overpass_json(query, timeout):
    """Ask each Overpass server in turn (`timeout` seconds each) and return the first good answer.
    A good answer is a JSON object with 'elements'; a 200 that only carries a 'remark' about a
    runtime error or timeout counts as a failure. Raises RuntimeError naming every server that failed."""
    urls = OVERPASS_URLS
    n = len(urls)
    start = _overpass_last_ok["i"] % n
    errs = []
    for k in range(n):
        i = (start + k) % n
        host = urllib.parse.urlparse(urls[i]).netloc or urls[i]
        try:
            j = http_json(urls[i] + "?" + urllib.parse.urlencode({"data": query}), timeout=timeout)
            if not isinstance(j, dict) or "elements" not in j:
                raise ValueError("unexpected answer")
            if not j["elements"] and j.get("remark"):
                raise ValueError(str(j["remark"])[:120])
        except Exception as e:
            errs.append("%s: %s" % (host, (str(e) or type(e).__name__)[:120]))
            log.warning("overpass %s failed: %s", host, errs[-1])
            continue
        _overpass_last_ok["i"] = i
        return j
    raise RuntimeError("overpass: all %d server%s failed (%s)" % (n, "" if n == 1 else "s", "; ".join(errs)))


def poi_query(lat, lon, miles):
    """Overpass QL for the box the map can show (shorter side `miles`, longer side up to ~1.3x,
    plus a margin because the cache key is rounded to 0.1 degree)."""
    import math
    half_mi = miles * 0.8 + 8
    dlat = half_mi / 69.0
    dlon = half_mi / (69.0 * max(0.2, math.cos(math.radians(lat))))
    box = "%.4f,%.4f,%.4f,%.4f" % (lat - dlat, lon - dlon, lat + dlat, lon + dlon)
    # No name regexes: they make the server read every name in the box, and a 50 mi box then times out
    # (12-04: 60 s+ vs 18 s). All cinemas and wholesale stores come back; poi_kind picks Regal and Costco by name.
    return ('[out:json][timeout:40];('
            'nwr["amenity"="post_office"](%(b)s);'
            'nwr["amenity"="library"](%(b)s);'
            'nwr["shop"]["brand"="Costco"](%(b)s);'
            'nwr["shop"]["brand:wikidata"="Q715583"](%(b)s);'
            'nwr["shop"="wholesale"](%(b)s);'
            'nwr["amenity"="cinema"](%(b)s););out center tags qt;' % {"b": box})


def poi_kind(tags):
    """'post' | 'library' | 'costco' | 'regal' | None for one OSM element's tags."""
    if tags.get("access") in ("private", "no"):
        return None
    if tags.get("amenity") == "post_office":
        return "post"
    if tags.get("amenity") == "library":
        return "library"
    if tags.get("shop") and (tags.get("brand") == "Costco" or tags.get("brand:wikidata") == "Q715583"
                             or tags.get("name", "").lower().startswith("costco")):
        return "costco"
    if tags.get("amenity") == "cinema" and (tags.get("brand", "").lower().startswith("regal")
                                            or tags.get("name", "").lower().startswith("regal")):
        return "regal"
    return None


def poi_parse(elements, lat, lon):
    """Overpass elements -> [{'t', 'lat', 'lon'}], nearest first per kind, near-duplicates merged
    (a building way and the node inside it are the same place)."""
    here = {"lat": lat, "lon": lon}
    per = {k: [] for k in POI_KINDS}
    for el in elements:
        kind = poi_kind(el.get("tags") or {})
        c = el if "lat" in el else el.get("center") or {}
        if kind is None or "lat" not in c or "lon" not in c:
            continue
        p = {"lat": float(c["lat"]), "lon": float(c["lon"])}
        if any(_km(p, q) < 0.08 for q in per[kind]):
            continue
        p["d"] = _km(here, p)
        per[kind].append(p)
    out = []
    for kind in POI_KINDS:
        for p in sorted(per[kind], key=lambda q: q["d"])[:POI_KEEP]:
            out.append({"t": kind, "lat": round(p["lat"], 5), "lon": round(p["lon"], 5)})
    return out


def poi_job(lat, lon, miles):
    j = overpass_json(poi_query(lat, lon, miles), timeout=45)     # the 50 mi box takes ~20 s on a good day
    return poi_parse(j["elements"], lat, lon)


async def get_poi():
    if not (NAV_ON and POI_ON):
        return None
    loc = await current_location()
    miles = get_map()["miles"]
    bucket = 25 if miles <= 25 else 50 if miles <= 50 else 100 if miles <= 100 else 250
    key = (round(loc["lat"], 1), round(loc["lon"], 1), bucket)
    value, error, at = _poi_bg.get(key, lambda: poi_job(loc["lat"], loc["lon"], bucket))
    _layer_errors["poi"] = error
    if value is None:
        # Overpass times out now and then, and a restart empties the cache. Any other box for the same place,
        # narrower or wider, holds the nearest pins (the ones the map draws), so show it meanwhile.
        for b in sorted((25, 50, 100, 250), key=lambda b: abs(b - bucket)):
            if b != bucket and (value := _poi_bg.peek((key[0], key[1], b))) is not None:
                break
    if value is None:
        return None
    # max_miles is the default limit; max_miles_by_kind overrides it per kind (0 = no limit for that kind)
    return {"items": value, "count": POI_COUNT, "max_miles": POI_MILES,
            "max_miles_by_kind": {"post": POI_LOCAL_MILES, "library": POI_LOCAL_MILES, "regal": POI_REGAL_MILES},
            "count_by_kind": {"post": POI_LOCAL_COUNT, "library": POI_LOCAL_COUNT}}


# ---- map layers: highways, campground pins, parked-car stops ------------------------------
# Roads: interstates and other motorways, trunk roads and US-numbered primary roads from
# OpenStreetMap (Overpass), simplified and sent as encoded polylines. TV_ROADS=off turns it off.
# Tent pins: every address in column K of the trip tabs plus column C of the "campgrounds" tab,
# geocoded in the background (one Nominatim request a second, cached on disk). TV_CAMPS=off.
# Stops: the iPhone reports "car parked" / "driving again" (POST /display/stop) when it leaves or
# rejoins the car's Bluetooth; a stay of TV_STOP_MINUTES or more becomes a white pin
# (every visit is kept; visits within TV_STOP_MERGE_M of each other share one pin on the map).
ROADS_ON = os.environ.get("TV_ROADS", "on").strip().lower() not in ("off", "0", "no", "false")
CAMPS_ON = os.environ.get("TV_CAMPS", "on").strip().lower() not in ("off", "0", "no", "false")
CAMPS_TAB = os.environ.get("TV_CAMPS_TAB", "campgrounds").strip() or "campgrounds"
CAMPS_URL = os.environ.get("TV_CAMPS_URL", "").strip()          # a CSV link; default: the campgrounds tab by name
STOP_MIN_MIN = float(os.environ.get("TV_STOP_MINUTES", "90"))     # parked at least this long to count
STOP_HOME_M = float(os.environ.get("TV_STOP_HOME_M", "300"))      # parking this close to the Mac does not count
STOP_MERGE_M = float(os.environ.get("TV_STOP_MERGE_M", "300"))    # visits this close share one pin on the map
STOP_KEEP = 20000                                                 # visits kept on disk (about 2 MB); far past a year of driving
PARK_LOG_KEEP = 300                                               # car park spots kept for Tools > Set location
STOP_PINS_MAX = 2000                                              # pins sent to the map, newest first
STOPS_FILE = RUN_DIR / "stops.json"
STOP_SRC_KEEP = 3000        # received events kept in stop_sources.json, with who sent them, for comparing phones
CMP_STAY_MIN = 15           # BatBelt reports a stay after this many minutes; shorter Shortcuts parks are not compared
CMP_MATCH_MIN = 20          # a park from each side this close in time ...
CMP_MATCH_M = 800           # ... and in space is the same stop (BatBelt pins short stops where iOS woke it, often
                            # 300-700 m from the car after a walk; its time is right, so 800 m still matches)
LOCATION_HISTORY_FILE = Path(os.environ.get("TV_LOCATION_HISTORY") or LOCATION_FILE.with_name("location_history.log"))
STOP_MAX_AGE_DAYS = 60      # an uploaded event older than this is dropped
STOP_FUTURE_SLACK = 300     # seconds: a phone clock this far ahead is clamped to now
CAMP_GEO_FILE = RUN_DIR / "camp_geocache.json"
ROADS_MAX_POINTS = 30000
_roads_bg = BgCache("roads", ok_ttl=24 * 3600, fail_ttl=300)


def roads_query(lat, lon, miles):
    """Overpass QL for the box the map can show. Wider than the post-office box: the water-edge
    shift can slide the view by a third of its size."""
    import math
    half_mi = miles * 0.9 + 8
    dlat = half_mi / 69.0
    dlon = half_mi / (69.0 * max(0.2, math.cos(math.radians(lat))))
    box = "%.4f,%.4f,%.4f,%.4f" % (lat - dlat, lon - dlon, lat + dlat, lon + dlon)
    return ('[out:json][timeout:40];('
            'way["highway"~"^(motorway|trunk)$"](%(b)s);'
            'way["highway"="primary"]["ref"~"^(US|I) "](%(b)s););out tags geom qt;' % {"b": box})


def _dp(pts, tol, k):
    """Douglas-Peucker, iterative. pts are (lat, lon); k = cos(latitude) so lon degrees match lat degrees."""
    import math
    n = len(pts)
    if n < 3:
        return list(pts)
    keep = [False] * n
    keep[0] = keep[-1] = True
    stack = [(0, n - 1)]
    while stack:
        a, b = stack.pop()
        ax, ay, bx, by = pts[a][1] * k, pts[a][0], pts[b][1] * k, pts[b][0]
        dx, dy = bx - ax, by - ay
        l2 = dx * dx + dy * dy
        best, idx = -1.0, -1
        for i in range(a + 1, b):
            px, py = pts[i][1] * k, pts[i][0]
            if l2 == 0:
                d = math.hypot(px - ax, py - ay)
            else:
                t = max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / l2))
                d = math.hypot(px - (ax + t * dx), py - (ay + t * dy))
            if d > best:
                best, idx = d, i
        if best > tol:
            keep[idx] = True
            stack.append((a, idx))
            stack.append((idx, b))
    return [p for p, kp in zip(pts, keep) if kp]


def enc_poly(pts):
    """Google's encoded polyline format at 1e-5 degrees (the page decodes it)."""
    out, plat, plon = [], 0, 0
    for la, lo in pts:
        a, b = int(round(la * 1e5)), int(round(lo * 1e5))
        for v in (a - plat, b - plon):
            v = ~(v << 1) if v < 0 else (v << 1)
            while v >= 0x20:
                out.append(chr((0x20 | (v & 0x1f)) + 63))
                v >>= 5
            out.append(chr(v + 63))
        plat, plon = a, b
    return "".join(out)


def roads_parse(elements, lat, miles):
    """Overpass ways -> [[kind, ref, encoded_polyline], ...]. kind 'i' = interstate / other motorway,
    'h' = trunk or US-numbered primary road. Geometry is thinned to about one screen pixel at the
    widest view this data serves, and thinned further if the total gets large."""
    import math
    k = math.cos(math.radians(lat))
    raw = []
    for el in elements:
        geom = el.get("geometry") or []
        if len(geom) < 2:
            continue
        tags = el.get("tags") or {}
        ref = (tags.get("ref") or "").split(";")[0].strip()
        kind = "i" if tags.get("highway") == "motorway" or ref.startswith("I ") else "h"
        raw.append((kind, ref, [(g["lat"], g["lon"]) for g in geom]))
    tol = max(0.00004, miles * 1609.344 / 900.0 / 111320.0 * 0.8)
    for _ in range(8):
        thin = [(kd, rf, _dp(pts, tol, k)) for kd, rf, pts in raw]
        if sum(len(t[2]) for t in thin) <= ROADS_MAX_POINTS:
            break
        tol *= 1.7
    return [[kd, rf, enc_poly(pts)] for kd, rf, pts in thin if len(pts) >= 2]


def roads_job(lat, lon, miles):
    j = overpass_json(roads_query(lat, lon, miles), timeout=45)
    return roads_parse(j["elements"], lat, miles)


async def get_roads():
    if not (NAV_ON and ROADS_ON):
        return None
    loc = await current_location()
    miles = get_map()["miles"]
    bucket = 25 if miles <= 25 else 50 if miles <= 50 else 100 if miles <= 100 else 250
    key = (round(loc["lat"], 1), round(loc["lon"], 1), bucket)
    value, error, at = _roads_bg.get(key, lambda: roads_job(loc["lat"], loc["lon"], bucket))
    _layer_errors["roads"] = error
    if value is None:
        return None
    return {"v": int(at or 0), "ways": value}


# -- tent pins ----------------------------------------------------------------------------
def camps_csv_url():
    if CAMPS_URL:
        return CAMPS_URL
    for src in ITIN_SOURCES + [SHEET_URL]:
        m = re.search(r"/spreadsheets/d/([A-Za-z0-9_-]+)", src or "")
        if m:
            return ("https://docs.google.com/spreadsheets/d/%s/gviz/tq?tqx=out:csv&headers=0&sheet=%s"
                    % (m[1], urllib.parse.quote(CAMPS_TAB)))      # headers=0: do not let Google fold the top rows into one header
    return None


def parse_camps(text):
    """CSV of the campgrounds tab -> [{'name', 'city', 'address'}]. Column A name, B city, C address."""
    out = []
    for r in csv.reader(io.StringIO(text)):
        if len(r) < 3 or r[0].strip().lower() == "name":
            continue
        addr = r[2].strip()
        if len(addr) > 160 or len(r[0]) > 160:          # Google folded many rows into one cell: unusable
            raise ValueError("the campgrounds tab came back merged into one row; "
                             "set TV_CAMPS_URL to the tab's CSV export link (File > Share > Publish, or .../export?format=csv&gid=<tab id>)")
        if addr and not addr.startswith("#"):
            out.append({"name": r[0].strip(), "city": r[1].strip(), "address": addr})
    return out


_cg_lock = threading.Lock()


def _cg_read():
    try:
        return json.loads(CAMP_GEO_FILE.read_text())
    except (OSError, ValueError):
        return {}


def _cg_put(key, val):
    with _cg_lock:
        data = _cg_read()
        data[key] = val
        if len(data) > 3000:
            data = dict(list(data.items())[-3000:])
        try:
            RUN_DIR.mkdir(parents=True, exist_ok=True)
            tmp = CAMP_GEO_FILE.with_suffix(".tmp")
            tmp.write_text(json.dumps(data))
            os.replace(tmp, CAMP_GEO_FILE)
        except OSError:
            pass


def camp_point(name, city, address):
    """Blocking. (lat, lon) for one campground / stop address, or None. Tries the address as written,
    then the campground by name and city, then the street alone near the city. Never falls back to the
    middle of a town: a tent pin in the wrong place is worse than none. Misses are remembered for a
    week so a bad address does not cost three lookups on every refresh."""
    key = "c:" + address.lower()
    hit = _cg_read().get(key)
    if hit:
        if hit[0] is not None:
            return hit[0], hit[1]
        if time.time() - hit[3] < 7 * 86400:
            return None
    try:
        cpt = _city_point(city) if city else None
    except Exception:
        cpt = None

    def sane(got):
        return got and not (cpt and _km({"lat": got[0], "lon": got[1]}, {"lat": cpt[0], "lon": cpt[1]}) > 80)

    got = None
    try:
        g = nominatim(address)
        if sane(g) and g[2] == "address":
            got = g
        if not got and name:
            g = nominatim("%s, %s" % (name, city) if city else name)
            if sane(g):
                got = g
        if not got and cpt:
            street = address.split(",")[0].strip()
            g = nominatim(street, near=cpt)
            if sane(g):
                got = g
    except Exception as e:
        log.warning("campground lookup failed for %s: %s", address, e)
        return None                                    # network trouble: do not cache a miss
    if got:
        _cg_put(key, [got[0], got[1], got[2], time.time()])
        return got[0], got[1]
    _cg_put(key, [None, None, "miss", time.time()])
    return None


_camps = {"items": [], "v": 0, "next": 0.0, "busy": False, "error": None}


def _camps_wanted():
    """Blocking. [(name, city, address)] without repeats: the campgrounds tab, then the trip stops."""
    seen, out = set(), []

    def add(name, city, addr):
        k = re.sub(r"\s+", " ", addr.strip().lower())
        if addr.strip() and k not in seen:
            seen.add(k)
            out.append((name, city, addr.strip()))

    url = camps_csv_url()
    if url:
        try:
            for c in parse_camps(read_source(url)):
                add(c["name"], c["city"], c["address"])
        except Exception as e:
            _camps["error"] = "campgrounds tab: " + (str(e) or type(e).__name__)
            log.warning("%s", _camps["error"])
    try:
        itinerary_city(datetime.date.today())            # makes sure the trip tabs are loaded
    except Exception as e:
        log.warning("trip tabs for pins: %s", e)
    for v in _itin.get("stops", {}).values():
        for st in v:
            add("", st["city"], st["address"])
    return out


def _camps_worker():
    now = time.time()
    try:
        _camps["error"] = None
        items = []
        for n, (name, city, addr) in enumerate(_camps_wanted(), 1):
            pt = camp_point(name, city, addr)
            if pt and not any(_km({"lat": pt[0], "lon": pt[1]}, {"lat": q["lat"], "lon": q["lon"]}) < 0.08 for q in items):
                items.append({"lat": round(pt[0], 5), "lon": round(pt[1], 5)})
            if n % 10 == 0:                              # pins appear while the slow part is still running
                _camps.update(items=list(items), v=_camps["v"] + 1)
        _camps.update(items=list(items), v=_camps["v"] + 1, next=now + 6 * 3600)
    except Exception as e:
        _camps["error"] = str(e) or type(e).__name__
        _camps["next"] = now + 300
        log.warning("campground pins failed: %s", _camps["error"])
    finally:
        _camps["busy"] = False


async def get_camps():
    if not (NAV_ON and CAMPS_ON):
        return None
    if time.time() >= _camps["next"] and not _camps["busy"]:
        _camps["busy"] = True
        threading.Thread(target=_camps_worker, daemon=True, name="bg-camps").start()
    return {"v": _camps["v"], "items": _camps["items"], "error": _camps["error"]}


# -- parked-car stops -----------------------------------------------------------------------
# The phone saves each "car parked" / "driving again" as a small file (event, time, place) and uploads the
# files whenever it has a connection, maybe hours later. So every event carries its OWN time (`at`), and
# everything below judges a stay by event time, never by when the upload happened to arrive.
_stops_lock = threading.Lock()


def _stops_read():
    try:
        d = json.loads(STOPS_FILE.read_text())
        return {"pending": d.get("pending"), "stops": list(d.get("stops") or []), "seen": list(d.get("seen") or []),
                "parks": list(d.get("parks") or []),
                "last_at": float(d.get("last_at") or 0), "last_upload": d.get("last_upload"),
                "last_error": d.get("last_error")}
    except (OSError, ValueError, AttributeError, TypeError):
        return {"pending": None, "stops": [], "seen": [], "parks": [], "last_at": 0.0, "last_upload": None,
                "last_error": None}


def _stops_write(d):
    RUN_DIR.mkdir(parents=True, exist_ok=True)
    tmp = STOPS_FILE.with_suffix(".tmp")
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(d, f)
    os.replace(tmp, STOPS_FILE)


def _mac_fix():
    """The Mac's exact position from the location agent (a fix held back as implausible does not count),
    or None when it is missing or stale."""
    t = _judged_fix()
    return {"lat": t["lat"], "lon": t["lon"]} if t else None


def _rejected_times():
    """Epoch seconds of the fixes held back by judge_fix, sorted."""
    out = []
    try:
        for ln in _rejected_file().read_text().splitlines()[-600:]:
            try:
                out.append(float(ln.split("|", 1)[0]))
            except ValueError:
                continue
    except OSError:
        pass
    return sorted(out)


def _mac_fix_at(t):
    """Where the Mac was around time t. The location agent logs a fix every 10 minutes
    (location_history.log): the nearest one within 45 minutes wins. Without one, a recent event falls
    back to the current fix (the old behaviour); an older one gets None, so it is never mistaken
    for 'parked at the RV'."""
    best = None
    try:
        lines = LOCATION_HISTORY_FILE.read_text().splitlines()[-3000:]
    except OSError:
        lines = []
    rejected = _rejected_times()
    for ln in lines:
        parts = ln.split("|")
        try:
            ts, la, lo = float(parts[0]), float(parts[1]), float(parts[2])
        except (ValueError, IndexError):
            continue
        i = bisect.bisect_left(rejected, ts - 90)       # the agent logs a fix a second or two after writing it
        if i < len(rejected) and rejected[i] <= ts + 90:
            continue                                    # judge_fix held this one back: not where the Mac was
        gap = abs(ts - t)
        if gap <= 45 * 60 and (best is None or gap < best[0]):
            best = (gap, la, lo)
    if best:
        return {"lat": best[1], "lon": best[2]}
    return _mac_fix() if time.time() - t <= 3 * 3600 else None


def parse_event_time(v):
    """Epoch seconds for the phone's time stamp, or None. Accepts ISO 8601 with an offset
    ('2026-10-24T14:03:11-07:00', '...Z', '...-0700'), the same without one (read as the Mac's local
    time) and plain epoch seconds or milliseconds."""
    if v is None or isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        t = float(v)
        return t / 1000.0 if t > 1e11 else t
    t = str(v).strip()
    if not t:
        return None
    if re.fullmatch(r"\d{9,13}(\.\d+)?", t):
        n = float(t)
        return n / 1000.0 if n > 1e11 else n
    t = re.sub(r"[zZ]$", "+00:00", t)
    t = re.sub(r"([+-]\d{2})(\d{2})$", r"\1:\2", t)
    t = re.sub(r"\.(\d+)", lambda m: "." + (m.group(1) + "000000")[:6], t, count=1)
    try:
        dt = datetime.datetime.fromisoformat(t.replace("/", "-"))
    except ValueError:
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M"):
            try:
                dt = datetime.datetime.strptime(t, fmt)
                break
            except ValueError:
                dt = None
        if dt is None:
            return None
    try:
        return dt.timestamp()
    except (OverflowError, OSError, ValueError):
        return None


def _num(v):
    """A latitude/longitude from a number or text ('45,99' with a decimal comma too), else None."""
    if v is None or isinstance(v, bool):
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        pass
    try:
        t = str(v).strip()
        return float(t.replace(",", ".")) if t.count(",") == 1 and "." not in t else None
    except ValueError:
        return None


def parse_stop_lines(text):
    """The phone's plain-text form, one event per line: 'park|2026-10-24T14:03:11-07:00|45.93|-123.96' or
    'drive|2026-10-24T16:10:00-07:00'. No quotes to mangle (iOS turns typed quotes into curly ones).
    Returns a list of event dicts, or None when a line does not look like one."""
    events = []
    for ln in text.splitlines():
        ln = ln.strip().strip("\ufeff")
        if not ln:
            continue
        parts = [x.strip() for x in ln.split("|")]
        if parts[0].lower() not in ("park", "drive") or len(parts) > 4:
            return None
        e = {"event": parts[0], "at": parts[1] if len(parts) > 1 else None}
        if len(parts) > 2:
            e["lat"] = parts[2]
        if len(parts) > 3:
            e["lon"] = parts[3]
        events.append(e)
    return events or None


def _stop_prepare(raw, now):
    """One uploaded event -> (event dict, None) or (None, why it cannot be used). Bad data is a
    permanent problem: retrying the same file will never fix it, so the caller drops it."""
    if not isinstance(raw, dict):
        return None, "not an event"
    ev = str(raw.get("event") or "").strip().lower()
    if ev not in ("park", "drive"):
        return None, "event must be park or drive"
    at, note = parse_event_time(raw.get("at")), None
    stamped = at is not None            # only a time the phone gave can be a re-send; an arrival time cannot
    if at is None:
        at, note = now, ("no usable time, used the arrival time" if raw.get("at") not in (None, "") else None)
    if at > now + STOP_FUTURE_SLACK:
        at, note, stamped = now, "time was in the future, used the arrival time", False
    if at < now - STOP_MAX_AGE_DAYS * 86400:
        return None, "older than %d days" % STOP_MAX_AGE_DAYS
    lat, lon = _num(raw.get("lat")), _num(raw.get("lon"))
    if ev == "park" and (lat is None or lon is None or not (-90 <= lat <= 90) or not (-180 <= lon <= 180)):
        return None, "park needs a valid lat and lon"
    return {"event": ev, "at": at, "lat": lat, "lon": lon, "note": note, "stamped": stamped}, None


def _stop_apply(d, ev):
    """One event in time order against the saved state. Returns the result for the phone."""
    at, pend = ev["at"], d["pending"]
    if ev["event"] == "park":
        here = _mac_fix_at(at)
        at_home = bool(here) and _km(here, {"lat": ev["lat"], "lon": ev["lon"]}) * 1000 < STOP_HOME_M
        d["pending"] = None if at_home else {"lat": round(ev["lat"], 5), "lon": round(ev["lon"], 5), "at": at}
        d["parks"].append({"lat": round(ev["lat"], 5), "lon": round(ev["lon"], 5), "at": at, "rv": at_home})
        d["parks"] = d["parks"][-PARK_LOG_KEEP:]                # every park, even at the RV: Set location offers these
        return {"event": "park", "tracking": not at_home, "note": "at the RV, ignored" if at_home else None}
    if pend and at - pend["at"] > 36 * 3600:        # a park the drive never answered
        pend = d["pending"] = None
    if not pend:
        return {"event": "drive", "logged": False, "note": "no parked car on record"}
    mins = (at - pend["at"]) / 60.0
    d["pending"] = None
    logged = mins >= STOP_MIN_MIN
    if logged:                                       # every visit is kept; the map merges nearby ones (_stop_pins)
        d["stops"].append({"lat": pend["lat"], "lon": pend["lon"], "at": pend["at"], "mins": round(mins)})
        d["stops"] = d["stops"][-STOP_KEEP:]
    return {"event": "drive", "logged": logged, "minutes": round(mins)}


def stops_ingest(events, now=None, src=None):
    """Blocking. Takes uploaded events (dicts with event, at, lat, lon) in any order and applies them
    in time order. Safe to send twice: an event already seen is acknowledged and ignored, and one older
    than the newest event already applied is skipped. Every result carries ok=True when the phone may
    delete its copy (applied, duplicate, stale, or permanently unusable)."""
    now = time.time() if now is None else now
    prepared, results = [], [None] * len(events)
    for i, raw in enumerate(events):
        ev, why = _stop_prepare(raw, now)
        if ev is None:
            log.warning("stops: dropped an event (%s): %.120r", why, raw)
            results[i] = {"ok": True, "dropped": why}
        else:
            prepared.append((ev["at"], i, ev))
    prepared.sort(key=lambda x: (x[0], x[1]))
    with _stops_lock:
        d = _stops_read()
        seen = d["seen"]
        for _at, i, ev in prepared:
            key = "%s|%d" % (ev["event"], int(ev["at"]))
            if ev["stamped"] and key in seen:
                results[i] = {"ok": True, "event": ev["event"], "duplicate": True}
            elif ev["stamped"] and ev["at"] < d["last_at"]:
                results[i] = {"ok": True, "event": ev["event"], "skipped": "older than an event already applied"}
            else:
                res = _stop_apply(d, ev)
                res["ok"] = True
                if ev["note"]:
                    res["time_note"] = ev["note"]
                if ev["stamped"]:
                    seen.append(key)
                    d["last_at"] = max(d["last_at"], ev["at"])
                results[i] = res
        d["seen"] = seen[-400:]
        if src:
            _stop_src_add([{"src": src, "event": ev["event"], "at": ev["at"], "got": now,
                            "lat": None if ev["lat"] is None else round(ev["lat"], 5),
                            "lon": None if ev["lon"] is None else round(ev["lon"], 5),
                            "result": next((k for k in ("duplicate", "skipped") if k in results[i]), "applied")}
                           for _at, i, ev in prepared])
        applied = sum(1 for r in results if r and "duplicate" not in r and "skipped" not in r and "dropped" not in r)
        d["last_upload"] = {"at": now, "received": len(events), "applied": applied,
                            "newest": max([e[0] for e in prepared], default=None)}
        d["last_error"] = None
        _stops_write(d)
    return results


def _stop_src_file():
    return RUN_DIR / "stop_sources.json"     # read at call time so tests that move RUN_DIR stay out of the live one


def _stop_src_read():
    try:
        return list(json.loads(_stop_src_file().read_text()))
    except (OSError, ValueError, TypeError):
        return []


def _stop_src_add(rows):
    """Called under _stops_lock."""
    if not rows:
        return
    data = (_stop_src_read() + rows)[-STOP_SRC_KEEP:]
    RUN_DIR.mkdir(parents=True, exist_ok=True)
    tmp = _stop_src_file().with_suffix(".tmp")
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(data, f)
    os.replace(tmp, _stop_src_file())


def stops_compare(days=7, now=None, a="carphone", b="batbelt"):
    """Parks sent by token `a` (the Volt Shortcuts) matched against parks sent by `b` (BatBelt), from the source
    log, so a park the stop log skipped as already seen still counts. Only `a` parks that lasted CMP_STAY_MIN
    (or whose end is unknown) are compared, since BatBelt reports nothing shorter; parks younger than
    CMP_STAY_MIN + 15 min are left out because BatBelt may not have sent them yet."""
    now = time.time() if now is None else now
    rows = _stop_src_read()
    cut = now - days * 86400
    a_rows = sorted((r for r in rows if r.get("src") == a), key=lambda r: r["at"])
    b_parks = [r for r in rows if r.get("src") == b and r["event"] == "park" and r["at"] >= cut - CMP_MATCH_MIN * 60]
    used, both, only_a = set(), [], []
    for i, r in enumerate(a_rows):
        if r["event"] != "park" or r["at"] < cut or now - r["at"] < (CMP_STAY_MIN + 15) * 60:
            continue
        nxt = a_rows[i + 1] if i + 1 < len(a_rows) else None
        mins = (nxt["at"] - r["at"]) / 60 if nxt and nxt["event"] == "drive" else None
        if mins is not None and mins < CMP_STAY_MIN:
            continue
        best = None
        for j, q in enumerate(b_parks):
            if j in used or abs(q["at"] - r["at"]) > CMP_MATCH_MIN * 60:
                continue
            m = _km(q, r) * 1000
            if m <= CMP_MATCH_M and (best is None or m < best[1]):
                best = (j, m)
        item = {"at": r["at"], "mins": None if mins is None else round(mins), "lat": r["lat"], "lon": r["lon"]}
        if best:
            used.add(best[0])
            item.update(late_min=round((b_parks[best[0]]["at"] - r["at"]) / 60), off_m=round(best[1]))
            both.append(item)
        else:
            only_a.append(item)
    only_b = [{"at": q["at"], "lat": q["lat"], "lon": q["lon"]} for j, q in enumerate(b_parks)
              if j not in used and q["at"] >= cut]
    return {"days": days, "since": min((r["got"] for r in rows), default=None),
            "both": both, "only_a": only_a, "only_b": only_b, "a": a, "b": b}


def stops_compare_cmd(args):
    days = int(args[1]) if len(args) > 1 and args[1].isdigit() else 7
    c = stops_compare(days)
    t = lambda x: time.strftime("%a %m-%d %H:%M", time.localtime(x))
    if c["since"] is None:
        print("No uploads logged by source yet.")
        return
    print("Logging by source since %s. Last %d days, Shortcuts parks of %d min or more:" % (t(c["since"]), days, CMP_STAY_MIN))
    print("  both: %d   only Shortcuts (BatBelt missed): %d   only BatBelt: %d" % (len(c["both"]), len(c["only_a"]), len(c["only_b"])))
    for x in c["both"]:
        print("  both      %s  %s min  BatBelt %+d min, %d m off" % (t(x["at"]), x["mins"] if x["mins"] is not None else "?", x["late_min"], x["off_m"]))
    for x in c["only_a"]:
        print("  MISSED    %s  %s min  %.4f,%.4f" % (t(x["at"]), x["mins"] if x["mins"] is not None else "?", x["lat"], x["lon"]))
    for x in c["only_b"]:
        print("  BatBelt   %s  %.4f,%.4f" % (t(x["at"]), x["lat"], x["lon"]))


def stop_event(event, lat, lon, at=None):
    """One event, as the old shortcuts send it (no `at`: now). Kept for them and for the tests."""
    return stops_ingest([{"event": event, "lat": lat, "lon": lon, "at": at}])[0]


def stops_note_error(msg):
    with _stops_lock:
        d = _stops_read()
        d["last_error"] = {"at": time.time(), "msg": msg[:200]}
        _stops_write(d)


def _stop_pins(stops, merge_m):
    """Saved visits -> map pins. Visits within merge_m of a pin's first visit join it: the pin sits at their
    average, shows the newest visit time and the longest stay, and counts the visits. Old records that
    were merged on save carry their own count in 'n'. Newest pin first."""
    pins = []
    for s_ in sorted(stops, key=lambda v: v["at"]):
        n = s_.get("n", 1)
        for p in pins:
            if _km(p["anchor"], s_) * 1000 <= merge_m:
                p["sum_lat"] += s_["lat"] * n
                p["sum_lon"] += s_["lon"] * n
                p["n"] += n
                p["at"] = max(p["at"], s_["at"])
                p["mins"] = max(p["mins"] or 0, s_.get("mins") or 0)
                break
        else:
            pins.append({"anchor": s_, "sum_lat": s_["lat"] * n, "sum_lon": s_["lon"] * n, "n": n,
                         "at": s_["at"], "mins": s_.get("mins") or 0})
    pins.sort(key=lambda p: -p["at"])
    return [{"lat": round(p["sum_lat"] / p["n"], 5), "lon": round(p["sum_lon"] / p["n"], 5),
             "at": p["at"], "mins": p["mins"], "n": p["n"]} for p in pins[:STOP_PINS_MAX]]


_stop_pins_cache = {"key": None, "items": []}


async def get_stops():
    try:
        st = STOPS_FILE.stat()
        key = (st.st_mtime_ns, st.st_size, STOP_MERGE_M)
    except OSError:
        return {"items": []}
    if _stop_pins_cache["key"] != key:               # the file changes a few times a day; /display/data is polled
        _stop_pins_cache.update(key=key, items=_stop_pins(_stops_read()["stops"], STOP_MERGE_M))
    return {"items": _stop_pins_cache["items"]}


@app.post("/display/stop")
async def stop_endpoint(request: Request, event: str = Query(None, pattern="^(park|drive)$"),
                        lat: float = Query(None, ge=-90, le=90), lon: float = Query(None, ge=-180, le=180),
                        at: str = Query(None), who: Who = Depends(need("stops"))):
    """The phone's parking automation. One event in the query (event=park&lat=..&lon=..[&at=<time>]) or in
    the body: JSON (one object {"event","at","lat","lon"} or a list of them) or plain lines like
    park|2026-10-24T14:03:11-07:00|45.93|-123.96 (one event per line), whatever the content type.
    The reply has "ok": true when the phone may delete its copy. Needs a token with the 'stops' action
    (tvserver.py token add NAME --stops)."""
    raw = await request.body()
    if len(raw) > 200000:
        raise HTTPException(413, "too much data")
    loop = asyncio.get_running_loop()
    if raw.strip():
        try:
            text = raw.decode("utf-8-sig")
            try:
                body = json.loads(text)
            except ValueError:
                body = parse_stop_lines(text)          # 'park|time|lat|lon' lines
                if body is None:
                    raise ValueError("neither JSON nor park|time|lat|lon lines")
                if len(body) == 1:
                    body = body[0]
        except (ValueError, UnicodeDecodeError):
            await loop.run_in_executor(None, stops_note_error, "the body was not JSON or park|time|lat|lon lines (%d bytes)" % len(raw))
            raise HTTPException(400, "the body is not JSON or park|time|lat|lon lines")
        events = body if isinstance(body, list) else [body]
        if len(events) > 500:
            raise HTTPException(413, "at most 500 events at a time")
        results = await loop.run_in_executor(None, stops_ingest, events, None, who.name)
        if who.name == "batbelt":
            try:
                await away_note_phone(events)
            except Exception as e:                      # never let this break the phone's upload
                log.warning("away: phone time zone not noted: %s", e)
        if isinstance(body, list):
            return {"ok": True, "received": len(events), "results": results}
        return results[0]
    if event is None:
        raise HTTPException(400, "send event=park|drive in the query or a JSON body")
    if event == "park" and (lat is None or lon is None):
        raise HTTPException(400, "park needs lat and lon")
    return (await loop.run_in_executor(None, stops_ingest, [{"event": event, "lat": lat, "lon": lon, "at": at}], None, who.name))[0]


@app.get("/tools/stops/status")
async def stops_status(who: Who = Depends(need("display"))):
    """What the Tools page shows about the phone's stop log."""
    d = _stops_read()
    p = d["pending"]
    return {"last_upload": d["last_upload"], "last_error": d["last_error"], "last_event_at": d["last_at"] or None,
            "parked_since": p["at"] if p else None, "stops": len(d["stops"]),
            "pins": len(_stop_pins(d["stops"], STOP_MERGE_M)), "now": time.time(), "compare": _compare_counts()}


def _compare_counts():
    c = stops_compare()
    return {"since": c["since"], "days": c["days"], "both": len(c["both"]), "missed": len(c["only_a"]),
            "batbelt_only": len(c["only_b"])}


async def _soft(coro, what):
    """Run an optional part of /display/data; a failure there must not blank the weather or TV."""
    try:
        return await coro
    except Exception as e:
        log.warning("%s failed: %s", what, e)
        return None


# ==== end NAV =========================================================================


@app.get("/whoami")
async def whoami(who: Who = Depends(need(None))):
    return {"name": who.name, "admin": who.admin,
            "actions": ALL_ACTIONS if who.admin else sorted(who.actions)}


ICON_DIR = DISPLAY_DIR / "icons"


@app.get("/favicon.ico", include_in_schema=False)
async def favicon():
    # Browsers ask for these at the root on their own; the bat icon holds no secrets, so no token.
    return FileResponse(ICON_DIR / "favicon.ico", headers={"Cache-Control": "max-age=86400"})


@app.get("/apple-touch-icon.png", include_in_schema=False)
@app.get("/apple-touch-icon-precomposed.png", include_in_schema=False)
async def apple_touch_icon():
    return FileResponse(ICON_DIR / "apple-touch-icon.png", headers={"Cache-Control": "max-age=86400"})


@app.get("/display", response_class=FileResponse)
async def display_page():
    # Holds no secrets; the page reads its token from the URL fragment.
    return FileResponse(DISPLAY_DIR / "index.html", headers={"Cache-Control": "no-cache"})


# ---- map zoom: how many miles the dashboard map spans (shorter side). A setting, like the weather
# place: default from TV_MAP_MILES (35), changed by POST /display/map, kept in .run/map.json.
MAP_MILES_MIN, MAP_MILES_MAX = 5.0, 500.0


def _clean_miles(v, fallback):
    try:
        v = float(v)
    except (TypeError, ValueError):
        return fallback
    if not (MAP_MILES_MIN <= v <= MAP_MILES_MAX):
        return fallback
    return int(v) if v == int(v) else round(v, 1)


MAP_MILES_DEFAULT = _clean_miles(os.environ.get("TV_MAP_MILES", "35"), 35)
MAP_FILE = STATE_FILE.parent / "map.json"


def get_map():
    try:
        miles = _clean_miles(json.loads(MAP_FILE.read_text()).get("miles"), MAP_MILES_DEFAULT)
    except (FileNotFoundError, ValueError, AttributeError):
        miles = MAP_MILES_DEFAULT
    return {"miles": miles, "default": MAP_MILES_DEFAULT}


@app.post("/display/map")
async def set_map(miles: float = Query(None, ge=5, le=500), reset: bool = Query(False),
                  who: Who = Depends(need(("board", "display")))):
    """How wide the dashboard map is, in miles: /display/map?miles=25, or ?reset=true for the default."""
    if reset:
        try:
            MAP_FILE.unlink()
        except FileNotFoundError:
            pass
    elif miles is None:
        raise HTTPException(400, "give miles=<%d-%d> or reset=true" % (MAP_MILES_MIN, MAP_MILES_MAX))
    else:
        fd = os.open(str(MAP_FILE), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump({"miles": _clean_miles(miles, MAP_MILES_DEFAULT)}, f)
    return get_map()


@app.get("/display/data")
async def display_data(who: Who = Depends(need("display_data"))):
    return await board_payload(who)


async def board_payload(who):
    out = {"now": time.time(), "tv": await status(who), "weather": await get_weather()}
    out["weather_extra"] = await _soft(get_weather_extra(), "weather_extra")
    out["moon"] = moon_info() if MOON_ON else None
    out["reminder"] = await _soft(get_reminder(), "reminder")
    out["nav"] = await _soft(get_nav(), "nav")
    out["tides"] = await _soft(get_tides(), "tides")
    out["map"] = get_map()
    out["poi"] = await _soft(get_poi(), "poi")
    out["roads"] = await _soft(get_roads(), "roads")
    out["camps"] = await _soft(get_camps(), "camps")
    out["stops"] = await _soft(get_stops(), "stops")
    out["ups"] = ups_view()
    # why a layer is empty or stale, so a failure shows here and not only in the log
    errs = dict(_layer_errors)
    errs["camps"] = (out["camps"] or {}).get("error")
    out["layer_errors"] = {k: v for k, v in errs.items() if v}
    return out


# ---- remote BatBoard: the dashboard, read-only, in any browser on your tailnet or in BatBelt ---------------
# /board serves the same page as the kiosk; its data comes from /board/data. Who may read it:
#   - a token with the 'display' or 'display_data' action (BatBelt passes its token in the URL fragment), or
#   - with no token, a device on the tailnet signed in to Tailscale as an allowed login: `tailscale whois`
#     on the caller's address. TV_BOARD_LOGINS (comma separated) lists them; empty means the login that owns
#     this Mac. TV_BOARD_TAILSCALE=off turns the no-token way off.
BOARD_TS_ON = os.environ.get("TV_BOARD_TAILSCALE", "on").strip().lower() not in ("off", "0", "no", "false")
BOARD_LOGINS = {x.strip().lower() for x in os.environ.get("TV_BOARD_LOGINS", "").split(",") if x.strip()}
# Where the phone is: when BatBelt's last check-in (or park) is more than this far from the RV and this fresh, the
# board centres on it and marks it with a white star. The TV kiosk never gets it.
BOARD_PHONE_MILES = float(os.environ.get("TV_BOARD_PHONE_MILES", "5") or 5)
BOARD_PHONE_HOURS = float(os.environ.get("TV_BOARD_PHONE_HOURS", "24") or 24)
TAILSCALE_BIN = os.environ.get("TV_TAILSCALE_BIN", "") or shutil.which("tailscale") or "/usr/local/bin/tailscale"
_whois_cache = {}                                   # ip -> (expires, login or None, device name)


def _ts_whois(ip):
    """(login, device) for a tailnet address, or (None, None). Cached for five minutes, failures for one."""
    now = time.time()
    hit = _whois_cache.get(ip)
    if hit and hit[0] > now:
        return hit[1], hit[2]
    login = dev = None
    try:
        r = subprocess.run([TAILSCALE_BIN, "whois", "--json", ip], capture_output=True, text=True, timeout=5)
        if r.returncode == 0:
            d = json.loads(r.stdout)
            login = ((d.get("UserProfile") or {}).get("LoginName") or "").strip().lower() or None
            dev = (d.get("Node") or {}).get("ComputedName") or (d.get("Node") or {}).get("Name")
    except (OSError, subprocess.SubprocessError, ValueError) as e:
        log.warning("tailscale whois %s failed: %s", ip, e)
    if len(_whois_cache) > 200:
        _whois_cache.clear()
    _whois_cache[ip] = (now + (300 if login else 60), login, dev)
    return login, dev


def _tailnet_ip(ip):
    """True for a Tailscale address (100.64.0.0/10 or fd7a:115c:a1e0::/48)."""
    try:
        import ipaddress
        a = ipaddress.ip_address(ip or "")
        return a in ipaddress.ip_network("100.64.0.0/10") or a in ipaddress.ip_network("fd7a:115c:a1e0::/48")
    except ValueError:
        return False


def _board_logins():
    if BOARD_LOGINS:
        return BOARD_LOGINS
    own = _whois_cache.get("__own__")
    if own is None:                                  # who owns this Mac, asked once
        login = None
        try:
            r = subprocess.run([TAILSCALE_BIN, "status", "--json"], capture_output=True, text=True, timeout=5)
            d = json.loads(r.stdout) if r.returncode == 0 else {}
            uid = str((d.get("Self") or {}).get("UserID", ""))
            login = (((d.get("User") or {}).get(uid) or {}).get("LoginName") or "").strip().lower() or None
        except (OSError, subprocess.SubprocessError, ValueError) as e:
            log.warning("tailscale status failed: %s", e)
        own = (time.time() + 3600 * 24 * 365, login, None) if login else (time.time() + 60, None, None)
        _whois_cache["__own__"] = own
    if own[0] < time.time():
        _whois_cache.pop("__own__", None)
    return {own[1]} if own[1] else set()


async def board_who(request: Request, authorization: str = Header(default="")):
    if authorization:
        if not TV_TOKEN:
            raise HTTPException(500, "server has no TV_TOKEN configured")
        who = identify(authorization)
        if not (who.admin or {"display", "display_data"} & set(who.actions or ())):
            log.warning("denied: %s tried the remote board", who.name)
            raise HTTPException(403, "not allowed: board")
        return who
    ip = request.client.host if request.client else ""
    if BOARD_TS_ON and _tailnet_ip(ip):
        login, dev = await asyncio.to_thread(_ts_whois, ip)
        allowed = await asyncio.to_thread(_board_logins)
        if login and login in allowed:
            return Who("tailnet:" + (dev or ip), False, {"display_data"})
        log.warning("denied: remote board from %s (%s)", dev or ip, "not on the allowed login" if login else "unknown device")
    raise HTTPException(401, "open the board from BatBelt, or from a device signed in to your Tailscale")


@app.get("/board", response_class=FileResponse)
async def board_page():
    # The same page as the kiosk; display.js sees the /board path and switches to the remote mode.
    return FileResponse(DISPLAY_DIR / "index.html", headers={"Cache-Control": "no-cache"})


@app.get("/board/data")
async def board_data(who: Who = Depends(board_who)):
    out = await board_payload(who)
    ph = board_phone(((out.get("nav") or {}).get("here")) if isinstance(out, dict) else None)
    if ph:
        out["phone"] = ph
    return out


def board_phone(here, now=None):
    """BatBelt's last position (from .run/away.json) when it is over BOARD_PHONE_MILES from the RV and under
    BOARD_PHONE_HOURS old: {"lat", "lon", "at", "miles"}; else None."""
    now = time.time() if now is None else now
    p = away_read().get("phone") or {}
    lat, lon, at = _num(p.get("lat")), _num(p.get("lon")), _num(p.get("at"))
    if not here or _num(here.get("lat")) is None or _num(here.get("lon")) is None or None in (lat, lon, at):
        return None
    if not -300 <= now - at <= BOARD_PHONE_HOURS * 3600:
        return None
    miles = _km(here, {"lat": lat, "lon": lon}) / 1.609344
    if miles <= BOARD_PHONE_MILES:
        return None
    return {"lat": lat, "lon": lon, "at": at, "miles": round(miles, 1)}


@app.get("/display/state")
async def display_state(who: Who = Depends(need(None))):
    return {"open": kiosk_running(), "page": _display["page"], "browser": _display["browser"],
            "location": await current_location(), "itinerary": bool(ITIN_SOURCES),
            "itinerary_error": _itin["error"], "sheet": bool(SHEET_URL),
            "batcam": bool(_display.get("batcam")), "cams": cam_list(), "picams": picam_list(), "map": get_map()}


@app.post("/display/open")
async def display_open(tv: bool = Query(True), page: str = Query("dashboard", pattern="^(dashboard|sheet)$"),
                       who: Who = Depends(need(("board", "display")))):
    """Wake the TV, switch it to the Mac's input, and show the dashboard (or, with
    page=sheet, the configured Google Sheet) fullscreen on the Mac's screen.
    A guest (board without display) may open the dashboard only, and does not copy or text the move-day destination."""
    owner = who.admin or "display" in who.actions
    if page == "sheet" and not owner:
        raise HTTPException(403, "not allowed: display")
    if page == "sheet" and not SHEET_URL:
        raise HTTPException(404, "no sheet configured: add TV_SHEET_URL=<link> to tv.env and restart")
    async with get_lock("display"):
        await asyncio.get_running_loop().run_in_executor(None, batcam_close)   # BatCam window out of the way
        out = await _display_open(tv, page)
    if page == "dashboard" and COPY_ON_OPEN and owner and isinstance(out, dict):
        try:                                      # best effort: never let the clipboard break opening
            out["copied"] = (await copy_destination())["copied"]
        except Exception as e:
            out["copied"] = None
            log.info("destination not copied on open: %s", getattr(e, "detail", e))
    if page == "dashboard" and TEXT_TO and owner and isinstance(out, dict):
        try:                                      # best effort too
            res = await text_destination()
            out["texted"] = res.get("sent") or res.get("skipped")
        except Exception as e:
            out["texted"] = "failed: %s" % e
            log.warning("destination not texted on open: %s", e)
    return out


async def _display_open(tv, page="dashboard"):
    exe = find_browser()
    if not exe:
        raise HTTPException(500, "no kiosk-capable browser found: install Google Chrome, Brave, "
                                 "Edge or Firefox, or set TV_DISPLAY_BROWSER to its binary")
    out = {}
    if tv:
        try:
            if await wake_tv(30):
                out["tv"] = "on"
                await call("ssap://tv/switchInput", {"inputId": MAC_INPUT})
                out["input"] = MAC_INPUT
            else:
                out["tv"] = "not answering (dashboard opened anyway)"
        except (TVError, TVUnreachable) as e:
            out["tv"] = f"problem: {e} (dashboard opened anyway)"
    loop = asyncio.get_running_loop()
    await loop.run_in_executor(None, kiosk_stop)            # replace any running copy
    RUN_DIR.mkdir(parents=True, exist_ok=True)
    if page == "sheet":
        token = None                                         # an ordinary web page: no token
        try:
            url = await loop.run_in_executor(None, sheet_target, datetime.date.today())
        except Exception as e:
            log.warning("sheet jump failed, opening the plain link: %s", e)
            url = SHEET_URL
    else:
        token = secrets.token_urlsafe(18)                    # fresh, valid only until close
        url = f"http://{BIND}:{SERVER_PORT}/display#{token}"
    logf = open(RUN_DIR / "kiosk.log", "ab")
    proc = subprocess.Popen(browser_cmd(exe, url), stdin=subprocess.DEVNULL,
                            stdout=logf, stderr=logf)
    logf.close()
    _display.update(proc=proc, token=token, browser=os.path.basename(exe), page=page)
    await asyncio.sleep(1.5)
    if proc.poll() is not None:                              # browser quit straight away
        code = proc.returncode
        _display.update(proc=None, token=None, browser=None, page=None)
        raise TVError(f"the browser exited at once (code {code}); see {RUN_DIR / 'kiosk.log'}")
    out.update(display="open", page=page, browser=os.path.basename(exe))
    return out


@app.post("/display/close")
async def display_close(who: Who = Depends(need(("board", "display")))):
    async with get_lock("display"):
        was = kiosk_running()
        await asyncio.get_running_loop().run_in_executor(None, kiosk_stop)
        cam = await asyncio.get_running_loop().run_in_executor(None, batcam_close)
    return {"display": "closed", "was_open": was, "batcam_closed": cam}


@app.post("/display/batcam")
async def batcam_open_endpoint(page: str = Query("watch", pattern="^(login|watch)$"), tv: bool = Query(True),
                               who: Who = Depends(need("display"))):
    """Wake the TV, switch it to the Mac, and open the cameras site (page=watch) or its login
    page (page=login) in Safari, fullscreen. The dashboard keeps running underneath."""
    out = {}
    async with get_lock("display"):
        if tv:
            try:
                if await wake_tv(30):
                    out["tv"] = "on"
                    await call("ssap://tv/switchInput", {"inputId": MAC_INPUT})
                    out["input"] = MAC_INPUT
                else:
                    out["tv"] = "not answering (Safari opened anyway)"
            except (TVError, TVUnreachable) as e:
                out["tv"] = f"problem: {e} (Safari opened anyway)"
        try:
            out.update(await asyncio.get_running_loop().run_in_executor(None, batcam_open, page, who.name))
        except RuntimeError as e:
            raise HTTPException(500, "could not open Safari: %s" % e)
    return out


@app.post("/batcam/link")
async def batcam_link_endpoint(request: Request, who: Who = Depends(need("display"))):
    """A one-time sign-in link to the cameras page, for the caller's own browser (BatCam > Matrix on the phone).
    Good once, for 60 s; /watch then shows a link back to this server's /guest."""
    back = str(request.base_url).rstrip("/") + "/guest"
    try:
        url = await asyncio.get_running_loop().run_in_executor(None, matrix_handoff, "phone:" + who.name, back)
    except RuntimeError as e:
        raise HTTPException(503 if not MATRIX_KEY else 502, str(e))
    log.info("BatCam: one-time cameras link for %s", who.name)
    return {"url": url, "expires_in": 60}


@app.post("/display/batcam/close")
async def batcam_close_endpoint(who: Who = Depends(need("display"))):
    """Closes the Safari window BatCam opened (the dashboard underneath stays)."""
    async with get_lock("display"):
        was = await asyncio.get_running_loop().run_in_executor(None, batcam_close)
    return {"batcam": "closed", "was_open": was}


@app.post("/display/batcam/do")
async def batcam_do_endpoint(action: str = Query(..., pattern="^(top|bottom|past|new)$"),
                             who: Who = Depends(need("display"))):
    """top / bottom scroll the BatCam window; past / new click the left / right side of the
    camera image on screen (older / newer frame). Result text comes from the page."""
    async with get_lock("display"):
        try:
            res = await asyncio.get_running_loop().run_in_executor(None, batcam_do, action)
        except LookupError as e:
            raise HTTPException(409, str(e))
        except RuntimeError as e:
            raise HTTPException(500, str(e))
    return {"action": action, "result": res}


# ---- Tools > Network test: runs nettest.py in the background and serves its results to the phone menu ----
_nettest = {"proc": None, "seconds": 0, "started": 0.0}
NETTEST_RUN_RE = r"^(latest|\d{8}-\d{6})$"


def nettest_mod():
    """nettest.py next to this file (standard library only), imported on first use."""
    if str(BASE) not in sys.path:
        sys.path.insert(0, str(BASE))
    import nettest
    return nettest


def nettest_running():
    """{'pid','started','duration_s','id'} while a test runs (ours, or one started from the shell), else None."""
    nt = nettest_mod()
    info = nt.running_info() or {}
    p = _nettest["proc"]
    if p is not None and p.poll() is None:
        return {"pid": p.pid, "started": info.get("started") or _nettest["started"],
                "duration_s": info.get("duration_s") or _nettest["seconds"], "id": info.get("id"),
                "phase": info.get("phase")}
    if info:
        return {"pid": int(info["pid"]), "started": info.get("started") or time.time(),
                "duration_s": info.get("duration_s") or 0, "id": info.get("id"), "phase": info.get("phase")}
    return None


def nettest_last():
    """The newest finished run, boiled down for the phone page, or None."""
    nt = nettest_mod()
    d = nt.latest_dir()
    if not d:
        return None
    try:
        r = json.loads((d / "result.json").read_text())
        o = r.get("overall", {})
    except (OSError, ValueError):
        return None
    keys = ("rtt_avg", "rtt_p95", "jitter_ms", "loss_pct", "longest_lost", "usable", "of")
    return {"id": r.get("id"), "started": r.get("started"), "place": r.get("place"), "partial": bool(r.get("partial")),
            "site": (r.get("site") or {}).get("name"),
            "duration_s": r.get("duration_s"), "sent": r.get("sent"), "verdict": o.get("verdict"), "rank": o.get("rank"),
            "mos": o.get("mos"), "summary": o.get("summary"), "why": o.get("why"), "numbers": {k: o.get(k) for k in keys},
            "speed": {k: (r.get("speed") or {}).get(k) for k in ("down_mbps", "up_mbps")} if r.get("speed") else None,
            "udp": any(t.get("udp") for t in r.get("targets", [])), "notes": list(r.get("notes", []))[:3]}


def nettest_error():
    """Why the last test we started did not run, or None (exit 0 and 3 both leave a saved result)."""
    p = _nettest["proc"]
    if p is None or p.poll() in (None, 0, 3):
        return None
    try:
        tail = (nettest_mod().RUN_DIR / "last.log").read_text(errors="replace").strip().splitlines()
        return (tail[-1] if tail else "") or "the test stopped (exit %s)" % p.returncode
    except OSError:
        return "the test stopped (exit %s)" % p.returncode


@app.post("/tools/nettest/start")
async def nettest_start(seconds: int = Query(600, ge=10, le=1800), who: Who = Depends(need(("nettest", "display")))):
    """Starts a network test in the background (one at a time). It reads tv.env like ./tv nettest does."""
    nt = nettest_mod()
    async with get_lock("nettest"):
        if nettest_running():
            raise HTTPException(409, "A test is already running.")
        env = dict(os.environ)
        env["PATH"] = ":".join(["/opt/homebrew/bin", "/usr/local/bin", env.get("PATH", "")])   # launchd's PATH has no brew
        nt.RUN_DIR.mkdir(parents=True, exist_ok=True)
        with open(str(nt.RUN_DIR / "last.log"), "wb") as logf:
            try:
                proc = subprocess.Popen([sys.executable, str(BASE / "nettest.py"), "run", "--duration", str(seconds)],
                                        stdin=subprocess.DEVNULL, stdout=logf, stderr=subprocess.STDOUT, env=env,
                                        cwd=str(BASE), start_new_session=True)
            except OSError as e:
                raise HTTPException(500, "could not start the test: %s" % e)
        _nettest.update(proc=proc, seconds=seconds, started=time.time())
    return {"started": True, "seconds": seconds}


@app.post("/tools/nettest/stop")
async def nettest_stop(who: Who = Depends(need(("nettest", "display")))):
    """Ends the running test early; what was measured so far is still saved as a short run."""
    run = nettest_running()
    if not run:
        return {"stopped": False}
    try:
        cmd = subprocess.run(["ps", "-p", str(run["pid"]), "-o", "command="], capture_output=True, text=True, timeout=5).stdout
    except (OSError, subprocess.TimeoutExpired):
        cmd = ""
    if "nettest.py" not in cmd:
        raise HTTPException(409, "the running process is not the network test")
    os.kill(run["pid"], signal.SIGTERM)
    return {"stopped": True}


@app.get("/tools/nettest/status")
async def nettest_status(who: Who = Depends(need(("nettest", "display")))):
    run = nettest_running()
    out = {"running": bool(run), "error": None if run else nettest_error(), "last": nettest_last()}
    if run:
        dur = int(run["duration_s"] or 0)
        out.update(elapsed_s=round(max(0.0, min(time.time() - float(run["started"]), dur + 45 if dur else 1e9)), 1), duration_s=dur, id=run["id"],
                   phase=run.get("phase"))
    return out


@app.get("/tools/nettest/report", response_class=HTMLResponse)
async def nettest_report(run: str = Query("latest", pattern=NETTEST_RUN_RE), who: Who = Depends(need(("nettest", "display")))):
    """The saved report page of a run. It shows where the RV was, so it is only served to a valid token."""
    nt = nettest_mod()
    d = nt.latest_dir() if run == "latest" else nt.RUN_DIR / run
    f = (d / "report.html") if d else None
    if not f or not f.exists():
        raise HTTPException(404, "No report yet. Run a test first.")
    return HTMLResponse(f.read_text(), headers={"Cache-Control": "no-store"})


@app.get("/tools/nettest/compare", response_class=HTMLResponse)
async def nettest_compare(days: int = Query(None, ge=1, le=3650), who: Who = Depends(need(("nettest", "display")))):
    """compare.html made fresh from every saved run; per-site averages cover the last `days` days (default TV_SITE_WINDOW_DAYS)."""
    nt = nettest_mod()

    def build():
        path, _n = nt.write_compare(None, days)
        return path.read_text()
    page = await asyncio.get_running_loop().run_in_executor(None, build)
    return HTMLResponse(page, headers={"Cache-Control": "no-store"})


# ---- Tools > Network test > Dish: the Starlink dish's own stats (starlink.py, via grpcurl) ---------------------------
# The dish keeps its event log (outages, packet-loss spells, alerts) only since its last reboot, so it is copied to
# .run/dish_events.jsonl every DISH_POLL_S; the page shows the last 24 hours from that copy.
DISH_ON = os.environ.get("TV_DISH", "on").lower() != "off"
DISH_POLL_S = 600
_dish = {"task": None, "error": None}


def dish_log_path():
    return RUN_DIR / "dish_events.jsonl"


def starlink_mod():
    """starlink.py next to this file (standard library only), imported on first use."""
    if str(BASE) not in sys.path:
        sys.path.insert(0, str(BASE))
    import starlink
    return starlink


async def dish_loop():
    await asyncio.sleep(60)                  # not at start-up: a restart should not wait on the dish
    while True:
        try:
            n = await asyncio.get_running_loop().run_in_executor(None, starlink_mod().poll, dish_log_path())
            if _dish["error"] or n:
                log.info("dish: %d new event(s) saved%s", n, " (dish answering again)" if _dish["error"] else "")
            _dish["error"] = None
        except asyncio.CancelledError:
            raise
        except Exception as e:
            if str(e) != _dish["error"]:
                log.warning("dish: %s", e)
            _dish["error"] = str(e)
        await asyncio.sleep(DISH_POLL_S)


@app.get("/tools/dish")
async def tools_dish(who: Who = Depends(need(("nettest", "display")))):
    """The dish now (view blocked, alerts, alignment, delay to Starlink) and its last 24 hours of events."""
    sl = starlink_mod()
    loop = asyncio.get_running_loop()
    out = {"error": None, "status": None}
    try:
        out["status"] = await loop.run_in_executor(None, sl.status)
    except Exception as e:
        out["error"] = str(e)[:200]
    rec = sl.recent(24, dish_log_path())
    out.update(outages=rec["outages"], outage_seconds=rec["outage_seconds"], by_cause=rec["by_cause"],
               events=[dict(e, words=sl.event_words(e["reason"])) for e in rec["events"][:8]],
               event_count=len(rec["events"]), alert_words=[sl.alert_words(a) for a in (out["status"] or {}).get("alerts", [])],
               poll_error=_dish["error"])
    return out


# ---- Tools > Network test > Set location: name the campground the dish is at and tag the runs done there ----------
SITE_PARK_RANGE_M = float(os.environ.get("TV_SITE_PARK_RANGE_M", "2000"))     # car spots this close to the Mac are offered
SITE_PARKS_MAX = 5
_site_lock = threading.Lock()


def site_candidates():
    """Blocking. What the Set location screen needs: the Mac's fix, the car's recent park spots near it (one per
    place, nearest first), saved sites near it, the site the Mac is on now, and today's campground from the sheet."""
    nt = nettest_mod()
    fix = nt.location_fix()
    out = {"mac": None, "parks": [], "sites": [], "current": None, "sheet": None, "now": time.time()}
    if fix and fix["lat"] is not None:
        out["mac"] = {"lat": fix["lat"], "lon": fix["lon"], "accuracy_m": fix["accuracy_m"], "age_s": fix["age_s"],
                      "place": fix["place"]}
        out["current"] = nt.site_tag_for_fix(fix)
        kept = []
        for p in sorted(_stops_read()["parks"], key=lambda x: -x["at"]):                     # newest first
            if out["now"] - p["at"] > nt.SITE_LOOKBACK_S:
                break
            d = nt.dist_m(fix["lat"], fix["lon"], p["lat"], p["lon"])
            if d <= SITE_PARK_RANGE_M and not any(nt.dist_m(k["lat"], k["lon"], p["lat"], p["lon"]) < 30 for k in kept):
                kept.append({"lat": p["lat"], "lon": p["lon"], "at": p["at"], "dist_m": int(round(d)), "at_rv": bool(p.get("rv"))})
        out["parks"] = sorted(kept, key=lambda k: (k["dist_m"], -k["at"]))[:SITE_PARKS_MAX]
        for st in nt.read_sites()["sites"]:
            d = nt.dist_m(fix["lat"], fix["lon"], st["lat"], st["lon"])
            if d <= SITE_PARK_RANGE_M:
                out["sites"].append({"id": st["id"], "name": st["name"], "lat": st["lat"], "lon": st["lon"], "dist_m": int(round(d))})
        out["sites"].sort(key=lambda x: x["dist_m"])
    try:
        d0 = datetime.date.today()
        itinerary_city(d0)                                   # makes sure the trip tabs are loaded
        row = place_for(d0)
        if row:
            out["sheet"] = {"city": row["city"], "camp": row["camp"]}
    except Exception as e:
        log.warning("set location: today's campground unavailable: %s", e)
    return out


@app.get("/tools/site/candidates")
async def site_candidates_endpoint(who: Who = Depends(need(("site", "display")))):
    return await asyncio.get_running_loop().run_in_executor(None, site_candidates)


@app.get("/tools/site/preview")
async def site_preview_endpoint(lat: float = Query(..., ge=-90, le=90), lon: float = Query(..., ge=-180, le=180),
                                who: Who = Depends(need(("site", "display")))):
    """The runs a Set location at this point could tag, each with whether it is ticked by default and why."""
    nt = nettest_mod()
    return {"runs": await asyncio.get_running_loop().run_in_executor(None, nt.retag_candidates, lat, lon)}


@app.post("/tools/site/set")
async def site_set_endpoint(request: Request, who: Who = Depends(need(("site", "display")))):
    """Body: {name, lat, lon, ids?: [run ids], source?}. Saves the site (or reuses the saved one within
    TV_SITE_MATCH_M), makes it the newest Set location and tags the runs (ids, or the suggested ones)."""
    try:
        body = await request.json()
        name, lat, lon = str(body["name"]), float(body["lat"]), float(body["lon"])
        ids = body.get("ids")
        if ids is not None and not (isinstance(ids, list) and all(isinstance(i, str) for i in ids)):
            raise ValueError("ids must be a list of run ids")
        source = re.sub(r"[^a-z]", "", str(body.get("source") or "manual").lower())[:12] or "manual"
    except (ValueError, KeyError, TypeError):
        raise HTTPException(400, "send {name, lat, lon} as JSON (ids and source are optional)")
    nt = nettest_mod()

    def run():
        with _site_lock:
            return nt.set_site(name, lat, lon, ids=ids, source=source)
    try:
        return await asyncio.get_running_loop().run_in_executor(None, run)
    except ValueError as e:
        raise HTTPException(400, str(e))


CAM_NAME_RE = "^(all|%s)$" % "|".join(c for c, _ in CAMS)


@app.get("/display/cams", response_class=HTMLResponse)
async def cams_page(src: str = Query("all", pattern=CAM_NAME_RE)):
    """The camera page Safari shows: one camera filling the screen, or src=all for a 2-wide grid.
    Holds no secrets (the video itself comes from go2rtc, reachable only from the Mac)."""
    html = (DISPLAY_DIR / "cams.html").read_text()
    cfg = {"g2r": GO2RTC_URL, "cams": cam_list(), "src": src}
    return html.replace("__CFG__", json.dumps(cfg).replace("<", "\\u003c"))


@app.get("/display/picam/{cam}/photo")
async def picam_photo(cam: str = PathParam(..., pattern=PICAM_ID_RE), who: Who = Depends(need("display"))):
    """A fresh full-resolution photo from one Pi's camera, as a JPEG for the phone. One shot at a time per Pi."""
    if cam not in PICAMS:
        raise HTTPException(404, "no such Pi camera")
    async with get_lock("picam-" + cam):
        try:
            jpg = await asyncio.get_running_loop().run_in_executor(None, picam_shot, cam)
        except PiCamError as e:
            raise HTTPException(502, str(e))
    return Response(content=jpg, media_type="image/jpeg", headers={"Cache-Control": "no-store"})


@app.post("/display/cams")
async def cams_open_endpoint(cam: str = Query("all", pattern=CAM_NAME_RE), tv: bool = Query(True),
                             who: Who = Depends(need("display"))):
    """Wake the TV, switch it to the Mac, and show one Canny camera (cam=driveway ...) or all of
    them in a 2-wide grid (cam=all) fullscreen in Safari. Close screen / Home removes it."""
    if cam == "all":
        if not CAMS_LIVE:
            raise HTTPException(409, "no cameras are set up yet (TV_CAMS_LIVE is empty)")
    elif cam not in CAMS_LIVE:
        raise HTTPException(409, "%s is not connected yet" % CAM_LABEL[cam])
    out = {}
    async with get_lock("display"):
        if tv:
            try:
                if await wake_tv(30):
                    out["tv"] = "on"
                    await call("ssap://tv/switchInput", {"inputId": MAC_INPUT})
                    out["input"] = MAC_INPUT
                else:
                    out["tv"] = "not answering (Safari opened anyway)"
            except (TVError, TVUnreachable) as e:
                out["tv"] = f"problem: {e} (Safari opened anyway)"
        try:
            out.update(await asyncio.get_running_loop().run_in_executor(None, cams_open, cam))
        except RuntimeError as e:
            raise HTTPException(500, "could not open Safari: %s" % e)
    return out


def geocode(place):
    """'Moab, Utah' -> (lat, lon, 'Moab, Utah'). Blocking; run in a thread."""
    name, _, hint = place.partition(",")
    hint = hint.strip().lower()
    us = hint.upper() in US_STATES                      # "CA" means California, not Canada
    if us:
        hint = US_STATES[hint.upper()].lower()
    q = urllib.parse.urlencode({"name": name.strip(), "count": 10, "language": "en", "format": "json"})
    with urllib.request.urlopen(f"{GEOCODE_URL}?{q}", timeout=8) as r:
        results = json.load(r).get("results") or []
    if not results:
        return None
    def matches(x):
        fields = [str(x.get(k, "")).lower() for k in ("admin1", "country", "country_code")]
        return any(hint and (hint == f or hint in f) for f in fields)
    best = next((x for x in results if matches(x) and (not us or x.get("country_code") == "US")),
                None) or next((x for x in results if matches(x)), results[0])
    label = ", ".join(v for v in (best.get("name"), best.get("admin1") or best.get("country")) if v)
    return best["latitude"], best["longitude"], label


@app.post("/display/location")
async def set_location(place: str = Query("", max_length=80),
                       lat: float = Query(None, ge=-90, le=90), lon: float = Query(None, ge=-180, le=180),
                       label: str = Query("", max_length=60), auto: bool = Query(False),
                       who: Who = Depends(need("admin"))):
    """Where the weather tile looks. The RV moves, so this is a setting, not a constant.
    Give either place=\"Moab, Utah\" (looked up for you) or lat= and lon=, which pins the
    weather there. auto=true goes back to following the itinerary."""
    if auto:
        if not ITIN_SOURCES and not LOCATION_FILE.exists():
            raise HTTPException(400, "no itinerary configured: add TV_ITINERARY=<csv url> to tv.env")
        save_state(mode="auto")
        _weather["next"] = 0.0
        return await current_location()
    if place.strip():
        try:
            found = await asyncio.get_running_loop().run_in_executor(None, geocode, place.strip())
        except Exception as e:
            raise TVError(f"place lookup failed (is the Mac online?): {e}")
        if not found:
            raise HTTPException(404, f"no place found for {place!r}; try 'City, State'")
        lat, lon, label = found[0], found[1], label or found[2]
    elif lat is None or lon is None:
        raise HTTPException(400, "give place=... or both lat= and lon=")
    loc = {"lat": lat, "lon": lon, "label": label.strip() or f"{lat:.2f}, {lon:.2f}"}
    save_state(**loc, mode="manual")
    _weather["next"] = 0.0
    return loc


@app.post("/location/rv")
async def rv_is_here(lat: float = Query(..., ge=-90, le=90), lon: float = Query(..., ge=-180, le=180),
                     acc: float = Query(0, ge=0, le=5000), city: str = Query("", max_length=60),
                     region: str = Query("", max_length=60), who: Who = Depends(need("location"))):
    """BatBelt's "RV is here": the phone's GPS position becomes the RV's location. Unlike a manual pin
    (POST /display/location) it lets go on its own when the RV really moves (see judge_fix). A manual pin
    in place is switched back to following the location."""
    if load_location().get("mode") == "manual":
        save_state(mode="auto")
    pin = await asyncio.get_running_loop().run_in_executor(
        None, set_rv_pin, lat, lon, acc, city.strip(), region.strip(), who.name)
    _weather["next"] = 0.0
    return {"pin": pin, "shown": await current_location()}


@app.get("/location/rv")
async def rv_location(who: Who = Depends(need("location"))):
    """What BatBelt's Location tab shows: the active pin (or null), where the dashboard is, what the Mac says."""
    shown = await current_location()
    _load_fixstate()
    raw = _fixstate.get("raw")
    return {"pin": _active_pin(), "pin_days": LOC_PIN_MAX_AGE / 86400, "shown": shown,
            "mac": {k: raw[k] for k in ("lat", "lon", "acc", "at")} if raw else None}


COPY_ON_OPEN = os.environ.get("TV_COPY_ON_OPEN", "on").strip().lower() not in ("off", "0", "no", "false")


async def copy_destination():
    """Puts the destination address (sheet column K of the target: today's row on a move day,
    otherwise the next stop) on the Mac's clipboard with pbcopy, so Universal Clipboard can hand
    it to a phone signed in to the same Apple ID. Returns {"copied", "label", "date"}."""
    nav = await get_nav()
    t = (nav or {}).get("target") or {}
    text = t.get("address") or t.get("label")
    if not text:
        raise HTTPException(404, "no destination found in the itinerary")
    import shutil as _sh
    if not _sh.which("pbcopy"):
        raise HTTPException(501, "pbcopy not found: copying only works on the Mac")

    def run():
        subprocess.run(["pbcopy"], input=text.encode("utf-8"), timeout=5, check=True,
                       env={**os.environ, "LC_ALL": "en_US.UTF-8"})
    try:
        await asyncio.get_running_loop().run_in_executor(None, run)
    except Exception as e:
        raise HTTPException(500, "could not use the clipboard: %s" % e)
    return {"copied": text, "label": t.get("label"), "date": t.get("date")}


# ---- text the destination to friends (iMessage through the Messages app on the Mac) ----------
TEXT_TO = [x.strip() for x in os.environ.get("TV_TEXT_TO", "").split(",") if x.strip()]
TEXT_MODE = os.environ.get("TV_TEXT_MODE", "move").strip().lower()
try:
    TEXT_MIN_GAP = float(os.environ.get("TV_TEXT_MIN_GAP", "300"))
except ValueError:
    TEXT_MIN_GAP = 300.0
TEXT_FILE = STATE_FILE.parent / "text_sent.json"
IMESSAGE_SCRIPT = """on run argv
  set theTo to item 1 of argv
  set theMsg to item 2 of argv
  tell application "Messages"
    set svc to 1st service whose service type = iMessage
    try
      set theBuddy to buddy theTo of svc
    on error
      set theBuddy to participant theTo of svc
    end try
    send theMsg to theBuddy
  end tell
end run"""


def text_state():
    try:
        return json.loads(TEXT_FILE.read_text())
    except (FileNotFoundError, ValueError):
        return {}


def text_save(**kv):
    fd = os.open(str(TEXT_FILE), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(kv, f)


def text_body(nav):
    t = nav["target"]
    when = ""
    if t.get("date"):
        try:
            d = datetime.date.fromisoformat(t["date"])
            when = " (%s %d)" % (d.strftime("%a %b"), d.day)
        except ValueError:
            pass
    addr = t.get("address") or t.get("label")
    if nav.get("move_day"):
        lines = ["Move day: heading to %s" % (t.get("label") or addr)]
    else:
        lines = ["Next stop%s: %s" % (when, t.get("label") or addr)]
    if t.get("address"):
        lines.append(t["address"])
    r = nav.get("route") or {}
    if r.get("miles") and not r.get("straight"):
        mins = r.get("minutes")
        frm = (nav.get("here") or {}).get("label")
        lines.append("%s mi%s%s" % (int(round(r["miles"])), (", about %dh %02dm" % (mins // 60, mins % 60)) if mins else "",
                                    (" from " + frm) if frm else ""))
    lines.append("https://maps.apple.com/?dirflg=d&daddr=" + urllib.parse.quote(addr))
    return "\n".join(lines)


def send_imessage(to, body):
    try:
        r = subprocess.run(["osascript", "-e", IMESSAGE_SCRIPT, to, body], capture_output=True, text=True, timeout=45)
    except FileNotFoundError:
        raise RuntimeError("osascript not found: texting only works on the Mac")
    except subprocess.TimeoutExpired:
        raise RuntimeError("Messages did not answer in 45 s: is there a permission prompt on the Mac's screen?")
    if r.returncode != 0:
        err = (r.stderr or "").strip()
        if "-1743" in err or "not authorized" in err.lower():
            err = "not allowed to control Messages: System Settings > Privacy & Security > Automation, allow it. (%s)" % err[:120]
        raise RuntimeError(err[:300] or "osascript failed")


async def text_destination(force=False):
    """Texts the destination to TV_TEXT_TO. Returns {"sent": [...]} or {"skipped": reason}."""
    if not TEXT_TO:
        return {"skipped": "TV_TEXT_TO is not set"}
    if TEXT_MODE not in ("move", "always") and not force:
        return {"skipped": "texting is off (TV_TEXT_MODE=%s)" % TEXT_MODE}
    nav = await get_nav()
    t = (nav or {}).get("target") or {}
    if not (t.get("address") or t.get("label")):
        return {"skipped": "no destination in the itinerary"}
    st, now = text_state(), time.time()
    key = "%s|%s" % (datetime.date.today().isoformat(), t.get("address") or t.get("label"))
    if force:
        if now - st.get("at", 0) < 30:
            return {"skipped": "texted %d s ago" % (now - st["at"])}
    elif TEXT_MODE == "move":
        if not nav.get("move_day"):
            return {"skipped": "not a move day"}
        if st.get("key") == key:
            return {"skipped": "already texted today"}
    elif now - st.get("at", 0) < TEXT_MIN_GAP:
        return {"skipped": "texted %d s ago (minimum gap %d s)" % (now - st["at"], TEXT_MIN_GAP)}
    body = text_body(nav)
    loop = asyncio.get_running_loop()
    for to in TEXT_TO:
        await loop.run_in_executor(None, send_imessage, to, body)
    text_save(key=key, at=now)
    log.info("texted destination %r to %d recipient(s)", t.get("address") or t.get("label"), len(TEXT_TO))
    return {"sent": TEXT_TO, "text": body}


@app.post("/display/text-address")
async def text_address(who: Who = Depends(need("display"))):
    """Texts the destination (address + maps link) to TV_TEXT_TO right now."""
    if not TEXT_TO:
        raise HTTPException(400, "no recipient: add TV_TEXT_TO=+1... to tv.env and restart")
    try:
        res = await text_destination(force=True)
    except RuntimeError as e:
        raise HTTPException(500, "could not send the text: %s" % e)
    log.info("%s: text-address %s", who.name, "sent" if "sent" in res else res)
    return res


@app.post("/display/copy-address")
async def copy_address(who: Who = Depends(need("display"))):
    """Copies the destination address to the Mac's clipboard (see copy_destination)."""
    res = await copy_destination()
    log.info("%s: copied destination %r", who.name, res["copied"])
    return res


# ---- Tools > Prep for move: make the Mac safe for a power cut ---------------------------------------
# The mini is unplugged with the Mac still running, so everything that could be writing to disk is
# stopped first: the TV goes off, the destination is texted, then prepmove.py (its own one-shot launchd
# job, because it has to outlive this service) stops the RV TV agents, quits every app, texts "ready"
# with the apps that would not quit and the Apple Maps link, and syncs. Tailscale, the reverse tunnel and
# sshd stay up. TV_PREPMOVE=off disables it (run-dev.sh does, so a dev copy can never quit your apps).
TEXT_SELF = [x.strip() for x in os.environ.get("TV_TEXT_SELF", "").split(",") if x.strip()]
IS_MAC = sys.platform == "darwin"
PREP_ON = os.environ.get("TV_PREPMOVE", "on").strip().lower() not in ("off", "0", "no", "false")
PREP_KEEP = [x.strip() for x in os.environ.get("TV_PREP_KEEP", "").split(",") if x.strip()]   # more app names to leave open
PREP_JOB = "com.lowone.prepmove"
PREP_DEST_TIMEOUT = 8.0          # seconds the prep reply waits for the destination the phone copies
_prep = {"running": False, "started": 0.0, "task": None}


def prep_report():
    try:
        return json.loads((RUN_DIR / "prepmove-report.json").read_text())
    except (OSError, ValueError):
        return None


def prep_spawn(plan):
    """Blocking. Writes the plan and starts prepmove.py as a one-shot launchd job named com.lowone.prepmove;
    where launchd refuses (not a login session), a detached process does the same work."""
    RUN_DIR.mkdir(parents=True, exist_ok=True)
    plan_file = RUN_DIR / "prepmove-plan.json"
    fd = os.open(str(plan_file), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(plan, f)
    args = [sys.executable, str(BASE / "prepmove.py"), "--plan", str(plan_file)]
    return oneshot_job(PREP_JOB, args, str(RUN_DIR / "prepmove.log"))


def oneshot_job(label, args, logf, restart=False):
    """Blocking. Runs `args` as a one-shot launchd job `label` (it outlives tvserver); where launchd refuses (not a
    login session), as a detached process. Returns "launchd" or "detached". restart: launchd starts it again when it
    ends with an error or is killed (a clean exit ends it)."""
    plist = RUN_DIR / (label + ".plist")
    plist.write_text("""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
<key>Label</key><string>%s</string>
<key>ProgramArguments</key><array>%s</array>
<key>WorkingDirectory</key><string>%s</string>
<key>RunAtLoad</key><true/>
%s<key>StandardOutPath</key><string>%s</string>
<key>StandardErrorPath</key><string>%s</string>
</dict></plist>
""" % (label, "".join("<string>%s</string>" % a.replace("&", "&amp;").replace("<", "&lt;") for a in args),
       BASE, "<key>KeepAlive</key><dict><key>SuccessfulExit</key><false/></dict>\n" if restart else "", logf, logf))
    dom = "gui/%d" % os.getuid()
    subprocess.run(["launchctl", "bootout", "%s/%s" % (dom, label)], capture_output=True, timeout=15)
    r = subprocess.run(["launchctl", "bootstrap", dom, str(plist)], capture_output=True, text=True, timeout=15)
    if r.returncode == 0:
        return "launchd"
    log.warning("%s: launchctl bootstrap failed (%s); starting it detached instead", label, (r.stderr or "").strip()[:100])
    with open(logf, "ab") as lf:
        subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=lf, stderr=lf, cwd=str(BASE), start_new_session=True)
    return "detached"


async def prep_flow(dry_run):
    """The part that needs this service (the TV, the nav data, the friend text); the rest is prepmove.py."""
    loop = asyncio.get_running_loop()
    warnings = []
    try:
        friend = None
        if not dry_run:
            try:
                friend = await text_destination()       # the usual rule: once a day per destination, TV_TEXT_MODE applies
            except Exception as e:
                warnings.append("The text to your friend failed: %s" % str(e)[:100])
        body = None
        try:
            nav = await get_nav()
            t = (nav or {}).get("target") or {}
            if t.get("address") or t.get("label"):
                body = text_body(nav)
        except Exception as e:
            warnings.append("No destination in the text (%s)." % str(e)[:80])
        if not dry_run:
            try:
                await call("ssap://system/turnOff", expect_close=True)
            except Exception as e:
                warnings.append("TV did not confirm power off (%s)." % (str(e)[:60] or "unreachable"))
            await loop.run_in_executor(None, kiosk_stop)
            if friend and friend.get("sent"):
                await asyncio.sleep(10)                  # let iMessage hand the text over before apps start closing
        if not dry_run and UPS_HOST:
            try:
                await loop.run_in_executor(None, ups_stay_new)
            except Exception as e:
                log.warning("prepmove: new UPS stay not started: %s", e)
            note = await loop.run_in_executor(None, ups_arm)
            if note:
                warnings.append(note)
        plan = {"dry_run": dry_run, "self_to": TEXT_SELF, "destination_text": body, "warnings": warnings,
                "imessage_script": IMESSAGE_SCRIPT, "keep_extra": PREP_KEEP}
        how = await loop.run_in_executor(None, prep_spawn, plan)
        log.info("prepmove: %s started (%s)%s", "dry run" if dry_run else "run", how,
                 "; friend text: %s" % (friend if friend else "none"))
    except Exception:
        log.exception("prepmove failed before the helper started")
    finally:
        _prep["running"] = False


@app.post("/tools/prepmove/start")
async def prepmove_start(dry_run: bool = Query(False), who: Who = Depends(need("display"))):
    """Starts the prep. dry_run=1 only lists what would be quit and stopped. The reply comes first; for a real run
    this service stops about a minute later, so the phone page cannot show the end: the ready text does."""
    if not PREP_ON:
        raise HTTPException(501, "Prep for move is switched off here (TV_PREPMOVE=off).")
    if not IS_MAC:
        raise HTTPException(501, "Prep for move only works on the Mac.")
    if _prep["running"] and time.time() - _prep["started"] < 300:
        raise HTTPException(409, "Already prepping.")
    _prep.update(running=True, started=time.time())
    _prep["task"] = asyncio.get_running_loop().create_task(prep_flow(dry_run))      # kept so it is not collected
    log.info("%s: prepmove %s", who.name, "dry run" if dry_run else "START")
    return {"started": True, "dry_run": dry_run, "text_to_you": bool(TEXT_SELF), "text_to_friend": bool(TEXT_TO),
            "tv_off": not dry_run, "destination": await prep_destination()}


async def prep_destination():
    """The destination the prep texts, for the phone to put on its own clipboard: {"address", "label", "date"},
    or None when there is none or the lookup is slow (a cold route cache must not hold up the reply)."""
    try:
        nav = await asyncio.wait_for(get_nav(), timeout=PREP_DEST_TIMEOUT)
    except Exception as e:
        log.info("prepmove: no destination for the phone (%s)", str(e)[:80] or type(e).__name__)
        return None
    t = (nav or {}).get("target") or {}
    text = t.get("address") or t.get("label")
    return {"address": text, "label": t.get("label"), "date": t.get("date")} if text else None


@app.get("/tools/prepmove/destination")
async def prepmove_destination(who: Who = Depends(need("display"))):
    """The move address for the first tap on Prep for move, which copies it on the phone. Starts nothing."""
    return {"destination": await prep_destination()}


@app.get("/tools/prepmove/status")
async def prepmove_status(who: Who = Depends(need("display"))):
    return {"enabled": PREP_ON and IS_MAC, "running": _prep["running"], "report": prep_report(),
            "text_to_you": bool(TEXT_SELF), "now": time.time()}


def fixip_mod():
    """fixip.py next to this file (standard library only), imported on first use so a missing file only breaks this tool."""
    if str(BASE) not in sys.path:
        sys.path.insert(0, str(BASE))
    import fixip
    return fixip


@app.post("/tools/fixip")
async def fixip_run(apply: bool = Query(True), who: Who = Depends(need("debug"))):
    """Checks that the TV answers at TV_IP; if not, looks for its MAC on the Mac's own network and, when it is at another
    address, switches to it at once and writes it to tv.env (only the TV_IP line). apply=0 only reports.
    TODO(tokens): "status" lets every token with the default guest actions use this; tighten when the tokens are sorted out."""
    global TV_IP
    lock = get_lock("fixip")
    if lock.locked():
        raise HTTPException(409, "Already looking for the TV.")
    async with lock:
        fx = fixip_mod()
        env_file = Path(os.environ.get("TV_ENV_FILE", str(BASE / "tv.env")))
        log.info("fixip: %s asked (TV_IP %s, %s)", who.name, TV_IP, "fix" if apply else "check only")
        loop = asyncio.get_running_loop()
        r = await loop.run_in_executor(None, lambda: fx.check_and_fix(TV_MAC, TV_IP, TV_WS_PORT, env_file, apply))
        if r["result"] == "fixed":
            old, TV_IP = TV_IP, r["ip"]
            os.environ["TV_IP"] = TV_IP                      # tv_connect() reads TV_IP on every connect: no restart needed
            fx.log_change(RUN_DIR / "fixip.log", old, TV_IP, TV_MAC, who.name)
            log.warning("fixip: TV moved %s -> %s (saved to tv.env: %s)", old, TV_IP, r.get("saved"))
        else:
            log.info("fixip: %s", r["message"])
        return r


def powercycle_mod():
    """powercycle.py next to this file (standard library only), imported on first use like fixip.py."""
    if str(BASE) not in sys.path:
        sys.path.insert(0, str(BASE))
    import powercycle
    return powercycle


_pc = {"last": 0.0}          # when the plug was last told to cut the power (monotonic-free: wall clock is enough here)


@app.get("/tools/plug")
async def plug_check(who: Who = Depends(need("debug"))):
    """Tools > Check TV plug: read-only status of the smart plug (on/off, watts, volts, Wi-Fi, the settings that matter) and
    of the last power cycle. Changes nothing, so it is safe at any time. Permission: status, like Check TV address."""
    if not PLUG_HOST:
        raise HTTPException(400, "No plug set up: add SHELLY_PLUG_HOST to tv.env and restart the service.")
    pc = powercycle_mod()
    loop = asyncio.get_running_loop()
    left = max(0, int(PC_COOLDOWN - (time.time() - _pc["last"])))
    last = pc.last_cycle(RUN_DIR / "powercycle.log")
    try:
        i = await loop.run_in_executor(None, lambda: pc.info(PLUG_HOST))
    except pc.PlugError as e:
        msg = "Could not reach the plug (%s). The TV may still have power: look at it." % e
        return {"result": "plug_unreachable", "reachable": False, "warnings": [msg], "lines": ["\u25b2 " + msg,
                "Last power cycle: " + (last or "none logged")]}
    return dict(i, result="warn" if i["warnings"] else "ok", reachable=True, last_cycle=last, cooldown_left=left,
                lines=pc.describe(i, last, left))


@app.post("/tools/powercycle")
async def powercycle_run(who: Who = Depends(need("powercycle"))):
    """Cuts the TV's power at the smart plug for PC_OFF_S seconds (the plug brings it back itself), then waits for the
    TV, wakes it, switches to MAC_INPUT. If the TV does not come back it runs Check TV address once and waits again.
    Takes 1 to 3 minutes. Only on a tap: nothing in the server calls this by itself.
    Permission: power_off (whoever can switch the TV off can cycle it). One at a time (409); PC_COOLDOWN apart (429)."""
    lock = get_lock("powercycle")
    if lock.locked():
        raise HTTPException(409, "Already power cycling the TV.")
    async with lock:
        if not PLUG_HOST:
            raise HTTPException(400, "No plug set up: add SHELLY_PLUG_HOST to tv.env and restart the service.")
        ago = time.time() - _pc["last"]
        if ago < PC_COOLDOWN:
            raise HTTPException(429, "The TV was power cycled %d s ago. Wait %d s." % (ago, PC_COOLDOWN - ago + 1))
        pc = powercycle_mod()
        log.warning("powercycle: %s asked (plug %s)", who.name, PLUG_HOST)
        loop = asyncio.get_running_loop()
        try:
            cut = await loop.run_in_executor(None, lambda: pc.cycle(PLUG_HOST, PC_OFF_S))
        except pc.PlugError as e:
            log.warning("powercycle: plug not reached: %s", e)
            pc.log_cycle(RUN_DIR / "powercycle.log", who.name, "plug_unreachable", None)
            return {"result": "plug_unreachable", "plug_was_on": None,
                    "message": "Could not reach the plug (%s). Nothing was changed: the TV still has power." % e}
        _pc["last"] = t0 = time.time()
        await asyncio.sleep(PC_SETTLE)
        up, problem = False, ""
        try:
            up = await wake_tv(PC_WAIT, check_first=False)
            if not up:
                try:
                    moved = await fixip_run(apply=True, who=who)
                    problem = " " + moved.get("message", "")
                except HTTPException:
                    pass
                up = await wake_tv(PC_RETRY_WAIT, check_first=False)
        except TVError as e:
            problem = " " + str(e)
        took = int(time.time() - t0)
        result = "ok" if up else "tv_not_back"
        note = ""
        if cut["action"] == "turned_on":
            note = " The plug was off, so it was turned on instead of cycled."
        if up:
            for attempt in (1, 2):
                try:
                    await call("ssap://tv/switchInput", {"inputId": MAC_INPUT})
                    break
                except (TVError, TVUnreachable) as e:
                    if attempt == 2:
                        note += " Could not switch to %s (%s)." % (MAC_INPUT, e)
                    else:
                        await asyncio.sleep(3)
            msg = "Power cycled. The TV answered again after about %d s.%s" % (took, note)
        else:
            msg = ("The plug cycled but the TV is not answering after %d s.%s%s Look at the TV itself (standby light, an "
                   "update, the Wi-Fi), then try Power on." % (took, note, problem))
        log.warning("powercycle: %s after %d s", result, took)
        pc.log_cycle(RUN_DIR / "powercycle.log", who.name, result, took if up else None)
        return {"result": result, "plug_was_on": cut["was_on"], "seconds": took, "message": msg}


# ---- lights (Shelly relays, lights.py) --------------------------------------------------------------------------
# Same permissions as the TV plug: anyone with status sees them, anyone with power_off switches them.
def lights_mod():
    """lights.py next to this file (standard library only), imported on first use like powercycle.py."""
    if str(BASE) not in sys.path:
        sys.path.insert(0, str(BASE))
    import lights
    return lights


def light_list():
    return lights_mod().parse(LIGHTS_SPEC)[0]


async def light_states(timeout=2.0):
    """[{"name", "label", "on": True | False | None}] for every light, asked at the same time. None = did not answer.
    Short timeout: /status waits for this, and the phone and BatBoard call /status every 15 s."""
    lm = lights_mod()
    loop = asyncio.get_running_loop()

    async def one(l):
        try:
            on = await loop.run_in_executor(None, lambda: lm.is_on(l["host"], timeout))
        except lm.PlugError:
            on = None
        return {"name": l["name"], "label": l["label"], "on": on}
    return list(await asyncio.gather(*(one(l) for l in light_list())))


@app.get("/lights")
async def lights_get(who: Who = Depends(need(("lights", "debug")))):
    return {"lights": await light_states()}


@app.post("/lights/{name}/{state}")
async def lights_set(name: str = PathParam(..., pattern=r"^[a-z][a-z0-9_]{0,23}$"),
                     state: str = PathParam(..., pattern=r"^(on|off|toggle)$"),
                     who: Who = Depends(need("lights"))):
    """Switches one light. toggle reads the light first. Returns the state read back from the relay."""
    lm = lights_mod()
    light = next((l for l in light_list() if l["name"] == name), None)
    if not light:
        raise HTTPException(404, "No light called %s. Lights come from RV_LIGHTS in tv.env." % name)
    loop = asyncio.get_running_loop()

    def work():
        want = (not lm.is_on(light["host"])) if state == "toggle" else state == "on"
        return lm.set_on(light["host"], want)
    try:
        on = await loop.run_in_executor(None, work)
    except lm.PlugError as e:
        log.warning("lights: %s %s by %s failed: %s", name, state, who.name, e)
        raise HTTPException(503, "The %s light did not answer (%s)." % (light["label"].lower(), e))
    log.info("lights: %s %s by %s -> %s", name, state, who.name, "on" if on else "off")
    return {"name": name, "label": light["label"], "on": on}


@app.get("/tools/lights")
async def lights_check(who: Who = Depends(need("debug"))):
    """Check/Debug > Check lights: read-only state, wall switch and settings of every light relay."""
    lm = lights_mod()
    lights, problems = lm.parse(LIGHTS_SPEC)
    if not lights and not problems:
        raise HTTPException(400, "No lights set up: add RV_LIGHTS to tv.env and restart the service.")
    loop = asyncio.get_running_loop()

    async def one(l):
        try:
            i = await loop.run_in_executor(None, lambda: lm.info(l["host"]))
        except lm.PlugError as e:
            return {"name": l["name"], "reachable": False,
                    "lines": ["\u25b2 %s: did not answer at %s (%s)." % (l["label"], l["host"], e)]}
        return {"name": l["name"], "reachable": True, "on": i["on"], "warn": bool(i["warnings"]),
                "lines": lm.describe(l["label"], i)}
    res = list(await asyncio.gather(*(one(l) for l in lights)))
    bad = sum(1 for r in res if not r["reachable"])
    result = "unreachable" if bad else ("warn" if problems or any(r["warn"] for r in res) else "ok")
    lines = ["\u25b2 " + p for p in problems]
    for r in res:
        lines.extend(r["lines"])
    return {"result": result, "lights": res, "lines": lines}


# ---- away mode (away.py): lived-in lights and the morning reminder text -----------------------------------------
# Tools > Away switches it. While on: every day from noon a random plan for the evening's lights (sunset and sky from
# the weather at the RV), run by away_loop; each "on" also tells the relay to switch itself off when the session ends,
# so a dead server cannot leave a light on. At 8:30 phone time (BatBelt's stops carry the phone's UTC offset; else
# the Mac's) the day's sheet reminder is texted to TV_TEXT_TO. State: .run/away.json.
AWAY_FILE = RUN_DIR / "away.json"
AWAY_PLAN_HOUR = 12
AWAY_REMIND = (8, 30)
AWAY_REMIND_UNTIL = 12          # after a long outage, a reminder later than this is not sent that day
_away = {"lock": None, "test": None, "task": None}


def away_mod():
    if str(BASE) not in sys.path:
        sys.path.insert(0, str(BASE))
    import away
    return away


def _away_lock():
    if _away["lock"] is None:
        _away["lock"] = asyncio.Lock()
    return _away["lock"]


def away_read():
    try:
        d = json.loads(AWAY_FILE.read_text())
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def away_write(d):
    AWAY_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = AWAY_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(d, indent=1))
    tmp.replace(AWAY_FILE)


async def away_note_phone(events):
    """From BatBelt's uploads (stops and check-ins): the phone's UTC offset ("...-05:00", for the 8:30 reminder) and
    the newest position (a park or a check-in with lat/lon), which Away AUTO measures from the RV."""
    off, pos = None, None
    for e in events if isinstance(events, list) else []:
        if not isinstance(e, dict):
            continue
        m = re.search(r"([+-])(\d{2}):?(\d{2})$", str(e.get("at") or ""))
        if m:
            off = (1 if m.group(1) == "+" else -1) * (int(m.group(2)) * 60 + int(m.group(3)))
        lat, lon, t = _num(e.get("lat")), _num(e.get("lon")), parse_event_time(e.get("at"))
        if lat is not None and lon is not None and -90 <= lat <= 90 and -180 <= lon <= 180 and t \
                and t <= time.time() + 300 and (pos is None or t >= pos["at"]):
            pos = {"lat": lat, "lon": lon, "at": t}
    if off is None and pos is None:
        return
    async with _away_lock():
        d = away_read()
        changed = False
        old = d.get("phone_tz") or {}
        if off is not None and (old.get("offset_min") != off or time.time() - (old.get("at") or 0) > 3600):
            d["phone_tz"] = {"offset_min": off, "at": time.time()}
            changed = True
        if pos and pos["at"] > ((d.get("phone") or {}).get("at") or 0):
            d["phone"] = dict(pos, got=time.time())
            changed = True
        if changed:
            away_write(d)


def _phone_now(d, now):
    """(naive local datetime on the phone, "phone" or "mac" for where the offset came from)."""
    tz = d.get("phone_tz") or {}
    utc = datetime.datetime.fromtimestamp(now, datetime.timezone.utc).replace(tzinfo=None)
    if isinstance(tz.get("offset_min"), int) and now - (tz.get("at") or 0) < 3 * 86400:
        return utc + datetime.timedelta(minutes=tz["offset_min"]), "phone"
    return datetime.datetime.fromtimestamp(now), "mac"


async def _away_plan(night):
    am = away_mod()
    sunset, code, guess = None, None, False
    try:
        w = await get_weather()
        for row in ((w or {}).get("data") or {}).get("days") or []:
            if row.get("date") == night.isoformat():
                code = row.get("code")
                if row.get("set"):
                    sunset = datetime.datetime.fromisoformat(row["set"]).timestamp()
    except Exception as e:
        log.warning("away: no weather for the plan: %s", e)
    if sunset is None:
        sunset, guess = datetime.datetime.combine(night, datetime.time(17, 0)).timestamp(), True
    plan = am.make_plan(night, sunset, am.not_sunny(code), [l["name"] for l in light_list()])
    plan["sunset_guessed"], plan["code"] = guess, code
    log.info("away: plan for %s: %d sessions, sunset %s%s", night, len(plan["sessions"]),
             time.strftime("%H:%M", time.localtime(sunset)), " (guessed)" if guess else "")
    return plan


async def _away_run(sessions, now, who="away"):
    """Switches whatever is due. True if anything changed."""
    lm, am = lights_mod(), away_mod()
    todo = am.due(sessions, now)
    hosts = {l["name"]: l["host"] for l in light_list()}
    loop = asyncio.get_running_loop()
    for i, act, left in todo:
        s = sessions[i]
        host = hosts.get(s["light"])
        if not host:
            continue
        off_after = left + 60 if act == "on" else None      # the relay's own backstop, a minute after the plan's off
        try:
            await loop.run_in_executor(None, lambda: lm.set_on(host, act == "on", off_after=off_after))
            log.info("lights: %s %s by %s (%s)", s["light"], act, who, s.get("why"))
        except lm.PlugError as e:
            s["error"] = str(e)
            log.warning("lights: %s %s by %s failed: %s", s["light"], act, who, e)
    return bool(todo)


async def _away_remind(d, now):
    pnow, src = _phone_now(d, now)
    day = pnow.date().isoformat()
    if d.get("reminded") == day or (pnow.hour, pnow.minute) < AWAY_REMIND or pnow.hour >= AWAY_REMIND_UNTIL:
        return False
    if now < (d.get("remind_retry") or 0):
        return False
    loop = asyncio.get_running_loop()
    r = (await loop.run_in_executor(None, reminder_today, pnow.date())) if ITIN_SOURCES else None
    if not r:
        d["reminded"] = day
        d["reminder_last"] = {"day": day, "at": now, "text": None, "why": "nothing on the sheet today"}
        return True
    body = "Reminder (%s %s %d): %s" % (pnow.strftime("%a"), pnow.strftime("%b"), pnow.day, r["text"])
    # BatBelt push first, once a day (an iMessage retry must not push again)
    pushed = d.get("pushed") == day
    if not pushed and push_ready():
        res = await push_all("RV reminder", r["text"])
        if res.get("sent"):
            d["pushed"], pushed = day, True
    if not TEXT_TO:
        d["reminded"] = day
        d["reminder_last"] = {"day": day, "at": now, "text": body, "sent": pushed, "pushed": pushed,
                              "why": None if pushed else "no recipient: TV_TEXT_TO is not set and no BatBelt push"}
        return True
    try:
        for to in TEXT_TO:
            await loop.run_in_executor(None, send_imessage, to, body)
    except RuntimeError as e:
        d["remind_retry"] = now + 600
        d["reminder_last"] = {"day": day, "at": now, "text": body, "why": "not sent: %s" % e}
        log.warning("away: reminder not sent: %s", e)
        return True
    d["reminded"], d["remind_retry"] = day, None
    d["reminder_last"] = {"day": day, "at": now, "text": body, "sent": True, "pushed": pushed, "clock": src}
    log.info("away: reminder texted to %d recipient(s)", len(TEXT_TO))
    return True


AWAY_MODES = ("auto", "home", "away")
AWAY_AUTO_ON_MI = 200           # AUTO: on when BatBelt is farther than this from the RV
AWAY_AUTO_OFF_MI = 5            # ... and off again within this; in between nothing changes
AWAY_AUTO_EVERY = 300           # seconds between checks when the phone has not reported anything new


def away_mode(d):
    m = d.get("mode")
    return m if m in AWAY_MODES else "auto"


async def _away_auto(d, now):
    """AUTO: returns None (nothing checked), "checked", ("on", miles) or ("off", miles); updates d. Move days count
    too (moves are under 200 mi; if the RV's position lags the phone, the next check-in near the new site switches
    it back off)."""
    ph = d.get("phone")
    last = d.get("auto_checked") or 0
    if away_mode(d) != "auto" or not ph or (now - last < AWAY_AUTO_EVERY and (ph.get("got") or 0) <= last):
        return None
    d["auto_checked"] = now
    loc = await current_location()
    mi = _km(loc, ph) * 0.621371
    d["auto_last"] = {"mi": round(mi, 1), "at": now, "phone_at": ph["at"], "rv": loc.get("label")}
    if not d.get("on") and mi > AWAY_AUTO_ON_MI:
        d.update(on=True, since=now, plan=None, by="auto")
        return ("on", mi)
    if d.get("on") and mi < AWAY_AUTO_OFF_MI:
        d.update(on=False, since=None, plan=None, by="auto")
        return ("off", mi)
    return "checked"


async def _away_lights_off():
    lm, loop = lights_mod(), asyncio.get_running_loop()
    for l in light_list():
        try:
            await loop.run_in_executor(None, lambda h=l["host"]: lm.set_on(h, False))
        except lm.PlugError as e:
            log.warning("away: %s not switched off: %s", l["name"], e)


async def away_tick():
    now = time.time()
    switched = None
    async with _away_lock():
        d = away_read()
        changed = False
        auto = await _away_auto(d, now)
        if auto:
            changed = True
            if isinstance(auto, tuple):
                switched = auto
                log.warning("away: AUTO switched %s, BatBelt %.0f mi from the RV", auto[0], auto[1])
        if d.get("on"):
            here = datetime.datetime.now()
            night = away_mod().night_of(here)
            plan = d.get("plan")
            if (not plan or plan.get("night") != night.isoformat()) and \
                    here >= datetime.datetime.combine(night, datetime.time(AWAY_PLAN_HOUR)):
                d["plan"] = plan = away_mod().late_start(await _away_plan(night), now)
                changed = True
            if plan:
                changed |= await _away_run(plan["sessions"], now)
            changed |= await _away_remind(d, now)
        if changed:
            away_write(d)
    if switched:
        if switched[0] == "off":
            _away["test"] = None
            await _away_lights_off()
        await push_all("Away mode %s" % switched[0],
                       ("Turned on automatically: BatBelt is %.0f mi from the RV." if switched[0] == "on" else
                        "Turned off automatically: BatBelt is back within %.0f mi of the RV.") % switched[1])
    t = _away["test"]
    if t:
        await _away_run(t["sessions"], now, "away test")
        if all(s.get("state") in ("done", "skipped") for s in t["sessions"]):
            _away["test"] = None


async def away_loop():
    while True:
        try:
            await away_tick()
        except asyncio.CancelledError:
            raise
        except Exception as e:
            log.warning("away: %s", e)
        await asyncio.sleep(2)


def _away_view(d):
    def hm(t):
        return time.strftime("%H:%M", time.localtime(t))
    labels = {l["name"]: l["label"] for l in light_list()}
    plan = d.get("plan") or {}
    # Every time on this page is RV time (the Mac's clock, which is the RV's), labelled with its zone; the phone's own
    # zone can differ when the user is away, which is when this page matters.
    tz = time.strftime("%Z", time.localtime(plan.get("sunset") or time.time()))
    rows = [{"light": labels.get(s["light"], s["light"]), "start": s["start"], "end": s["end"], "why": s.get("why"),
             "state": s.get("state"), "error": s.get("error"),
             "text": "%s-%s %s, %s" % (hm(s["start"]), hm(s["end"]), labels.get(s["light"], s["light"]), s.get("why"))}
            for s in plan.get("sessions") or []]
    pnow, src = _phone_now(d, time.time())
    return {"on": bool(d.get("on")), "mode": away_mode(d), "by": d.get("by"), "auto": d.get("auto_last"),
            "phone_at": (d.get("phone") or {}).get("at"), "auto_on_mi": AWAY_AUTO_ON_MI, "auto_off_mi": AWAY_AUTO_OFF_MI,
            "since": d.get("since"), "night": plan.get("night"), "sunset": plan.get("sunset"),
            "sunset_text": hm(plan["sunset"]) if plan.get("sunset") else None, "tz": tz, "late": plan.get("late"),
            "late_text": hm(plan["late"]["at"]) if plan.get("late") else None,
            "sunset_guessed": plan.get("sunset_guessed"), "not_sunny": plan.get("not_sunny"), "sessions": rows,
            "plan_at": AWAY_PLAN_HOUR, "reminder_last": d.get("reminder_last"), "test": bool(_away["test"]),
            "phone_time": pnow.strftime("%H:%M"), "phone_clock": src, "text_to": bool(TEXT_TO), "now": time.time()}


@app.get("/away")
async def away_get(who: Who = Depends(need("away"))):
    return _away_view(away_read())


@app.post("/away/{state}")
async def away_set(state: str = PathParam(..., pattern=r"^(auto|home|away|on|off|test)$"),
                   who: Who = Depends(need("away"))):
    """The mode: auto (by BatBelt's distance from the RV), home (always off), away (always on); on / off are the old
    names for away / home. Leaving Away switches every light off. test runs a two-minute sample of the plan."""
    if state == "test":
        _away["test"] = away_mod().test_plan(time.time(), [l["name"] for l in light_list()])
        log.info("away: light test by %s", who.name)
        return _away_view(away_read())
    mode = {"on": "away", "off": "home"}.get(state, state)
    async with _away_lock():
        d = away_read()
        was = bool(d.get("on"))
        d["mode"] = mode
        if mode == "away" and not was:
            d.update(on=True, since=time.time(), plan=None, by=who.name)
        elif mode == "home" and was:
            d.update(on=False, since=None, plan=None, by=who.name)
        elif mode == "auto":
            d["auto_checked"] = 0                       # decide on the next tick
        away_write(d)
    log.warning("away: mode %s by %s", mode, who.name)
    if was and mode == "home":
        _away["test"] = None
        await _away_lights_off()
    return _away_view(away_read())


@app.post("/phone/where")
async def phone_where(request: Request, who: Who = Depends(need("location"))):
    """BatBelt's check-in while it moves: {"lat", "lon", "at"[, "acc"]}. Feeds Away AUTO and the phone's time zone."""
    try:
        b = await request.json()
    except ValueError:
        raise HTTPException(400, "send JSON {lat, lon, at}")
    if not isinstance(b, dict) or _num(b.get("lat")) is None or _num(b.get("lon")) is None:
        raise HTTPException(400, "lat and lon are required")
    if (_num(b.get("acc")) or 0) > 5000:
        return {"ok": True, "used": False}
    await away_note_phone([b])
    return {"ok": True, "used": True}


# ---- push notifications to BatBelt (push.py) ----------------------------------------------------------------------
# BatBelt posts its device token to /push/register; pushes go through Apple, signed with the team's APNs key
# (APNS_KEY_ID, APNS_KEY_FILE, APNS_TEAM_ID in tv.env; the key file stays outside the repo). Devices: .run/push.json.
APNS_KEY_ID = os.environ.get("APNS_KEY_ID", "").strip()
APNS_KEY_FILE = os.path.expanduser(os.environ.get("APNS_KEY_FILE", "").strip()
                                   or ("~/.config/rv-tv/AuthKey_%s.p8" % APNS_KEY_ID if APNS_KEY_ID else ""))
APNS_TEAM_ID = os.environ.get("APNS_TEAM_ID", "4N5BQ5N43B").strip()
APNS_TOPIC = os.environ.get("APNS_TOPIC", "com.lowone.BatBelt").strip()
# apps that may register for pushes (each push goes out under the app's own bundle id; one team key signs them all)
APNS_TOPICS = {APNS_TOPIC, "com.lowone.GoatOverlord"} | {
    x.strip() for x in os.environ.get("TV_APNS_TOPICS", "").split(",") if x.strip()}
PUSH_FILE = RUN_DIR / "push.json"
JWT_MAX_AGE = 45 * 60           # Apple: renew within the hour, but not more than every 20 minutes
_jwt = {"jwt": None, "at": 0.0}


def push_mod():
    if str(BASE) not in sys.path:
        sys.path.insert(0, str(BASE))
    import push
    return push


def push_read():
    try:
        d = json.loads(PUSH_FILE.read_text())
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def push_write(d):
    PUSH_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = PUSH_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(d, indent=1))
    tmp.replace(PUSH_FILE)


def push_configured():
    return bool(APNS_KEY_ID and APNS_TEAM_ID and APNS_KEY_FILE and os.path.isfile(APNS_KEY_FILE))


def push_ready():
    return push_configured() and bool(push_read().get("devices"))


def _push_jwt(fresh=False):
    now = time.time()
    if fresh or not _jwt["jwt"] or now - _jwt["at"] > JWT_MAX_AGE:
        _jwt.update(jwt=push_mod().make_jwt(APNS_KEY_FILE, APNS_KEY_ID, APNS_TEAM_ID, now), at=now)
    return _jwt["jwt"]


def push_all_blocking(title, body, names=None):
    """Sends to every registered device (only those of the token names in `names`, if given). Returns {"sent": n, "failed": [reasons], "why": text or None}.
    Dead device tokens are forgotten; an expired provider token is renewed once."""
    pm = push_mod()
    if not push_configured():
        return {"sent": 0, "failed": [], "why": "push is not set up on the server (APNS_KEY_ID / key file)"}
    d = push_read()
    devs = d.get("devices") or {}
    if not devs:
        return {"sent": 0, "failed": [], "why": "no phone has registered yet: open BatBelt"}
    data = pm.payload(title, body)
    sent, failed = 0, []
    for dev, info in list(devs.items()):
        if names is not None and info.get("name") not in names:
            continue
        try:
            topic = info.get("topic") or APNS_TOPIC
            code, reason = pm.send(dev, data, _push_jwt(), topic, info.get("env", "sandbox"))
            if code == 403 and reason in ("ExpiredProviderToken", "InvalidProviderToken"):
                code, reason = pm.send(dev, data, _push_jwt(fresh=True), topic, info.get("env", "sandbox"))
        except pm.PushError as e:
            failed.append(str(e))
            continue
        if code == 200:
            sent += 1
        else:
            failed.append("%s %s" % (code, reason))
            if code == 410 or reason in pm.GONE:
                devs.pop(dev, None)
                log.warning("push: forgot a %s device (%s)", info.get("name"), reason)
    d["devices"] = devs
    d["last"] = {"at": time.time(), "title": title, "sent": sent, "failed": failed}
    push_write(d)
    log.info("push: %r sent to %d device(s)%s", title, sent, (", failed: %s" % failed) if failed else "")
    return {"sent": sent, "failed": failed, "why": None if sent else ("; ".join(failed) or "not sent")}


async def push_all(title, body, names=None):
    try:
        return await asyncio.get_running_loop().run_in_executor(None, push_all_blocking, title, body, names)
    except Exception as e:                              # never let a push break the caller (the Away reminder)
        log.warning("push: %s", e)
        return {"sent": 0, "failed": [str(e)], "why": str(e)}


# ---- car alerts: the car Pis post alerts to drive.low-ones.com (homelab drive/); this pushes each new one to BatBelt.
DRIVE_URL = os.environ.get("DRIVE_URL", "https://drive.low-ones.com").strip().rstrip("/")
DRIVE_TOKEN = os.environ.get("DRIVE_TOKEN", "").strip()          # a reader token: drive_api `token add rvtv-alerts`
CAR_ALERTS_FILE = RUN_DIR / "car_alerts.json"                    # {"after": last alert seq pushed}
CAR_ALERT_NAMES = ["batbelt"]                                    # push to the phones registered with these tokens
_car_alerts = {"task": None}


def car_alerts_fetch(after):
    req = urllib.request.Request("%s/v1/alerts?after=%d" % (DRIVE_URL, after),
                                 headers={"Authorization": "Bearer " + DRIVE_TOKEN, "User-Agent": "rv-tv"})
    with urllib.request.urlopen(req, timeout=15) as r:
        return json.loads(r.read())


async def car_alerts_tick(fetch=car_alerts_fetch, push=None):
    """One poll: pushes alerts newer than the saved cursor. The first poll ever only sets the cursor (no flood of
    old alerts). Returns the number pushed."""
    push = push or push_all
    try:
        state = json.loads(CAR_ALERTS_FILE.read_text())
    except (OSError, ValueError):
        state = None
    after = state.get("after", 0) if state else 0
    got = await asyncio.get_running_loop().run_in_executor(None, fetch, after)
    if state is None:
        CAR_ALERTS_FILE.write_text(json.dumps({"after": got.get("last", 0)}))
        return 0
    n = 0
    for a in got.get("alerts") or []:
        await push("%s alert" % (a.get("car") or "Car"), a.get("message") or a.get("rule") or "alert", names=CAR_ALERT_NAMES)
        after = max(after, int(a.get("seq") or 0))
        CAR_ALERTS_FILE.write_text(json.dumps({"after": after}))
        log.info("car alert pushed: %s %s", a.get("rule"), a.get("message"))
        n += 1
    return n


async def car_alerts_loop():
    while True:
        try:
            await car_alerts_tick()
        except asyncio.CancelledError:
            raise
        except Exception as e:                     # offline, server down: try again next round
            log.warning("car alerts: %s", e)
        await asyncio.sleep(20)


@app.post("/push/register")
async def push_register(request: Request, who: Who = Depends(need("location"))):
    """BatBelt / GoatOverlord: {"token": "<hex device token>", "env": "sandbox" | "production"[, "topic": bundle id]}."""
    try:
        b = await request.json()
    except ValueError:
        raise HTTPException(400, "send JSON {token, env}")
    tok, env = str((b or {}).get("token") or "").lower(), str((b or {}).get("env") or "sandbox")
    topic = str((b or {}).get("topic") or APNS_TOPIC)
    if not push_mod().DEVICE_RE.match(tok) or env not in push_mod().HOSTS:
        raise HTTPException(400, "token must be the hex device token and env sandbox or production")
    if topic not in APNS_TOPICS:
        raise HTTPException(400, "unknown app for pushes: %s" % topic[:60])
    d = push_read()
    devs = d.setdefault("devices", {})
    new = tok not in devs
    devs[tok] = {"env": env, "name": who.name, "at": time.time(), "topic": topic}
    push_write(d)
    if new:
        log.info("push: %s registered a %s device", who.name, env)
    return {"ok": True, "configured": push_configured()}


@app.get("/push")
async def push_status(who: Who = Depends(need("debug"))):
    d = push_read()
    return {"configured": push_configured(), "devices": [{"name": v.get("name"), "env": v.get("env"), "at": v.get("at"),
                                                          "app": v.get("topic") or APNS_TOPIC}
                                                         for v in (d.get("devices") or {}).values()],
            "last": d.get("last")}


@app.post("/push/test")
async def push_test(who: Who = Depends(need("display"))):
    res = await push_all("RV TV test", "Push notifications work. Sent by %s at %s." % (who.name, time.strftime("%H:%M")))
    return res


# ---- Starlink UPS: the CyberPower behind Starlink, read through an ESP32 NUT bridge (nut.py) ----------------------
# ups_loop reads it every UPS_POLL s for BatBoard and pushes "Park power lost" (on battery UPS_PUSH_AFTER s), "Starlink
# UPS low" and "Power back". Prep for move arms upswatch.py (a one-shot launchd job that outlives this service): once the
# pedestal breaker is cut it sends shutdown.stayoff, so Starlink goes dark for the drive. It stays off, also on shore
# power, until someone presses the UPS power button (the user's choice, 2026-12-16; see upswatch.py for why).
UPS_HOST = os.environ.get("TV_UPS_HOST", "").strip()
UPS_NAME = os.environ.get("TV_UPS_NAME", "ups").strip() or "ups"
UPS_PORT = int(os.environ.get("TV_UPS_PORT", "3493") or 3493)
UPS_USER = os.environ.get("TV_UPS_USER", "").strip()
UPS_PASSWORD = os.environ.get("TV_UPS_PASSWORD", "").strip()
UPS_POLL = 10.0
UPS_PUSH_AFTER = float(os.environ.get("TV_UPS_PUSH_AFTER", "60") or 60)       # s on battery before "Park power lost"
UPS_LOW_RUNTIME = float(os.environ.get("TV_UPS_LOW_RUNTIME", "600") or 600)   # s of runtime left = "Starlink UPS low"
UPS_MOVE_TRIGGER = float(os.environ.get("TV_UPS_MOVE_TRIGGER", "30") or 30)   # s on battery before the move power-down
UPS_DELAY_OFF = int(os.environ.get("TV_UPS_DELAY_OFF", "1") or 1)             # UPS: outlets off this many MINUTES after the command
UPS_ARM_HOURS = float(os.environ.get("TV_UPS_ARM_HOURS", "24") or 24)
UPS_VOLT_LOW = float(os.environ.get("TV_UPS_VOLT_LOW", "108") or 108)        # pedestal voltage warning limits; the UPS
UPS_VOLT_HIGH = float(os.environ.get("TV_UPS_VOLT_HIGH", "130") or 130)      # itself goes to battery at 100 / 139 V
UPS_VOLT_BAD_S, UPS_VOLT_OK_S = 120, 300                                     # out of range 2 min = push; 5 min back = clear
UPS_TEST_AT = os.environ.get("TV_UPS_TEST_AT", "14:15").strip()              # monthly quick battery test, local time
UPS_TEST_DAYS = float(os.environ.get("TV_UPS_TEST_DAYS", "30") or 30)
UPS_STALE_PUSH = float(os.environ.get("TV_UPS_STALE_PUSH", "600") or 600)   # s without a reading = "not reporting" push
UPS_TEST_WAIT = 120                                                          # s before reading the result
UPS_LOG_PORT = int(os.environ.get("TV_UPS_LOG_PORT", "5514") or 0)              # UDP syslog from the bridge; 0 = off
UPS_LOG_MAX = 40_000_000                                                      # bytes per stay, then one .1 copy (~8 weeks)
UPS_LOG_HOURLY = ("[DIAG] Stack free", "[DIAG] Heap:")                         # sent every minute; kept once an hour
UPS_LOG_QUIET = 24 * 3600                                                     # no line this long = "not arriving" in Check/Debug
UPS_JOB = "com.lowone.upswatch"
UPS_WATCH_FILE = RUN_DIR / "upswatch.json"
UPS_TEST_FILE = RUN_DIR / "ups_test.json"
_ups = {"vars": None, "at": 0.0, "error": None, "ob_since": None, "alerted": False, "low_alerted": False, "task": None,
        "volt_bad_since": None, "volt_ok_since": None, "volt_alerted": None, "down_since": None, "down_alerted": False}


_ups_log = {"transport": None, "ip": None, "ip_at": 0.0, "last_at": None, "dropped": 0, "error": None,
            "diag": None, "repeats": 0, "hourly": {}}
_DIAG = "[DIAG] UPS Info:"
_SYSLOG_PRI = re.compile(rb"^<\d{1,3}>")
_CTRL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")


def ups_log_file():
    """The open stay's bridge.log (the old single file when the stay folder cannot be made)."""
    try:
        return ups_stay_current()[0] / "bridge.log"
    except OSError:
        return RUN_DIR / "ups-bridge.log"


def ups_log_line(data, now):
    """One syslog datagram -> one log line: '<PRI>' dropped, control characters removed, at most 1000 characters,
    prefixed with neverland's time (the bridge's own clock may be unset)."""
    text = _CTRL.sub(" ", _SYSLOG_PRI.sub(b"", data.strip()).decode("utf-8", "replace")).strip()[:1000]
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(now)) + "  " + text


def ups_log_write(line):
    f = ups_log_file()
    try:
        f.parent.mkdir(parents=True, exist_ok=True)
        if f.exists() and f.stat().st_size > UPS_LOG_MAX:
            os.replace(f, f.with_name(f.name + ".1"))
        with open(f, "a", encoding="utf-8") as fh:
            fh.write(line + "\n")
    except OSError as e:
        _ups_log["error"] = str(e)[:120]


def ups_log_receive(data, addr, now=None):
    """Keeps only datagrams from the bridge's address (resolved from TV_UPS_HOST every few minutes)."""
    if not _ups_log["ip"] or addr[0] != _ups_log["ip"]:
        _ups_log["dropped"] += 1
        return False
    now = time.time() if now is None else now
    _ups_log["last_at"] = now
    line = ups_log_line(data, now)
    i = line.find(_DIAG)
    if i >= 0:                     # the bridge repeats this every 5 s: keep it only when the reading changes
        reading = line[i + len(_DIAG):].strip()
        if reading == _ups_log["diag"]:
            _ups_log["repeats"] += 1
            return True
        _ups_log["diag"] = reading
    for tag in UPS_LOG_HOURLY:     # the bridge's memory figures: enough once an hour
        if tag in line:
            if now - _ups_log["hourly"].get(tag, -1e18) < 3600:
                _ups_log["repeats"] += 1
                return True
            _ups_log["hourly"][tag] = now
    ups_log_write(line)
    return True


class UpsLogProtocol(asyncio.DatagramProtocol):
    def datagram_received(self, data, addr):
        ups_log_receive(data, addr)


async def ups_log_resolve(now):
    """Refresh the bridge's IP for the log filter; keeps the old one when DNS fails."""
    if now - _ups_log["ip_at"] < 300 and _ups_log["ip"]:
        return
    _ups_log["ip_at"] = now
    import socket
    try:
        _ups_log["ip"] = await asyncio.get_running_loop().run_in_executor(None, socket.gethostbyname, UPS_HOST)
    except OSError as e:
        log.warning("ups log: cannot resolve %s: %s", UPS_HOST, e)


async def ups_log_start():
    """Listen for the bridge's syslog on every interface (it is on the Starlink LAN, not Tailscale);
    only lines from the bridge's address are written."""
    if not (UPS_HOST and UPS_LOG_PORT):
        return
    await ups_log_resolve(time.time())
    try:
        tr, _ = await asyncio.get_running_loop().create_datagram_endpoint(UpsLogProtocol, local_addr=("0.0.0.0", UPS_LOG_PORT))
        _ups_log["transport"] = tr
        log.info("ups log: listening on udp %d for %s", UPS_LOG_PORT, _ups_log["ip"] or UPS_HOST)
    except OSError as e:
        _ups_log["error"] = str(e)[:120]
        log.warning("ups log: cannot listen on udp %d: %s", UPS_LOG_PORT, e)


def ups_log_tail(n=40):
    f = ups_log_file()
    try:
        with open(f, "rb") as fh:
            fh.seek(0, os.SEEK_END)
            start = max(0, fh.tell() - 300 * n)
            fh.seek(start)
            lines = fh.read().decode("utf-8", "replace").splitlines()
    except OSError:
        return []
    if start and lines:
        lines = lines[1:]                              # the first one is cut
    return lines[-n:]


def nut_mod():
    if str(BASE) not in sys.path:
        sys.path.insert(0, str(BASE))
    import nut
    return nut


def ups_creds():
    """The NUT login is set (tv.env still holding the CHANGE_ME placeholders counts as not set)."""
    return bool(UPS_USER and UPS_PASSWORD and "CHANGE_ME" not in (UPS_USER, UPS_PASSWORD))


def ups_watch(now=None):
    """The move power-down watcher's state: {"state": armed | fired | expired | error | cancelled, "until", ...};
    "armed" only while its process still runs and its time has not run out."""
    now = time.time() if now is None else now
    try:
        d = json.loads(UPS_WATCH_FILE.read_text())
    except (OSError, ValueError):
        return {"state": None}
    if d.get("state") == "armed":
        alive = True
        try:
            os.kill(int(d.get("pid") or 0), 0)
        except (OSError, ValueError):
            alive = False
        if not alive or now > float(d.get("until") or 0):
            d["state"] = "stopped"
    return d


def ups_view(now=None):
    """For BatBoard: None when no UPS is set up."""
    if not UPS_HOST:
        return None
    now = time.time() if now is None else now
    v, w = _ups["vars"] or {}, ups_watch(now)
    st = nut_mod().flags(v.get("ups.status"))
    def num(k):
        x = _num(v.get(k))
        return None if x is None else int(round(x))
    rt = num("battery.runtime")
    stale = not _ups["at"] or now - _ups["at"] > 3 * UPS_POLL + 5
    testing = ups_testing(now)
    vin = _num(v.get("input.voltage"))
    return {"status": " ".join(sorted(st)) or None, "on_battery": "OB" in st and not stale and not testing,
            "testing": testing, "input_v": None if vin is None or "OB" in st else round(vin),
            "volt_bad": vin is not None and "OB" not in st and not stale and not (UPS_VOLT_LOW <= vin <= UPS_VOLT_HIGH),
            "beeper": v.get("ups.beeper.status"),
            "low": ("LB" in st or (rt is not None and "OB" in st and rt <= UPS_LOW_RUNTIME)) and not stale,
            "charge": num("battery.charge"), "runtime_min": None if rt is None else rt // 60, "load": num("ups.load"),
            "stale": stale, "error": _ups["error"] if stale else None,
            "on_battery_for": int(now - _ups["ob_since"]) if _ups["ob_since"] and not stale else None,
            "move_armed": w.get("state") == "armed", "move_until": w.get("until") if w.get("state") == "armed" else None}


def ups_step(vars_, now, armed=False):
    """Advances the alert state with a fresh reading; returns the pushes to send [(title, body)].
    While the move power-down is armed the breaker is cut on purpose, so no outage pushes."""
    fl = nut_mod().flags((vars_ or {}).get("ups.status"))
    out = []
    charge, rt = _num((vars_ or {}).get("battery.charge")), _num((vars_ or {}).get("battery.runtime"))
    left = ("about %d min left" % (rt // 60)) if rt is not None else "runtime unknown"
    if "OB" in fl:
        _ups["ob_since"] = _ups["ob_since"] or now
        if armed or ups_testing(now):            # cut on purpose, or the battery self-test's few seconds on battery
            return out
        if not _ups["alerted"] and now - _ups["ob_since"] >= UPS_PUSH_AFTER:
            _ups["alerted"] = True
            out.append(("Park power lost", "Starlink is on battery: %s%%, %s." % (
                "?" if charge is None else int(charge), left)))
        if not _ups["low_alerted"] and ("LB" in fl or (rt is not None and rt <= UPS_LOW_RUNTIME)):
            _ups["low_alerted"] = True
            out.append(("Starlink UPS low", "On battery with %s. Starlink goes dark when it runs out." % left))
    elif "OL" in fl:
        if _ups["alerted"] and not armed:
            mins = max(1, int((now - _ups["ob_since"]) // 60))
            out.append(("Power back", "Park power is back after %d min. Starlink UPS charging (%s%%)." % (
                mins, "?" if charge is None else int(charge))))
        _ups.update(ob_since=None, alerted=False, low_alerted=False)
        out += ups_volt_step(_num((vars_ or {}).get("input.voltage")), now)
    return out


def ups_stale_step(error, now, armed=False):
    """The bridge itself: one push after UPS_STALE_PUSH s without a good reading, one when readings come back.
    `error` is None for a good reading. Quiet while the move power-down is armed (the bridge goes dark with the UPS).
    DATA-STALE = the bridge answers but has no UPS (its USB recovery gave up): RST fixes it. A restart from its
    web UI does not, since the firmware keeps its restart count across a software restart."""
    if error is None:
        out = []
        if _ups["down_alerted"]:
            mins = max(1, int((now - _ups["down_since"]) // 60))
            out.append(("Starlink UPS reporting again", "The UPS bridge is answering again after %d min." % mins))
        _ups.update(down_since=None, down_alerted=False)
        return out
    _ups["down_since"] = _ups["down_since"] or now
    if armed or _ups["down_alerted"] or now - _ups["down_since"] < UPS_STALE_PUSH:
        return []
    _ups["down_alerted"] = True
    mins = int((now - _ups["down_since"]) // 60)
    if "DATA-STALE" in error.upper():
        return [("Starlink UPS not reporting", "The bridge is on but has lost the UPS for %d min. "
                 "Press RST on the ESP32 at the UPS." % mins)]
    return [("Starlink UPS not reporting", "The UPS bridge has not answered for %d min (%s). "
             "Check that it has power and Wi-Fi; press RST on the ESP32 if it is lit." % (mins, error[:60]))]


def ups_volt_step(vin, now):
    """Pedestal voltage on park power: a push after UPS_VOLT_BAD_S out of range, and one when it has been back in range
    UPS_VOLT_OK_S. Ignores missing readings."""
    if vin is None or vin < 50:
        return []
    if vin < UPS_VOLT_LOW or vin > UPS_VOLT_HIGH:
        kind = "low" if vin < UPS_VOLT_LOW else "high"
        _ups["volt_ok_since"] = None
        _ups["volt_bad_since"] = _ups["volt_bad_since"] or now
        if not _ups["volt_alerted"] and now - _ups["volt_bad_since"] >= UPS_VOLT_BAD_S:
            _ups["volt_alerted"] = kind
            return [("Pedestal voltage %s: %d V" % (kind, round(vin)),
                     "Park power has been %s for %d min (normal %d-%d V). The UPS goes to battery at %s V." % (
                         "low" if kind == "low" else "high", UPS_VOLT_BAD_S // 60, UPS_VOLT_LOW, UPS_VOLT_HIGH,
                         "100" if kind == "low" else "139"))]
        return []
    _ups["volt_bad_since"] = None
    if _ups["volt_alerted"]:
        _ups["volt_ok_since"] = _ups["volt_ok_since"] or now
        if now - _ups["volt_ok_since"] >= UPS_VOLT_OK_S:
            _ups.update(volt_alerted=None, volt_ok_since=None)
            return [("Pedestal voltage normal again", "Park power is %d V." % round(vin))]
    return []


def ups_test_read():
    try:
        d = json.loads(UPS_TEST_FILE.read_text())
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def ups_test_write(d):
    RUN_DIR.mkdir(parents=True, exist_ok=True)
    tmp = UPS_TEST_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(d, indent=1))
    tmp.replace(UPS_TEST_FILE)


def ups_testing(now=None):
    now = time.time() if now is None else now
    return now < float(ups_test_read().get("pending_until") or 0)


def ups_test_due(vars_, now, armed=False):
    """The monthly quick test: due at UPS_TEST_AT (until 18:00) once UPS_TEST_DAYS have passed since the last one,
    only on park power, 95 %+ charged, not armed for a move, with a NUT login."""
    d = ups_test_read()
    if ups_testing(now) or armed or not ups_creds():
        return False
    fl = nut_mod().flags((vars_ or {}).get("ups.status"))
    if "OL" not in fl or "OB" in fl or (_num((vars_ or {}).get("battery.charge")) or 0) < 95:
        return False
    if now - float(d.get("last_run") or 0) < (UPS_TEST_DAYS - 0.5) * 86400:
        return False
    try:
        hh, mm = (int(x) for x in UPS_TEST_AT.split(":"))
    except ValueError:
        hh, mm = 14, 15
    lt = time.localtime(now)
    return (hh, mm) <= (lt.tm_hour, lt.tm_min) and lt.tm_hour < 18


def ups_test_start(now, by="schedule"):
    """Blocking. Sends test.battery.start.quick. Returns None or why not."""
    if not ups_creds():
        return "No NUT login in tv.env (TV_UPS_USER / TV_UPS_PASSWORD)."
    try:
        nut_mod().command(UPS_HOST, "test.battery.start.quick", UPS_USER, UPS_PASSWORD, UPS_NAME, UPS_PORT)
    except Exception as e:
        return "The UPS refused the test: %s" % str(e)[:100]
    d = ups_test_read()
    d.update(last_run=now, pending_until=now + UPS_TEST_WAIT, by=by, result=None, result_at=None)
    ups_test_write(d)
    log.info("ups: quick battery test started (%s)", by)
    return None


def ups_test_check(vars_, now):
    """After UPS_TEST_WAIT: stores the UPS's result; a push only when it did not pass."""
    d = ups_test_read()
    if not d.get("pending_until") or d.get("result_at") or now < float(d["pending_until"]):
        return []
    res = str((vars_ or {}).get("ups.test.result") or "unknown")
    if "progress" in res.lower() and now < float(d["pending_until"]) + 180:
        return []                                   # still running: look again next poll
    d.update(result=res, result_at=now, pending_until=0)
    ups_test_write(d)
    log.info("ups: battery test result: %s", res)
    ups_stay_event("test", now, result=res[:80], by=d.get("by"))
    low = res.lower()
    if any(w in low for w in ("error", "warning", "fail", "abort")):
        return [("UPS battery test failed", "The Starlink UPS reports \"%s\". The battery may need replacing soon." % res)]
    return []


# ---- UPS stays: everything the UPS saw during one RV stay, for Check/Debug > UPS stay report ----------------------
# A stay runs from one real Prep for move to the next (a second prep within UPS_STAY_MIN keeps the same stay). Each has
# a folder in .run/ups-stays: meta.json, readings.csv (one UPS reading a minute), events.jsonl (park power lost/back,
# bridge silent/back, battery tests) and bridge.log (the ESP32's syslog). A closed stay's files are gzipped; the
# newest UPS_STAY_KEEP closed stays are kept.
UPS_STAY_KEEP = 12
UPS_STAY_MIN = 6 * 3600          # a stay younger than this is not split by another prep
UPS_STAY_PLACE_AFTER = 3 * 3600  # the place is read this long after the stay starts (the RV has arrived by then)
UPS_STAY_SAMPLE = 60
UPS_STAY_FILES = ("readings.csv", "events.jsonl", "bridge.log", "bridge.log.1")
UPS_READING_COLS = ("t", "status", "input_v", "load", "watts", "charge", "runtime", "batt_v")
_stay = {"id": None, "meta": None, "last_sample": 0.0}
_stay_lock = threading.Lock()


def ups_stays_dir():
    return RUN_DIR / "ups-stays"


def _stay_meta_write(sdir, meta):
    tmp = sdir / "meta.json.tmp"
    tmp.write_text(json.dumps(meta, indent=1))
    tmp.replace(sdir / "meta.json")


def _stay_meta_read(sdir):
    try:
        d = json.loads((sdir / "meta.json").read_text())
        return d if isinstance(d, dict) else None
    except (OSError, ValueError):
        return None


def ups_stay_current(now=None):
    """(folder, meta) of the open stay, starting one (and moving an old ups-bridge.log into it) when there is none."""
    with _stay_lock:
        root = ups_stays_dir()
        if _stay["id"]:
            sdir = root / _stay["id"]
            if sdir.is_dir():
                return sdir, _stay["meta"]
        cur = None
        try:
            cur = (root / "current").read_text().strip() or None
        except OSError:
            pass
        meta = _stay_meta_read(root / cur) if cur else None
        if not meta or meta.get("end"):
            return _stay_open_locked(time.time() if now is None else now, "first")
        _stay.update(id=cur, meta=meta)
        return root / cur, meta


def _stay_open_locked(now, why):
    root = ups_stays_dir()
    sid = time.strftime("%Y-%m-%d-%H%M", time.localtime(now))
    n = 2
    while (root / sid).exists():
        sid = time.strftime("%Y-%m-%d-%H%M", time.localtime(now)) + "-%d" % n
        n += 1
    sdir = root / sid
    sdir.mkdir(parents=True)
    meta = {"id": sid, "start": now, "end": None, "place": None, "started_by": why, "ob": None, "down": None}
    if why == "first":                       # the log from before stays existed
        old = RUN_DIR / "ups-bridge.log"
        parts = [p for p in (old.with_name(old.name + ".1"), old) if p.exists()]
        if parts:
            with open(sdir / "bridge.log", "ab") as out:
                for p in parts:
                    out.write(p.read_bytes())
            for p in parts:
                p.unlink()
    _stay_meta_write(sdir, meta)
    (root / "current.tmp").write_text(sid)
    (root / "current.tmp").replace(root / "current")
    _stay.update(id=sid, meta=meta, last_sample=0.0)
    _stay_event_locked(sdir, now, "stay_start", by=why)
    log.info("ups: stay %s started (%s)", sid, why)
    return sdir, meta


def _stay_event_locked(sdir, now, kind, **kw):
    try:
        with open(sdir / "events.jsonl", "a", encoding="utf-8") as fh:
            fh.write(json.dumps(dict(t=round(now, 1), kind=kind, **kw)) + "\n")
    except OSError as e:
        log.warning("ups: stay event not written: %s", e)


def ups_stay_event(kind, now=None, **kw):
    try:
        now = time.time() if now is None else now
        sdir, _meta = ups_stay_current(now)
        with _stay_lock:
            _stay_event_locked(sdir, now, kind, **kw)
    except OSError as e:
        log.warning("ups: stay event not written: %s", e)


def ups_stay_new(now=None, why="prep"):
    """Blocking. Closes the open stay and starts the next one (Prep for move). Returns the new stay id, or None when
    the open stay is younger than UPS_STAY_MIN (a second prep for the same move)."""
    now = time.time() if now is None else now
    sdir, meta = ups_stay_current(now)
    if now - float(meta["start"]) < UPS_STAY_MIN:
        ups_stay_event("prep_again", now)
        return None
    with _stay_lock:
        _stay_event_locked(sdir, now, "stay_end", by=why)
        meta["end"] = now
        _stay_meta_write(sdir, meta)
        _stay.update(id=None, meta=None)
        _stay_open_locked(now, why)
    ups_stay_pack(sdir)
    ups_stay_prune()
    return _stay["id"]


def ups_stay_pack(sdir):
    """gzips a closed stay's files (about a tenth of the size)."""
    import gzip
    for name in UPS_STAY_FILES:
        p = sdir / name
        if not p.exists():
            continue
        try:
            with open(p, "rb") as src, gzip.open(str(p) + ".gz", "wb") as dst:
                shutil.copyfileobj(src, dst)
            p.unlink()
        except OSError as e:
            log.warning("ups: cannot pack %s: %s", p, e)


def ups_stay_prune():
    closed = [s for s in ups_stay_list() if s["end"]]
    for s in closed[UPS_STAY_KEEP:]:
        shutil.rmtree(ups_stays_dir() / s["id"], ignore_errors=True)


def ups_stay_list():
    """Every stay, newest first: [{"id", "start", "end", "place"}]."""
    out = []
    try:
        dirs = [p for p in ups_stays_dir().iterdir() if p.is_dir()]
    except OSError:
        return out
    for p in dirs:
        m = _stay_meta_read(p)
        if m:
            out.append({"id": p.name, "start": m.get("start"), "end": m.get("end"), "place": m.get("place")})
    return sorted(out, key=lambda s: -float(s["start"] or 0))


def ups_stay_record(vars_, error, now, armed=False, testing=False, place=None):
    """Blocking. Called with every poll: events for park power lost/back and the bridge going silent/back, and one
    reading a minute in readings.csv. `place` is the RV's place label, stored once the stay is old enough."""
    sdir, meta = ups_stay_current(now)
    with _stay_lock:
        changed = False
        if error is not None:
            if not meta.get("down"):
                meta["down"] = now
                _stay_event_locked(sdir, now, "bridge_down", error=str(error)[:120])
                changed = True
        else:
            if meta.get("down"):
                _stay_event_locked(sdir, now, "bridge_up", since=meta["down"], secs=round(now - meta["down"]))
                meta["down"] = None
                changed = True
            fl = nut_mod().flags((vars_ or {}).get("ups.status"))
            charge = _num((vars_ or {}).get("battery.charge"))
            ob = meta.get("ob")
            if "OB" in fl:
                if not ob:
                    meta["ob"] = ob = {"t": now, "armed": bool(armed), "test": bool(testing), "min_charge": charge}
                    _stay_event_locked(sdir, now, "ob_start", armed=bool(armed), test=bool(testing), charge=charge)
                    changed = True
                elif charge is not None and (ob.get("min_charge") is None or charge < ob["min_charge"]):
                    ob["min_charge"] = charge
                    changed = True
            elif ob and "OL" in fl:
                _stay_event_locked(sdir, now, "ob_end", since=ob["t"], secs=round(now - ob["t"]), armed=ob.get("armed"),
                                   test=ob.get("test"), min_charge=ob.get("min_charge"))
                meta["ob"] = None
                changed = True
            if now - _stay["last_sample"] >= UPS_STAY_SAMPLE - 1:
                _stay["last_sample"] = now
                v = vars_ or {}
                row = [str(int(now)), " ".join(sorted(fl))] + [
                    "" if _num(v.get(k)) is None else ("%g" % round(_num(v.get(k)), 1))
                    for k in ("input.voltage", "ups.load", "ups.realpower", "battery.charge", "battery.runtime", "battery.voltage")]
                new = not (sdir / "readings.csv").exists()
                with open(sdir / "readings.csv", "a", encoding="utf-8") as fh:
                    if new:
                        fh.write(",".join(UPS_READING_COLS) + "\n")
                    fh.write(",".join(row) + "\n")
        if place and not meta.get("place") and now - float(meta["start"]) >= UPS_STAY_PLACE_AFTER:
            meta["place"] = str(place)[:80]
            changed = True
        if changed:
            _stay_meta_write(sdir, meta)


def _stay_open_file(sdir, name):
    import gzip
    p = sdir / name
    if p.exists():
        return open(p, "rt", encoding="utf-8", errors="replace")
    if (sdir / (name + ".gz")).exists():
        return gzip.open(str(p) + ".gz", "rt", encoding="utf-8", errors="replace")
    return None


def _fmt_dur(secs):
    secs = int(max(0, secs))
    if secs < 60:
        return "%d s" % secs
    if secs < 3600:
        return "%d min" % (secs // 60)
    if secs < 86400:
        return "%d h %d min" % (secs // 3600, secs % 3600 // 60)
    return "%d d %d h" % (secs // 86400, secs % 86400 // 3600)


def _fmt_when(t):
    lt = time.localtime(t)
    return time.strftime("%a %-m/%-d %-I:%M %p", lt).replace("AM", "am").replace("PM", "pm")


def ups_stay_summary(sid=None, now=None):
    """Blocking. The report for one stay (the open one by default): {"id", "title", "lines"} or None."""
    now = time.time() if now is None else now
    if sid is None:
        sdir, meta = ups_stay_current(now)
    else:
        if not re.fullmatch(r"[0-9A-Za-z-]{1,40}", sid or ""):
            return None
        sdir = ups_stays_dir() / sid
        meta = _stay_meta_read(sdir)
        if not meta:
            return None
    start, end = float(meta["start"]), meta.get("end")
    stop = float(end) if end else now
    events = []
    fh = _stay_open_file(sdir, "events.jsonl")
    if fh:
        with fh:
            for ln in fh:
                try:
                    events.append(json.loads(ln))
                except ValueError:
                    pass
    rows = []
    fh = _stay_open_file(sdir, "readings.csv")
    if fh:
        with fh:
            for r in csv.DictReader(fh):
                rows.append(r)
    def f(r, k):
        try:
            return float(r.get(k) or "")
        except ValueError:
            return None
    nights = (datetime.date.fromtimestamp(stop) - datetime.date.fromtimestamp(start)).days
    place = meta.get("place") or "place not known yet"
    title = "%s: %s to %s" % (place, _fmt_when(start), _fmt_when(stop) if end else "now")
    L = ["%s, %d night%s%s." % (_fmt_dur(stop - start), nights, "" if nights == 1 else "s", "" if end else " so far")]
    # park power
    outs, moves, tests = [], [], []
    for e in events:
        if e.get("kind") == "ob_end":
            (moves if e.get("armed") else tests if e.get("test") else outs).append(e)
    ob = meta.get("ob") if not end else None
    if ob and not ob.get("armed") and not ob.get("test"):
        outs.append({"since": ob["t"], "secs": now - ob["t"], "min_charge": ob.get("min_charge"), "open": True})
    if outs:
        tot = sum(e["secs"] for e in outs)
        longest = max(outs, key=lambda e: e["secs"])
        mc = [e["min_charge"] for e in outs if e.get("min_charge") is not None]
        L.append("Park power lost %d time%s, %s in all; longest %s (%s)%s." % (
            len(outs), "" if len(outs) == 1 else "s", _fmt_dur(tot), _fmt_dur(longest["secs"]), _fmt_when(longest["since"]),
            ("; battery down to %d%%" % min(mc)) if mc else ""))
        for e in outs[-8:]:
            L.append("  %s: %s%s" % (_fmt_when(e["since"]), _fmt_dur(e["secs"]), " (still on battery)" if e.get("open") else ""))
    else:
        L.append("Park power never lost.")
    for e in moves:
        L.append("Move power-down: %s, %s on battery." % (_fmt_when(e["since"]), _fmt_dur(e["secs"])))
    # pedestal volts, Starlink power
    ol = [r for r in rows if "OL" in (r.get("status") or "").split() and "OB" not in (r.get("status") or "").split()]
    vs = sorted(v for v in (f(r, "input_v") for r in ol) if v is not None and v >= 50)
    if vs:
        bad = sum(1 for v in vs if not (UPS_VOLT_LOW <= v <= UPS_VOLT_HIGH))
        L.append("Pedestal: %d-%d V, typical %d V%s." % (round(vs[0]), round(vs[-1]), round(vs[len(vs) // 2]),
                 (", outside %d-%d V for about %s" % (UPS_VOLT_LOW, UPS_VOLT_HIGH, _fmt_dur(bad * UPS_STAY_SAMPLE))) if bad
                 else ", always in range"))
    ws = [w for w in (f(r, "watts") for r in rows) if w is not None]
    if ws:
        L.append("Starlink draw: average %d W, peak %d W." % (round(sum(ws) / len(ws)), round(max(ws))))
    for e in events:
        if e.get("kind") == "test":
            L.append("Battery test %s: %s." % (_fmt_when(e["t"]), e.get("result") or "?"))
    # the bridge
    gaps = [e for e in events if e.get("kind") == "bridge_up"]
    if meta.get("down") and not end:
        gaps.append({"since": meta["down"], "secs": now - meta["down"], "open": True})
    if gaps:
        L.append("Bridge silent %d time%s, %s in all%s." % (len(gaps), "" if len(gaps) == 1 else "s",
                 _fmt_dur(sum(g["secs"] for g in gaps)), "; not answering now" if any(g.get("open") for g in gaps) else ""))
    else:
        L.append("Bridge answered the whole time.")
    # one line a day
    days = {}
    for r in rows:
        t = f(r, "t")
        if t is None:
            continue
        d = days.setdefault(datetime.date.fromtimestamp(t), {"v": [], "w": [], "out": 0, "secs": 0})
        v, w = f(r, "input_v"), f(r, "watts")
        if r in ol and v is not None and v >= 50:
            d["v"].append(v)
        if w is not None:
            d["w"].append(w)
    for e in outs:
        d = days.setdefault(datetime.date.fromtimestamp(e["since"]), {"v": [], "w": [], "out": 0, "secs": 0})
        d["out"] += 1
        d["secs"] += e["secs"]
    if days:
        L.append("")
        L.append("By day:")
        for day in sorted(days):
            d = days[day]
            bits = [day.strftime("%a %-m/%-d")]
            bits.append(("%d-%d V" % (round(min(d["v"])), round(max(d["v"])))) if d["v"] else "no volts")
            if d["w"]:
                bits.append("peak %d W" % round(max(d["w"])))
            bits.append(("%d outage%s %s" % (d["out"], "" if d["out"] == 1 else "s", _fmt_dur(d["secs"]))) if d["out"] else "no outages")
            L.append("  " + " · ".join(bits))
    return {"id": meta["id"], "title": title, "lines": L, "current": not end}


async def ups_stay_poll(v, error, now, armed=False):
    """Records the poll in the open stay; never lets the record break the poll."""
    try:
        place, m = None, _stay.get("meta")
        if m and not m.get("place") and now - float(m["start"]) >= UPS_STAY_PLACE_AFTER:   # once per stay
            try:
                place = (await current_location()).get("label")
            except Exception:
                place = None
        testing = ups_testing(now)
        await asyncio.get_running_loop().run_in_executor(None, lambda: ups_stay_record(v, error, now, armed, testing, place))
    except Exception as e:
        log.warning("ups: stay record failed: %s", e)


async def ups_poll_once():
    loop = asyncio.get_running_loop()
    if _ups_log["transport"]:
        await ups_log_resolve(time.time())
    try:
        v = await loop.run_in_executor(None, lambda: nut_mod().read_vars(UPS_HOST, UPS_NAME, UPS_PORT))
    except Exception as e:
        if not _ups["error"]:
            log.warning("ups: %s", e)
        _ups["error"] = str(e)[:120] or type(e).__name__
        now = time.time()
        await ups_stay_poll(None, _ups["error"], now)
        for title, body in ups_stale_step(_ups["error"], now, armed=ups_watch(now).get("state") == "armed"):
            log.info("ups: %s: %s", title, body)
            await push_all(title, body)
        return
    if _ups["error"]:
        log.info("ups: answering again")
    now = time.time()
    _ups.update(vars=v, at=now, error=None)
    armed = ups_watch(now).get("state") == "armed"
    await ups_stay_poll(v, None, now, armed)
    pushes = ups_stale_step(None, now, armed) + ups_step(v, now, armed=armed) + ups_test_check(v, now)
    if ups_test_due(v, now, armed):
        why = await loop.run_in_executor(None, ups_test_start, now)
        if why:
            log.warning("ups: monthly test not started: %s", why)
            d = ups_test_read()
            d.update(last_run=now, result=why, result_at=now, pending_until=0)   # try again next month, not every poll
            ups_test_write(d)
    for title, body in pushes:
        log.info("ups: %s: %s", title, body)
        await push_all(title, body)


async def ups_loop():
    while True:
        try:
            await ups_poll_once()
        except asyncio.CancelledError:
            raise
        except Exception as e:
            log.warning("ups: %s", e)
        await asyncio.sleep(UPS_POLL)


def ups_arm(now=None):
    """Blocking. Starts upswatch.py as a one-shot launchd job. Returns None when armed, else why not (for the prep
    report)."""
    if not UPS_HOST:
        return "No TV_UPS_HOST: Starlink will not be switched off for the move."
    if not ups_creds():
        return "Starlink UPS: set TV_UPS_USER and TV_UPS_PASSWORD in tv.env (the bridge's NUT login) to switch it off for the move."
    now = time.time() if now is None else now
    plan = {"host": UPS_HOST, "ups": UPS_NAME, "user": UPS_USER, "password": UPS_PASSWORD, "port": UPS_PORT,
            "until": now + UPS_ARM_HOURS * 3600, "trigger_s": UPS_MOVE_TRIGGER, "delay_off": UPS_DELAY_OFF,
            "job": UPS_JOB,
            "push": {"key_file": APNS_KEY_FILE, "key_id": APNS_KEY_ID, "team_id": APNS_TEAM_ID, "topic": APNS_TOPIC}
            if push_configured() else {}}
    RUN_DIR.mkdir(parents=True, exist_ok=True)
    plan_file = RUN_DIR / "upswatch-plan.json"          # holds the NUT password: 0600; deleted when done or cancelled
    fd = os.open(str(plan_file), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(plan, f)
    try:
        how = oneshot_job(UPS_JOB, [sys.executable, str(BASE / "upswatch.py"), "--plan", str(plan_file)],
                          str(RUN_DIR / "upswatch.log"), restart=True)
    except Exception as e:
        return "Starlink UPS power-down not armed: %s" % str(e)[:100]
    log.info("ups: move power-down armed (%s) for %g h", how, UPS_ARM_HOURS)
    return None


def ups_disarm():
    """Blocking. Stops the watcher and marks it cancelled."""
    subprocess.run(["launchctl", "bootout", "gui/%d/%s" % (os.getuid(), UPS_JOB)], capture_output=True, timeout=15)
    d = ups_watch()
    pid = d.get("pid")
    if d.get("state") in ("armed",) and pid:
        try:
            os.kill(int(pid), signal.SIGTERM)          # the detached case (no launchd job)
        except (OSError, ValueError):
            pass
    try:
        (RUN_DIR / "upswatch-plan.json").unlink()
    except OSError:
        pass
    if d.get("state"):
        d.update(state="cancelled", cancelled_at=time.time())
        UPS_WATCH_FILE.write_text(json.dumps(d, indent=1))


@app.get("/ups")
async def ups_get(who: Who = Depends(need(("ups_beeper", "debug")))):
    return {"configured": bool(UPS_HOST), "login_set": ups_creds(), "host": UPS_HOST, "view": ups_view(),
            "watch": {k: v for k, v in ups_watch().items() if k in ("state", "until", "armed_at", "fired_at", "note")},
            "test": {k: v for k, v in ups_test_read().items() if k in ("last_run", "result", "result_at", "by")},
            "test_at": UPS_TEST_AT, "volt_range": [UPS_VOLT_LOW, UPS_VOLT_HIGH], "now": time.time()}


@app.get("/ups/log")
async def ups_log_get(n: int = Query(40, ge=1, le=500), who: Who = Depends(need("debug"))):
    """Check/Debug > UPS bridge log: the last lines the ESP32 sent by syslog."""
    now = time.time()
    last = _ups_log["last_at"]
    if last is None:
        try:
            last = ups_log_file().stat().st_mtime
        except OSError:
            last = None
    return {"listening": bool(_ups_log["transport"]), "port": UPS_LOG_PORT, "bridge_ip": _ups_log["ip"],
            "last_at": last, "quiet": last is None or now - last > UPS_LOG_QUIET, "dropped": _ups_log["dropped"],
            "error": _ups_log["error"], "lines": ups_log_tail(n), "now": now}


@app.get("/ups/stays")
async def ups_stays_get(id: str = Query(None, max_length=40), who: Who = Depends(need("debug"))):
    """Check/Debug > UPS stay report: one stay's summary (the open one by default) and the list of stays."""
    if not UPS_HOST:
        raise HTTPException(404, "No Starlink UPS is set up (TV_UPS_HOST).")
    loop = asyncio.get_running_loop()
    rep = await loop.run_in_executor(None, ups_stay_summary, id)
    if rep is None:
        raise HTTPException(404, "No such stay.")
    stays = await loop.run_in_executor(None, ups_stay_list)
    return {"report": rep, "stays": [{"id": x["id"], "place": x["place"], "start": x["start"], "end": x["end"],
                                      "label": "%s, from %s" % (x["place"] or "place not known yet",
                                                                time.strftime("%-m/%-d", time.localtime(x["start"])))}
                                     for x in stays]}


@app.post("/ups/arm")
async def ups_arm_route(who: Who = Depends(need("display"))):
    """Arms the move power-down without the rest of the prep (to test it: arm, unplug the UPS from the wall, watch
    Starlink go dark about 1.5 min later, plug it back in, press the UPS power button)."""
    why = await asyncio.get_running_loop().run_in_executor(None, ups_arm)
    if why:
        raise HTTPException(409, why)
    log.info("%s: armed the Starlink UPS power-down", who.name)
    return await ups_get(who)


@app.post("/ups/test")
async def ups_test_route(who: Who = Depends(need("display"))):
    """A quick battery test now (about 10 s on battery); the result shows in Tools about 2 minutes later."""
    v = _ups["vars"] or {}
    fl = nut_mod().flags(v.get("ups.status"))
    if "OL" not in fl or "OB" in fl:
        raise HTTPException(409, "Only on park power.")
    if ups_testing():
        raise HTTPException(409, "A test is already running.")
    why = await asyncio.get_running_loop().run_in_executor(None, ups_test_start, time.time(), who.name)
    if why:
        raise HTTPException(409, why)
    return await ups_get(who)


@app.post("/ups/beeper/{state}")
async def ups_beeper(state: str = PathParam(..., pattern=r"^(on|off)$"), who: Who = Depends(need("ups_beeper"))):
    if not ups_creds():
        raise HTTPException(409, "No NUT login in tv.env (TV_UPS_USER / TV_UPS_PASSWORD).")
    cmd = "beeper.enable" if state == "on" else "beeper.disable"
    try:
        await asyncio.get_running_loop().run_in_executor(
            None, lambda: nut_mod().command(UPS_HOST, cmd, UPS_USER, UPS_PASSWORD, UPS_NAME, UPS_PORT))
    except Exception as e:
        raise HTTPException(502, "The UPS refused: %s" % str(e)[:100])
    log.info("%s: UPS beeper %s", who.name, state)
    await ups_poll_once()                            # show the new state right away
    return await ups_get(who)


@app.post("/ups/disarm")
async def ups_disarm_route(who: Who = Depends(need("display"))):
    await asyncio.get_running_loop().run_in_executor(None, ups_disarm)
    log.info("%s: cancelled the Starlink UPS power-down", who.name)
    return await ups_get(who)


@app.get("/tools/cams")
async def cams_check(who: Who = Depends(need("debug"))):
    """Check/Debug > Check cameras: asks go2rtc for one frame of each live camera's sub stream. A 200 with an empty
    body means go2rtc has no video from it; on 2026-11-15 that was ONVIF switched off in the camera app."""
    if not CAMS_LIVE:
        raise HTTPException(400, "No cameras set up: TV_CAMS_LIVE is empty.")
    loop = asyncio.get_running_loop()

    def one(c):
        url = "%s/api/frame.jpeg?src=%s" % (GO2RTC_URL, urllib.parse.quote(c + "_sub"))
        try:
            with urllib.request.urlopen(url, timeout=12) as r:
                return len(r.read(2_000_000)) > 0, None
        except urllib.error.HTTPError as e:
            return False, "HTTP %s" % e.code
        except (OSError, urllib.error.URLError) as e:
            return False, str(getattr(e, "reason", None) or e)
    res = await asyncio.gather(*(loop.run_in_executor(None, one, c) for c in CAMS_LIVE))
    label = dict(CAMS)
    lines, bad = [], []
    for c, (ok, err) in zip(CAMS_LIVE, res):
        lines.append("%s: %s" % (label.get(c, c), "video ok" if ok else "NO VIDEO" + (" (%s)" % err if err else "")))
        if not ok:
            bad.append(label.get(c, c))
    if bad:
        lines.append("\u25b2 No video from %s. ONVIF may be off in the camera app: turn it on there first." % ", ".join(bad))
    return {"result": "warn" if bad else "ok", "bad": bad, "lines": lines}


class FreshStatic(StaticFiles):
    """Display files are revalidated on every load (cheap: the ETag answers 304), so a changed widget
    reaches the kiosk at once instead of whenever Chrome decides its cached copy has expired."""
    async def get_response(self, path, scope):
        resp = await super().get_response(path, scope)
        resp.headers["Cache-Control"] = "no-cache"
        return resp


if DISPLAY_DIR.is_dir():
    app.mount("/display/static", FreshStatic(directory=str(DISPLAY_DIR)), name="display-static")


GUEST_PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>RV TV</title>
<link rel="icon" href="/favicon.ico" sizes="any">
<link rel="icon" type="image/png" href="/display/static/icons/icon-32.png" sizes="32x32">
<link rel="apple-touch-icon" href="/apple-touch-icon.png">
<meta name="theme-color" content="#0f121a">
<style>
:root{color-scheme:light dark;--bg:#f4f4f6;--fg:#111;--card:#fff;--line:#d0d0d6;--acc:#2a5bd7}
@media (prefers-color-scheme:dark){:root{--bg:#111;--fg:#eee;--card:#1e1e22;--line:#3a3a42;--acc:#6b93ff}}
*{box-sizing:border-box}
body{margin:0;padding:16px;background:var(--bg);color:var(--fg);font:17px system-ui,sans-serif;max-width:480px;margin-inline:auto}
h1{font-size:20px;margin:4px 0 12px}
#st{padding:10px 12px;border:1px solid var(--line);border-radius:10px;background:var(--card);margin-bottom:12px;min-height:44px}
.grid{display:grid;grid-template-columns:1fr 1fr;gap:10px;margin-bottom:10px}
button{padding:18px 8px;font:inherit;font-weight:600;border-radius:12px;border:1px solid var(--line);background:var(--card);color:var(--fg)}
button:active{background:var(--acc);color:#fff}
button.on{border-color:var(--acc)}
button.lit{background:#f5c400;border-color:#f5c400;color:#111}
button.gone{opacity:.5}
button:disabled{opacity:.5}
[hidden]{display:none!important}
form{display:flex;gap:8px;margin-bottom:10px}
input{flex:1;min-width:0;padding:12px;font:inherit;border-radius:12px;border:1px solid var(--line);background:var(--card);color:var(--fg)}
form button{padding:12px 14px}
.note{font-size:14px;opacity:.7;margin:0 0 10px}
.wide{grid-column:1/-1}
#picam-img{display:block;width:100%;height:auto;border-radius:12px;border:1px solid var(--line);margin-bottom:10px;cursor:pointer}
#picam-img.busy{opacity:.5}
.bb{grid-column:1/-1;padding:10px 14px 4px;border-radius:12px;border:1px solid var(--acc);background:var(--card);color:var(--fg);cursor:pointer;user-select:none;-webkit-user-select:none;-webkit-tap-highlight-color:transparent}
.bb.down{background:var(--acc);color:#fff}
.bb-h{display:flex;justify-content:space-between;align-items:baseline;font-size:14px;font-weight:600}
.bb-h span+span{font-weight:500;opacity:.8}
.bb-s{margin-top:2px;cursor:default}
.bb input{display:block;width:100%;flex:none;height:28px;margin:0;padding:0;border:0;border-radius:0;background:transparent;-webkit-appearance:none;appearance:none}
.bb input::-webkit-slider-runnable-track{height:4px;border-radius:2px;background:var(--line)}
.bb input::-webkit-slider-thumb{-webkit-appearance:none;box-sizing:border-box;width:24px;height:24px;margin-top:-10px;border-radius:50%;border:2px solid var(--card);background:var(--acc)}
.bb input::-moz-range-track{height:4px;border-radius:2px;background:var(--line)}
.bb input::-moz-range-thumb{box-sizing:border-box;width:24px;height:24px;border-radius:50%;border:2px solid var(--card);background:var(--acc)}
.bb-ticks{position:relative;height:28px;margin:0 12px}
.bb-ticks i{position:absolute;top:0;width:1px;height:5px;margin-left:-.5px;background:var(--fg);opacity:.45}
.bb-ticks i.m{height:9px;opacity:.8}
.res{border:1px solid var(--line);border-radius:12px;background:var(--card);padding:12px 14px;margin-bottom:10px}
.res .v{font-size:20px;font-weight:700}
.res .sub{font-size:14px;opacity:.8;margin-top:2px}
.tiles{display:grid;grid-template-columns:1fr 1fr;gap:8px;margin-top:10px}
.tiles div{border:1px solid var(--line);border-radius:10px;padding:8px 10px;font-size:13px}
.tiles b{display:block;font-size:19px}
.res ul{margin:10px 0 0;padding-left:18px;font-size:14px;opacity:.85}
.bar{height:8px;border-radius:4px;background:var(--line);overflow:hidden;margin-top:8px}
.bar i{display:block;height:100%;width:0;background:var(--acc);transition:width .6s linear}
#rep{width:100%;height:calc(100vh - 140px);min-height:460px;border:1px solid var(--line);border-radius:12px;background:transparent}
.bb-ticks b{position:absolute;top:12px;transform:translateX(-50%);font-size:11px;font-weight:500;opacity:.75}
.bb.off{opacity:.5}
#tvctl{padding:4px;margin-bottom:10px;border:1px solid var(--line);border-radius:14px}
.panel{padding:4px;margin-bottom:10px;border:1px solid var(--line);border-radius:14px}
.panel .grid{gap:4px;margin-bottom:4px}
.panel .grid:last-child{margin-bottom:0}
.panel button,.panel .mx-tv{border-radius:9px}
.mx-row{grid-template-columns:3fr 1fr}
.mx-tv{display:flex;align-items:center;justify-content:center;gap:8px;font-weight:600;border:1px solid var(--line);background:var(--card)}
.mx-tv input{flex:none;width:22px;height:22px;margin:0;padding:0}
.mx-tv.on{border-color:var(--acc)}
#tvctl .grid{gap:4px;margin-bottom:4px}
#tvctl .grid:last-child{margin-bottom:0}
#tvctl button,#tvctl .bb{border-radius:9px}
.bb-row{display:flex;align-items:flex-start;gap:6px;margin-top:2px;cursor:default}
.bb-row .bb-s{flex:1;min-width:0;margin-top:0}
.bb-n{flex:none;width:36px;height:28px;padding:0;font-size:20px;line-height:1;border-radius:8px}
#site-map{height:46vh;min-height:300px;border:1px solid var(--line);border-radius:12px;margin:0 0 10px;background:#222}
.sp{width:26px;height:26px;border-radius:50%;border:2px solid #fff;background:#2a5bd7;color:#fff;font:700 13px/22px system-ui,sans-serif;text-align:center;box-shadow:0 1px 4px #0009}
.sp.car{background:#d67a00}.sp.mac{background:#555}.sp.site{background:#1a9c55}.sp.drop{background:#9b30d0}
.sp.sel{outline:3px solid #fff;outline-offset:0;transform:scale(1.3)}
.sptip{font:600 12px system-ui,sans-serif;padding:1px 6px;border-radius:6px}
.prow{padding:10px 12px;margin-bottom:6px;border:1px solid var(--line);border-radius:10px;background:var(--card);cursor:pointer;font-size:15px}
.prow.sel{border-color:var(--acc);box-shadow:inset 0 0 0 1px var(--acc)}
.prow small{display:block;opacity:.7;font-size:13px}
.runrow{display:flex;gap:10px;align-items:flex-start;padding:8px 0;font-size:14px;border-top:1px solid var(--line)}
.runrow input{flex:none;width:20px;height:20px;margin-top:2px}
.runrow small{display:block;opacity:.7}
#site-name{width:100%;flex:none;margin:6px 0 10px}
.pad{grid-template-columns:1fr 1fr 1fr}
#msg-t{display:block;width:100%;margin-bottom:10px;padding:12px;font:inherit;border-radius:12px;border:1px solid var(--line);background:var(--card);color:var(--fg);resize:vertical}
#msg-o{display:block;width:100%;margin-bottom:10px}
.pad button{font-size:24px;padding:20px 8px}
.pad button.ok{font-size:17px}
</style></head><body>
<h1 id="title">RV TV</h1>
<div id="st">Checking TV...</div>
<div id="tvctl">
<div class="grid">
 <button class="on" data-act="power_on" onclick="go('/power/on?wait=30','Waking the TV (up to 30 s)...')">Power on</button>
 <button data-act="power_off" onclick="go('/power/off','Turning off...')">Power off</button>
</div>
<div class="grid">
 <div class="bb" id="vol" role="button" tabindex="0" data-act="volume" onclick="volSet()"
      onkeydown="if(event.key==='Enter')volSet()" onpointerdown="this.classList.add('down')"
      onpointerup="this.classList.remove('down')" onpointerleave="this.classList.remove('down')"
      onpointercancel="this.classList.remove('down')">
  <div class="bb-h"><span>Volume</span><span id="volv">-</span></div>
  <div class="bb-row" onclick="event.stopPropagation()" onpointerdown="event.stopPropagation()">
   <button class="bb-n" aria-label="Volume down one step" onclick="volStep(-1)">&lsaquo;</button>
   <div class="bb-s">
    <input type="range" id="volr" min="0" max="100" step="1" value="0" aria-label="TV volume">
    <div class="bb-ticks" id="volt"></div>
   </div>
   <button class="bb-n" aria-label="Volume up one step" onclick="volStep(1)">&rsaquo;</button>
  </div>
 </div>
</div>
<div class="grid">
 <button data-act="mute" onclick="go('/mute/on','')">Mute</button>
 <button data-act="mute" onclick="go('/mute/off','')">Unmute</button>
</div>
</div>
<div id="v-main">
<div class="grid">
 <button class="wide" data-act="input" onclick="go('/input/HDMI_1','Switching to the Mac...')">Mac screen</button>
</div>
<div class="grid">
 <div class="bb" id="bb" role="button" tabindex="0" data-act="board" onclick="batboard()"
      onkeydown="if(event.key==='Enter')batboard()" onpointerdown="this.classList.add('down')"
      onpointerup="this.classList.remove('down')" onpointerleave="this.classList.remove('down')"
      onpointercancel="this.classList.remove('down')">
  <div class="bb-h"><span>BatBoard</span><span id="bbv">35 miles</span></div>
  <div class="bb-s" onclick="event.stopPropagation()" onpointerdown="event.stopPropagation()">
   <input type="range" id="bbr" min="10" max="100" step="5" value="35" aria-label="Map width in miles">
   <div class="bb-ticks" id="bbt"></div>
  </div>
 </div>
 <button data-act="display" onclick="go('/display/open?page=sheet','Opening the sheet on the Mac (up to 40 s)...')">SNOW</button>
 <button data-act="board" onclick="go('/display/close','Closing the screen...')">Close screen</button>
 <button data-act="display" onclick="view('cam')">BatCam</button>
 <button data-act="tools" onclick="view('tools')">Tools</button>
</div>
<form data-act="admin" onsubmit="setPlace(event)">
 <input id="place" placeholder="Weather place, e.g. Moab, Utah" autocomplete="off">
 <button>Set</button>
 <button type="button" onclick="go('/display/location?auto=true','Weather now follows the Mac location, then the trip schedule...')">Follow location</button>
</form>
<div class="grid">
 <button data-act="lights" data-light="bedroom" onclick="lightTap('bedroom')">Bedroom</button>
 <button data-act="app" onclick="view('apps')">TV apps</button>
</div>
</div>
<div id="v-msg" hidden>
<textarea id="msg-t" rows="3" maxlength="200" placeholder="Message to show on the TV"></textarea>
<div class="grid" style="grid-template-columns:1fr 1fr 1fr">
 <button id="msg-k-none" class="on" onclick="msgKind('none')">No answer</button>
 <button id="msg-k-yn" onclick="msgKind('yn')">Yes / No</button>
 <button id="msg-k-own" onclick="msgKind('own')">Choices</button>
</div>
<input id="msg-o" hidden placeholder="2 to 4 choices, comma between: Now, 10 min, Later" autocomplete="off">
<div class="grid">
 <button class="wide" onclick="msgSend()">Send</button>
</div>
<div class="res">
 <div class="v" id="msg-state">No message yet</div>
 <div class="sub" id="msg-sub"></div>
</div>
<p class="note">The answer is picked with the TV remote. The TV briefly opens another app to report it, then goes back
(YouTube and Netflix start again at their home screen). You also get a push.</p>
<div class="grid">
 <button class="wide" onclick="view('apps')">Back</button>
</div>
</div>
<div id="v-apps" hidden>
<form data-act="app" onsubmit="ytSearch(event)">
 <input id="ytq" placeholder="Search (empty: just open)" autocomplete="off" enterkeyhint="search" maxlength="100">
 <button>YouTube</button>
</form>
<div class="grid">
 <button data-act="app" onclick="go('/app/netflix','Opening Netflix...')">Netflix</button>
 <button data-act="app" onclick="go('/app/amazon','Opening Prime Video...')">Prime Video</button>
 <button data-act="remote" onclick="view('remote')">Remote</button>
 <button data-act="message" onclick="view('msg')">Message on the TV</button>
</div>
<div class="grid">
 <button class="wide" onclick="view('main')">Back</button>
</div>
</div>
<div id="v-remote" hidden>
<div class="grid pad">
 <span></span><button aria-label="Up" onclick="rk('up')">&uarr;</button><span></span>
 <button aria-label="Left" onclick="rk('left')">&larr;</button><button class="ok" onclick="rk('ok')">OK</button><button aria-label="Right" onclick="rk('right')">&rarr;</button>
 <span></span><button aria-label="Down" onclick="rk('down')">&darr;</button><span></span>
</div>
<div class="grid">
 <button onclick="rk('back')">TV Back</button>
 <button onclick="rk('home')">TV Home</button>
 <button onclick="rk('play')">Play</button>
 <button onclick="rk('pause')">Pause</button>
 <button onclick="rk('screen/off')">Screen off</button>
 <button onclick="rk('screen/on')">Screen on</button>
</div>
<p class="note">Screen off keeps the sound playing. Any remote press turns the screen back on.</p>
<div class="grid">
 <button onclick="view('apps')">TV apps</button>
 <button onclick="view('main')">Back</button>
</div>
</div>
<div id="v-lights" hidden>
<div class="grid" id="lt-btns"></div>
<div class="grid">
 <button data-act="tools" onclick="view('tools')">Back</button>
 <button data-act="tools" onclick="home()">Home</button>
</div>
</div>
<div id="v-away" hidden>
<div class="grid" style="grid-template-columns:1fr 1fr 1fr">
 <button id="aw-auto" data-act="away" onclick="awayMode('auto')">AUTO</button>
 <button id="aw-home" data-act="away" onclick="awayMode('home')">HOME</button>
 <button id="aw-away" data-act="away" onclick="awayMode('away')">AWAY</button>
</div>
<div class="res">
 <div class="v" id="aw-state">Away</div>
 <div class="sub" id="aw-sub"></div>
 <ul id="aw-plan"></ul>
 <div class="sub" id="aw-rem"></div>
</div>
<div class="grid">
 <button id="aw-test" class="wide" data-act="away" onclick="awayTest()">Test the lights (2 min)</button>
</div>
<div class="grid">
 <button data-act="tools" onclick="view('tools')">Back</button>
 <button data-act="tools" onclick="home()">Home</button>
</div>
</div>
<div id="v-cam" hidden>
<div class="grid">
 <button data-act="display" onclick="view('canny')">Canny (live)</button>
 <button data-act="display" onclick="view('picam')">PiCam</button>
</div>
<div class="panel" id="mx-panel">
<div class="grid mx-row">
 <button class="on" data-act="display" onclick="matrix()">Matrix</button>
 <label class="mx-tv" data-act="display"><input type="checkbox" id="mx-tv" onchange="mxTv()"> TV</label>
</div>
<div class="grid">
 <button class="mx-ctl" data-act="display" onclick="cam('top')" disabled>Top</button>
 <button class="mx-ctl" data-act="display" onclick="cam('bottom')" disabled>Bottom</button>
</div>
<div class="grid">
 <button class="mx-ctl" data-act="display" onclick="cam('past')" disabled>PAST</button>
 <button class="mx-ctl" data-act="display" onclick="cam('new')" disabled>NEW</button>
</div>
</div>
<div class="grid">
 <button class="wide" data-act="display" onclick="home()">Home</button>
</div>
</div>
<div id="v-canny" hidden>
<div class="grid">
 <button class="wide on" data-act="display" onclick="camGo('all','all cameras')">All cameras</button>
</div>
<div class="grid" id="canny-btns"></div>
<div class="grid">
 <button data-act="display" onclick="view('cam')">Back</button>
 <button data-act="display" onclick="home()">Home</button>
</div>
</div>
<div id="v-picam" hidden>
<div class="grid" id="picam-btns"></div>
<img id="picam-img" alt="Photo from the Pi camera. Tap it for a new one." hidden onclick="picamAgain()">
<div class="grid">
 <button data-act="display" onclick="view('cam')">Back</button>
 <button data-act="display" onclick="home()">Home</button>
</div>
</div>
<div id="v-tools" hidden>
<div class="grid">
 <button data-act="nettest" onclick="view('nettest')">Network test</button>
 <button data-act="debug" onclick="view('check')">Check/Debug</button>
 <button id="pc-go" data-act="powercycle" onclick="pcTap()">Power cycle TV</button>
 <button id="pm-go" data-act="display" onclick="pmTap()">Prep for move</button>
 <button data-act="lights" onclick="view('lights')">Lights</button>
 <button id="aw-tool" data-act="away" onclick="view('away')">Away</button>
 <button id="ub-go" data-act="ups_beeper" onclick="upsBeeper()">UPS beeper</button>
 <button class="wide" data-act="display" onclick="location.href='/board?from=guest#'+T">Remote BatBoard</button>
</div>
<div id="tl-box">
<div class="res" id="pm-copy" hidden>
 <div class="sub">Destination</div>
 <div class="v" id="pm-addr"></div>
 <button style="width:100%;margin-top:8px" onclick="copyAddr()">Copy</button>
</div>
<div class="res" id="tl-info">
 <div class="sub" id="tl-fix"></div>
 <div class="sub" id="tl-plug"></div>
 <div class="sub" id="tl-lights"></div>
 <div class="sub" id="tl-cams"></div>
 <div class="sub" id="tl-pc"></div>
 <div class="sub" id="tl-stops"></div>
 <div class="sub" id="tl-cmp"></div>
 <div class="sub" id="tl-prep"></div>
 <div class="sub" id="tl-ups"></div>
</div>
</div>
<div class="grid">
 <button class="wide" data-act="tools" onclick="home()">Home</button>
</div>
</div>
<div id="v-check" hidden>
<div class="grid">
 <button id="fx-go" data-act="debug" onclick="fixIp()">Check TV address</button>
 <button id="pg-go" data-act="debug" onclick="plugCheck()">Check TV plug</button>
 <button id="lc-go" data-act="debug" onclick="lightsCheck()">Check lights</button>
 <button id="cc-go" data-act="debug" onclick="camsCheck()">Check cameras</button>
 <button id="pt-go" data-act="display" onclick="pushTest()">Send test push</button>
 <button data-act="display" onclick="pmRun(true)">Test the prep</button>
 <button id="ua-go" data-act="display" onclick="upsArmTap()">Arm UPS power-down</button>
 <button data-act="display" onclick="upsDisarm()">Cancel UPS power-down</button>
 <button id="ul-go" data-act="debug" onclick="upsLog()">UPS bridge log</button>
 <button id="us-go" data-act="debug" onclick="upsStays()">UPS stay report</button>
 <button data-act="display" onclick="upsCall('/ups/test','Battery test started: about 10 s on battery. The result shows here in about 2 minutes.');setTimeout(toolsInfo,130000)">Test UPS battery</button>
 <button onclick="view('tools')">Back</button>
</div>
<div id="tl-slot"></div>
</div>
<div id="v-nettest" hidden>
<div class="grid">
 <button id="nt-go10" class="on" data-act="nettest" onclick="ntStart(600)">Start 10 min</button>
 <button id="nt-go1" data-act="nettest" onclick="ntStart(60)">Quick 1 min</button>
</div>
<div class="grid">
 <button id="nt-stop" class="wide" data-act="nettest" onclick="ntStop()" disabled>Stop</button>
</div>
<div class="res" id="nt-prog" hidden>
 <div id="nt-ptxt">Testing...</div>
 <div class="bar"><i id="nt-bar"></i></div>
 <div class="sub">Sends a call-sized stream (3 Mbit/s each way, about 45 MB a minute), then a 20 s speed check
 (about 250 MB). Streaming or calls on the RV network will show up in the numbers.</div>
</div>
<div class="res" id="nt-res" hidden>
 <div class="v" id="nt-verdict"></div>
 <div class="sub" id="nt-sum"></div>
 <div class="sub" id="nt-when"></div>
 <div class="tiles">
  <div>Call quality<b id="nt-score"></b></div>
  <div>Round trip<b id="nt-rtt"></b></div>
  <div>Slowest 5%<b id="nt-p95"></b></div>
  <div>Jitter<b id="nt-jit"></b></div>
  <div>Packet loss<b id="nt-loss"></b></div>
  <div>Longest dropout<b id="nt-drop"></b></div>
  <div id="nt-dn-t" hidden>Download<b id="nt-dn"></b></div>
  <div id="nt-up-t" hidden>Upload<b id="nt-up"></b></div>
 </div>
 <ul id="nt-notes"></ul>
</div>
<div class="grid">
 <button id="nt-rep" data-act="nettest" onclick="ntShow('report')" disabled>Full report</button>
 <button data-act="nettest" onclick="ntShow('compare')">Compare places</button>
</div>
<div class="grid">
 <button class="wide" data-act="site" onclick="siteOpen()">Set location</button>
</div>
<div class="note" id="nt-site"></div>
<div class="grid">
 <button class="wide" data-act="nettest" onclick="dishShow()">Dish</button>
</div>
<div class="res" id="dish-res" hidden>
 <div class="v" id="dish-head"></div>
 <div class="sub" id="dish-sub"></div>
 <div class="tiles">
  <div>View blocked<b id="dish-obs"></b></div>
  <div>To Starlink<b id="dish-pop"></b></div>
  <div>Outages 24 h<b id="dish-out"></b></div>
  <div>Pointing<b id="dish-az"></b></div>
 </div>
 <ul id="dish-ev"></ul>
</div>
<div class="grid">
 <button data-act="tools" onclick="view('tools')">Back</button>
 <button data-act="tools" onclick="home()">Home</button>
</div>
</div>
<div id="v-site" hidden>
<div class="res"><div id="site-sum">Looking...</div><div class="sub" id="site-sub"></div></div>
<div id="site-map"></div>
<div class="note">Tap a pin or a row to choose where the dish is. Tap empty map to drop your own pin. Pinch or use + and - to zoom.</div>
<div id="site-pins"></div>
<label class="note" for="site-name">Name for this campground</label>
<input id="site-name" type="text" maxlength="60" autocomplete="off" placeholder="Campground name">
<div class="res" id="site-runs-box">
 <div id="site-runs-h"><b>Tests it will tag</b></div>
 <div id="site-runs"></div>
</div>
<div class="grid">
 <button id="site-save" class="on" data-act="site" onclick="siteSave()" disabled>Save location</button>
 <button data-act="site" onclick="view('nettest')">Cancel</button>
</div>
</div>
<div id="v-report" hidden>
<div class="grid">
 <button class="wide" data-act="nettest" onclick="view('nettest')">Back</button>
</div>
<iframe id="rep" sandbox="allow-scripts allow-popups allow-popups-to-escape-sandbox" title="Network test"></iframe>
</div>
<script>
var T=location.hash.slice(1);
try{if(T){localStorage.setItem('tvtok',T)}else{T=localStorage.getItem('tvtok')||''}}catch(e){}
var st=document.getElementById('st'), ME=null;
function show(t){st.textContent=t}
async function api(method,path){
  var r=await fetch(path,{method:method,headers:{Authorization:'Bearer '+T}});
  var j={};try{j=await r.json()}catch(e){}
  return {ok:r.ok,status:r.status,j:j};
}
function can(a){return ME&&(ME.admin||ME.actions.indexOf(a)>=0)}
function applyPerms(){
  document.querySelectorAll('[data-act]').forEach(function(e){e.hidden=!can(e.dataset.act)});
  document.querySelectorAll('.grid').forEach(function(g){
    g.hidden=!Array.prototype.some.call(g.children,function(c){return !c.hidden})});
}
async function go(path,msg){
  if(msg)show(msg);
  try{
    var r=await api('POST',path);
    if(r.status==401){show('This link is not valid any more. Ask Devon for a new one.');return}
    if(r.status==403){show('Not allowed for your link.');return}
    if(r.status==503){show('TV is off or not reachable. Press Power on.');return}
    if(r.status==202){show('Wake signal sent, the TV is slow. Try again in a few seconds.');return}
    if(!r.ok){show('Something went wrong: '+(r.j.detail||r.status));return}
  }catch(e){show('Cannot reach the TV box. Are you on the RV Wi-Fi?');return}
  setTimeout(refresh,1500);
}
async function rk(k){
  var path=k.indexOf('screen/')===0?'/'+k:'/remote/'+k;
  try{
    var r=await api('POST',path);
    if(r.status==401){show('This link is not valid any more. Ask Devon for a new one.');return}
    if(r.status==403){show('Not allowed for your link.');return}
    if(r.status==503){show('TV is off or not reachable. Press Power on.');return}
    if(!r.ok){show('Something went wrong: '+(r.j.detail||r.status));return}
    if(k==='screen/off')show('Screen off. The sound keeps playing.');
  }catch(e){show('Cannot reach the TV box. Are you on the RV Wi-Fi?')}
}
var MSG={kind:'none',timer:null};
function msgKind(k){
  MSG.kind=k;
  ['none','yn','own'].forEach(function(n){document.getElementById('msg-k-'+n).classList.toggle('on',n===k)});
  document.getElementById('msg-o').hidden=(k!=='own');
}
function msgAgo(t){var m=Math.round((Date.now()/1000-t)/60);return m<1?'just now':m+' min ago'}
function msgShow(j){
  var v=document.getElementById('msg-state'),sub=document.getElementById('msg-sub');
  if(!j||!j.id){v.textContent='No message yet';sub.textContent='';return}
  var said='\u201c'+j.text+'\u201d, sent '+msgAgo(j.sent)+(j.by?' by '+j.by:'');
  var s={sending:'Sending...',shown:'Shown on the TV',waiting:'Waiting for an answer...',
         answered:'Answer: '+j.answer,noanswer:'No answer (gave up after 10 min)',error:'Not shown: '+j.error}[j.state]||j.state;
  v.textContent=s;
  sub.textContent=said+(j.options&&j.options.length?' \u00b7 choices: '+j.options.join(', '):'')
    +(j.state==='answered'?' \u00b7 answered '+msgAgo(j.answered):'');
  if(MSG.timer){clearTimeout(MSG.timer);MSG.timer=null}
  if((j.state==='sending'||j.state==='waiting')&&CUR==='msg')MSG.timer=setTimeout(msgPoll,2000);
}
async function msgPoll(){
  try{var r=await api('GET','/message');if(r.ok)msgShow(r.j)}catch(e){}
}
async function msgSend(){
  var t=document.getElementById('msg-t').value.trim();
  if(!t){show('Type a message first.');return}
  var o=[];
  if(MSG.kind==='yn')o=['Yes','No'];
  else if(MSG.kind==='own'){
    o=document.getElementById('msg-o').value.split(',').map(function(x){return x.trim()}).filter(Boolean);
    if(o.length<2||o.length>4){show('Give 2 to 4 choices, with a comma between.');return}
  }
  show('Sending the message...');
  try{
    var r=await apiJson('POST','/message',{text:t,options:o});
    if(r.status==403){show('Not allowed for your link.');return}
    if(!r.ok){show('Not sent: '+(r.j.detail||r.status));return}
    show(o.length?'Sent. The answer shows here.':'Sent.');
    document.getElementById('msg-t').blur();
    msgShow(r.j);
  }catch(e){show('Cannot reach the TV box. Are you on the RV Wi-Fi?')}
}
function ytSearch(ev){
  ev.preventDefault();
  var q=document.getElementById('ytq').value.trim();
  document.getElementById('ytq').blur();
  if(!q){go('/app/youtube.leanback.v4','Opening YouTube...');return}
  go('/youtube/search?q='+encodeURIComponent(q),'Opening YouTube on "'+q+'" (about 5 s)...');
}
var BB={touched:false};
function bbShow(){document.getElementById('bbv').textContent=document.getElementById('bbr').value+' miles'}
function bbTicks(id,lo,hi,label){
  var h='';
  for(var m=lo;m<=hi;m+=5){
    var x=((m-lo)/(hi-lo)*100).toFixed(3);
    h+='<i'+(m%10===0?' class="m"':'')+' style="left:'+x+'%"></i>';
    if(label(m))h+='<b style="left:'+x+'%">'+m+'</b>';
  }
  document.getElementById(id).innerHTML=h;
}
function bbInit(){
  bbTicks('bbt',10,100,function(m){return m%20===10||m===100});
  document.getElementById('bbr').oninput=function(){BB.touched=true;bbShow()};
  bbTicks('volt',0,100,function(m){return m%20===0});
  document.getElementById('volr').oninput=function(){VOL.touched=true;volShow()};
}
var VOL={touched:false,tv:null,muted:false};
function volShow(){
  var v=document.getElementById('volr').value, t;
  if(VOL.tv==null)t='TV off';
  else if(VOL.touched)t=v+' - tap to set';
  else t=v+(VOL.muted?' (muted)':'');
  document.getElementById('volv').textContent=t;
  document.getElementById('vol').classList.toggle('off',VOL.tv==null);
}
function volSet(){
  var v=document.getElementById('volr').value;
  VOL.touched=false;VOL.tv=+v;volShow();
  go('/volume/'+v,'Volume '+v+'...');
}
function volStep(d){
  if(VOL.tv==null){go(d>0?'/volume/up':'/volume/down','');return}
  VOL.touched=false;VOL.tv=Math.max(0,Math.min(100,VOL.tv+d));
  document.getElementById('volr').value=VOL.tv;volShow();
  go(d>0?'/volume/up':'/volume/down','');
}
async function batboard(){
  var m=document.getElementById('bbr').value;
  show('Map set to '+m+' miles...');
  try{
    var r=await api('POST','/display/map?miles='+encodeURIComponent(m));
    if(r.status==401){show('This link is not valid any more. Ask Devon for a new one.');return}
    if(r.status==403){show('Not allowed for your link.');return}
    if(!r.ok){show('Could not set the map width: '+(r.j.detail||r.status));return}
  }catch(e){show('Cannot reach the TV box. Are you on the RV Wi-Fi?');return}
  go('/display/open','Map '+m+' miles. Waking the TV and opening the dashboard (up to 40 s)...');
}
var CUR='main', ntTimer=null;
function view(v){
  var titles={main:'RV TV',cam:'BatCam',canny:'Canny',picam:'PiCam',tools:'Tools',check:'Check/Debug',lights:'Lights',away:'Away',apps:'TV apps',remote:'Remote',msg:'Message',nettest:'Network test',site:'Set location',report:'Report'};
  Object.keys(titles).forEach(function(n){document.getElementById('v-'+n).hidden=(n!==v)});
  document.getElementById('title').textContent=titles[v];
  document.title=titles[v];
  CUR=v;
  document.getElementById('tvctl').hidden=['report','site','tools','check','lights','away','picam'].indexOf(v)>=0;   // these get the whole screen
  // one results box, shared by Tools and Check/Debug
  var box=document.getElementById('tl-box');
  if(v==='check')document.getElementById('tl-slot').appendChild(box);
  else if(v==='tools')document.getElementById('v-tools').insertBefore(box,document.getElementById('v-tools').lastElementChild);
  if(ntTimer){clearInterval(ntTimer);ntTimer=null}
  if(v==='cam')show('BatCam: Matrix opens the cameras here; tick TV to open them on the TV.');
  else if(v==='msg'){show('Message: type it, pick how they answer, Send.');msgPoll()}
  else if(v==='canny'){show('Canny: pick a camera.');loadCams()}
  else if(v==='picam'){show('PiCam: pick a camera. The picture shows here, not on the TV.');loadPicams()}
  else if(v==='tools'){show('Tools');toolsInfo()}
  else if(v==='check'){show('Check/Debug');toolsInfo()}
  else if(v==='lights'){show('Lights: tap one to switch it.');lightsLoad()}
  else if(v==='away'){show('Away');awayLoad()}
  else if(v==='nettest'){ntRefresh();ntTimer=setInterval(ntRefresh,3000)}
  else if(v==='report'||v==='site'){}
  else refresh();
}
function ago(t,now){
  var s=Math.max(0,Math.round((now||Date.now()/1000)-t));
  if(s<90)return 'just now';
  if(s<5400)return Math.round(s/60)+' min ago';
  if(s<172800)return Math.round(s/3600)+' h ago';
  return Math.round(s/86400)+' days ago';
}
async function toolsInfo(){
  var a=document.getElementById('tl-stops'),b=document.getElementById('tl-prep');
  a.textContent='';b.textContent='';document.getElementById('tl-fix').textContent='';
  try{
    var r=await api('GET','/tools/stops/status');
    if(r.ok){
      var j=r.j,t=[];
      t.push(j.last_upload?'Stop log: last upload '+ago(j.last_upload.at,j.now)+' ('+j.last_upload.applied+' new)':'Stop log: nothing uploaded yet');
      if(j.parked_since)t.push('car parked since '+ago(j.parked_since,j.now));
      if(j.last_error)t.push('last problem: '+j.last_error.msg+' ('+ago(j.last_error.at,j.now)+')');
      a.textContent=t.join('. ')+'.';
      var c=j.compare,o=document.getElementById('tl-cmp');
      if(!c||!c.since)o.textContent='BatBelt vs Shortcuts: nothing logged yet.';
      else{
        var n=c.both+c.missed;
        o.textContent='BatBelt vs Shortcuts, last '+c.days+' days (since '+new Date(c.since*1000).toLocaleDateString([],{month:'short',day:'numeric'})+'): '
          +(n?'BatBelt caught '+c.both+' of '+n+' stops'+(c.missed?', missed '+c.missed:''):'no 15 min stops yet')
          +(c.batbelt_only?', '+c.batbelt_only+' only BatBelt saw':'')+'.';
      }
    }
    var q=await api('GET','/tools/prepmove/status');
    if(q.ok){
      var p=q.j,rep=p.report,u=[];
      if(!p.enabled)u.push('Prep for move is not available on this copy.');
      else{
        if(rep){
          u.push((rep.dry_run?'Last test ':'Last prep ')+ago(rep.at,p.now)+': '+(rep.dry_run?'would quit ':'quit ')+(rep.quit.length)+' app(s)'
            +(rep.refused.length?', would not quit: '+rep.refused.join(', '):'')+'.');
          if(rep.dry_run&&rep.quit.length)u.push('Would quit: '+rep.quit.join(', ')+'.');
        }
        if(!p.text_to_you)u.push('No TV_TEXT_SELF in tv.env, so the ready text will not reach you.');
      }
      b.textContent=u.join(' ');
    }
    upsInfo();
  }catch(e){}
}
function upsLine(j){
  if(!j.configured)return '';
  var v=j.view||{},w=j.watch||{},t;
  if(v.stale)t='Starlink UPS: not answering'+(v.error?' ('+v.error+')':'')+'.';
  else t='Starlink UPS: '+(v.on_battery?'ON BATTERY':v.testing?'battery test running':'on park power'+(v.input_v?' ('+v.input_v+' V'+(v.volt_bad?', out of range':'')+')':''))+', '+v.charge+'%, about '+v.runtime_min+' min, load '+v.load+'%. Beeper '+(v.beeper||'?')+'.';
  var b=document.getElementById('ub-go');if(b&&v.beeper)b.textContent='UPS beeper: '+(v.beeper==='disabled'?'Off':'On');
  var ts=j.test||{};t+=ts.result_at?' Battery test '+ago(ts.result_at,j.now)+': '+ts.result+'.':' No battery test yet (monthly at '+j.test_at+').';
  if(w.state==='armed')t+=' Move power-down armed until '+new Date(w.until*1000).toLocaleTimeString([],{weekday:'short',hour:'numeric',minute:'2-digit'})+'.';
  else if(w.state==='fired')t+=' Last move power-down: fired '+ago(w.fired_at,j.now)+'.';
  if(!j.login_set)t+=' No NUT login in tv.env, so it cannot switch Starlink off for a move.';
  return t;
}
async function upsInfo(){
  var o=document.getElementById('tl-ups');o.textContent='';
  try{var r=await api('GET','/ups');if(r.ok)o.textContent=upsLine(r.j)}catch(e){}
}
var UA={armed:false,timer:null};
function upsArmTap(){
  var b=document.getElementById('ua-go');
  if(!UA.armed){
    UA.armed=true;b.classList.add('on');b.textContent='Tap again to arm';
    UA.timer=setTimeout(function(){UA.armed=false;b.classList.remove('on');b.textContent='Arm UPS power-down'},6000);
    show('Arms the move power-down: after 30 s on battery the UPS switches Starlink off about a minute later. It stays off until you press the UPS power button.');
    return;
  }
  clearTimeout(UA.timer);UA.armed=false;b.classList.remove('on');b.textContent='Arm UPS power-down';
  upsCall('/ups/arm','Armed for 24 h. To test: unplug the UPS from the wall, wait for Starlink to go dark (about 1.5 min), plug it back in, then press the UPS power button.');
}
function upsDisarm(){upsCall('/ups/disarm','UPS power-down cancelled.')}
async function upsBeeper(){
  try{var r=await api('GET','/ups');var on=!(r.ok&&r.j.view&&r.j.view.beeper==='disabled');
    upsCall('/ups/beeper/'+(on?'off':'on'),'UPS beeper '+(on?'off':'on')+'.')}catch(e){show('Cannot reach the TV box. Are you on the RV Wi-Fi?')}
}
async function upsCall(path,ok){
  try{
    var r=await api('POST',path);
    if(r.status==403){show('Not allowed for your link.');return}
    if(!r.ok){show(r.j.detail||('Failed: '+r.status));return}
    show(ok+' '+upsLine(r.j));
  }catch(e){show('Cannot reach the TV box. Are you on the RV Wi-Fi?')}
}
async function fixIp(){
  var b=document.getElementById('fx-go'),o=document.getElementById('tl-fix');
  b.disabled=true;o.textContent='';
  show('Looking for the TV on the network (up to 20 s)...');
  try{
    var r=await api('POST','/tools/fixip');
    if(r.status==401){show('This link is not valid any more. Ask Devon for a new one.');return}
    if(r.status==403){show('Not allowed for your link.');return}
    if(r.status==409){show('Already looking. Wait a few seconds.');return}
    if(!r.ok){show('Could not check: '+(r.j.detail||r.status));return}
    show(r.j.message||'Done.');o.textContent=r.j.message||'';
  }catch(e){show('Cannot reach the TV box. Are you on the RV Wi-Fi?')}
  finally{b.disabled=false}
}
async function plugCheck(){
  var b=document.getElementById('pg-go'),o=document.getElementById('tl-plug');
  b.disabled=true;o.textContent='';o.style.whiteSpace='pre-line';
  show('Asking the plug...');
  try{
    var r=await api('GET','/tools/plug');
    if(r.status==401){show('This link is not valid any more. Ask Devon for a new one.');return}
    if(r.status==403){show('Not allowed for your link.');return}
    if(!r.ok){show(r.j.detail||('Could not check: '+r.status));return}
    var L=r.j.lines||[];
    show(r.j.result=='ok'?'Plug is fine.':(r.j.result=='warn'?'Plug answers, but check the notes below.':'Plug did not answer.'));
    o.textContent=L.join('\\n');
  }catch(e){show('Cannot reach the TV box. Are you on the RV Wi-Fi?')}
  finally{b.disabled=false}
}
var LT={list:[],busy:{}};
function lightsShow(){
  document.querySelectorAll('[data-light]').forEach(function(b){
    var l=LT.list.filter(function(x){return x.name===b.dataset.light})[0];
    if(!l){if(LT.list.length||b.closest('#lt-btns'))b.hidden=true;return}
    b.hidden=!can(b.dataset.act);
    b.classList.toggle('lit',l.on===true);b.classList.toggle('gone',l.on==null);
    b.textContent=l.label+(LT.busy[l.name]?' ...':l.on==null?': not answering':l.on?': on':': off');
  });
}
async function pushTest(){
  show('Sending a test push to BatBelt...');
  try{
    var r=await api('POST','/push/test');
    if(!r.ok){show('Push failed: '+(r.j.detail||r.status));return}
    show(r.j.sent?'Test push sent to '+r.j.sent+' phone'+(r.j.sent>1?'s':'')+'.':'Push not sent: '+(r.j.why||'unknown'));
  }catch(e){show('Cannot reach the TV box. Are you on the RV Wi-Fi?')}
}
var AW={on:false,busy:false,armed:false};
function awayShow(j){
  AW.on=j.on;
  AW.mode=j.mode;
  document.getElementById('aw-state').textContent=(j.on?'Away is ON':'Away is off')+' - '+j.mode.toUpperCase();
  ['auto','home','away'].forEach(function(m){var b=document.getElementById('aw-'+m);b.classList.toggle('on',j.mode===m);b.textContent=m.toUpperCase()});
  var sub=[];
  if(j.mode=='auto'){
    if(j.auto)sub.push('BatBelt '+Math.round(j.auto.mi)+' mi from the RV ('+ago(j.auto.phone_at,j.now)+')'+(j.auto.held?' - '+j.auto.held:''));
    else sub.push('no position from BatBelt yet');
    sub.push('AUTO: on past '+j.auto_on_mi+' mi, off within '+j.auto_off_mi+' mi');
  }
  if(j.on&&j.since)sub.push('since '+ago(j.since,j.now));
  var rvt=' RV time ('+j.tz+')';
  if(j.night){
    sub.push('plan for '+j.night+', sunset '+j.sunset_text+(j.sunset_guessed?' (guessed, no weather)':'')+(j.not_sunny?', not sunny: living room starts 3 h early':''));
    if(j.late&&!(j.sessions||[]).length)sub.push("Away came on at "+j.late_text+", after tonight's lights: the next plan is made at "+j.plan_at+':00');
    else if(j.late)sub.push('Away came on at '+j.late_text+': '+j.late.dropped+' earlier session'+(j.late.dropped==1?'':'s')+' left out');
    sub.push('times in'+rvt);
  }
  else if(j.on)sub.push("tonight's plan is made at "+j.plan_at+':00'+rvt);
  if(j.test)sub.push('light test running');
  document.getElementById('aw-sub').textContent=sub.join(' - ');
  var ul=document.getElementById('aw-plan');ul.innerHTML='';
  (j.sessions||[]).forEach(function(s){
    var li=document.createElement('li');
    var mark={on:' (on now)',done:' \u2713',skipped:' (missed)'}[s.state]||'';
    li.textContent=s.text+mark+(s.error?' \u25b2 '+s.error:'');
    ul.appendChild(li);
  });
  var r=j.reminder_last,t='Reminder text: 8:30 phone time (now '+j.phone_time+(j.phone_clock=='mac'?', Mac clock: no recent BatBelt stop':'')+')';
  if(!j.text_to)t+=' - no recipient (TV_TEXT_TO)';
  if(r)t+='. Last: '+r.day+' - '+(r.sent?'sent'+(r.pushed?' (text + push)':'')+': '+r.text:(r.why||''));
  document.getElementById('aw-rem').textContent=t;
}
async function awayLoad(){
  try{
    var r=await api('GET','/away');
    if(!r.ok){show(r.j.detail||('Could not read Away: '+r.status));return}
    awayShow(r.j);
  }catch(e){show('Cannot reach the TV box. Are you on the RV Wi-Fi?')}
}
async function awayPost(path,msg){
  if(AW.busy)return;AW.busy=true;show(msg);
  try{
    var r=await api('POST',path);
    if(r.status==401){show('This link is not valid any more. Ask Devon for a new one.');return}
    if(r.status==403){show('Not allowed for your link.');return}
    if(!r.ok){show('Something went wrong: '+(r.j.detail||r.status));return}
    awayShow(r.j);show(r.j.test?'Light test: about 2 minutes.':('Mode '+r.j.mode.toUpperCase()+': Away is '+(r.j.on?'on.':'off.')));
  }catch(e){show('Cannot reach the TV box. Are you on the RV Wi-Fi?')}
  finally{AW.busy=false}
}
function awayMode(m){
  // no confirm dialog: BatBelt's web view has no pop-ups and answers it "no". HOME while Away is on takes a second tap.
  var b=document.getElementById('aw-'+m);
  if(m==='home'&&AW.on&&AW.armed!=='home'){
    AW.armed='home';b.textContent='Tap again';show('Tap HOME again to turn Away off (all lights go off).');
    setTimeout(function(){if(AW.armed==='home'){AW.armed=false;b.textContent='HOME';show('Away is still on.')}},5000);
    return;
  }
  AW.armed=false;
  awayPost('/away/'+m,'Setting '+m.toUpperCase()+'...');
}
function awayTest(){awayPost('/away/test','Starting the light test...')}
async function lightsLoad(){
  try{
    var r=await api('GET','/lights');
    if(!r.ok){show(r.j.detail||('Could not read the lights: '+r.status));return}
    LT.list=r.j.lights||[];
    var g=document.getElementById('lt-btns');
    g.innerHTML='';
    if(!LT.list.length){show('No lights set up yet (RV_LIGHTS in tv.env).');return}
    LT.list.forEach(function(l){
      var b=document.createElement('button');
      b.className='wide';b.dataset.act='power_off';b.dataset.light=l.name;
      b.onclick=function(){lightTap(l.name)};
      g.appendChild(b);
    });
    lightsShow();
    g.hidden=!Array.prototype.some.call(g.children,function(c){return !c.hidden});   // applyPerms hid it while it was empty
  }catch(e){show('Cannot reach the TV box. Are you on the RV Wi-Fi?')}
}
async function lightTap(name){
  if(LT.busy[name])return;
  var l=LT.list.filter(function(x){return x.name===name})[0], lab=l?l.label:name;
  LT.busy[name]=true;lightsShow();
  try{
    var r=await api('POST','/lights/'+name+'/toggle');
    if(r.status==401){show('This link is not valid any more. Ask Devon for a new one.');return}
    if(r.status==403){show('Not allowed for your link.');return}
    if(!r.ok){show(r.j.detail||('Could not switch the light: '+r.status));if(l)l.on=null;return}
    if(l)l.on=r.j.on;
    show(lab+' light '+(r.j.on?'on':'off')+'.');
  }catch(e){show('Cannot reach the TV box. Are you on the RV Wi-Fi?')}
  finally{LT.busy[name]=false;lightsShow()}
}
async function lightsCheck(){
  var b=document.getElementById('lc-go'),o=document.getElementById('tl-lights');
  b.disabled=true;o.textContent='';o.style.whiteSpace='pre-line';
  show('Asking the lights...');
  try{
    var r=await api('GET','/tools/lights');
    if(r.status==401){show('This link is not valid any more. Ask Devon for a new one.');return}
    if(r.status==403){show('Not allowed for your link.');return}
    if(!r.ok){show(r.j.detail||('Could not check: '+r.status));return}
    show(r.j.result=='ok'?'Lights are fine.':(r.j.result=='warn'?'Lights answer, but check the notes below.':'A light did not answer.'));
    o.textContent=(r.j.lines||[]).join('\\n');
  }catch(e){show('Cannot reach the TV box. Are you on the RV Wi-Fi?')}
  finally{b.disabled=false}
}
async function upsLog(){
  var b=document.getElementById('ul-go'),o=document.getElementById('tl-cams');
  b.disabled=true;o.textContent='';o.style.whiteSpace='pre-wrap';
  show('Reading the UPS bridge log...');
  try{
    var r=await api('GET','/ups/log?n=40');
    if(r.status==401){show('This link is not valid any more. Ask Devon for a new one.');return}
    if(r.status==403){show('Not allowed for your link.');return}
    if(!r.ok){show(r.j.detail||('Could not read: '+r.status));return}
    var j=r.j,head;
    if(!j.listening)head='Not listening for the bridge log'+(j.error?' ('+j.error+')':'')+'.';
    else if(!j.last_at)head='Listening on UDP '+j.port+'; nothing from the bridge yet. Its syslog setting must point at the Starlink address of neverland.';
    else head='Last line '+ago(j.last_at,j.now)+(j.quiet?': nothing for a day. Has the Starlink address of neverland changed?':'.');
    show(head);
    o.textContent=(j.lines||[]).slice().reverse().join('\\n');
  }catch(e){show('Cannot reach the TV box. Are you on the RV Wi-Fi?')}
  finally{b.disabled=false}
}
async function upsStays(id){
  var b=document.getElementById('us-go'),o=document.getElementById('tl-cams');
  b.disabled=true;o.textContent='';o.style.whiteSpace='pre-wrap';
  show('Reading the UPS stay...');
  try{
    var r=await api('GET','/ups/stays'+(id?'?id='+encodeURIComponent(id):''));
    if(r.status==401){show('This link is not valid any more. Ask Devon for a new one.');return}
    if(r.status==403){show('Not allowed for your link.');return}
    if(!r.ok){show(r.j.detail||('Could not read: '+r.status));return}
    var rep=r.j.report;
    show((rep.current?'This stay: ':'')+rep.title);
    var t=document.createElement('div');t.textContent=rep.lines.join('\\n');o.appendChild(t);
    var others=(r.j.stays||[]).filter(function(x){return x.id!=rep.id});
    if(others.length){
      var h=document.createElement('div');h.textContent='\\nOther stays:';o.appendChild(h);
      others.forEach(function(x){
        var k=document.createElement('button');k.textContent=x.end?x.label:'This stay';
        k.style.cssText='display:block;width:100%;margin-top:6px;padding:10px 8px';
        k.onclick=function(){upsStays(x.end?x.id:null)};o.appendChild(k);
      });
    }
  }catch(e){show('Cannot reach the TV box. Are you on the RV Wi-Fi?')}
  finally{b.disabled=false}
}
async function camsCheck(){
  var b=document.getElementById('cc-go'),o=document.getElementById('tl-cams');
  b.disabled=true;o.textContent='';o.style.whiteSpace='pre-line';
  show('Asking each camera for a picture (up to 15 s)...');
  try{
    var r=await api('GET','/tools/cams');
    if(r.status==401){show('This link is not valid any more. Ask Devon for a new one.');return}
    if(r.status==403){show('Not allowed for your link.');return}
    if(!r.ok){show(r.j.detail||('Could not check: '+r.status));return}
    show(r.j.result=='ok'?'All cameras have video.':'No video from '+r.j.bad.join(', ')+'.');
    o.textContent=(r.j.lines||[]).join('\\n');
  }catch(e){show('Cannot reach the TV box. Are you on the RV Wi-Fi?')}
  finally{b.disabled=false}
}
var PC={armed:false,timer:null,tick:null,left:0};
var PC_WINDOW=15;
function pcReset(){
  PC.armed=false;if(PC.timer){clearTimeout(PC.timer);PC.timer=null}
  if(PC.tick){clearInterval(PC.tick);PC.tick=null}
  var b=document.getElementById('pc-go');b.textContent='Power cycle TV';b.classList.remove('on');
}
function pcTap(){
  if(!PC.armed){
    PC.armed=true;
    var b=document.getElementById('pc-go');b.classList.add('on');
    PC.left=PC_WINDOW;b.textContent='Tap again to cut TV power ('+PC.left+' s)';
    PC.tick=setInterval(function(){PC.left--;if(PC.left>0)b.textContent='Tap again to cut TV power ('+PC.left+' s)'},1000);
    PC.timer=setTimeout(function(){pcReset();show('Power cycle cancelled.')},PC_WINDOW*1000);
    var h=new Date().getHours();
    show('This cuts the TV power for about 10 seconds. The screen goes black for 1 to 3 minutes.'+(h>=6&&h<12?' It is call time: do this only if the TV is really stuck.':''));
    return;
  }
  pcReset();pcRun();
}
async function pcRun(){
  var b=document.getElementById('pc-go'),o=document.getElementById('tl-pc');
  b.disabled=true;o.textContent='';
  show('Cutting the TV power. It should be back in 1 to 3 minutes. Keep this page open.');
  try{
    var r=await api('POST','/tools/powercycle');
    if(r.status==401){show('This link is not valid any more. Ask Devon for a new one.');return}
    if(r.status==403){show('Not allowed for your link.');return}
    if(r.status==409){show('Already power cycling. Wait.');return}
    if(!r.ok){show(r.j.detail||('Could not power cycle: '+r.status));return}
    show(r.j.message||'Done.');o.textContent=r.j.message||'';
  }catch(e){show('Lost contact with the TV box. The power cycle may still be running: wait 3 minutes, then check the TV.')}
  finally{b.disabled=false}
}
var PM={armed:false,timer:null,tick:null,left:0,seq:0,copied:''};
var PM_WINDOW=30;
var PM_WARN='Tap again to prep: it turns the TV off, quits every app and stops the RV TV service on the mini.';
function pmReset(){
  PM.armed=false;PM.seq++;if(PM.timer){clearTimeout(PM.timer);PM.timer=null}
  if(PM.tick){clearInterval(PM.tick);PM.tick=null}
  var b=document.getElementById('pm-go');b.textContent='Prep for move';b.classList.remove('on');
}
// First tap: copies the move address and arms the button, starts nothing. Second tap: the full prep.
function pmTap(){
  if(!PM.armed){
    PM.armed=true;PM.copied='';
    var b=document.getElementById('pm-go');b.classList.add('on');
    PM.left=PM_WINDOW;b.textContent='Tap again to prep ('+PM.left+' s)';
    PM.tick=setInterval(function(){PM.left--;if(PM.left>0)b.textContent='Tap again to prep ('+PM.left+' s)'},1000);
    PM.timer=setTimeout(function(){pmReset();show('Prep not started.'+(PM.copied?' The address is still copied.':''))},PM_WINDOW*1000);
    show('Getting the address... '+PM_WARN);
    pmFirst(++PM.seq);
    return;
  }
  pmReset();pmRun(false);
}
async function pmFirst(seq){
  var m;
  try{
    var r=await api('GET','/tools/prepmove/destination');
    if(seq!=PM.seq)return;                  // tapped again or timed out meanwhile: the prep copies it itself
    if(r.status==401){pmReset();show('This link is not valid any more. Ask Devon for a new one.');return}
    if(r.status==403){pmReset();show('Not allowed for your link.');return}
    if(!r.ok)m='Could not get the address.';
    else{
      var d=r.j.destination,c=pmDest(d);
      m=!c?'No move address found.':PM.copied?'Copied: '+d.address+'.':'Address: '+d.address+'.'+c;
    }
  }catch(e){if(seq!=PM.seq)return;m='Could not get the address.'}
  show(m+' '+PM_WARN);
}
var pmAddr='';
function bbCopy(t){
  var h=window.webkit&&window.webkit.messageHandlers&&window.webkit.messageHandlers.batbelt;
  if(!h)return false;
  h.postMessage({copy:t});return true;
}
function copyAddr(){
  var ta=document.createElement('textarea');ta.value=pmAddr;ta.setAttribute('readonly','');
  ta.style.position='fixed';ta.style.opacity='0';document.body.appendChild(ta);
  ta.select();ta.setSelectionRange(0,ta.value.length);
  var ok=false;try{ok=document.execCommand('copy')}catch(e){}
  document.body.removeChild(ta);
  show(ok?'Copied: '+pmAddr:'Could not copy. Press and hold the address to copy it.');
}
function pmDest(d,keep){
  var box=document.getElementById('pm-copy');
  if(!d||!d.address){box.hidden=true;return ''}
  pmAddr=d.address;document.getElementById('pm-addr').textContent=d.address;box.hidden=false;
  if(keep&&PM.copied==d.address)return ' The address was copied on the first tap.';
  if(!bbCopy(d.address))return ' Tap Copy below for the address.';
  PM.copied=d.address;return ' Copied the address.';
}
async function pmRun(dry){
  show(dry?'Testing the prep...':'Starting the prep...');
  try{
    var r=await api('POST','/tools/prepmove/start'+(dry?'?dry_run=1':''));
    if(r.status==401){show('This link is not valid any more. Ask Devon for a new one.');return}
    if(r.status==403){show('Not allowed for your link.');return}
    if(r.status==409){show('Already prepping.');return}
    if(!r.ok){show('Could not start: '+(r.j.detail||r.status));return}
    var c=pmDest(r.j.destination,!dry);
    if(dry){show('Testing. Results show here in about 30 seconds.'+c);setTimeout(toolsInfo,20000);setTimeout(toolsInfo,40000)}
    else show('Prepping. This page goes quiet in about a minute'+(r.j.text_to_you?', then you get a text when the mini is ready.':'. No TV_TEXT_SELF is set, so no text will come: wait 2 minutes before cutting power.')+c);
  }catch(e){show('Cannot reach the TV box. Are you on the RV Wi-Fi?')}
}
function ntClock(s){s=Math.max(0,Math.round(s));return Math.floor(s/60)+':'+('0'+(s%60)).slice(-2)}
var NTICON=['✓','▲','✕'];
function ntSet(id,t){document.getElementById(id).textContent=t}
function ntNum(v,u,d){return (v===null||v===undefined)?'-':Number(v).toFixed(d||0)+(u||'')}
function ntRender(j){
  document.getElementById('nt-go10').disabled=j.running;
  document.getElementById('nt-go1').disabled=j.running;
  document.getElementById('nt-stop').disabled=!j.running;
  var pr=document.getElementById('nt-prog');pr.hidden=!j.running;
  if(j.running){
    var f=j.duration_s?Math.min(1,j.elapsed_s/j.duration_s):0;
    document.getElementById('nt-bar').style.width=(f*100).toFixed(1)+'%';
    ntSet('nt-ptxt',j.phase==='speed'?'Speed check (download, then upload)...':'Testing '+ntClock(j.elapsed_s)+(j.duration_s?' of '+ntClock(j.duration_s):''));
  }
  var L=j.last,res=document.getElementById('nt-res');
  res.hidden=!L;
  document.getElementById('nt-rep').disabled=!L;
  if(L){
    var rk=(L.rank===0||L.rank===1||L.rank===2)?L.rank:2;
    ntSet('nt-verdict',NTICON[rk]+' '+(L.verdict||'').charAt(0)+(L.verdict||'').slice(1).toLowerCase());
    ntSet('nt-sum',(L.summary||'')+(L.why?' '+L.why:''));
    var sp=L.speed||{};
    document.getElementById('nt-dn-t').hidden=sp.down_mbps==null;document.getElementById('nt-up-t').hidden=sp.up_mbps==null;
    ntSet('nt-dn',ntNum(sp.down_mbps,' Mbit/s'));ntSet('nt-up',ntNum(sp.up_mbps,' Mbit/s',1));
    var d=L.started?new Date(L.started*1000).toLocaleString([],{weekday:'short',hour:'numeric',minute:'2-digit'}):'';
    var len=L.sent>=60?Math.round(L.sent/60*10)/10+' min':(L.sent||0)+' s';
    ntSet('nt-when',[L.site||L.place||'place unknown',d,len+(L.partial?' (stopped early)':'')+(L.udp?'':', ping only')].join(' · '));
    var n=L.numbers||{};
    ntSet('nt-score',ntNum(L.mos,' / 5',1));ntSet('nt-rtt',ntNum(n.rtt_avg,' ms'));ntSet('nt-p95',ntNum(n.rtt_p95,' ms'));
    ntSet('nt-jit',ntNum(n.jitter_ms,' ms',1));ntSet('nt-loss',ntNum(n.loss_pct,' %',1));ntSet('nt-drop',ntNum(n.longest_lost,' s'));
    var ul=document.getElementById('nt-notes');ul.textContent='';
    (L.notes||[]).forEach(function(t){var li=document.createElement('li');li.textContent=t;ul.appendChild(li)});
  }
  if(j.running)show('Network test running...');
  else if(j.error)show('The test did not run: '+j.error);
  else show(L?'Last test is below.':'No test yet. Press Start.');
}
async function dishShow(){
  var box=document.getElementById('dish-res');
  show('Asking the dish...');
  try{
    var r=await api('GET','/tools/dish');
    if(!r.ok){show('Dish stats unavailable ('+(r.j.detail||r.status)+')');return}
    var j=r.j,s=j.status;box.hidden=false;
    if(!s){ntSet('dish-head','\u26a0\ufe0f Dish not answering');ntSet('dish-sub',j.error||'');}
    else{
      var ok=s.ready&&!s.disabled&&!(j.alert_words||[]).length;
      ntSet('dish-head',(ok?'\u2705 ':'\u26a0\ufe0f ')+(s.ready?'Dish connected':'Dish not ready')+((j.alert_words||[]).length?': '+j.alert_words.join(', '):''));
      var up=s.uptime_s||0,d=Math.floor(up/86400),h=Math.floor(up%86400/3600);
      ntSet('dish-sub','Up '+(d?d+' d ':'')+h+' h \u00b7 software '+(s.software||'?')+' \u00b7 '+(s.gps_sats||0)+' GPS satellites');
      ntSet('dish-obs',ntNum(s.obstructed_pct,' %',2));ntSet('dish-pop',ntNum(s.pop_rtt_ms,' ms'));
      var off=s.azimuth_off_deg;
      ntSet('dish-az',off==null?'-':(Math.abs(off)<5?'on target':Math.abs(Math.round(off))+'\u00b0 off'));
    }
    var bc=j.by_cause||{},parts=Object.keys(bc).map(function(k){return bc[k]+' '+k});
    ntSet('dish-out',String(j.outages||0));
    var ul=document.getElementById('dish-ev');ul.textContent='';
    if(parts.length){var li=document.createElement('li');li.textContent='Outages: '+parts.join(', ')+' ('+ntNum(j.outage_seconds,' s',1)+' in all).';ul.appendChild(li)}
    (j.events||[]).slice(0,5).forEach(function(e){
      var li=document.createElement('li');
      li.textContent=new Date(e.start*1000).toLocaleString([],{weekday:'short',hour:'numeric',minute:'2-digit'})+': '+e.words+' ('+ntNum(e.seconds,' s',1)+')';
      ul.appendChild(li)});
    if(j.event_count>5){var li=document.createElement('li');li.textContent=(j.event_count-5)+' more in the last 24 h.';ul.appendChild(li)}
    show(s?'Dish stats are below.':'The dish did not answer.');
  }catch(e){show('Cannot reach the TV box. Are you on the RV Wi-Fi?')}
}
async function ntRefresh(){
  try{
    var r=await api('GET','/tools/nettest/status');
    if(r.status==401){show('This link is not valid any more. Ask Devon for a new one.');return}
    if(r.status==403){show('Not allowed for your link.');return}
    if(!r.ok){show('Status unavailable ('+(r.j.detail||r.status)+')');return}
    ntRender(r.j);
  }catch(e){show('Cannot reach the TV box. Are you on the RV Wi-Fi?')}
}
async function ntStart(sec){
  show('Starting the '+(sec>=600?'10 minute':'1 minute')+' test...');
  try{
    var r=await api('POST','/tools/nettest/start?seconds='+sec);
    if(r.status==409){show('A test is already running.')}
    else if(!r.ok){show('Could not start: '+(r.j.detail||r.status));return}
  }catch(e){show('Cannot reach the TV box. Are you on the RV Wi-Fi?');return}
  ntRefresh();
}
async function ntStop(){
  show('Stopping...');
  try{await api('POST','/tools/nettest/stop')}catch(e){show('Cannot reach the TV box.');return}
  setTimeout(ntRefresh,1500);
}
var SITE={map:null,layer:null,pins:[],sel:-1,cand:null,nameTouched:false,runsFor:'',seq:0};
async function apiJson(method,path,body){
  var r=await fetch(path,{method:method,headers:{Authorization:'Bearer '+T,'Content-Type':'application/json'},body:JSON.stringify(body)});
  var j={};try{j=await r.json()}catch(e){}
  return {ok:r.ok,status:r.status,j:j};
}
function siteLeaflet(){
  return new Promise(function(ok,bad){
    if(window.L){ok();return}
    var c=document.createElement('link');c.rel='stylesheet';c.href='/display/static/vendor/leaflet.css';document.head.appendChild(c);
    var s=document.createElement('script');s.src='/display/static/vendor/leaflet.js';s.onload=ok;s.onerror=bad;document.head.appendChild(s);
  });
}
function siteMapInit(){
  if(SITE.map){SITE.map.invalidateSize();return}
  var m=L.map('site-map',{zoomControl:true,attributionControl:true,tap:true});
  m.attributionControl.setPrefix(false);
  L.tileLayer('https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{z}/{y}/{x}',{maxZoom:19,maxNativeZoom:18,attribution:'Esri'}).addTo(m);
  L.tileLayer('https://server.arcgisonline.com/ArcGIS/rest/services/Reference/World_Boundaries_and_Places/MapServer/tile/{z}/{y}/{x}',{maxZoom:19,maxNativeZoom:18}).addTo(m);
  SITE.layer=L.layerGroup().addTo(m);
  m.setView([44.5,-123],6);
  m.on('click',function(e){siteDrop(e.latlng.lat,e.latlng.lng)});
  SITE.map=m;
}
function siteWhen(t){return new Date(t*1000).toLocaleString([],{weekday:'short',hour:'numeric',minute:'2-digit'})}
function siteDist(m){return m<1000?Math.round(m)+' m':(m/1000).toFixed(1)+' km'}
function siteBuildPins(c){
  var pins=[],n=0;
  (c.sites||[]).forEach(function(x){pins.push({kind:'site',id:x.id,lat:x.lat,lon:x.lon,tag:x.name,title:x.name,sub:'Saved site, '+siteDist(x.dist_m)+' from the Mac',name:x.name})});
  (c.parks||[]).forEach(function(x){n++;pins.push({kind:'car',lat:x.lat,lon:x.lon,tag:n+' · '+siteWhen(x.at),title:'Car stop '+n,sub:'Parked '+siteWhen(x.at)+', '+siteDist(x.dist_m)+' from the Mac',mark:String(n)})});
  if(c.mac)pins.push({kind:'mac',lat:c.mac.lat,lon:c.mac.lon,tag:'Mac',dir:'bottom',title:'Where the Mac is',sub:(c.mac.place||'')+(c.mac.accuracy_m!=null?' (±'+c.mac.accuracy_m+' m)':'')+(c.mac.age_s>1800?', position is '+Math.round(c.mac.age_s/3600)+' h old':''),mark:'M'});
  return pins;
}
function siteDraw(){
  SITE.layer.clearLayers();
  SITE.pins.forEach(function(p,i){
    var cls='sp '+p.kind+(i===SITE.sel?' sel':'');
    var ic=L.divIcon({className:'',html:'<div class="'+cls+'"></div>',iconSize:[26,26],iconAnchor:[13,13]});
    var mk=L.marker([p.lat,p.lon],{icon:ic,zIndexOffset:i===SITE.sel?1000:0}).addTo(SITE.layer);
    var el=mk.getElement();
    if(el&&el.firstChild)el.firstChild.textContent=p.mark||(p.kind==='site'?'S':'+');
    var tip=document.createElement('span');tip.textContent=p.tag;
    var dn=p.dir==='bottom';mk.bindTooltip(tip,{permanent:true,direction:dn?'bottom':'top',offset:[0,dn?16:-16],className:'sptip'});
    mk.on('click',function(ev){L.DomEvent.stopPropagation(ev);siteSelect(i)});
  });
}
function siteFit(){
  var sel=SITE.pins[SITE.sel];if(!sel)return;
  var b=SITE.pins.filter(function(p){return SITE.map.distance([p.lat,p.lon],[sel.lat,sel.lon])<=600}).map(function(p){return [p.lat,p.lon]});
  if(b.length<2)SITE.map.setView([sel.lat,sel.lon],17);
  else SITE.map.fitBounds(b,{padding:[60,60],maxZoom:18});
}
function siteRows(){
  var box=document.getElementById('site-pins');box.textContent='';
  SITE.pins.forEach(function(p,i){
    var d=document.createElement('div');d.className='prow'+(i===SITE.sel?' sel':'');d.setAttribute('role','button');d.tabIndex=0;
    d.appendChild(document.createTextNode(p.title));
    var sm=document.createElement('small');sm.textContent=p.sub||'';d.appendChild(sm);
    d.onclick=function(){siteSelect(i)};
    box.appendChild(d);
  });
}
function siteDrop(lat,lon){
  SITE.pins=SITE.pins.filter(function(p){return p.kind!=='drop'});
  SITE.pins.push({kind:'drop',lat:lat,lon:lon,tag:'Dropped pin',title:'Dropped pin',sub:lat.toFixed(5)+', '+lon.toFixed(5),mark:'*'});
  siteSelect(SITE.pins.length-1);
}
function siteSelect(i){
  SITE.sel=i;
  var p=SITE.pins[i];
  var nm=document.getElementById('site-name');
  if(p.kind==='site'){nm.value=p.name;nm.disabled=true;SITE.nameTouched=false}
  else{
    nm.disabled=false;
    if(!SITE.nameTouched){
      var sh=SITE.cand&&SITE.cand.sheet;
      nm.value=(sh&&sh.camp)||(SITE.cand&&SITE.cand.mac&&SITE.cand.mac.place)||'';
    }
  }
  siteDraw();siteRows();siteRuns();
  document.getElementById('site-save').disabled=false;
}
async function siteRuns(){
  var p=SITE.pins[SITE.sel];if(!p)return;
  var key=p.lat+','+p.lon,my=++SITE.seq;
  var box=document.getElementById('site-runs');box.textContent='Checking earlier tests...';
  var r;
  try{r=await api('GET','/tools/site/preview?lat='+encodeURIComponent(p.lat)+'&lon='+encodeURIComponent(p.lon))}
  catch(e){box.textContent='Could not list earlier tests.';return}
  if(my!==SITE.seq)return;
  box.textContent='';
  if(!r.ok){box.textContent='Could not list earlier tests ('+(r.j.detail||r.status)+').';return}
  var runs=(r.j.runs||[]).slice().sort(function(a,b){return b.started-a.started});
  if(!runs.length){box.textContent='No earlier tests since your last Set location. Tests from now on tag themselves here.';return}
  runs.forEach(function(x){
    var row=document.createElement('label');row.className='runrow';
    var cb=document.createElement('input');cb.type='checkbox';cb.checked=!!x.suggest;cb.dataset.id=x.id;row.appendChild(cb);
    var tx=document.createElement('div');
    tx.appendChild(document.createTextNode(siteWhen(x.started)+' · '+(x.place||'place unknown')+(x.short?' (short)':'')));
    var sm=document.createElement('small');sm.textContent=x.reason||'';tx.appendChild(sm);
    row.appendChild(tx);box.appendChild(row);
  });
}
async function siteOpen(){
  view('site');show('Looking up where the Mac and the car are...');
  document.getElementById('site-save').disabled=true;
  document.getElementById('site-runs').textContent='';
  document.getElementById('site-pins').textContent='';
  SITE.pins=[];SITE.sel=-1;SITE.nameTouched=false;
  try{await siteLeaflet()}catch(e){show('The map did not load. Is the Mac online?');return}
  siteMapInit();
  var nm=document.getElementById('site-name');
  nm.oninput=function(){SITE.nameTouched=true};
  var r;
  try{r=await api('GET','/tools/site/candidates')}
  catch(e){show('Cannot reach the TV box. Are you on the RV Wi-Fi?');return}
  if(r.status==401){show('This link is not valid any more. Ask Devon for a new one.');return}
  if(r.status==403){show('Not allowed for your link.');return}
  if(!r.ok){show('Could not look up positions ('+(r.j.detail||r.status)+')');return}
  var c=r.j;SITE.cand=c;
  document.getElementById('site-sum').textContent=c.current?('Tests here are tagged '+c.current.name+'.'):'No saved site here yet.';
  var sub=[];
  if(c.mac&&c.mac.age_s>1800)sub.push('The position from the Mac is '+Math.round(c.mac.age_s/3600)+' h old, so check the pin.');
  if(c.sheet&&(c.sheet.camp||c.sheet.city))sub.push('Sheet for today: '+[c.sheet.camp,c.sheet.city].filter(Boolean).join(', ')+'.');
  document.getElementById('site-sub').textContent=sub.join(' ');
  SITE.pins=siteBuildPins(c);
  if(!SITE.pins.length){
    SITE.map.setView([44.5,-123],6);SITE.map.invalidateSize();siteRows();
    show('No position from the Mac or the car yet. Zoom the map and tap where the dish is.');return;
  }
  var pick=SITE.pins.findIndex(function(p){return c.current&&p.kind==='site'&&p.id===c.current.id});
  if(pick<0)pick=SITE.pins.findIndex(function(p){return p.kind==='car'});
  if(pick<0)pick=SITE.pins.findIndex(function(p){return p.kind==='mac'});
  SITE.map.invalidateSize();
  siteSelect(pick);siteFit();
  show('Choose where the dish is, check the name, and save.');
}
async function siteSave(){
  var p=SITE.pins[SITE.sel];if(!p)return;
  var name=document.getElementById('site-name').value.trim();
  if(!name){show('Type a name for this campground first.');return}
  var ids=[];document.querySelectorAll('#site-runs input[type=checkbox]').forEach(function(c){if(c.checked)ids.push(c.dataset.id)});
  var b=document.getElementById('site-save');b.disabled=true;show('Saving...');
  var r;
  try{r=await apiJson('POST','/tools/site/set',{name:name,lat:p.lat,lon:p.lon,ids:ids,source:p.kind})}
  catch(e){b.disabled=false;show('Cannot reach the TV box. Are you on the RV Wi-Fi?');return}
  if(!r.ok){b.disabled=false;show('Could not save: '+(r.j.detail||r.status));return}
  var n=r.j.retagged;
  view('nettest');
  var msg='Saved '+r.j.site.name+'. '+n+' earlier test'+(n===1?'':'s')+' tagged. Tests from now on here tag themselves.';
  document.getElementById('nt-site').textContent=msg;
  show(msg);
}
async function ntShow(kind){
  view('report');show('Loading...');
  var f=document.getElementById('rep');f.srcdoc='';
  try{
    var r=await fetch('/tools/nettest/'+kind,{headers:{Authorization:'Bearer '+T}});
    var t=await r.text();
    if(!r.ok){var m='';try{m=JSON.parse(t).detail}catch(e){}show(m||('Could not load ('+r.status+')'));return}
    f.srcdoc=t;show(kind==='report'?'Report. Touch the graphs for the numbers.':'Compare places. Tick runs in the table to show them.');
  }catch(e){show('Cannot reach the TV box. Are you on the RV Wi-Fi?')}
}
async function loadCams(){
  var box=document.getElementById('canny-btns');
  try{
    var d=await api('GET','/display/state');
    if(!d.ok||!d.j.cams)return;
    box.innerHTML='';
    d.j.cams.forEach(function(c){
      var b=document.createElement('button');
      b.dataset.act='display';
      b.textContent=c.live?c.label:c.label+' (not connected)';
      if(!c.live)b.style.opacity='.5';
      b.onclick=function(){camGo(c.id,c.label)};
      box.appendChild(b);
    });
    applyPerms();
  }catch(e){show('Cannot reach the TV box. Are you on the RV Wi-Fi?')}
}
var PICAM={id:null,label:'',busy:false,url:null};
async function loadPicams(){
  var box=document.getElementById('picam-btns');
  try{
    var d=await api('GET','/display/state');
    if(!d.ok||!d.j.picams)return;
    box.innerHTML='';
    d.j.picams.forEach(function(c){
      var b=document.createElement('button');
      b.dataset.act='display';
      b.textContent=c.label;
      if(d.j.picams.length%2&&c===d.j.picams[d.j.picams.length-1])b.className='wide';
      b.onclick=function(){picamShot(c.id,c.label)};
      box.appendChild(b);
    });
    applyPerms();
  }catch(e){show('Cannot reach the TV box. Are you on the RV Wi-Fi?')}
}
function picamAgain(){if(PICAM.id)picamShot(PICAM.id,PICAM.label)}
async function picamShot(id,label){
  if(PICAM.busy)return;
  var img=document.getElementById('picam-img');
  PICAM.busy=true;PICAM.id=id;PICAM.label=label;img.classList.add('busy');
  show('Taking a picture on '+label+' (about 10 s)...');
  try{
    var r=await fetch('/display/picam/'+encodeURIComponent(id)+'/photo',{headers:{Authorization:'Bearer '+T}});
    if(r.status==401){show('This link is not valid any more. Ask Devon for a new one.');return}
    if(r.status==403){show('Not allowed for your link.');return}
    if(!r.ok){var m='';try{m=(await r.json()).detail}catch(e){}show(m||('No picture ('+r.status+')'));return}
    var url=URL.createObjectURL(await r.blob()), old=PICAM.url;
    img.onload=function(){
      if(old)URL.revokeObjectURL(old);
      var t=new Date();
      show(label+', '+img.naturalWidth+' x '+img.naturalHeight+', '+t.toLocaleTimeString([],{hour:'numeric',minute:'2-digit',second:'2-digit'})+'. Tap the picture for a new one.');
    };
    PICAM.url=url;img.src=url;img.hidden=false;
  }catch(e){show('Cannot reach the TV box. Are you on the RV Wi-Fi?')}
  finally{PICAM.busy=false;img.classList.remove('busy')}
}
function camGo(id,label){
  go('/display/cams?cam='+encodeURIComponent(id),'Opening '+label+' (up to 40 s)...');
}
function mxTv(){
  var on=document.getElementById('mx-tv').checked;
  document.querySelector('.mx-tv').classList.toggle('on',on);
  document.querySelectorAll('.mx-ctl').forEach(function(b){b.disabled=!on});
}
async function matrix(){
  if(document.getElementById('mx-tv').checked){matrixTv();return}
  show('Opening the cameras...');
  try{
    var r=await api('POST','/batcam/link');
    if(r.status==401){show('This link is not valid any more. Ask Devon for a new one.');return}
    if(r.status==403){show('Not allowed for your link.');return}
    if(!r.ok||!r.j.url){show(r.j.detail||('Could not open the cameras ('+r.status+')'));return}
    location.href=r.j.url;
  }catch(e){show('Cannot reach the TV box. Are you on the RV Wi-Fi?')}
}
async function matrixTv(){
  show('Opening the cameras on the TV (turning it on if needed, up to 40 s)...');
  try{
    var r=await api('POST','/display/batcam?page=watch');
    if(r.status==401){show('This link is not valid any more. Ask Devon for a new one.');return}
    if(r.status==403){show('Not allowed for your link.');return}
    if(!r.ok){show(r.j.detail||('Could not open the cameras ('+r.status+')'));return}
    var say=[];
    if(r.j.tv&&r.j.tv!=='on')say.push('TV: '+r.j.tv);
    if(r.j.signin&&r.j.signin!=='handoff')say.push('opened without sign-in, '+r.j.signin);
    show(say.length?'Cameras opened on the TV, but '+say.join('; ')+'.':'Cameras are on the TV.');
  }catch(e){show('Cannot reach the TV box. Are you on the RV Wi-Fi?')}
}
var CAMSAY={top:'Top',bottom:'Bottom',past:'PAST',new:'NEW'};
async function cam(action){
  show(CAMSAY[action]+'...');
  try{
    var r=await api('POST','/display/batcam/do?action='+action);
    if(r.status==401){show('This link is not valid any more. Ask Devon for a new one.');return}
    if(r.status==403){show('Not allowed for your link.');return}
    if(!r.ok){show(r.j.detail||('Could not do that ('+r.status+')'));return}
    var t=r.j.result||'';
    if(t.indexOf('no-camera')==0){show('The cameras are not on the TV. Tick TV and press Matrix first.');return}
    show(CAMSAY[action]+(t.indexOf('ok ')==0?'':' ('+t+')'));
  }catch(e){show('Cannot reach the TV box. Are you on the RV Wi-Fi?')}
}
async function home(){
  view('main');
  try{await api('POST','/display/batcam/close')}catch(e){}
  setTimeout(refresh,800);
}
async function setPlace(ev){
  ev.preventDefault();
  var p=document.getElementById('place').value.trim();
  if(!p)return;
  show('Looking up '+p+'...');
  try{
    var r=await api('POST','/display/location?place='+encodeURIComponent(p));
    if(!r.ok){show(r.j.detail||('Could not set the place ('+r.status+')'));return}
    show('Weather place set to '+r.j.label);
    document.getElementById('place').value='';
  }catch(e){show('Cannot reach the TV box.')}
}
async function refresh(){
  try{
    if(!ME){
      var w=await api('GET','/whoami');
      if(w.status==401){show('This link is not valid any more. Ask Devon for a new one.');return}
      if(!w.ok){show('Status unavailable');return}
      ME=w.j;applyPerms();
    }
    var r=await api('GET','/status');
    if(r.status==401){show('This link is not valid any more. Ask Devon for a new one.');return}
    if(!r.ok){show('Status unavailable');return}
    var j=r.j, line;
    if(j.power!='on'){line='TV is off'}
    else{line='TV is on'+(j.volume!=null?' - volume '+j.volume:'')+(j.muted?' (muted)':'')}
    LT.list=j.lights||[];lightsShow();
    var lit=LT.list.filter(function(l){return l.on}).map(function(l){return l.label.toLowerCase()});
    if(LT.list.length)line+=' - '+(lit.length?lit.join(', ')+' light'+(lit.length>1?'s':'')+' on':'lights off');
    if(j.away)line='AWAY - '+line;
    VOL.tv=j.power=='on'&&j.volume!=null?j.volume:null;VOL.muted=!!j.muted;
    if(VOL.tv!=null&&!VOL.touched)document.getElementById('volr').value=VOL.tv;
    volShow();
    if(can('display')||can('board')){
      var d=await api('GET','/display/state');
      if(d.ok&&d.j.open)line+=d.j.page==='sheet'?' - sheet open on the Mac':' - dashboard open';
      if(d.ok&&d.j.batcam)line+=' - BatCam open on the Mac';
      if(d.ok&&d.j.map&&!BB.touched){document.getElementById('bbr').value=d.j.map.miles;bbShow()}
    }
    if(CUR!=='nettest'&&CUR!=='report')show(line);
  }catch(e){show('Cannot reach the TV box. Are you on the RV Wi-Fi?')}
}
bbInit();refresh();setInterval(refresh,15000);
</script></body></html>"""


@app.get("/guest", response_class=HTMLResponse)
async def guest_page():
    # The page holds no secrets; the token comes from the URL fragment (#token),
    # which browsers never send to the server or put in logs.
    return GUEST_PAGE


async def pair():
    print(f"Pairing with {TV_IP}. Watch the TV and accept the prompt with the remote.")
    ws = await tv_connect(connect_timeout=10, register_timeout=120)
    await ws.close()
    print(f"Paired. Key saved to {KEYFILE}")


def base_url():
    return os.environ.get("TV_BASE_URL", f"http://{BIND}:{SERVER_PORT}").rstrip("/")


def token_cmd(args):
    cmd = args[0] if args else "list"
    data = load_tokens()
    if cmd == "add" and len(args) >= 2:
        name = args[1]
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,32}", name):
            sys.exit("name: letters, digits, - and _ only")
        if name in data:
            sys.exit(f"{name} already exists (revoke it first to rotate)")
        rec = {"token": secrets.token_urlsafe(24)}
        acts = [a for a in GUEST_ACTIONS if not ("--no-off" in args and a == "power_off")]
        if "--full" in args:
            acts += [a for a in OWNER_ACTIONS if a not in acts]   # the owner's own links: everything but admin
        if "--display" in args:
            acts.append("display")      # may open and close the dashboard on the Mac
        if "--stops" in args:
            acts = ["stops"]            # the phone's parking automation: nothing else
        if "--location" in args:
            acts += [a for a in ("stops", "location") if a not in acts]   # BatBelt: reports stays, sets "RV is here"
        if "--remote" in args and "remote" not in acts:
            acts.append("remote")       # Remote page: arrows/OK/Back/Home, play/pause, screen off/on
        if acts != GUEST_ACTIONS:
            rec["actions"] = acts
        data[name] = rec
        save_tokens(data)
        if "--stops" in args:
            print(f"Added {name} (may only report parking). Token for the Shortcut:\n  {rec['token']}")
        else:
            print(f"Added {name}. Send them this link:\n  {base_url()}/guest#{rec['token']}")
    elif cmd == "revoke" and len(args) >= 2:
        if data.pop(args[1], None) is None:
            sys.exit("no such guest")
        save_tokens(data)
        print(f"Revoked {args[1]}.")
    elif cmd == "allow" and len(args) >= 3 and args[1] in data:
        bad = [a for a in args[2:] if a not in ALL_ACTIONS or a == "admin"]
        if bad:
            sys.exit("action: one of " + ", ".join(a for a in ALL_ACTIONS if a != "admin"))
        rec = data[args[1]]
        acts = list(rec.get("actions", GUEST_ACTIONS))
        acts += [a for a in dict.fromkeys(args[2:]) if a not in acts]
        rec["actions"] = acts
        save_tokens(data)
        print(f"{args[1]} may now: {','.join(acts)} (same link)")
    elif cmd == "list":
        for n, r in data.items():
            acts = r.get("actions")
            print(f"{n}: {'custom ' + ','.join(acts) if acts else 'default guest'}")
        if not data:
            print("(no guests)")
    elif cmd == "link" and len(args) >= 2 and args[1] in data:
        print(f"{base_url()}/guest#{data[args[1]]['token']}")
    else:
        sys.exit("usage: tvserver.py token add NAME [--no-off] [--display] [--stops] [--location] [--remote] [--full] | allow NAME ACTION... | revoke NAME | list | link NAME")


def log_config_with_times():
    """uvicorn's own logging setup with a time in front of every line, access lines included. Without it the log
    could not say when the TV was switched on. The UTC offset tells apart the hour that repeats when the clocks
    go back."""
    import copy
    import uvicorn.config
    cfg = copy.deepcopy(uvicorn.config.LOGGING_CONFIG)
    for name in ("default", "access"):
        fmt = cfg["formatters"][name]
        fmt["fmt"] = "%(asctime)s " + fmt["fmt"]
        fmt["datefmt"] = "%Y-%m-%d %H:%M:%S%z"
    return cfg


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "pair":
        asyncio.run(pair())
    elif len(sys.argv) > 1 and sys.argv[1] == "token":
        token_cmd(sys.argv[2:])
    elif len(sys.argv) > 2 and sys.argv[1] == "stops" and sys.argv[2] == "compare":
        stops_compare_cmd(sys.argv[2:])
    else:
        if not TV_TOKEN:
            sys.exit("TV_TOKEN is not set (put it in tv.env). Refusing to start without auth.")
        import uvicorn
        cfg = uvicorn.Config(app, log_level="info", log_config=log_config_with_times(),
                             proxy_headers=True, forwarded_allow_ips="127.0.0.1")
        socks = []
        for host, port in [(BIND, SERVER_PORT)] + ([("127.0.0.1", LOCAL_PORT)] if LOCAL_PORT else []):
            sk = socket.socket(socket.AF_INET6 if ":" in host else socket.AF_INET, socket.SOCK_STREAM)
            sk.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sk.bind((host, port))
            sk.set_inheritable(True)
            socks.append(sk)
            log.info("listening on %s:%d", host, port)
        uvicorn.Server(cfg).run(sockets=socks)
