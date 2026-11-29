#!/usr/bin/env python3
"""Family photos API (photos.low-ones.com): activities and their curated photos for the family displays.

Phones (GoatOverlord, later BatBelt and others) create an activity, ask for one-time upload links, send the original
and a display copy straight to Cloudflare R2, then mark each photo done. The API never handles photo bytes.

Auth: Authorization: Bearer <token>. Tokens are made on the server: `python app.py token add NAME` prints one; the
person is created with it. Only a hash of each token is stored.

Storage: R2 through its S3 interface (R2_ENDPOINT, R2_BUCKET, R2_ACCESS_KEY_ID, R2_SECRET_ACCESS_KEY), so Backblaze B2
or MinIO on the VPS disk are a settings change. Database: SQLite at $PHOTOS_DB (default /data/photos.db).
"""
import datetime
import hashlib
import os
import re
import secrets
import sqlite3
import sys
import threading
import time
import uuid

from fastapi import Depends, FastAPI, Header, HTTPException
from pydantic import BaseModel, Field

DB_PATH = os.environ.get("PHOTOS_DB", "/data/photos.db")
BUCKET = os.environ.get("R2_BUCKET", "")
LINK_TTL = 3600                         # seconds an upload link stays good
TYPES = {"heic": "image/heic", "heif": "image/heif", "jpg": "image/jpeg", "jpeg": "image/jpeg", "png": "image/png"}
SHA_RE = re.compile(r"^[0-9a-f]{64}$")

SCHEMA = """
CREATE TABLE IF NOT EXISTS people (id INTEGER PRIMARY KEY, name TEXT UNIQUE NOT NULL, created REAL NOT NULL);
CREATE TABLE IF NOT EXISTS tokens (hash TEXT PRIMARY KEY, person_id INTEGER NOT NULL REFERENCES people(id),
    name TEXT NOT NULL, created REAL NOT NULL, revoked REAL);
CREATE TABLE IF NOT EXISTS activities (id TEXT PRIMARY KEY, person_id INTEGER NOT NULL REFERENCES people(id),
    client_id TEXT NOT NULL, kind TEXT NOT NULL, title TEXT NOT NULL, start_at REAL NOT NULL, end_at REAL,
    journal TEXT, created REAL NOT NULL, updated REAL NOT NULL, UNIQUE (person_id, client_id));
CREATE TABLE IF NOT EXISTS media (id TEXT PRIMARY KEY, activity_id TEXT NOT NULL REFERENCES activities(id),
    person_id INTEGER NOT NULL REFERENCES people(id), client_id TEXT NOT NULL, kind TEXT NOT NULL DEFAULT 'photo',
    taken_at REAL, lat REAL, lon REAL, caption TEXT, sha256 TEXT NOT NULL, original_key TEXT NOT NULL,
    original_type TEXT NOT NULL, display_key TEXT NOT NULL, state TEXT NOT NULL, created REAL NOT NULL,
    uploaded REAL, UNIQUE (person_id, sha256));
"""

_local = threading.local()


def db():
    c = getattr(_local, "c", None)
    if c is None:
        os.makedirs(os.path.dirname(DB_PATH) or ".", exist_ok=True)
        c = sqlite3.connect(DB_PATH, isolation_level=None)
        c.row_factory = sqlite3.Row
        c.execute("PRAGMA journal_mode=WAL")
        c.execute("PRAGMA foreign_keys=ON")
        c.executescript(SCHEMA)
        _local.c = c
    return c


def _hash(token):
    return hashlib.sha256(token.encode()).hexdigest()


def add_token(name):
    """Makes a person called NAME (if new) and a token for them. Returns the token, which is not stored."""
    now = time.time()
    c = db()
    c.execute("INSERT OR IGNORE INTO people (name, created) VALUES (?, ?)", (name, now))
    pid = c.execute("SELECT id FROM people WHERE name = ?", (name,)).fetchone()["id"]
    tok = secrets.token_urlsafe(32)
    c.execute("INSERT INTO tokens (hash, person_id, name, created) VALUES (?, ?, ?, ?)", (_hash(tok), pid, name, now))
    return tok


# ---- storage --------------------------------------------------------------------------------------------------------
class R2:
    """Presigned PUT links and existence checks on the bucket. boto3 is imported on first use."""

    def __init__(self):
        self._c = None

    def client(self):
        if self._c is None:
            import boto3
            from botocore.config import Config
            self._c = boto3.client("s3", endpoint_url=os.environ["R2_ENDPOINT"], region_name="auto",
                                   aws_access_key_id=os.environ["R2_ACCESS_KEY_ID"],
                                   aws_secret_access_key=os.environ["R2_SECRET_ACCESS_KEY"],
                                   config=Config(signature_version="s3v4"))
        return self._c

    def put_link(self, key, content_type):
        return self.client().generate_presigned_url("put_object", ExpiresIn=LINK_TTL,
                                                    Params={"Bucket": BUCKET, "Key": key, "ContentType": content_type})

    def exists(self, key):
        try:
            self.client().head_object(Bucket=BUCKET, Key=key)
            return True
        except Exception:
            return False


storage = R2()

# ---- the API --------------------------------------------------------------------------------------------------------
app = FastAPI(title="Family photos", docs_url=None, redoc_url=None, openapi_url=None)


class Who:
    def __init__(self, person_id, name):
        self.person_id, self.name = person_id, name


def who(authorization: str = Header(None)) -> Who:
    scheme, _, tok = (authorization or "").partition(" ")
    if scheme.lower() != "bearer" or not tok:
        raise HTTPException(401, "missing token")
    r = db().execute("SELECT p.id, p.name FROM tokens t JOIN people p ON p.id = t.person_id "
                     "WHERE t.hash = ? AND t.revoked IS NULL", (_hash(tok),)).fetchone()
    if not r:
        raise HTTPException(401, "bad token")
    return Who(r["id"], r["name"])


class ActivityIn(BaseModel):
    client_id: str = Field(..., min_length=1, max_length=100)     # the phone's own id: a retry finds the same activity
    kind: str = Field("day", pattern=r"^(day|walk|other|hike|stop|drive)$")
    title: str = Field(..., min_length=1, max_length=200)
    start: float
    end: float = None


class MediaIn(BaseModel):
    client_id: str = Field(..., min_length=1, max_length=200)
    sha256: str
    original_ext: str = Field(..., pattern=r"^[A-Za-z]{3,4}$")
    taken_at: float = None
    lat: float = Field(None, ge=-90, le=90)
    lon: float = Field(None, ge=-180, le=180)
    caption: str = Field(None, max_length=2000)


@app.get("/health")
def health():
    return {"ok": True}


@app.get("/v1/me")
def me(w: Who = Depends(who)):
    return {"person": w.name}


@app.post("/v1/activities")
def activity_upsert(a: ActivityIn, w: Who = Depends(who)):
    """Creates the activity, or returns the one this phone already made with the same client_id."""
    c, now = db(), time.time()
    r = c.execute("SELECT id FROM activities WHERE person_id = ? AND client_id = ?", (w.person_id, a.client_id)).fetchone()
    if r:
        c.execute("UPDATE activities SET kind = ?, title = ?, start_at = ?, end_at = ?, updated = ? WHERE id = ?",
                  (a.kind, a.title, a.start, a.end, now, r["id"]))
        return {"id": r["id"], "new": False}
    aid = str(uuid.uuid4())
    c.execute("INSERT INTO activities (id, person_id, client_id, kind, title, start_at, end_at, created, updated) "
              "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)", (aid, w.person_id, a.client_id, a.kind, a.title, a.start, a.end, now, now))
    return {"id": aid, "new": True}


@app.post("/v1/activities/{aid}/media")
def media_new(aid: str, m: MediaIn, w: Who = Depends(who)):
    """One photo of an activity. Returns upload links for the original and the display copy (JPEG), or
    {"already": true} when this person has uploaded the same file before."""
    c = db()
    if not c.execute("SELECT 1 FROM activities WHERE id = ? AND person_id = ?", (aid, w.person_id)).fetchone():
        raise HTTPException(404, "no such activity")
    sha, ext = m.sha256.lower(), m.original_ext.lower()
    if not SHA_RE.match(sha):
        raise HTTPException(400, "sha256 must be 64 hex characters")
    if ext not in TYPES:
        raise HTTPException(400, "original_ext must be one of %s" % ", ".join(sorted(TYPES)))
    r = c.execute("SELECT id, state, original_key, original_type, display_key FROM media WHERE person_id = ? AND sha256 = ?",
                  (w.person_id, sha)).fetchone()
    if r and r["state"] == "uploaded":
        return {"id": r["id"], "already": True}
    if r:
        mid, okey, otype, dkey = r["id"], r["original_key"], r["original_type"], r["display_key"]
    else:
        mid = str(uuid.uuid4())
        base = "%s/%s/%s" % (w.name, aid, mid)
        okey, otype, dkey = "%s/original.%s" % (base, ext), TYPES[ext], "%s/display.jpg" % base
        c.execute("INSERT INTO media (id, activity_id, person_id, client_id, taken_at, lat, lon, caption, sha256, "
                  "original_key, original_type, display_key, state, created) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                  (mid, aid, w.person_id, m.client_id, m.taken_at, m.lat, m.lon, m.caption, sha, okey, otype, dkey,
                   "pending", time.time()))
    return {"id": mid, "already": False, "expires_in": LINK_TTL,
            "original": {"url": storage.put_link(okey, otype), "content_type": otype},
            "display": {"url": storage.put_link(dkey, "image/jpeg"), "content_type": "image/jpeg"}}


@app.post("/v1/media/{mid}/done")
def media_done(mid: str, w: Who = Depends(who)):
    """The phone has PUT both files: check they are in the bucket, then the photo counts."""
    c = db()
    r = c.execute("SELECT original_key, display_key, state FROM media WHERE id = ? AND person_id = ?",
                  (mid, w.person_id)).fetchone()
    if not r:
        raise HTTPException(404, "no such photo")
    if r["state"] != "uploaded":
        missing = [k for k in ("original_key", "display_key") if not storage.exists(r[k])]
        if missing:
            raise HTTPException(409, "not in storage yet: %s" % ", ".join(k.split("_")[0] for k in missing))
        c.execute("UPDATE media SET state = 'uploaded', uploaded = ? WHERE id = ?", (time.time(), mid))
    return {"id": mid, "state": "uploaded"}


@app.get("/v1/activities")
def activities(w: Who = Depends(who), since: float = 0):
    """This person's activities with their uploaded photos, newest first (the displays get their own view later)."""
    c = db()
    out = []
    for a in c.execute("SELECT * FROM activities WHERE person_id = ? AND updated >= ? ORDER BY start_at DESC LIMIT 200",
                       (w.person_id, since)):
        media = [dict(id=m["id"], taken_at=m["taken_at"], lat=m["lat"], lon=m["lon"], caption=m["caption"])
                 for m in c.execute("SELECT * FROM media WHERE activity_id = ? AND state = 'uploaded' ORDER BY taken_at",
                                    (a["id"],))]
        out.append(dict(id=a["id"], kind=a["kind"], title=a["title"], start=a["start_at"], end=a["end_at"], media=media))
    return {"activities": out}


if __name__ == "__main__":
    if sys.argv[1:3] == ["token", "add"] and len(sys.argv) == 4 and re.fullmatch(r"[a-z][a-z0-9_-]{0,31}", sys.argv[3]):
        print(add_token(sys.argv[3]))
    elif sys.argv[1:2] == ["token"] and sys.argv[2:3] == ["list"]:
        for r in db().execute("SELECT name, created, revoked FROM tokens ORDER BY created"):
            print("%s  made %s%s" % (r["name"], datetime.date.fromtimestamp(r["created"]),
                                     "  REVOKED" if r["revoked"] else ""))
    elif sys.argv[1:3] == ["token", "revoke"] and len(sys.argv) == 4:
        n = db().execute("UPDATE tokens SET revoked = ? WHERE name = ? AND revoked IS NULL", (time.time(), sys.argv[3])).rowcount
        print("revoked %d token(s) for %s" % (n, sys.argv[3]))
    else:
        sys.exit("usage: app.py token add NAME | token list | token revoke NAME")
