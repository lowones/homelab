#!/usr/bin/env python3
"""Family Christmas party game (party.low-ones.com): who's playing whom.

Guests scan a QR code, enter their real name and pick a movie from data/movies.json (a movie someone else picked
leaves the list, so the list gives nothing away and picks spread out; once all are taken, all come back). When the host starts the game,
each guest gets a main character from a movie someone else picked (never their own) and acts like that character
without saying who it is. Guests then guess: for each other guest they pick from 10 characters, 2 from each of 5
movies (the right one's movie, and movies with characters given to other guests or to nobody), so no movie stands out
by having two. The same 10 come back every time. Guesses can be changed until the host
ends the game. A guest who picks a movie after the start gets a character at once.

Scoring: a right guess is 1 point to the guesser and 1 point to the person guessed. Tie-break: the sum over your right
guesses of how long before the end you made them (a changed guess counts from the change).

Movie trivia (separate scores): the host starts it on /trivia (cast to the TV). It runs by itself: a question is
open for t_answer_s() seconds, then the answer shows for t_reveal_s() seconds, then the next (the host can change both
while it runs; a change applies to the question on screen too). Questions favour the movies the
guests picked (data/trivia.json). One answer per question, changeable until time is up; 1 point per right answer. The host can pause, skip,
void a question (it stops counting) and end. Guests come and go: questions they miss don't count against them.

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
from typing import Optional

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
PER_MOVIE = 2            # each movie in a guess list shows this many characters, so none stands out
FROM_OTHERS = 3          # of the 4 wrong movies, at most this many have characters given to other guests
MAX_PLAYERS = 300
SAVES_DIR = os.environ.get("PARTY_SAVES", os.path.join(os.path.dirname(DB_PATH) or ".", "saves"))
AUTO_KEEP = 20           # automatic saves (before Reset, Wipe, Load) kept; named saves are never pruned
MAX_UPLOAD = 50 * 1024 * 1024

SCHEMA = """
CREATE TABLE IF NOT EXISTS players (id INTEGER PRIMARY KEY, name TEXT NOT NULL, name_key TEXT UNIQUE NOT NULL,
    token TEXT UNIQUE NOT NULL, movie_id TEXT, character_id TEXT UNIQUE, created REAL NOT NULL, assigned REAL);
CREATE TABLE IF NOT EXISTS guesses (guesser_id INTEGER NOT NULL, target_id INTEGER NOT NULL,
    character_id TEXT NOT NULL, updated REAL NOT NULL, PRIMARY KEY (guesser_id, target_id));
CREATE TABLE IF NOT EXISTS choices (guesser_id INTEGER NOT NULL, target_id INTEGER NOT NULL,
    target_character TEXT NOT NULL, options TEXT NOT NULL, PRIMARY KEY (guesser_id, target_id));
CREATE TABLE IF NOT EXISTS state (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS off (id TEXT PRIMARY KEY);
CREATE TABLE IF NOT EXISTS trivia_rounds (seq INTEGER PRIMARY KEY, qid TEXT NOT NULL, q TEXT NOT NULL,
    options TEXT NOT NULL, answer INTEGER NOT NULL, opens REAL NOT NULL, voided INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS trivia_answers (seq INTEGER NOT NULL, player_id INTEGER NOT NULL, choice INTEGER NOT NULL,
    at REAL NOT NULL, PRIMARY KEY (seq, player_id));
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

TRIVIA_FILE = os.environ.get("PARTY_TRIVIA", os.path.join(HERE, "data", "trivia.json"))


def load_trivia(path=TRIVIA_FILE):
    """Trivia questions: {id, movie (a movie id) or cat (a franchise), q, a (right answer), w (3 wrong)}."""
    if not os.path.isfile(path):
        return []
    with open(path, encoding="utf-8") as f:
        return [t for t in json.load(f) if t.get("id") and t.get("q") and t.get("a") and len(t.get("w") or []) == 3]


TRIVIA = load_trivia()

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
            and c["movie_id"] != me["movie_id"] and char_on(cid, off) and len(chars_on(c["movie_id"], off)) >= PER_MOVIE]
    pool = [cid for cid in free if CHARS[cid]["movie_id"] in picked] or free
    if not pool:
        return
    least = min(used.get(CHARS[cid]["movie_id"], 0) for cid in pool)
    pool = [cid for cid in pool if used.get(CHARS[cid]["movie_id"], 0) == least]
    d.execute("UPDATE players SET character_id=?, assigned=? WHERE id=?", (rng.choice(pool), time.time(), player_id))


def chars_on(movie_id, off):
    m = MOVIE_BY_ID.get(movie_id)
    return [c["id"] for c in m["characters"] if char_on(c["id"], off)] if m else []


def movie_of(cid):
    return CHARS[cid]["movie_id"] if cid in CHARS else None


def make_choices(guesser, target_char, rng=random):
    """The target's character plus 9 others, PER_MOVIE from each of 5 movies: the target's movie, then movies with
    characters given to other guests, then movies guests picked, then any. The guesser's own movie is never a decoy."""
    d = db()
    taken = [r["character_id"] for r in d.execute("SELECT character_id FROM players WHERE character_id IS NOT NULL")]
    picked = {r["movie_id"] for r in d.execute("SELECT DISTINCT movie_id FROM players WHERE movie_id IS NOT NULL")}
    off = switched_off()
    mine = guesser["character_id"]
    target_movie, my_movie = movie_of(target_char), movie_of(mine)

    def fill(movie_id, first):
        """PER_MOVIE characters of a movie: those in first (in order), then its other characters that are on."""
        rest = [c for c in chars_on(movie_id, off) if c not in first]
        rng.shuffle(rest)
        return [c for c in first + rest if c != mine][:PER_MOVIE]

    # target's movie: the target plus a partner (one that is switched off if no other is on, so it never shows alone)
    out = fill(target_movie, [target_char])
    if len(out) < PER_MOVIE and target_movie in MOVIE_BY_ID:
        out += [c["id"] for c in MOVIE_BY_ID[target_movie]["characters"] if c["id"] not in out and c["id"] != mine
                ][:PER_MOVIE - len(out)]

    skip = {target_movie, my_movie, None}
    by_movie = {}
    for c in taken:
        if c not in (target_char, mine):
            by_movie.setdefault(movie_of(c), []).append(c)
    others = [m for m in by_movie if m not in skip and len(chars_on(m, off) + [c for c in by_movie[m]
              if not char_on(c, off)]) >= PER_MOVIE]
    rng.shuffle(others)
    chosen = others[:FROM_OTHERS]
    free = [m["id"] for m in MOVIES if m["id"] not in skip and m["id"] not in chosen
            and m["id"] not in by_movie and len(chars_on(m["id"], off)) >= PER_MOVIE]
    free_picked = [m for m in free if m in picked]
    free_rest = [m for m in free if m not in picked]
    rng.shuffle(free_picked)
    rng.shuffle(free_rest)
    for m in free_picked + free_rest + others[FROM_OTHERS:]:
        if len(chosen) >= CHOICES // PER_MOVIE - 1:
            break
        chosen.append(m)
    for m in chosen:
        first = list(by_movie.get(m, []))
        rng.shuffle(first)
        picks = first[:PER_MOVIE]
        rest = [c for c in chars_on(m, off) if c not in picks and c != mine]
        rng.shuffle(rest)
        out += (picks + rest)[:PER_MOVIE]
    rng.shuffle(out)
    return out


def paired(opts):
    """True if every movie in a guess list shows exactly PER_MOVIE characters (lists made before this rule don't)."""
    n = {}
    for c in opts:
        n[movie_of(c)] = n.get(movie_of(c), 0) + 1
    return bool(n) and all(v == PER_MOVIE for v in n.values())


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


# ---------------------------------------------------------------- trivia

T_ANSWER = int(os.environ.get("PARTY_T_ANSWER", "15"))   # defaults; the host changes them live (state table)
T_REVEAL = int(os.environ.get("PARTY_T_REVEAL", "12"))
T_ANSWER_RANGE = (5, 120)
T_REVEAL_RANGE = (3, 60)


def t_answer_s():
    return int(get_state("trivia_answer_s") or T_ANSWER)


def t_reveal_s():
    return int(get_state("trivia_reveal_s") or T_REVEAL)
T_MIX = {"picked": 65, "rest": 20, "cat": 15}      # % of questions from guest-picked movies, other movies, franchises
T_BEST_MIN = 20                                   # answers needed for the Best percent award


def t_state():
    return get_state("trivia", "off")             # off -> running <-> paused -> ended (-> running again)


def t_key(t):
    return t.get("movie") or "cat:" + (t.get("cat") or "")


def t_label(t):
    if t.get("movie"):
        return MOVIE_BY_ID.get(t["movie"], {}).get("title", t["movie"])
    return t.get("cat") or "Movies"


T_BY_ID = {}


def t_by_id(qid):
    if len(T_BY_ID) != len(TRIVIA):
        T_BY_ID.clear()
        T_BY_ID.update({t["id"]: t for t in TRIVIA})
    return T_BY_ID.get(qid)


def t_current():
    return db().execute("SELECT * FROM trivia_rounds ORDER BY seq DESC LIMIT 1").fetchone()


def t_stage(r, now=None):
    """(stage, seconds left) of a round: answer, reveal or done. A pause freezes the clock."""
    if not r:
        return "none", 0
    now = now or time.time()
    if t_state() == "paused" and r["seq"] == (t_current() or {"seq": None})["seq"]:
        now = float(get_state("trivia_paused") or now)
    t = now - r["opens"]
    ans, rev = t_answer_s(), t_reveal_s()
    if t < ans:
        return "answer", ans - t
    if t < ans + rev and t_state() in ("running", "paused"):
        return "reveal", ans + rev - t
    return "done", 0


def t_pick(rng=random):
    """The next question: a pool by T_MIX (guest-picked movies, other movies, franchises), then within it the movie or
    franchise asked least so far, never the last one's if there is a choice."""
    d = db()
    rows = d.execute("SELECT qid FROM trivia_rounds ORDER BY seq").fetchall()
    asked = {r["qid"] for r in rows}
    last = t_by_id(rows[-1]["qid"]) if rows else None
    picked = {r["movie_id"] for r in d.execute("SELECT DISTINCT movie_id FROM players WHERE movie_id IS NOT NULL")}
    left = [t for t in TRIVIA if t["id"] not in asked]
    pools = {"picked": [t for t in left if t.get("movie") in picked],
             "rest": [t for t in left if t.get("movie") and t["movie"] not in picked],
             "cat": [t for t in left if not t.get("movie")]}
    if last:                                       # not the same movie or franchise twice in a row, if avoidable
        other = {k: [t for t in v if t_key(t) != t_key(last)] for k, v in pools.items()}
        if any(other.values()):
            pools = other
    names = [k for k in T_MIX if pools[k]]
    if not names:
        return None
    pool = pools[rng.choices(names, weights=[T_MIX[k] for k in names])[0]]
    used = {}
    for r in rows:
        t = t_by_id(r["qid"])
        if t:
            used[t_key(t)] = used.get(t_key(t), 0) + 1
    least = min(used.get(t_key(t), 0) for t in pool)
    return rng.choice([t for t in pool if used.get(t_key(t), 0) == least])


def t_next(now=None, rng=random):
    """Open the next question now; with none left, trivia ends."""
    t = t_pick(rng)
    if not t:
        set_state("trivia", "ended")
        set_state("trivia_ended", time.time())
        return
    opts = [t["a"]] + list(t["w"])
    rng.shuffle(opts)
    db().execute("INSERT INTO trivia_rounds (qid, q, options, answer, opens) VALUES (?, ?, ?, ?, ?)",
                 (t["id"], t["q"], json.dumps(opts), opts.index(t["a"]), now or time.time()))


def t_tick():
    """Moves trivia on: called by every trivia request (the TV asks every second), so no timer thread is needed."""
    if t_state() != "running":
        return
    if t_stage(t_current())[0] in ("none", "done"):
        t_next()


def t_counted():
    """Rounds that count: not voided and no longer open for answers."""
    cur = t_current()
    out = []
    for r in db().execute("SELECT * FROM trivia_rounds WHERE voided=0 ORDER BY seq"):
        if cur and r["seq"] == cur["seq"] and t_stage(r)[0] == "answer":
            continue
        out.append(r)
    return out


def t_scores():
    d = db()
    answer = {r["seq"]: r["answer"] for r in t_counted()}
    names = {p["id"]: p["name"] for p in d.execute("SELECT id, name FROM players")}
    rows = {}
    for a in d.execute("SELECT * FROM trivia_answers"):
        if a["seq"] not in answer or a["player_id"] not in names:
            continue
        r = rows.setdefault(a["player_id"], {"id": a["player_id"], "name": names[a["player_id"]], "right": 0, "answered": 0})
        r["answered"] += 1
        r["right"] += a["choice"] == answer[a["seq"]]
    out = list(rows.values())
    for r in out:
        r["pct"] = round(100 * r["right"] / r["answered"]) if r["answered"] else 0
    out.sort(key=lambda r: (-r["right"], -r["pct"], r["name"].lower()))
    for i, r in enumerate(out):
        r["rank"] = i + 1
    return out


def t_awards(rows):
    """Most points, best percent (T_BEST_MIN+ answers, or half the most anyone answered if nobody has that many),
    most attempted. Ties share; more than AWARD_MAX_TIED tied is skipped."""
    out = []

    def add(key, emoji, title, blurb, pool, value, label):
        if not pool:
            return
        top = max(value(r) for r in pool)
        if not top:
            return
        won = [r for r in pool if value(r) == top]
        if len(won) <= AWARD_MAX_TIED:
            out.append({"key": key, "emoji": emoji, "title": title, "blurb": blurb,
                        "winners": [{"name": r["name"], "value": label(r)} for r in won]})

    add("points", "🏆", "Trivia champion", "the most right answers", rows, lambda r: r["right"],
        lambda r: f"{r['right']} right")
    most = max((r["answered"] for r in rows), default=0)
    need = min(T_BEST_MIN, max(1, most // 2))
    add("best", "🎯", "Best percent", f"best share right ({need}+ answers)", [r for r in rows if r["answered"] >= need],
        lambda r: Fraction(r["right"], r["answered"]), lambda r: f"{r['right']} of {r['answered']} ({r['pct']}%)")
    add("most", "🍿", "Most attempted", "answered the most questions", rows, lambda r: r["answered"],
        lambda r: f"{r['answered']} answered")
    return out


def t_view(player=None):
    """What a guest phone or the TV shows now. The right answer only once answers have closed."""
    d = db()
    cur = t_current()
    stage, left = t_stage(cur)
    out = {"state": t_state(), "stage": stage, "left": round(left, 1), "answer_s": t_answer_s(),
           "reveal_s": t_reveal_s()}
    if cur and stage in ("answer", "reveal"):
        n = d.execute("SELECT COUNT(*) FROM trivia_rounds WHERE seq<=? AND voided=0", (cur["seq"],)).fetchone()[0]
        t = t_by_id(cur["qid"]) or {}
        out["round"] = {"seq": cur["seq"], "n": n, "q": cur["q"], "options": json.loads(cur["options"]),
                        "about": t_label(t), "poster": poster(t.get("movie")), "voided": bool(cur["voided"]),
                        "answered": d.execute("SELECT COUNT(*) FROM trivia_answers WHERE seq=?", (cur["seq"],)).fetchone()[0]}
        if stage == "reveal":
            counts = [0] * len(out["round"]["options"])
            for a in d.execute("SELECT choice FROM trivia_answers WHERE seq=?", (cur["seq"],)):
                if 0 <= a["choice"] < len(counts):
                    counts[a["choice"]] += 1
            tot = sum(counts)
            out["round"].update(answer=cur["answer"], counts=counts,
                                pct=round(100 * counts[cur["answer"]] / tot) if tot else None)
        if player:
            a = d.execute("SELECT choice FROM trivia_answers WHERE seq=? AND player_id=?",
                          (cur["seq"], player["id"])).fetchone()
            out["round"]["mine"] = a["choice"] if a else None
    if player:
        me = next((r for r in t_scores() if r["id"] == player["id"]), None)
        out["me"] = me or {"right": 0, "answered": 0, "pct": 0, "rank": None}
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


@app.get("/trivia")
def page_trivia():
    return web("trivia.html")


@app.get("/links")
def page_links():
    return web("links.html")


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
        t_tick()
        out = {"phase": phase(), "players": count, "player": None, "trivia": t_state() if TRIVIA else "none"}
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
        if phase() == "ended" and t_state() not in ("running", "paused"):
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


def movies_open(p=None):
    """Movies a guest may pick: switched on and not picked by anyone else (their own pick stays), so the list never
    shows what others chose and picks spread out. Once every movie is taken, all are open again (duplicates)."""
    off = switched_off()
    on = [m for m in MOVIES if movie_on(m, off)]
    q = "SELECT DISTINCT movie_id FROM players WHERE movie_id IS NOT NULL" + (" AND id<>?" if p else "")
    taken = {r["movie_id"] for r in db().execute(q, (p["id"],) if p else ())}
    return [m for m in on if m["id"] not in taken] or on


@app.get("/api/movies")
def api_movies(request: Request):
    with _lock:
        ms = movies_open(me(request))
    return [{"id": m["id"], "title": m["title"], "year": m.get("year"), "poster": poster(m["id"])} for m in ms]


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
        if body.movie_id not in {m["id"] for m in movies_open(p)}:
            raise HTTPException(409, "Someone just picked that one. Please pick another.")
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
    old = json.loads(row["options"]) if row and row["target_character"] == t["character_id"] else None
    if old is not None and paired(old):
        return t, old
    opts = make_choices(p, t["character_id"])
    if old is not None:
        if not paired(opts):            # pairs can't be had (e.g. guesser and target share a movie): keep the list
            return t, old
        # a list made before the pairs rule: a guess that is not in the new list no longer counts
        d.execute("DELETE FROM guesses WHERE guesser_id=? AND target_id=? AND character_id NOT IN (%s)"
                  % ",".join("?" * len(opts)), (p["id"], t["id"], *opts))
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
            save_game("Before reset", auto=True)
            d.execute("UPDATE players SET character_id=NULL, assigned=NULL")
            d.execute("DELETE FROM guesses")
            d.execute("DELETE FROM choices")
            for k in ("phase", "started", "ended"):
                set_state(k, None)
        elif action == "wipe":
            if body.confirm != "WIPE":
                raise HTTPException(400, "Type WIPE to confirm.")
            save_game("Before wipe", auto=True)
            for t in ("players", "guesses", "choices", "state", "trivia_rounds", "trivia_answers"):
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
            d.execute("DELETE FROM trivia_answers WHERE player_id=?", (pid,))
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


# ---------------------------------------------------------------- saved games
# A save is a full copy of the database (players, movies, characters, guesses, trivia, off switches, settings) in
# SAVES_DIR/<id>.db, with <id>.json beside it (name, time, counts). Load copies one back over the live game.

def game_counts(conn):
    def n(t):
        try:
            return conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
        except sqlite3.Error:
            return 0
    ph = conn.execute("SELECT value FROM state WHERE key='phase'").fetchone()
    return {"players": n("players"), "guesses": n("guesses"), "trivia_answers": n("trivia_answers"),
            "phase": ph[0] if ph else "setup"}


def save_meta(name, auto, conn, saved=None):
    return dict(name=name, auto=auto, saved=saved or time.time(), **game_counts(conn))


def new_save_id(name):
    slug = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:40] or "game"
    base = time.strftime("%Y%m%d-%H%M%S") + "-" + slug
    sid, i = base, 1
    while os.path.exists(os.path.join(SAVES_DIR, sid + ".db")):
        i += 1
        sid = f"{base}-{i}"
    return sid


def save_path(sid):
    if not re.fullmatch(r"[0-9]{8}-[0-9]{6}-[a-z0-9-]+", sid or ""):
        raise HTTPException(404, "No such save.")
    path = os.path.join(SAVES_DIR, sid + ".db")
    if not os.path.isfile(path):
        raise HTTPException(404, "No such save.")
    return path


def write_meta(sid, meta):
    tmp = os.path.join(SAVES_DIR, sid + ".json.tmp")
    with open(tmp, "w") as f:
        json.dump(meta, f)
    os.replace(tmp, os.path.join(SAVES_DIR, sid + ".json"))


def save_game(name, auto=False):
    """Copy the live game to a new save; returns its id. Call with _lock held."""
    os.makedirs(SAVES_DIR, exist_ok=True)
    name = clean_name(name)[:60] or "Game"
    sid = new_save_id(name)
    path = os.path.join(SAVES_DIR, sid + ".db")
    dst = sqlite3.connect(path + ".tmp")
    try:
        db().backup(dst)
        dst.execute("PRAGMA journal_mode=DELETE")      # one plain file: no -wal/-shm beside it
    finally:
        dst.close()
    os.replace(path + ".tmp", path)
    write_meta(sid, save_meta(name, auto, db()))
    if auto:
        prune_auto()
    return sid


def list_saves():
    out = []
    if not os.path.isdir(SAVES_DIR):
        return out
    for f in os.listdir(SAVES_DIR):
        if not f.endswith(".db"):
            continue
        sid = f[:-3]
        try:
            with open(os.path.join(SAVES_DIR, sid + ".json")) as fh:
                meta = json.load(fh)
        except (OSError, ValueError):
            meta = {"name": sid, "auto": False, "saved": os.path.getmtime(os.path.join(SAVES_DIR, f))}
        out.append(dict(meta, id=sid, size=os.path.getsize(os.path.join(SAVES_DIR, f))))
    return sorted(out, key=lambda m: m.get("saved", 0), reverse=True)


def prune_auto():
    for m in [m for m in list_saves() if m.get("auto")][AUTO_KEEP:]:
        delete_save(m["id"])


def delete_save(sid):
    path = save_path(sid)
    for p in (path, os.path.join(SAVES_DIR, sid + ".json")):
        if os.path.exists(p):
            os.remove(p)


def check_game_file(path):
    """A save must be a sound SQLite file with this game's players table."""
    try:
        conn = sqlite3.connect(path)
        try:
            conn.execute("PRAGMA journal_mode=DELETE")
            if conn.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                raise ValueError
            cols = {r[1] for r in conn.execute("PRAGMA table_info(players)")}
            if not {"id", "name", "token", "movie_id", "character_id"} <= cols:
                raise ValueError
            return game_counts(conn)
        finally:
            conn.close()
    except (sqlite3.Error, ValueError):
        raise HTTPException(400, "That file is not a saved party game.")


def load_game(sid):
    """Replace the live game with a save (the live one is saved first). Call with _lock held."""
    path = save_path(sid)
    check_game_file(path)
    save_game("Before load", auto=True)
    src = sqlite3.connect(path)
    try:
        src.backup(db())
    finally:
        src.close()
    db().execute("PRAGMA journal_mode=WAL")
    db().executescript(SCHEMA)            # an older save may lack newer tables


class SaveGame(BaseModel):
    name: str = Field("", max_length=60)


class GameId(BaseModel):
    id: str = ""


@app.get("/api/admin/games", dependencies=[Depends(need_admin)])
def admin_games():
    with _lock:
        return {"saves": list_saves(), "live": game_counts(db())}


@app.post("/api/admin/games/save", dependencies=[Depends(need_admin)])
def admin_game_save(body: SaveGame):
    with _lock:
        if not clean_name(body.name):
            raise HTTPException(400, "Give the save a name.")
        return {"ok": True, "id": save_game(body.name)}


@app.post("/api/admin/games/load", dependencies=[Depends(need_admin)])
def admin_game_load(body: GameId):
    with _lock:
        load_game(body.id)
        return {"ok": True, "phase": phase()}


@app.post("/api/admin/games/delete", dependencies=[Depends(need_admin)])
def admin_game_delete(body: GameId):
    with _lock:
        delete_save(body.id)
    return {"ok": True}


@app.get("/api/admin/games/{sid}/file", dependencies=[Depends(need_admin)])
def admin_game_file(sid: str):
    with _lock:
        path = save_path(sid)
    return FileResponse(path, media_type="application/vnd.sqlite3", filename=f"party-{sid}.db")


@app.post("/api/admin/games/upload", dependencies=[Depends(need_admin)])
async def admin_game_upload(request: Request, name: str = ""):
    """Body: a downloaded save file. It becomes a new save (not loaded)."""
    data = await request.body()
    if not data or len(data) > MAX_UPLOAD:
        raise HTTPException(400, "Send a saved game file (up to 50 MB).")
    with _lock:
        os.makedirs(SAVES_DIR, exist_ok=True)
        name = clean_name(name)[:60] or "Uploaded game"
        sid = new_save_id(name)
        path = os.path.join(SAVES_DIR, sid + ".db")
        with open(path + ".tmp", "wb") as f:
            f.write(data)
        try:
            check_game_file(path + ".tmp")
        except HTTPException:
            os.remove(path + ".tmp")
            raise
        os.replace(path + ".tmp", path)
        conn = sqlite3.connect(path)
        try:
            write_meta(sid, save_meta(name, False, conn))
        finally:
            conn.close()
    return {"ok": True, "id": sid}


# ---------------------------------------------------------------- trivia routes

@app.get("/api/trivia")
def api_trivia(request: Request):
    with _lock:
        p = need_me(request)
        t_tick()
        return t_view(p)


class TAnswer(BaseModel):
    seq: int
    choice: int


@app.post("/api/trivia/answer")
def api_trivia_answer(body: TAnswer, request: Request):
    with _lock:
        p = need_me(request)
        t_tick()
        cur = t_current()
        if t_state() == "paused":
            raise HTTPException(409, "Trivia is paused.")
        if t_state() != "running" or not cur or cur["seq"] != body.seq or t_stage(cur)[0] != "answer":
            raise HTTPException(409, "Too late: time is up for that question.")
        if not 0 <= body.choice < len(json.loads(cur["options"])):
            raise HTTPException(400, "Pick one of the answers.")
        # changeable until time is up: the last answer the server gets in time counts
        db().execute("INSERT OR REPLACE INTO trivia_answers VALUES (?, ?, ?, ?)",
                     (cur["seq"], p["id"], body.choice, time.time()))
    return {"ok": True}


@app.get("/api/admin/trivia", dependencies=[Depends(need_admin)])
def admin_trivia(request: Request):
    with _lock:
        d = db()
        t_tick()
        out = t_view()
        rows = t_scores()
        out["scores"] = rows
        out["join"] = base_url(request) + "/"
        out["awards"] = t_awards(rows) if t_state() == "ended" else []
        out["questions"] = len(TRIVIA)
        out["asked"] = d.execute("SELECT COUNT(*) FROM trivia_rounds").fetchone()[0]
        out["players"] = d.execute("SELECT COUNT(*) FROM players").fetchone()[0]
        recent = []
        for r in d.execute("SELECT * FROM trivia_rounds ORDER BY seq DESC LIMIT 15"):
            opts = json.loads(r["options"])
            got = d.execute("SELECT COUNT(*) n, SUM(choice=?) ok FROM trivia_answers WHERE seq=?",
                            (r["answer"], r["seq"])).fetchone()
            open_now = t_stage(r)[0] == "answer"
            recent.append({"seq": r["seq"], "q": r["q"], "about": t_label(t_by_id(r["qid"]) or {}),
                           "answer": None if open_now else opts[r["answer"]], "voided": bool(r["voided"]),
                           "open": open_now, "n": got["n"],
                           "pct": round(100 * (got["ok"] or 0) / got["n"]) if got["n"] and not open_now else None})
        out["recent"] = recent
        return out


class TAction(BaseModel):
    seq: Optional[int] = None
    confirm: str = ""
    answer_s: Optional[int] = None
    reveal_s: Optional[int] = None


@app.post("/api/admin/trivia/{action}", dependencies=[Depends(need_admin)])
def admin_trivia_action(action: str, body: TAction = TAction()):
    with _lock:
        d = db()
        st = t_state()
        now = time.time()
        cur = t_current()
        if action == "start":
            if st in ("running", "paused"):
                raise HTTPException(409, "Trivia is already on.")
            if not TRIVIA:
                raise HTTPException(409, "No trivia questions are loaded.")
            set_state("trivia", "running")
            set_state("trivia_ended", None)
            t_next(now)
        elif action == "pause":
            if st != "running":
                raise HTTPException(409, "Trivia is not running.")
            set_state("trivia_paused", now)
            set_state("trivia", "paused")
        elif action == "resume":
            if st != "paused":
                raise HTTPException(409, "Trivia is not paused.")
            at = float(get_state("trivia_paused") or now)
            if cur:
                d.execute("UPDATE trivia_rounds SET opens=opens+? WHERE seq=?", (now - at, cur["seq"]))
            set_state("trivia_paused", None)
            set_state("trivia", "running")
        elif action == "skip":
            if st not in ("running", "paused"):
                raise HTTPException(409, "Trivia is not on.")
            if cur and t_stage(cur)[0] == "answer":
                d.execute("UPDATE trivia_rounds SET voided=1 WHERE seq=?", (cur["seq"],))
            if st == "paused":
                set_state("trivia_paused", None)
                set_state("trivia", "running")
            t_next(now)
        elif action in ("void", "unvoid"):
            seq = body.seq or (cur["seq"] if cur else None)
            if not seq or not d.execute("SELECT 1 FROM trivia_rounds WHERE seq=?", (seq,)).fetchone():
                raise HTTPException(404, "No such question.")
            d.execute("UPDATE trivia_rounds SET voided=? WHERE seq=?", (int(action == "void"), seq))
        elif action == "end":
            if st not in ("running", "paused"):
                raise HTTPException(409, "Trivia is not on.")
            if cur and t_stage(cur)[0] == "answer":       # ended mid-question: that one does not count
                d.execute("UPDATE trivia_rounds SET voided=1 WHERE seq=?", (cur["seq"],))
            set_state("trivia_paused", None)
            set_state("trivia", "ended")
            set_state("trivia_ended", now)
        elif action == "timing":
            # a question already open keeps its start: a longer time extends it, a shorter one may close it now
            for key, val, (lo, hi) in (("trivia_answer_s", body.answer_s, T_ANSWER_RANGE),
                                       ("trivia_reveal_s", body.reveal_s, T_REVEAL_RANGE)):
                if val is not None:
                    set_state(key, max(lo, min(hi, int(val))))
        elif action == "reset":
            if body.confirm != "TRIVIA":
                raise HTTPException(400, "Type TRIVIA to confirm.")
            save_game("Before trivia reset", auto=True)
            d.execute("DELETE FROM trivia_answers")
            d.execute("DELETE FROM trivia_rounds")
            for k in ("trivia", "trivia_paused", "trivia_ended"):
                set_state(k, None)
        else:
            raise HTTPException(404, "Unknown action.")
    return {"ok": True, "state": t_state()}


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
