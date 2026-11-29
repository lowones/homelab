#!/usr/bin/env python3
"""Apple push notifications (APNs) to BatBelt, with no extra packages: the token-based JWT is signed by the
system `openssl` (ES256 with the team's .p8 key) and sent over HTTP/2 by the system `curl`.

  make_jwt(key_file, key_id, team_id) -> "header.claims.signature"   (Apple wants it reused, renewed within the hour)
  send(device, payload, jwt, topic, env) -> (http_status, reason)    (200 = accepted by Apple)

The key never leaves the file: openssl reads it, and the JWT goes to curl on stdin, not on the command line.
Standard library only (Python 3.9 compatible). tvserver.py calls these from /push/* and the Away reminder.
"""
import base64
import json
import re
import subprocess
import time

HOSTS = {"sandbox": "https://api.sandbox.push.apple.com", "production": "https://api.push.apple.com"}
DEVICE_RE = re.compile(r"^[0-9a-f]{64,200}$")
# Apple's answers that mean the device token is dead: forget it
GONE = {"BadDeviceToken", "Unregistered", "DeviceTokenNotForTopic", "ExpiredToken"}


class PushError(Exception):
    pass


def _b64(b):
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def der_to_raw(der):
    """An ECDSA signature as openssl writes it (DER SEQUENCE of two INTEGERs) -> the 64 bytes r || s a JWT wants."""
    try:
        if der[0] != 0x30:
            raise ValueError
        i = 2 if der[1] < 0x80 else 2 + (der[1] & 0x7F)
        parts = []
        for _ in range(2):
            if der[i] != 0x02:
                raise ValueError
            n = der[i + 1]
            v = der[i + 2:i + 2 + n].lstrip(b"\x00")
            if len(v) > 32:
                raise ValueError
            parts.append(v.rjust(32, b"\x00"))
            i += 2 + n
        return parts[0] + parts[1]
    except (IndexError, ValueError):
        raise PushError("openssl gave a signature that is not ECDSA P-256")


def make_jwt(key_file, key_id, team_id, now=None, openssl="openssl"):
    head = _b64(json.dumps({"alg": "ES256", "kid": key_id}, separators=(",", ":")).encode())
    claims = _b64(json.dumps({"iss": team_id, "iat": int(now or time.time())}, separators=(",", ":")).encode())
    msg = ("%s.%s" % (head, claims)).encode()
    try:
        r = subprocess.run([openssl, "dgst", "-sha256", "-sign", str(key_file)], input=msg, capture_output=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise PushError("openssl did not run: %s" % e)
    if r.returncode or not r.stdout:
        raise PushError("openssl could not sign with the key (%s)" % r.stderr.decode(errors="replace").strip()[:200])
    return msg.decode() + "." + _b64(der_to_raw(r.stdout))


def payload(title, body, sound=True):
    aps = {"alert": {"title": title, "body": body}}
    if sound:
        aps["sound"] = "default"
    return {"aps": aps}


def send(device, data, jwt, topic, env, curl="curl", timeout=15):
    """Sends one push. Returns (status, reason): 200 and None when Apple took it, else Apple's reason
    ("BadDeviceToken", "ExpiredProviderToken", ...). Raises PushError when curl itself fails (no network)."""
    if not DEVICE_RE.match(device or ""):
        return 400, "BadDeviceToken"
    if env not in HOSTS:
        return 400, "unknown environment %r" % env
    cfg = "\n".join(['header = "authorization: bearer %s"' % jwt, 'header = "apns-topic: %s"' % topic,
                     'header = "apns-push-type: alert"', 'header = "apns-priority: 10"']) + "\n"
    cmd = [curl, "-s", "--http2", "--max-time", str(timeout), "-o", "-", "-w", "\n%{http_code}", "-K", "-",
           "--data-binary", json.dumps(data, separators=(",", ":")), "%s/3/device/%s" % (HOSTS[env], device)]
    try:
        r = subprocess.run(cmd, input=cfg.encode(), capture_output=True, timeout=timeout + 5)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise PushError("curl did not run: %s" % e)
    out = r.stdout.decode(errors="replace").rsplit("\n", 1)
    code = int(out[-1]) if out[-1].strip().isdigit() else 0
    if r.returncode or not code:
        raise PushError("could not reach Apple (curl exit %d)" % r.returncode)
    reason = None
    if code != 200:
        try:
            reason = json.loads(out[0]).get("reason")
        except (ValueError, AttributeError):
            reason = out[0].strip()[:100] or None
    return code, reason
