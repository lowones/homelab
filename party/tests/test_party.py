import importlib
import json
import os
import sys

import pytest
from fastapi.testclient import TestClient

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
KEY = {"X-Admin-Key": "k"}
NAMES = {"A": "Ann", "B": "Bob", "C": "Cy", "D": "Di", "Late": "Late"}


@pytest.fixture
def party(tmp_path, monkeypatch):
    movies = [{"id": f"m{i}", "title": f"Movie {i}", "year": 2000 + i,
               "characters": [{"id": f"m{i}/c{j}", "name": f"Char {i}.{j}", "blurb": "b"} for j in range(4)]}
              for i in range(8)]
    (tmp_path / "movies.json").write_text(json.dumps(movies))
    monkeypatch.setenv("PARTY_MOVIES", str(tmp_path / "movies.json"))
    monkeypatch.setenv("PARTY_DB", str(tmp_path / "party.db"))
    monkeypatch.setenv("PARTY_ADMIN_KEY", "k")
    import app
    importlib.reload(app)
    return app


def player(party, name, movie=None):
    c = TestClient(party.app)
    name = NAMES.get(name, name)
    assert c.post("/api/join", json={"name": name}).status_code == 200
    if movie:
        assert c.post("/api/movie", json={"movie_id": movie}).status_code == 200
    return c


def start(party):
    a = TestClient(party.app)
    r = a.post("/api/admin/start", json={}, headers=KEY)
    assert r.status_code == 200, r.text
    return a


def test_join_duplicate_name_and_admin_key(party):
    player(party, "Ann Lee")
    r = TestClient(party.app).post("/api/join", json={"name": "  ann   LEE "})
    assert r.status_code == 409
    assert TestClient(party.app).get("/api/admin/state", headers={"X-Admin-Key": "x"}).status_code == 403


def test_never_own_movie_and_unique(party):
    cs = [player(party, f"P{i}", f"m{i % 8}") for i in range(9)]   # 9th: every movie taken, so all open again
    start(party)
    seen = set()
    for c in cs:
        p = c.get("/api/me").json()["player"]
        own = p["movie"]
        assert p["character"]["movie"] != own
        seen.add(p["character"]["id"])
    assert len(seen) == 9


def test_late_joiner_gets_character(party):
    player(party, "A", "m0"); player(party, "B", "m1")
    start(party)
    late = player(party, "Late", "m2")
    assert late.get("/api/me").json()["player"]["character"]
    assert late.post("/api/movie", json={"movie_id": "m3"}).status_code == 409


def test_choices_stable_and_scoring(party):
    a, b, c = player(party, "A", "m0"), player(party, "B", "m1"), player(party, "C", "m2")
    admin = start(party)
    people = a.get("/api/people").json()["people"]
    assert {p["name"] for p in people} == {"Bob", "Cy"}
    bid = next(p["id"] for p in people if p["name"] == "Bob")
    ch1 = a.get(f"/api/choices/{bid}").json()["options"]
    ch2 = a.get(f"/api/choices/{bid}").json()["options"]
    assert ch1 == ch2 and len(ch1) == 10
    b_char = b.get("/api/me").json()["player"]["character"]["id"]
    a_char = a.get("/api/me").json()["player"]["character"]["id"]
    ids = [o["id"] for o in ch1]
    assert b_char in ids and a_char not in ids
    wrong = next(i for i in ids if i != b_char)
    assert a.post("/api/guess", json={"target_id": bid, "character_id": wrong}).status_code == 200
    assert a.post("/api/guess", json={"target_id": bid, "character_id": "m7/c0x"}).status_code == 400
    assert a.post("/api/guess", json={"target_id": bid, "character_id": b_char}).status_code == 200
    rows = {r["name"]: r for r in admin.get("/api/admin/state", headers=KEY).json()["players"]}
    assert rows["Ann"]["points"] == 1 and rows["Bob"]["points"] == 1 and rows["Cy"]["points"] == 0
    assert admin.post("/api/admin/end", json={}, headers=KEY).status_code == 200
    assert a.post("/api/guess", json={"target_id": bid, "character_id": wrong}).status_code == 409
    s = admin.get("/api/admin/scores", headers=KEY).json()["players"]
    assert s[-1]["name"] == "Cy" and "token" not in s[0]


def test_early_breaks_tie(party, monkeypatch):
    a, b, c, d = (player(party, n, f"m{i}") for i, n in enumerate("ABCD"))
    admin = start(party)
    t = [1000.0]
    monkeypatch.setattr(party.time, "time", lambda: t[0])

    def guess(cl, name, right=True):
        tid = next(p["id"] for p in cl.get("/api/people").json()["people"] if p["name"] == NAMES[name])
        target = {"A": a, "B": b, "C": c, "D": d}[name]
        cid = target.get("/api/me").json()["player"]["character"]["id"]
        assert cl.post("/api/guess", json={"target_id": tid, "character_id": cid}).status_code == 200

    guess(a, "C"); t[0] = 5000.0; guess(b, "D")
    t[0] = 9000.0
    admin.post("/api/admin/end", json={}, headers=KEY)
    s = admin.get("/api/admin/scores", headers=KEY).json()["players"]
    order = [r["name"] for r in s]
    assert order.index("Ann") < order.index("Bob")


def test_reset_reroll_remove_wipe(party):
    a, b, c = player(party, "A", "m0"), player(party, "B", "m1"), player(party, "C", "m2")
    admin = start(party)
    st = admin.get("/api/admin/state", headers=KEY).json()
    bid = next(r["id"] for r in st["players"] if r["name"] == "Bob")
    old = b.get("/api/me").json()["player"]["character"]["id"]
    assert admin.post(f"/api/admin/player/{bid}/reroll", headers=KEY).status_code == 200
    assert b.get("/api/me").json()["player"]["character"]["id"] != old
    assert admin.post("/api/admin/reset", json={"confirm": "nope"}, headers=KEY).status_code == 400
    assert admin.post("/api/admin/reset", json={"confirm": "RESET"}, headers=KEY).status_code == 200
    me = a.get("/api/me").json()
    assert me["phase"] == "setup" and me["player"]["character"] is None and me["player"]["movie"]
    assert admin.post(f"/api/admin/player/{bid}/remove", headers=KEY).status_code == 200
    assert len(admin.get("/api/admin/state", headers=KEY).json()["players"]) == 2
    assert admin.post("/api/admin/wipe", json={"confirm": "WIPE"}, headers=KEY).status_code == 200
    assert a.get("/api/me").json()["player"] is None


def test_login_link_and_pages(party):
    a = player(party, "A", "m0")
    link = a.get("/api/me").json()["player"]["link"]
    other = TestClient(party.app)
    other.get(link.split("testserver")[1])
    assert other.get("/api/me").json()["player"]["name"] == "Ann"
    for path in ("/", "/admin", "/reveal", "/static/style.css"):
        assert other.get(path).status_code == 200
    assert other.get("/api/qr", params={"data": "https://x"}).headers["content-type"].startswith("image/svg")


def test_admin_cast(party):
    a = player(party, "A", "m0")
    player(party, "B", "m1")
    admin = start(party)
    assert TestClient(party.app).get("/api/admin/cast").status_code == 403
    cast = admin.get("/api/admin/cast", headers=KEY).json()
    assert len(cast) == 8 and cast[0]["picked_by"] == ["Ann"]
    mine = a.get("/api/me").json()["player"]["character"]["name"]
    assert any(c["player"] == "Ann" and c["name"] == mine for m in cast for c in m["characters"])


def test_switches(party):
    admin = TestClient(party.app)
    tg = lambda **b: admin.post("/api/admin/toggle", json=b, headers=KEY)
    assert TestClient(party.app).post("/api/admin/toggle", json={"id": "m1"}).status_code == 403
    assert tg(id="nope", on=False).status_code == 404
    assert tg(id="m1", on=False).status_code == 200
    for j in range(4):
        tg(id=f"m2/c{j}", on=False)            # every character off = movie gone too
    tg(id="m3/c0", on=False)
    ids = [m["id"] for m in TestClient(party.app).get("/api/movies").json()]
    assert "m1" not in ids and "m2" not in ids and "m3" in ids
    c = player(party, "A")
    assert c.post("/api/movie", json={"movie_id": "m1"}).status_code == 409
    cs = [c] + [player(party, n) for n in ("B", "C", "D")]
    for i, cl in enumerate(cs):
        assert cl.post("/api/movie", json={"movie_id": ["m0", "m3", "m4", "m5"][i]}).status_code == 200
    start(party)
    off = {"m3/c0"} | {f"m1/c{j}" for j in range(4)} | {f"m2/c{j}" for j in range(4)}
    for cl in cs:
        assert cl.get("/api/me").json()["player"]["character"]["id"] not in off
    pid = cs[0].get("/api/people").json()["people"][0]["id"]
    opts = {o["id"] for o in cs[0].get(f"/api/choices/{pid}").json()["options"]}
    assert not opts & off
    cast = admin.get("/api/admin/cast", headers=KEY).json()
    assert [m["on"] for m in cast if m["id"] == "m1"] == [False]
    assert tg(all=True).status_code == 200
    assert len(TestClient(party.app).get("/api/movies").json()) == 4      # all on; the 4 picked ones are hidden


def test_start_refuses_too_few_on(party):
    admin = TestClient(party.app)
    for i in range(2, 8):
        admin.post("/api/admin/toggle", json={"id": f"m{i}", "on": False}, headers=KEY)
    player(party, "A", "m0"); player(party, "B", "m1")
    r = admin.post("/api/admin/start", json={}, headers=KEY)
    assert r.status_code == 409 and "Only 8 characters" in r.json()["detail"]


def test_posters(party, tmp_path, monkeypatch):
    web = tmp_path / "web"
    (web / "posters").mkdir(parents=True)
    (web / "posters" / "m1.jpg").write_bytes(b"jpg")
    monkeypatch.setattr(party, "WEB_DIR", str(web))
    posters = {m["id"]: m["poster"] for m in TestClient(party.app).get("/api/movies").json()}
    assert posters["m1"] == "/static/posters/m1.jpg" and posters["m0"] is None
    a = player(party, "A", "m1")
    player(party, "B", "m0")
    start(party)
    me = a.get("/api/me").json()["player"]
    assert me["movie_poster"] == "/static/posters/m1.jpg"
    assert me["character"]["poster"] is None            # A never gets their own movie, m0 has no poster


def test_movie_data_and_posters():
    """The real list: two characters each, unique ids, and a poster file for every movie."""
    root = os.path.dirname(HERE)
    movies = json.load(open(os.path.join(root, "data", "movies.json")))
    ids = [c["id"] for m in movies for c in m["characters"]]
    assert len(ids) == len(set(ids)) and all(len(m["characters"]) == 2 for m in movies)
    missing = [m["id"] for m in movies if not os.path.isfile(os.path.join(root, "web", "posters", m["id"] + ".jpg"))]
    assert not missing, missing


def test_awards_rules(party):
    def r(name, guesses, right, by, char=True):
        return {"name": name, "guesses": guesses, "right": right, "guessed_by": by,
                "character": {"name": "c", "movie": "m", "poster": None} if char else None}

    rows = [r("Ann", 10, 8, 5), r("Bob", 4, 4, 5), r("Cy", 6, 3, 1), r("Di", 0, 0, 2), r("Eve", 9, 9, 0, char=False)]
    got = {a["key"]: [w["name"] for w in a["winners"]] for a in party.awards(rows)}
    assert got["actor"] == ["Ann", "Bob"]                # a tie shares the award
    assert got["disguise"] == ["Cy"]                     # Eve has no character: not in the game
    assert got["detective"] == ["Ann"]
    assert got["sharp"] == ["Ann"]                       # Bob's 4 of 4 is under the 5-guess minimum
    assert party.awards([]) == []
    # nobody guessed anything: no awards at all
    assert party.awards([r("Ann", 0, 0, 0), r("Bob", 0, 0, 0)]) == []
    # more than AWARD_MAX_TIED tied: skipped
    many = [r(f"P{i}", 5, 1, 1) for i in range(party.AWARD_MAX_TIED + 1)]
    assert party.awards(many) == []


def test_awards_in_scores(party):
    a, b, c = player(party, "A", "m0"), player(party, "B", "m1"), player(party, "C", "m2")
    admin = start(party)
    bid = next(p["id"] for p in a.get("/api/people").json()["people"] if p["name"] == "Bob")
    b_char = b.get("/api/me").json()["player"]["character"]["id"]
    assert a.post("/api/guess", json={"target_id": bid, "character_id": b_char}).status_code == 200
    d = admin.get("/api/admin/scores", headers=KEY).json()
    got = {x["key"]: [w["name"] for w in x["winners"]] for x in d["awards"]}
    assert got == {"actor": ["Bob"], "disguise": ["Ann", "Cy"], "detective": ["Ann"]}
    assert d["awards"][0]["winners"][0]["character"]["name"]


def test_picked_movies_leave_the_list(party):
    ids = lambda c: [m["id"] for m in c.get("/api/movies").json()]
    a = player(party, "A", "m0")
    b = player(party, "B")
    assert "m0" not in ids(b) and "m0" in ids(a)            # others don't see it; your own pick stays
    r = b.post("/api/movie", json={"movie_id": "m0"})
    assert r.status_code == 409 and "picked" in r.json()["detail"]
    assert a.post("/api/movie", json={"movie_id": "m1"}).status_code == 200   # changing frees m0
    assert "m0" in ids(b) and "m1" not in ids(b)
    TestClient(party.app).post("/api/admin/player/1/remove", headers=KEY)   # a removed guest frees theirs
    assert "m1" in ids(b)


def _movies(opts):
    n = {}
    for o in opts:
        n[o["movie"]] = n.get(o["movie"], 0) + 1
    return n


def test_choices_are_movie_pairs(party):
    cs = [player(party, n, f"m{i}") for i, n in enumerate("ABCD")]
    start(party)
    for c in cs:
        me = c.get("/api/me").json()["player"]["character"]
        for person in c.get("/api/people").json()["people"]:
            opts = c.get(f"/api/choices/{person['id']}").json()["options"]
            n = _movies(opts)
            assert len(opts) == 10 and len(n) == 5 and set(n.values()) == {2}
            target = next(o for o in cs if o.get("/api/me").json()["player"]["name"] == person["name"])
            t_char = target.get("/api/me").json()["player"]["character"]
            assert t_char["id"] in {o["id"] for o in opts}
            if me["movie"] != t_char["movie"]:
                assert me["movie"] not in n        # the guesser's own character's movie is never a decoy


def test_single_character_movies_left_out(party):
    admin = TestClient(party.app)
    for i in range(3, 8):                  # m3..m7 keep one character on: none can show as a pair
        for j in range(1, 4):
            admin.post("/api/admin/toggle", json={"id": f"m{i}/c{j}", "on": False}, headers=KEY)
    cs = [player(party, n, f"m{i}") for i, n in enumerate("ABC")]
    start(party)
    for c in cs:
        assert c.get("/api/me").json()["player"]["character"]["id"].split("/")[0] in {"m0", "m1", "m2"}
    pid = cs[0].get("/api/people").json()["people"][0]["id"]
    opts = cs[0].get(f"/api/choices/{pid}").json()["options"]
    singles = {f"Movie {i}" for i in range(3, 8)}
    assert not set(_movies(opts)) & singles and set(_movies(opts).values()) == {2}


def test_old_unpaired_list_replaced(party):
    a, b, c = player(party, "A", "m0"), player(party, "B", "m1"), player(party, "C", "m2")
    start(party)
    me, bob = a.get("/api/me").json()["player"], b.get("/api/me").json()["player"]
    d = party.db()
    me["id"] = d.execute("SELECT id FROM players WHERE name='Ann'").fetchone()[0]
    bob["id"] = d.execute("SELECT id FROM players WHERE name='Bob'").fetchone()[0]
    a.get(f"/api/choices/{bob['id']}")
    # an old-style list: the target plus one character from each of 9 other movies... as many as exist
    old = [bob["character"]["id"]] + [f"m{i}/c3" for i in range(8) if f"m{i}" != bob["character"]["id"].split("/")[0]
                                      and f"m{i}" != me["character"]["id"].split("/")[0]]
    d.execute("UPDATE choices SET options=? WHERE guesser_id=? AND target_id=?",
              (json.dumps(old), me["id"], bob["id"]))
    lone = old[1]
    assert a.post("/api/guess", json={"target_id": bob["id"], "character_id": lone}).status_code == 200
    new = a.get(f"/api/choices/{bob['id']}").json()
    assert set(_movies(new["options"]).values()) == {2}
    if lone not in {o["id"] for o in new["options"]}:
        assert new["current"] is None      # a guess that left the list no longer counts
    assert a.get(f"/api/choices/{bob['id']}").json()["options"] == new["options"]
