#!/usr/bin/env python3
"""Family Christmas party game (party.low-ones.com): who's playing whom.

Guests scan a QR code, enter their real name and pick a movie from data/movies.json. When the host starts the game,
each guest gets a main character from a movie someone else picked (never their own) and acts like that character
without saying who it is. Guests then guess: for each other guest they pick from 10 characters (the right one, some
given to other guests, some given to nobody). The same 10 come back every time. Guesses can be changed until the host
ends the game. A guest who picks a movie after the start gets a character at once.

Scoring: a right guess is 1 point to the guesser and 1 point to the person guessed. Tie-break: the sum over your right
guesses of how long before the end you made them (a changed guess counts from the change).

A guest is remembered by a cookie; /p/<token> logs a guest in on another phone (the host page and the guest's own page
show it). Host pages: /admin#KEY and /reveal#KEY, KEY = $PARTY_ADMIN_KEY; their API calls send X-Admin-Key.

Database: SQLite at $PARTY_DB (default /data/party.db).
"""
import io
import json
import os
import random
import re
import secrets
import sqlite3
import threading
import time
from fractions import Fraction

from fastapi import Depends, FastAPI, Header, HTTPException, Request, Response
from fastapi.responses import FileResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

HERE = os.path.dirname(os.path.abspath(__file__))
WEB_DIR = os.path.join(HERE, "web")
MOVIES_FILE = os.environ.get("PARTY_MOVIES", os.path.join(HERE, "data", "movies.json"))
DB_PATH = os.environ.get("PARTY_DB", "/data/party.db")
ADMIN_KEY = os.environ.get("PARTY_ADMIN_KEY", "")
PUBLIC_URL = os.environ.get("PARTY_URL", "").rstrip("/")
COOKIE = "party"
CHOICES = 10
FROM_OTHERS = 5          # of the 9 wrong choices, at most this many are characters given to other guests
MAX_PLAYERS = 300

SCHEMA = """
CREATE TABLE IF NOT EXISTS players (id INTEGER PRIMARY KEY, name TEXT NOT NULL, name_key TEXT UNIQUE NOT NULL,
    token TEXT UNIQUE NOT NULL, movie_id TEXT, character_id TEXT UNIQUE, created REAL NOT NULL, assigned REAL);
CREATE TABLE IF NOT EXISTS guesses (guesser_id INTEGER NOT NULL, target_id INTEGER NOT NULL,
    character_id TEXT NOT NULL, updated REAL NOT NULL, PRIMARY KEY (guesser_id, target_id));
CREATE TABLE IF NOT EXISTS choices (guesser_id INTEGER NOT NULL, target_id INTEGER NOT NULL,
    target_character TEXT NOT NULL, options TEXT NOT NULL, PRIMARY KEY (guesser_id, target_id));
CREATE TABLE IF NOT EXISTS state (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS off (id TEXT PRIMARY KEY);
"""


def load_movies(path=MOVIES_FILE):
    with open(path, encoding="utf-8") as f:
        movies = json.load(f)
    by_id, chars = {}, {}
    for m in movies:
        by_id[m["id"]] = m
        for c in m["characters"]:
            chars[c["id"]] = dict(c, movie_id=m["id"], movie=m["title"])
    return movies, by_id, chars


MOVIES, MOVIE_BY_ID, CHARS = load_movies()

_lock = threading.RLock()
_db = None


def db():
    global _db
    if _db is None:
        os.makedirs(os.path.dirname(DB_PATH) or ".", exist_ok=True)
        _db = sqlite3.connect(DB_PATH, check_same_thread=False, isolation_level=None)
        _db.row_factory = sqlite3.Row
        _db.execute("PRAGMA journal_mode=WAL")
        _db.executescript(SCHEMA)
    return _db


def get_state(key, default=None):
    row = db().execute("SELECT value FROM state WHERE key=?", (key,)).fetchone()
    return row["value"] if row else default


def set_state(key, value):
    if value is None:
        db().execute("DELETE FROM state WHERE key=?", (key,))
    else:
        db().execute("INSERT OR REPLACE INTO state (key, value) VALUES (?, ?)", (key, str(value)))


def phase():
    return get_state("phase", "setup")       # setup -> playing -> ended


def poster(movie_id):
    """URL of the movie's poster (web/posters/<id>.jpg, made by tools/fetch_posters.py), or None."""
    if movie_id and os.path.isfile(os.path.join(WEB_DIR, "posters", f"{movie_id}.jpg")):
        return f"/static/posters/{movie_id}.jpg"
    return None


def char_view(cid):
    c = CHARS.get(cid)
    return {"id": cid, "name": c["name"], "movie": c["movie"], "poster": poster(c["movie_id"])} if c else None


# ---------------------------------------------------------------- game logic

def switched_off():
    """Movie and character ids the host turned off (kept across resets and wipes)."""
    return {r["id"] for r in db().execute("SELECT id FROM off")}


def char_on(cid, off):
    return cid in CHARS and cid not in off and CHARS[cid]["movie_id"] not in off


def movie_on(m, off):
    return m["id"] not in off and any(c["id"] not in off for c in m["characters"])


def assign(player_id, rng=random, exclude=()):
    """Give a player a character: from a picked movie that is not theirs, the least used movie first."""
    d = db()
    me = d.execute("SELECT * FROM players WHERE id=?", (player_id,)).fetchone()
    if not me or not me["movie_id"] or me["character_id"]:
        return
    taken = {r["character_id"] for r in d.execute("SELECT character_id FROM players WHERE character_id IS NOT NULL")}
    picked = {r["movie_id"] for r in d.execute("SELECT DISTINCT movie_id FROM players WHERE movie_id IS NOT NULL")}
    used = {}
    for cid in taken:
        if cid in CHARS:
            used[CHARS[cid]["movie_id"]] = used.get(CHARS[cid]["movie_id"], 0) + 1
    off = switched_off()
    free = [cid for cid, c in CHARS.items() if cid not in taken and cid not in exclude
            and c["movie_id"] != me["movie_id"] and char_on(cid, off)]
    pool = [cid for cid in free if CHARS[cid]["movie_id"] in picked] or free
    if not pool:
        return
    least = min(used.get(CHARS[cid]["movie_id"], 0) for cid in pool)
    pool = [cid for cid in pool if used.get(CHARS[cid]["movie_id"], 0) == least]
    d.execute("UPDATE players SET character_id=?, assigned=? WHERE id=?", (rng.choice(pool), time.time(), player_id))


def make_choices(guesser, target_char, rng=random):
    """The target's character plus 9 others: some given to other guests, the rest given to nobody."""
    d = db()
    taken = [r["character_id"] for r in d.execute("SELECT character_id FROM players WHERE character_id IS NOT NULL")]
    picked = {r["movie_id"] for r in d.execute("SELECT DISTINCT movie_id FROM players WHERE movie_id IS NOT NULL")}
    skip = {target_char, guesser["character_id"]}
    others = [c for c in taken if c not in skip]
    rng.shuffle(others)
    out = others[:FROM_OTHERS]
    off = switched_off()
    free = [c for c in CHARS if c not in skip and c not in taken and char_on(c, off)]
    free_picked = [c for c in free if CHARS[c]["movie_id"] in picked]
    free_rest = [c for c in free if CHARS[c]["movie_id"] not in picked]
    rng.shuffle(free_picked)
    rng.shuffle(free_rest)
    for c in free_picked + free_rest + others[FROM_OTHERS:]:
        if len(out) >= CHOICES - 1:
            break
        if c not in out:
            out.append(c)
    out.append(target_char)
    rng.shuffle(out)
    return out


def scores():
    d = db()
    cutoff = float(get_state("ended") or time.time())
    players = d.execute("SELECT * FROM players ORDER BY id").fetchall()
    char_of = {p["id"]: p["character_id"] for p in players}
    rows = {p["id"]: {"id": p["id"], "name": p["name"], "movie": MOVIE_BY_ID.get(p["movie_id"], {}).get("title"),
                      "character": char_view(p["character_id"]), "guesses": 0, "right": 0, "guessed_by": 0,
                      "early": 0.0, "token": p["token"]} for p in players}
    for g in d.execute("SELECT * FROM guesses"):
        if g["guesser_id"] not in rows or g["target_id"] not in rows:
            continue
        rows[g["guesser_id"]]["guesses"] += 1
        if char_of.get(g["target_id"]) and g["character_id"] == char_of[g["target_id"]]:
            rows[g["guesser_id"]]["right"] += 1
            rows[g["guesser_id"]]["early"] += max(0.0, cutoff - g["updated"]) / 3600
            rows[g["target_id"]]["guessed_by"] += 1
    out = list(rows.values())
    for r in out:
        r["points"] = r["right"] + r["guessed_by"]
        r["early"] = round(r["early"], 2)
    out.sort(key=lambda r: (-r["points"], -r["early"], r["name"].lower()))
    for i, r in enumerate(out):
        r["rank"] = i + 1
    return out


AWARD_MAX_TIED = 4          # more tied than this and the award says nothing: it is skipped
SHARP_MIN_GUESSES = 5


def awards(rows):
    """Fun awards for the reveal, from scores() rows. Ties share an award; an award nobody earns, or one
    shared by more than AWARD_MAX_TIED people, is left out."""
    ps = [r for r in rows if r["character"]]
    out = []

    def add(key, emoji, title, blurb, pool, value, best, label, need=lambda v: v > 0):
        if not pool:
            return
        top = best(value(r) for r in pool)
        if not need(top):
            return
        won = [r for r in pool if value(r) == top]
        if len(won) > AWARD_MAX_TIED:
            return
        out.append({"key": key, "emoji": emoji, "title": title, "blurb": blurb,
                    "winners": [{"name": r["name"], "character": r["character"], "value": label(r)} for r in won]})

    n = lambda k: (lambda r: r[k])
    add("actor", "🎭", "Best actor", "guessed by the most people", ps, n("guessed_by"), max,
        lambda r: f"guessed by {r['guessed_by']}")
    # the fewest right guesses about them; only worth giving if somebody else was guessed more
    most = max((r["guessed_by"] for r in ps), default=0)
    add("disguise", "🥸", "Master of disguise", "guessed by the fewest people", ps, n("guessed_by"), min,
        lambda r: f"guessed by {r['guessed_by']}", need=lambda v: v < most)
    add("detective", "🔍", "Detective", "the most right guesses", ps, n("right"), max,
        lambda r: f"{r['right']} right")
    sharp = [r for r in ps if r["guesses"] >= SHARP_MIN_GUESSES]
    add("sharp", "🎯", "Sharpshooter", f"best share of guesses right ({SHARP_MIN_GUESSES}+ guesses)", sharp,
        lambda r: Fraction(r["right"], r["guesses"]), max,
        lambda r: f"{r['right']} of {r['guesses']} right ({round(100 * r['right'] / r['guesses'])}%)")
    return out


# ---------------------------------------------------------------- web

app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
app.mount("/static", StaticFiles(directory=WEB_DIR), name="static")


def web(name):
    return FileResponse(os.path.join(WEB_DIR, name), headers={"Cache-Control": "no-cache"})


@app.get("/")
def page_home():
    return web("index.html")


@app.get("/admin")
def page_admin():
    return web("admin.html")


@app.get("/reveal")
def page_reveal():
    return web("reveal.html")


def set_cookie(resp, token, request):
    resp.set_cookie(COOKIE, token, max_age=60 * 86400, httponly=True, samesite="lax",
                    secure=request.url.scheme == "https" or request.headers.get("x-forwarded-proto") == "https")


@app.get("/p/{token}")
def login_link(token: str, request: Request):
    with _lock:
        ok = db().execute("SELECT 1 FROM players WHERE token=?", (token,)).fetchone()
    resp = RedirectResponse("/", status_code=303)
    if ok:
        set_cookie(resp, token, request)
    return resp


def me(request: Request):
    tok = request.cookies.get(COOKIE)
    if not tok:
        return None
    return db().execute("SELECT * FROM players WHERE token=?", (tok,)).fetchone()


def need_me(request: Request):
    p = me(request)
    if not p:
        raise HTTPException(401, "Please enter your name first.")
    return p


def base_url(request: Request):
    if PUBLIC_URL:
        return PUBLIC_URL
    proto = request.headers.get("x-forwarded-proto", request.url.scheme)
    return f"{proto}://{request.headers.get('host', request.url.netloc)}"


@app.get("/api/me")
def api_me(request: Request):
    with _lock:
        p = me(request)
        count = db().execute("SELECT COUNT(*) FROM players").fetchone()[0]
        out = {"phase": phase(), "players": count, "player": None}
        if p:
            c = CHARS.get(p["character_id"])
            out["player"] = {
                "name": p["name"], "movie": MOVIE_BY_ID.get(p["movie_id"], {}).get("title"),
                "movie_poster": poster(p["movie_id"]),
                "character": dict(char_view(p["character_id"]), blurb=c["blurb"]) if c else None,
                "link": f"{base_url(request)}/p/{p['token']}",
            }
        return out


class Join(BaseModel):
    name: str = Field(max_length=60)


def clean_name(s):
    return re.sub(r"\s+", " ", s).strip()


@app.post("/api/join")
def api_join(body: Join, request: Request, response: Response):
    name = clean_name(body.name)
    if len(name) < 2:
        raise HTTPException(400, "Please enter your real name.")
    with _lock:
        d = db()
        if phase() == "ended":
            raise HTTPException(409, "The game has ended.")
        if d.execute("SELECT COUNT(*) FROM players").fetchone()[0] >= MAX_PLAYERS:
            raise HTTPException(409, "The game is full.")
        if d.execute("SELECT 1 FROM players WHERE name_key=?", (name.lower(),)).fetchone():
            raise HTTPException(409, f"{name} is already playing. On a new phone? Ask the host for your link.")
        token = secrets.token_urlsafe(12)
        d.execute("INSERT INTO players (name, name_key, token, created) VALUES (?, ?, ?, ?)",
                  (name, name.lower(), token, time.time()))
    set_cookie(response, token, request)
    return {"ok": True}


@app.get("/api/movies")
def api_movies():
    with _lock:
        off = switched_off()
    return [{"id": m["id"], "title": m["title"], "year": m.get("year"), "poster": poster(m["id"])}
            for m in MOVIES if movie_on(m, off)]


class PickMovie(BaseModel):
    movie_id: str


@app.post("/api/movie")
def api_movie(body: PickMovie, request: Request):
    if body.movie_id not in MOVIE_BY_ID:
        raise HTTPException(400, "Unknown movie.")
    with _lock:
        if not movie_on(MOVIE_BY_ID[body.movie_id], switched_off()):
            raise HTTPException(409, "That movie is not in the game. Please pick another.")
        p = need_me(request)
        if p["character_id"]:
            raise HTTPException(409, "You already have a character; your movie is locked in.")
        if phase() == "ended":
            raise HTTPException(409, "The game has ended.")
        db().execute("UPDATE players SET movie_id=? WHERE id=?", (body.movie_id, p["id"]))
        if phase() == "playing":
            assign(p["id"])
    return {"ok": True}


@app.get("/api/people")
def api_people(request: Request):
    with _lock:
        p = need_me(request)
        d = db()
        mine = {g["target_id"]: g["character_id"] for g in
                d.execute("SELECT * FROM guesses WHERE guesser_id=?", (p["id"],))}
        people = [{"id": r["id"], "name": r["name"], "guess": char_view(mine.get(r["id"]))} for r in
                  d.execute("SELECT id, name FROM players WHERE character_id IS NOT NULL AND id<>? "
                            "ORDER BY name COLLATE NOCASE", (p["id"],))]
        return {"phase": phase(), "people": people}


def target_and_options(p, target_id):
    d = db()
    t = d.execute("SELECT * FROM players WHERE id=?", (target_id,)).fetchone()
    if not t or not t["character_id"] or t["id"] == p["id"]:
        raise HTTPException(404, "No such player.")
    row = d.execute("SELECT * FROM choices WHERE guesser_id=? AND target_id=?", (p["id"], t["id"])).fetchone()
    if row and row["target_character"] == t["character_id"]:
        opts = json.loads(row["options"])
    else:
        opts = make_choices(p, t["character_id"])
        d.execute("INSERT OR REPLACE INTO choices VALUES (?, ?, ?, ?)",
                  (p["id"], t["id"], t["character_id"], json.dumps(opts)))
    return t, opts


@app.get("/api/choices/{target_id}")
def api_choices(target_id: int, request: Request):
    with _lock:
        p = need_me(request)
        if phase() == "setup":
            raise HTTPException(409, "Guessing opens when the host starts the game.")
        t, opts = target_and_options(p, target_id)
        d = db()
        cur = d.execute("SELECT character_id FROM guesses WHERE guesser_id=? AND target_id=?",
                        (p["id"], t["id"])).fetchone()
        elsewhere = {g["character_id"]: g["name"] for g in d.execute(
            "SELECT g.character_id, pl.name FROM guesses g JOIN players pl ON pl.id=g.target_id "
            "WHERE g.guesser_id=? AND g.target_id<>?", (p["id"], t["id"]))}
        return {"phase": phase(), "target": {"id": t["id"], "name": t["name"]},
                "current": cur["character_id"] if cur else None,
                "options": [dict(char_view(c), also=elsewhere.get(c)) for c in opts if c in CHARS]}


class Guess(BaseModel):
    target_id: int
    character_id: str


@app.post("/api/guess")
def api_guess(body: Guess, request: Request):
    with _lock:
        p = need_me(request)
        if phase() != "playing":
            raise HTTPException(409, "Guessing is closed." if phase() == "ended" else "Guessing has not opened yet.")
        t, opts = target_and_options(p, body.target_id)
        if body.character_id not in opts:
            raise HTTPException(400, "Pick one of the listed characters.")
        d = db()
        cur = d.execute("SELECT character_id FROM guesses WHERE guesser_id=? AND target_id=?",
                        (p["id"], t["id"])).fetchone()
        if not cur or cur["character_id"] != body.character_id:
            d.execute("INSERT OR REPLACE INTO guesses VALUES (?, ?, ?, ?)",
                      (p["id"], t["id"], body.character_id, time.time()))
    return {"ok": True}


# ---------------------------------------------------------------- host

def need_admin(x_admin_key: str = Header("")):
    if not ADMIN_KEY or not secrets.compare_digest(x_admin_key, ADMIN_KEY):
        raise HTTPException(403, "Wrong host key.")


@app.get("/api/admin/state", dependencies=[Depends(need_admin)])
def admin_state(request: Request):
    with _lock:
        d = db()
        rows = scores()
        base = base_url(request)
        for r in rows:
            r["link"] = f"{base}/p/{r.pop('token')}"
        counts = {}
        for r in d.execute("SELECT movie_id, COUNT(*) n FROM players WHERE movie_id IS NOT NULL GROUP BY movie_id"):
            counts[MOVIE_BY_ID[r["movie_id"]]["title"] if r["movie_id"] in MOVIE_BY_ID else r["movie_id"]] = r["n"]
        return {"phase": phase(), "started": get_state("started"), "ended": get_state("ended"), "join": base + "/",
                "players": rows, "movies": counts,
                "guesses": d.execute("SELECT COUNT(*) FROM guesses").fetchone()[0],
                "with_movie": sum(1 for r in rows if r["movie"]),
                "with_character": sum(1 for r in rows if r["character"])}


@app.get("/api/admin/cast", dependencies=[Depends(need_admin)])
def admin_cast():
    """Every movie and character, with who picked each movie and who plays each character."""
    with _lock:
        d = db()
        off = switched_off()
        pickers, plays = {}, {}
        for p in d.execute("SELECT name, movie_id, character_id FROM players ORDER BY name COLLATE NOCASE"):
            if p["movie_id"]:
                pickers.setdefault(p["movie_id"], []).append(p["name"])
            if p["character_id"]:
                plays[p["character_id"]] = p["name"]
        return [{"id": m["id"], "title": m["title"], "year": m.get("year"), "on": m["id"] not in off,
                 "picked_by": pickers.get(m["id"], []),
                 "characters": [{"id": c["id"], "name": c["name"], "blurb": c["blurb"], "on": c["id"] not in off,
                                 "player": plays.get(c["id"])} for c in m["characters"]]} for m in MOVIES]


class Toggle(BaseModel):
    id: str = ""
    on: bool = True
    all: bool = False


@app.post("/api/admin/toggle", dependencies=[Depends(need_admin)])
def admin_toggle(body: Toggle):
    """Turn a movie or a character on or off; all=true turns everything back on."""
    with _lock:
        d = db()
        if body.all:
            d.execute("DELETE FROM off")
        elif body.id not in MOVIE_BY_ID and body.id not in CHARS:
            raise HTTPException(404, "No such movie or character.")
        elif body.on:
            d.execute("DELETE FROM off WHERE id=?", (body.id,))
        else:
            d.execute("INSERT OR IGNORE INTO off VALUES (?)", (body.id,))
    return {"ok": True}


@app.get("/api/admin/scores", dependencies=[Depends(need_admin)])
def admin_scores():
    with _lock:
        rows = scores()
        for r in rows:
            r.pop("token")
        return {"phase": phase(), "players": rows, "awards": awards(rows)}


class Action(BaseModel):
    confirm: str = ""


@app.post("/api/admin/{action}", dependencies=[Depends(need_admin)])
def admin_action(action: str, body: Action = Action()):
    with _lock:
        d = db()
        ph = phase()
        if action == "start":
            if ph != "setup":
                raise HTTPException(409, "Already started.")
            ids = [r["id"] for r in d.execute("SELECT id FROM players WHERE movie_id IS NOT NULL")]
            if len(ids) < 2:
                raise HTTPException(409, "Need at least 2 players with a movie.")
            off = switched_off()
            n_on = sum(1 for c in CHARS if char_on(c, off))
            if n_on < len(ids) + CHOICES:
                raise HTTPException(409, f"Only {n_on} characters are on for {len(ids)} players. Turn more on: "
                                         f"each player needs one, plus a few spare for the guess choices.")
            random.shuffle(ids)
            for pid in ids:
                assign(pid)
            set_state("phase", "playing")
            set_state("started", time.time())
        elif action == "end":
            if ph != "playing":
                raise HTTPException(409, "The game is not running.")
            set_state("phase", "ended")
            set_state("ended", time.time())
        elif action == "reopen":
            if ph != "ended":
                raise HTTPException(409, "The game has not ended.")
            set_state("phase", "playing")
            set_state("ended", None)
        elif action == "reset":
            if body.confirm != "RESET":
                raise HTTPException(400, "Type RESET to confirm.")
            d.execute("UPDATE players SET character_id=NULL, assigned=NULL")
            d.execute("DELETE FROM guesses")
            d.execute("DELETE FROM choices")
            for k in ("phase", "started", "ended"):
                set_state(k, None)
        elif action == "wipe":
            if body.confirm != "WIPE":
                raise HTTPException(400, "Type WIPE to confirm.")
            for t in ("players", "guesses", "choices", "state"):
                d.execute(f"DELETE FROM {t}")
        else:
            raise HTTPException(404, "Unknown action.")
    return {"ok": True, "phase": phase()}


@app.post("/api/admin/player/{pid}/{action}", dependencies=[Depends(need_admin)])
def admin_player(pid: int, action: str):
    with _lock:
        d = db()
        if not d.execute("SELECT 1 FROM players WHERE id=?", (pid,)).fetchone():
            raise HTTPException(404, "No such player.")
        if action == "remove":
            d.execute("DELETE FROM guesses WHERE guesser_id=? OR target_id=?", (pid, pid))
            d.execute("DELETE FROM choices WHERE guesser_id=? OR target_id=?", (pid, pid))
            d.execute("DELETE FROM players WHERE id=?", (pid,))
        elif action == "reroll":
            if phase() == "setup":
                raise HTTPException(409, "Characters are given out at the start.")
            old = d.execute("SELECT character_id FROM players WHERE id=?", (pid,)).fetchone()["character_id"]
            d.execute("UPDATE players SET character_id=NULL WHERE id=?", (pid,))
            d.execute("DELETE FROM guesses WHERE target_id=?", (pid,))
            assign(pid, exclude={old})
        else:
            raise HTTPException(404, "Unknown action.")
    return {"ok": True}


@app.get("/api/qr")
def qr(data: str):
    import segno
    if len(data) > 300:
        raise HTTPException(400, "Too long.")
    buf = io.BytesIO()
    segno.make(data, error="m").save(buf, kind="svg", scale=8, border=2, dark="#111", light="#fff")
    return Response(buf.getvalue(), media_type="image/svg+xml", headers={"Cache-Control": "max-age=3600"})


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="127.0.0.1", port=8000)
