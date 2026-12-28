from fastapi.testclient import TestClient

from test_party import KEY, party, player, start  # noqa: F401  (party is a fixture)


def admin(party):
    return TestClient(party.app)


def test_save_wipe_load_brings_the_game_back(party):
    a = player(party, "A", "m0"); player(party, "B", "m1")
    h = start(party)
    before = a.get("/api/me").json()["player"]
    r = h.post("/api/admin/games/save", json={"name": "Christmas 2026"}, headers=KEY)
    assert r.status_code == 200, r.text
    sid = r.json()["id"]
    saves = h.get("/api/admin/games", headers=KEY).json()["saves"]
    assert saves[0]["name"] == "Christmas 2026" and saves[0]["players"] == 2 and saves[0]["phase"] == "playing"

    assert h.post("/api/admin/wipe", json={"confirm": "WIPE"}, headers=KEY).status_code == 200
    assert h.get("/api/admin/state", headers=KEY).json()["players"] == []
    names = [g["name"] for g in h.get("/api/admin/games", headers=KEY).json()["saves"]]
    assert "Before wipe" in names

    assert h.post("/api/admin/games/load", json={"id": sid}, headers=KEY).status_code == 200
    st = h.get("/api/admin/state", headers=KEY).json()
    assert st["phase"] == "playing" and {p["name"] for p in st["players"]} == {"Ann", "Bob"}
    assert a.get("/api/me").json()["player"] == before       # the old cookie works again
    names = [g["name"] for g in h.get("/api/admin/games", headers=KEY).json()["saves"]]
    assert "Before load" in names


def test_download_and_upload(party):
    player(party, "A", "m0")
    h = admin(party)
    sid = h.post("/api/admin/games/save", json={"name": "Test"}, headers=KEY).json()["id"]
    r = h.get(f"/api/admin/games/{sid}/file", headers=KEY)
    assert r.status_code == 200 and r.content[:15] == b"SQLite format 3"
    up = h.post("/api/admin/games/upload?name=Back", content=r.content, headers=KEY)
    assert up.status_code == 200, up.text
    g = next(g for g in h.get("/api/admin/games", headers=KEY).json()["saves"] if g["id"] == up.json()["id"])
    assert g["name"] == "Back" and g["players"] == 1
    assert h.post("/api/admin/games/upload", content=b"not a db", headers=KEY).status_code == 400
    assert h.post("/api/admin/games/upload", content=b"", headers=KEY).status_code == 400


def test_bad_ids_auth_and_delete(party):
    h = admin(party)
    assert h.get("/api/admin/games").status_code == 403
    assert h.post("/api/admin/games/save", json={"name": "x"}).status_code == 403
    assert h.get("/api/admin/games/../../etc/file", headers=KEY).status_code == 404
    assert h.post("/api/admin/games/load", json={"id": "../party"}, headers=KEY).status_code == 404
    assert h.post("/api/admin/games/save", json={"name": "  "}, headers=KEY).status_code == 400
    sid = h.post("/api/admin/games/save", json={"name": "Gone"}, headers=KEY).json()["id"]
    assert h.post("/api/admin/games/delete", json={"id": sid}, headers=KEY).status_code == 200
    assert h.get("/api/admin/games", headers=KEY).json()["saves"] == []


def test_auto_saves_pruned_named_kept(party, monkeypatch):
    monkeypatch.setattr(party, "AUTO_KEEP", 2)
    h = admin(party)
    h.post("/api/admin/games/save", json={"name": "Keep me"}, headers=KEY)
    for _ in range(4):
        assert h.post("/api/admin/reset", json={"confirm": "RESET"}, headers=KEY).status_code == 200
    saves = h.get("/api/admin/games", headers=KEY).json()["saves"]
    assert sum(g["auto"] for g in saves) == 2 and any(g["name"] == "Keep me" for g in saves)


def test_links_page(party):
    r = admin(party).get("/links")
    assert r.status_code == 200 and "Recover links" in r.text
