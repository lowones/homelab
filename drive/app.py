#!/usr/bin/env python3
"""Vehicle drive logs (drive.low-ones.com): the car Pis upload each drive here, kept for later analysis.

A BatHub Pi with the OBD Diagnostics experience logs every drive as JSON lines (see summary.py for the format) and,
whenever it has internet, uploads each finished drive:

    PUT /v1/drives/<VIN>/<drive id>     body: the gzipped log; header X-Sha256: sha256 of the body

The drive id is the start time in UTC plus the Pi's name, e.g. 20261231T175903Z-bathub-6ff4. Sending the same
drive again is harmless (same bytes: nothing changes; new bytes: the copy is replaced). Each upload gets a summary
(miles, minutes, battery vs engine, 12 V low/high, battery current, lowest cell, cell spread, codes).

Files: $DRIVE_DATA/vehicles/<VIN>/<year>/<month>/<drive id>.jsonl.gz and <drive id>.summary.json, so a new car
files itself under its own VIN. Index in SQLite ($DRIVE_DATA/drive.db).

Reading: GET /v1/vehicles, GET /v1/drives?vin=&since=&until= (unix times), GET /v1/drives/<VIN>/<id> (the file),
GET /v1/drives/<VIN>/<id>/summary.

Auth: Authorization: Bearer <token>. Tokens belong to a device (a Pi, or a reader such as the owner's analysis):
`python app.py token add NAME` prints one once; only a hash is kept. `token list`, `token revoke NAME`.
`python app.py vehicle VIN NICKNAME` names a car.
"""
import gzip
import hashlib
import io
import json
import os
import re
import secrets
import sqlite3
import sys
import threading
import time

from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import FileResponse

from summary import summarize

DATA = os.environ.get("DRIVE_DATA", "/data")
DB_PATH = os.path.join(DATA, "drive.db")
MAX_BODY = 50 * 1024 * 1024        # gzipped upload
MAX_RAW = 1024 * 1024 * 1024       # unzipped log
VIN_RE = re.compile(r"^[A-HJ-NPR-Z0-9]{17}$")
ID_RE = re.compile(r"^(\d{4})(\d{2})\d{2}T\d{6}Z-[a-z0-9][a-z0-9-]{0,39}$")

SCHEMA = """
CREATE TABLE IF NOT EXISTS tokens (hash TEXT PRIMARY KEY, name TEXT NOT NULL, created REAL NOT NULL,
    revoked REAL, last_used REAL);
CREATE TABLE IF NOT EXISTS vehicles (vin TEXT PRIMARY KEY, nickname TEXT, created REAL NOT NULL);
CREATE TABLE IF NOT EXISTS drives (vin TEXT NOT NULL, id TEXT NOT NULL, device TEXT NOT NULL, start REAL,
    "end" REAL, size INTEGER NOT NULL, sha256 TEXT NOT NULL, received REAL NOT NULL, summary TEXT NOT NULL,
    PRIMARY KEY (vin, id));
CREATE INDEX IF NOT EXISTS drives_start ON drives (vin, start);
"""

_local = threading.local()
_write = threading.Lock()


def db():
    c = getattr(_local, "c", None)
    if c is None:
        os.makedirs(DATA, exist_ok=True)
        c = sqlite3.connect(DB_PATH, isolation_level=None)
        c.row_factory = sqlite3.Row
        c.execute("PRAGMA journal_mode=WAL")
        c.executescript(SCHEMA)
        _local.c = c
    return c


def _hash(token):
    return hashlib.sha256(token.encode()).hexdigest()


def add_token(name):
    tok = secrets.token_urlsafe(32)
    db().execute("INSERT INTO tokens (hash, name, created) VALUES (?, ?, ?)", (_hash(tok), name, time.time()))
    return tok


app = FastAPI(title="Drive logs", docs_url=None, redoc_url=None, openapi_url=None)


@app.middleware("http")
async def _headers(request, call_next):
    resp = await call_next(request)
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers["Referrer-Policy"] = "no-referrer"
    return resp


def who(authorization: str = Header(None)) -> str:
    scheme, _, tok = (authorization or "").partition(" ")
    if scheme.lower() != "bearer" or not tok:
        raise HTTPException(401, "missing token")
    h = _hash(tok)
    r = db().execute("SELECT name FROM tokens WHERE hash = ? AND revoked IS NULL", (h,)).fetchone()
    if not r:
        raise HTTPException(401, "bad token")
    db().execute("UPDATE tokens SET last_used = ? WHERE hash = ?", (time.time(), h))
    return r["name"]


def _paths(vin, drive_id):
    m = ID_RE.match(drive_id)
    d = os.path.join(DATA, "vehicles", vin, m.group(1), m.group(2))
    return d, os.path.join(d, drive_id + ".jsonl.gz"), os.path.join(d, drive_id + ".summary.json")


def _check(vin, drive_id):
    if not VIN_RE.match(vin):
        raise HTTPException(422, "bad VIN")
    if not ID_RE.match(drive_id):
        raise HTTPException(422, "bad drive id (want YYYYMMDDTHHMMSSZ-device)")


def _unzip(body):
    out, f = io.BytesIO(), gzip.GzipFile(fileobj=io.BytesIO(body))
    while True:
        chunk = f.read(1 << 20)
        if not chunk:
            break
        out.write(chunk)
        if out.tell() > MAX_RAW:
            raise HTTPException(413, "log too large")
    return out.getvalue()


@app.get("/health")
def health():
    return {"ok": True}


@app.put("/v1/drives/{vin}/{drive_id}")
async def put_drive(vin: str, drive_id: str, request: Request, x_sha256: str = Header(None),
                    device: str = Depends(who)):
    _check(vin, drive_id)
    body = await request.body()
    if len(body) > MAX_BODY:
        raise HTTPException(413, "upload too large")
    sha = hashlib.sha256(body).hexdigest()
    if not x_sha256 or x_sha256.lower() != sha:
        raise HTTPException(422, "X-Sha256 does not match the body")
    old = db().execute("SELECT sha256 FROM drives WHERE vin = ? AND id = ?", (vin, drive_id)).fetchone()
    if old and old["sha256"] == sha:
        return {"status": "exists", "id": drive_id}
    try:
        raw = _unzip(body)
    except (OSError, EOFError):
        raise HTTPException(422, "body is not gzip")
    s = summarize(raw.decode("utf-8", errors="replace").splitlines())
    if s.get("vin") and s["vin"] != vin:
        raise HTTPException(422, "VIN in the log (%s) is not the VIN in the path" % s["vin"])
    s.update(vin=vin, id=drive_id, device=device)
    d, gz, sj = _paths(vin, drive_id)
    os.makedirs(d, exist_ok=True)
    for path, data in ((gz, body), (sj, json.dumps(s, indent=1).encode())):
        tmp = path + ".part"
        with open(tmp, "wb") as f:
            f.write(data)
        os.replace(tmp, path)
    now = time.time()
    with _write:
        c = db()
        c.execute("INSERT OR IGNORE INTO vehicles (vin, created) VALUES (?, ?)", (vin, now))
        c.execute('INSERT OR REPLACE INTO drives (vin, id, device, start, "end", size, sha256, received, summary) '
                  "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                  (vin, drive_id, device, s.get("start"), s.get("end"), len(body), sha, now, json.dumps(s)))
    return {"status": "replaced" if old else "stored", "id": drive_id, "summary": s}


@app.get("/v1/vehicles")
def vehicles(_: str = Depends(who)):
    rows = db().execute("SELECT v.vin, v.nickname, COUNT(d.id) AS drives, MAX(d.start) AS last FROM vehicles v "
                        "LEFT JOIN drives d ON d.vin = v.vin GROUP BY v.vin ORDER BY v.vin").fetchall()
    return [dict(r) for r in rows]


@app.get("/v1/drives")
def drives(vin: str = None, since: float = 0, until: float = 1e12, limit: int = 500, _: str = Depends(who)):
    q, args = "SELECT summary FROM drives WHERE start >= ? AND start < ?", [since, until]
    if vin:
        q += " AND vin = ?"
        args.append(vin)
    q += " ORDER BY start DESC LIMIT ?"
    args.append(max(1, min(limit, 5000)))
    return [json.loads(r["summary"]) for r in db().execute(q, args).fetchall()]


@app.get("/v1/drives/{vin}/{drive_id}")
def get_drive(vin: str, drive_id: str, _: str = Depends(who)):
    _check(vin, drive_id)
    gz = _paths(vin, drive_id)[1]
    if not os.path.exists(gz):
        raise HTTPException(404, "no such drive")
    return FileResponse(gz, media_type="application/gzip", filename=drive_id + ".jsonl.gz")


@app.get("/v1/drives/{vin}/{drive_id}/summary")
def get_summary(vin: str, drive_id: str, _: str = Depends(who)):
    _check(vin, drive_id)
    r = db().execute("SELECT summary FROM drives WHERE vin = ? AND id = ?", (vin, drive_id)).fetchone()
    if not r:
        raise HTTPException(404, "no such drive")
    return json.loads(r["summary"])


def main(argv):
    if argv[:2] == ["token", "add"] and len(argv) == 3:
        print(add_token(argv[2]))
    elif argv[:2] == ["token", "list"]:
        for r in db().execute("SELECT name, created, revoked, last_used FROM tokens ORDER BY created"):
            print(r["name"], time.strftime("%Y-%m-%d", time.localtime(r["created"])),
                  "revoked" if r["revoked"] else "active",
                  "used " + time.strftime("%Y-%m-%d %H:%M", time.localtime(r["last_used"])) if r["last_used"] else "never used")
    elif argv[:2] == ["token", "revoke"] and len(argv) == 3:
        n = db().execute("UPDATE tokens SET revoked = ? WHERE name = ? AND revoked IS NULL",
                         (time.time(), argv[2])).rowcount
        print("revoked %d" % n)
    elif argv[:1] == ["vehicle"] and len(argv) == 3 and VIN_RE.match(argv[1]):
        db().execute("INSERT INTO vehicles (vin, nickname, created) VALUES (?, ?, ?) "
                     "ON CONFLICT(vin) DO UPDATE SET nickname = excluded.nickname", (argv[1], argv[2], time.time()))
        print("ok")
    else:
        sys.exit("usage: app.py token add NAME | token list | token revoke NAME | vehicle VIN NICKNAME")


if __name__ == "__main__":
    main(sys.argv[1:])
