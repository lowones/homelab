import importlib
import json
import os
import sys

import pytest
from fastapi.testclient import TestClient

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
KEY = {"X-Admin-Key": "k"}


class Clock:
    def __init__(self):
        self.t = 1_000_000.0

    def __call__(self):
        return self.t


@pytest.fixture
def party(tmp_path, monkeypatch):
    movies = [{"id": f"m{i}", "title": f"Movie {i}", "year": 2000 + i,
               "characters": [{"id": f"m{i}/c{j}", "name": f"Char {i}.{j}", "blurb": "b"} for j in range(4)]}
              for i in range(4)]
    qs = [{"id": f"m{i}-{k}", "movie": f"m{i}", "q": f"Q {i}.{k}?", "a": "right", "w": ["x", "y", "z"]}
          for i in range(4) for k in range(3)]
    qs += [{"id": f"mcu-{k}", "movie": None, "cat": "MCU", "q": f"MCU {k}?", "a": "right", "w": ["x", "y", "z"]}
           for k in range(3)]
    (tmp_path / "movies.json").write_text(json.dumps(movies))
    (tmp_path / "trivia.json").write_text(json.dumps(qs))
    monkeypatch.setenv("PARTY_MOVIES", str(tmp_path / "movies.json"))
    monkeypatch.setenv("PARTY_TRIVIA", str(tmp_path / "trivia.json"))
    monkeypatch.setenv("PARTY_DB", str(tmp_path / "party.db"))
    monkeypatch.setenv("PARTY_ADMIN_KEY", "k")
    import app
    importlib.reload(app)
    clock = Clock()
    monkeypatch.setattr(app.time, "time", clock)
    app.clock = clock
    return app


def guest(party, name, movie=None):
    c = TestClient(party.app)
    assert c.post("/api/join", json={"name": name}).status_code == 200
    if movie:
        assert c.post("/api/movie", json={"movie_id": movie}).status_code == 200
    return c


def host(party):
    return TestClient(party.app)


def act(party, action, **body):
    return host(party).post(f"/api/admin/trivia/{action}", json=body, headers=KEY)


def tv(party):
    return host(party).get("/api/admin/trivia", headers=KEY).json()


def answer(party, c, right=True):
    v = c.get("/api/trivia").json()
    r = v["round"]
    choice = r["options"].index("right") if right else r["options"].index("x")
    return c.post("/api/trivia/answer", json={"seq": r["seq"], "choice": choice})


def test_round_flow_and_scores(party):
    a, b = guest(party, "Ann", "m0"), guest(party, "Bob")      # Bob never picked a movie: can still play
    assert a.get("/api/me").json()["trivia"] == "off"
    assert act(party, "start").status_code == 200
    v = a.get("/api/trivia").json()
    assert v["stage"] == "answer" and "answer" not in v["round"] and v["round"]["mine"] is None
    assert answer(party, a, right=False).status_code == 200
    assert answer(party, a).status_code == 200            # changed before time is up: the last one counts
    assert a.get("/api/trivia").json()["round"]["mine"] == a.get("/api/trivia").json()["round"]["options"].index("right")
    assert answer(party, b, right=False).status_code == 200
    assert tv(party)["round"]["answered"] == 2
    assert tv(party)["scores"] == []                       # still open: nothing counts yet
    party.clock.t += party.t_answer_s() + 1
    assert answer(party, b).status_code == 409             # too late: Bob's wrong answer stands
    v = tv(party)
    assert v["stage"] == "reveal" and v["round"]["pct"] == 50 and sum(v["round"]["counts"]) == 2
    s = {r["name"]: r for r in v["scores"]}
    assert (s["Ann"]["right"], s["Ann"]["answered"], s["Bob"]["right"], s["Bob"]["answered"]) == (1, 1, 0, 1)
    seq = v["round"]["seq"]
    party.clock.t += party.t_reveal_s()
    v = tv(party)
    assert v["stage"] == "answer" and v["round"]["seq"] == seq + 1 and v["round"]["n"] == 2


def test_pause_freezes_clock(party):
    a = guest(party, "Ann", "m0")
    act(party, "start")
    party.clock.t += 10
    act(party, "pause")
    assert answer(party, a).status_code == 409
    party.clock.t += 500
    v = tv(party)
    assert v["state"] == "paused" and v["stage"] == "answer" and 4.9 <= v["left"] <= 5
    act(party, "resume")
    assert 4.9 <= tv(party)["left"] <= 5
    assert answer(party, a).status_code == 200


def test_skip_and_void_and_end(party):
    a = guest(party, "Ann", "m0")
    act(party, "start")
    answer(party, a)
    first = tv(party)["round"]["seq"]
    act(party, "skip")                                     # mid-question: voided, next one opens
    v = tv(party)
    assert v["round"]["seq"] == first + 1 and v["round"]["n"] == 1 and v["scores"] == []
    answer(party, a)
    party.clock.t += party.t_answer_s() + 1
    assert tv(party)["scores"][0]["right"] == 1
    act(party, "void")                                     # host spotted a wrong answer
    assert tv(party)["scores"] == []
    act(party, "unvoid", seq=first + 1)
    assert tv(party)["scores"][0]["right"] == 1
    party.clock.t += party.t_reveal_s()
    answer(party, a)
    act(party, "end")                                      # ended mid-question: that one does not count
    v = tv(party)
    assert v["state"] == "ended" and v["scores"][0]["answered"] == 1
    assert [w["key"] for w in v["awards"]] == ["points", "best", "most"]
    assert act(party, "start").status_code == 200          # continue: scores kept
    assert tv(party)["scores"][0]["answered"] == 1


def test_mix_favours_picked_movies_and_runs_out(party):
    guest(party, "Ann", "m0")
    guest(party, "Bob", "m1")
    act(party, "start")
    about = []
    for _ in range(40):
        v = tv(party)
        if v["state"] == "ended":
            break
        about.append(v["round"]["about"])
        party.clock.t += party.t_answer_s() + party.t_reveal_s()
    assert len(about) == 15 and len(set(about)) == 5        # every question once, then trivia ends
    assert set(about[:4]) <= {"Movie 0", "Movie 1", "Movie 2", "Movie 3", "MCU"}
    assert all(x != y for x, y in zip(about[:10], about[1:10]))  # no movie twice in a row while there is a choice
    assert tv(party)["state"] == "ended"


def test_join_while_trivia_after_game_end_and_reset(party):
    a = guest(party, "Ann", "m0")
    guest(party, "Bob", "m1")
    host(party).post("/api/admin/start", json={}, headers=KEY)
    host(party).post("/api/admin/end", json={}, headers=KEY)
    assert TestClient(party.app).post("/api/join", json={"name": "Late"}).status_code == 409
    act(party, "start")
    late = guest(party, "Late")
    assert answer(party, late).status_code == 200
    assert act(party, "reset", confirm="nope").status_code == 400
    assert act(party, "reset", confirm="TRIVIA").status_code == 200
    assert tv(party)["state"] == "off" and tv(party)["asked"] == 0
    assert a.get("/api/me").json()["phase"] == "ended"      # the character game is untouched


def test_remove_player_drops_answers(party):
    a = guest(party, "Ann", "m0")
    act(party, "start")
    answer(party, a)
    party.clock.t += party.t_answer_s() + 1
    pid = tv(party)["scores"][0]["id"]
    host(party).post(f"/api/admin/player/{pid}/remove", headers=KEY)
    assert tv(party)["scores"] == []


def test_real_question_file():
    here = os.path.dirname(HERE)
    qs = json.load(open(os.path.join(here, "data", "trivia.json"), encoding="utf-8"))
    movies = {m["id"] for m in json.load(open(os.path.join(here, "data", "movies.json"), encoding="utf-8"))}
    assert len(qs) > 500 and len({q["id"] for q in qs}) == len(qs)
    for q in qs:
        assert (q["movie"] in movies) if q.get("movie") else q.get("cat"), q["id"]
        assert len(q["w"]) == 3 and q["a"] not in q["w"] and len(set(q["w"])) == 3, q["id"]
    assert {q["movie"] for q in qs if q.get("movie")} == movies


def test_timing_live(party):
    a = guest(party, "Ann", "m0")
    assert tv(party)["answer_s"] == 15 and tv(party)["reveal_s"] == 12
    act(party, "start")
    party.clock.t += 10
    act(party, "timing", answer_s=16)                     # +1 while a question is open: it gets 1 s more
    assert 5.9 <= tv(party)["left"] <= 6
    act(party, "timing", answer_s=1, reveal_s=999)        # clamped
    v = tv(party)
    assert (v["answer_s"], v["reveal_s"]) == (5, 60) and v["stage"] == "reveal"
    assert answer(party, a).status_code == 409
    act(party, "timing", reveal_s=4)
    party.clock.t += 4
    assert tv(party)["round"]["n"] == 2
