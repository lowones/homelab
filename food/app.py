#!/usr/bin/env python3
"""Calorie diary backup and sync (food.low-ones.com) for BatBelt's Fit > Calories, and later a web app.

The phone keeps the diary; this keeps a copy and lets other clients (a web page) change it. Everything is a record:
(kind, id) -> JSON data, the client's change time, and a deleted flag (a deletion is kept so other clients learn it).
Kinds: entry (diary line), food (saved food), favorite, weighin, activity (a day's steps), setting (goals).

One call, POST /v1/sync: the client sends what it changed and the cursor it last saw; the server keeps a change
when it is newer than what it has (newest change time wins), gives each kept change a sequence number, and answers
with every record past the cursor that the client did not just send, plus the server's copy of any change it
turned down. Paged: `more` says to call again.

Auth: Authorization: Bearer <token>, made on the server with `python app.py token add NAME` (prints it once; the
person is created with it; only a hash is stored). Each person has their own diary.

Database: SQLite at $FOOD_DB (default /data/food.db). A copy is written to /data/backups once a day, 30 kept.
"""
import datetime
import hashlib
import json
import os
import re
import secrets
import sqlite3
import sys
import threading
import time

from fastapi import Depends, FastAPI, Header, HTTPException
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

WEB_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "web")
DB_PATH = os.environ.get("FOOD_DB", "/data/food.db")
BACKUP_DIR = os.environ.get("FOOD_BACKUPS", os.path.join(os.path.dirname(DB_PATH) or ".", "backups"))
BACKUP_KEEP = 30
PAGE = 1000                       # records per answer
MAX_CHANGES = 1000                # records per request
MAX_DATA = 64_000                 # bytes of JSON per record
KINDS = {"entry", "food", "favorite", "weighin", "activity", "setting"}

SCHEMA = """
CREATE TABLE IF NOT EXISTS people (id INTEGER PRIMARY KEY, name TEXT UNIQUE NOT NULL, created REAL NOT NULL);
CREATE TABLE IF NOT EXISTS tokens (hash TEXT PRIMARY KEY, person_id INTEGER NOT NULL REFERENCES people(id),
    name TEXT NOT NULL, created REAL NOT NULL, revoked REAL, last_used REAL);
CREATE TABLE IF NOT EXISTS records (person_id INTEGER NOT NULL REFERENCES people(id), kind TEXT NOT NULL,
    id TEXT NOT NULL, data TEXT, updated REAL NOT NULL, deleted INTEGER NOT NULL DEFAULT 0, seq INTEGER NOT NULL,
    PRIMARY KEY (person_id, kind, id));
CREATE INDEX IF NOT EXISTS records_seq ON records (person_id, seq);
"""

_local = threading.local()
_write = threading.Lock()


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
    c, now = db(), time.time()
    c.execute("INSERT OR IGNORE INTO people (name, created) VALUES (?, ?)", (name, now))
    pid = c.execute("SELECT id FROM people WHERE name = ?", (name,)).fetchone()["id"]
    tok = secrets.token_urlsafe(32)
    c.execute("INSERT INTO tokens (hash, person_id, name, created) VALUES (?, ?, ?, ?)", (_hash(tok), pid, name, now))
    return tok


def backup_once(now=None):
    """Writes today's copy if it is missing, and keeps the newest BACKUP_KEEP. Returns the path written, or None."""
    day = datetime.date.fromtimestamp(now or time.time()).isoformat()
    os.makedirs(BACKUP_DIR, exist_ok=True)
    path = os.path.join(BACKUP_DIR, "food-%s.db" % day)
    wrote = None
    if not os.path.exists(path):
        tmp = path + ".part"
        dst = sqlite3.connect(tmp)
        with dst:
            db().backup(dst)
        dst.close()
        os.replace(tmp, path)
        wrote = path
    old = sorted(f for f in os.listdir(BACKUP_DIR) if re.fullmatch(r"food-\d{4}-\d{2}-\d{2}\.db", f))
    for f in old[:-BACKUP_KEEP]:
        os.remove(os.path.join(BACKUP_DIR, f))
    return wrote


def _backup_loop():
    while True:
        try:
            backup_once()
        except Exception as e:  # keep serving; try again next hour
            print("backup failed:", e, file=sys.stderr)
        time.sleep(3600)


app = FastAPI(title="Food diary", docs_url=None, redoc_url=None, openapi_url=None)


_backups_started = False


@app.middleware("http")
async def _start_and_headers(request, call_next):
    global _backups_started
    if not _backups_started and os.environ.get("FOOD_BACKUP_THREAD", "1") == "1":
        _backups_started = True
        threading.Thread(target=_backup_loop, daemon=True).start()
    resp = await call_next(request)
    if not request.url.path.startswith("/v1/"):
        resp.headers["Content-Security-Policy"] = ("default-src 'self'; img-src 'self' data:; style-src 'self' 'unsafe-inline'; "
                                                   "connect-src 'self'; frame-ancestors 'none'; base-uri 'none'")
        resp.headers["Cache-Control"] = "no-cache"
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers["Referrer-Policy"] = "no-referrer"
    return resp


# The web page (read-only views); the data comes from /v1/export with the token kept in the browser.
@app.get("/")
def page():
    return FileResponse(os.path.join(WEB_DIR, "index.html"), media_type="text/html")


@app.get("/{name}.js")
def script(name: str):
    if name not in ("app", "calc"):
        raise HTTPException(404)
    return FileResponse(os.path.join(WEB_DIR, name + ".js"), media_type="text/javascript")


def who(authorization: str = Header(None)) -> int:
    scheme, _, tok = (authorization or "").partition(" ")
    if scheme.lower() != "bearer" or not tok:
        raise HTTPException(401, "missing token")
    h = _hash(tok)
    r = db().execute("SELECT person_id FROM tokens WHERE hash = ? AND revoked IS NULL", (h,)).fetchone()
    if not r:
        raise HTTPException(401, "bad token")
    db().execute("UPDATE tokens SET last_used = ? WHERE hash = ?", (time.time(), h))
    return r["person_id"]


class Change(BaseModel):
    kind: str
    id: str = Field(..., min_length=1, max_length=200)
    updated: float
    deleted: bool = False
    data: object = None


class SyncIn(BaseModel):
    cursor: int = 0
    changes: list[Change] = []


def _out(r):
    return {"kind": r["kind"], "id": r["id"], "updated": r["updated"], "deleted": bool(r["deleted"]),
            "data": json.loads(r["data"]) if r["data"] is not None else None, "seq": r["seq"]}


@app.get("/health")
def health():
    return {"ok": True}


@app.post("/v1/sync")
def sync(body: SyncIn, pid: int = Depends(who)):
    if len(body.changes) > MAX_CHANGES:
        raise HTTPException(413, "at most %d changes per call" % MAX_CHANGES)
    now = time.time()
    for ch in body.changes:
        if ch.kind not in KINDS:
            raise HTTPException(422, "unknown kind %s" % ch.kind)
        if ch.updated > now + 86400:
            raise HTTPException(422, "change time is in the future")
    c = db()
    own, turned_down = set(), []
    with _write:
        c.execute("BEGIN IMMEDIATE")
        try:
            seq = c.execute("SELECT COALESCE(MAX(seq), 0) FROM records WHERE person_id = ?", (pid,)).fetchone()[0]
            for ch in body.changes:
                data = None if ch.deleted else json.dumps(ch.data, separators=(",", ":"))
                if data is not None and len(data) > MAX_DATA:
                    raise HTTPException(413, "record %s/%s is too big" % (ch.kind, ch.id))
                cur = c.execute("SELECT updated FROM records WHERE person_id = ? AND kind = ? AND id = ?",
                                (pid, ch.kind, ch.id)).fetchone()
                if cur is not None and cur["updated"] >= ch.updated:
                    turned_down.append((ch.kind, ch.id))
                    continue
                seq += 1
                c.execute("INSERT INTO records (person_id, kind, id, data, updated, deleted, seq) "
                          "VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT (person_id, kind, id) DO UPDATE SET "
                          "data = excluded.data, updated = excluded.updated, deleted = excluded.deleted, "
                          "seq = excluded.seq", (pid, ch.kind, ch.id, data, ch.updated, int(ch.deleted), seq))
                own.add(seq)
            c.execute("COMMIT")
        except BaseException:
            c.execute("ROLLBACK")
            raise
    rows = c.execute("SELECT * FROM records WHERE person_id = ? AND seq > ? ORDER BY seq LIMIT ?",
                     (pid, body.cursor, PAGE)).fetchall()
    out = [_out(r) for r in rows if r["seq"] not in own]
    sent = {(o["kind"], o["id"]) for o in out}
    for kind, rid in turned_down:
        if (kind, rid) not in sent:
            r = c.execute("SELECT * FROM records WHERE person_id = ? AND kind = ? AND id = ?",
                          (pid, kind, rid)).fetchone()
            out.append(_out(r))
    cursor = rows[-1]["seq"] if rows else body.cursor
    return {"cursor": cursor, "more": len(rows) == PAGE, "changes": out,
            "accepted": len(own), "turned_down": len(turned_down)}


@app.get("/v1/export")
def export(pid: int = Depends(who)):
    """Everything not deleted, for a download or a fresh client."""
    rows = db().execute("SELECT * FROM records WHERE person_id = ? AND deleted = 0 ORDER BY kind, id", (pid,))
    return {"records": [_out(r) for r in rows]}


@app.get("/v1/stats")
def stats(pid: int = Depends(who)):
    rows = db().execute("SELECT kind, COUNT(*) n FROM records WHERE person_id = ? AND deleted = 0 GROUP BY kind",
                        (pid,))
    return {"counts": {r["kind"]: r["n"] for r in rows}}


if __name__ == "__main__":
    if sys.argv[1:3] == ["token", "add"] and len(sys.argv) == 4 and re.fullmatch(r"[a-z][a-z0-9_-]{0,31}", sys.argv[3]):
        print(add_token(sys.argv[3]))
    elif sys.argv[1:2] == ["token"] and sys.argv[2:3] == ["list"]:
        for r in db().execute("SELECT t.name, p.name person, t.created, t.revoked, t.last_used FROM tokens t "
                              "JOIN people p ON p.id = t.person_id ORDER BY t.created"):
            print(r["name"], r["person"], time.strftime("%Y-%m-%d", time.localtime(r["created"])),
                  "revoked" if r["revoked"] else "active",
                  "last used " + time.strftime("%Y-%m-%d %H:%M", time.localtime(r["last_used"])) if r["last_used"] else "")
    elif sys.argv[1:3] == ["token", "revoke"] and len(sys.argv) == 4:
        n = db().execute("UPDATE tokens SET revoked = ? WHERE name = ? AND revoked IS NULL", (time.time(), sys.argv[3])).rowcount
        print("revoked %d token(s) for %s" % (n, sys.argv[3]))
    elif sys.argv[1:2] == ["backup"]:
        print(backup_once() or "today's backup already exists")
    else:
        sys.exit("usage: app.py token add NAME | token list | token revoke NAME | backup")
