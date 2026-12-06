#!/usr/bin/env python3
"""Checks for the food diary API (nothing leaves the machine):
    python3 tests/test_api.py   (needs fastapi + httpx)"""
import os
import sys
import tempfile
import time
from pathlib import Path

TMP = Path(tempfile.mkdtemp(prefix="food-api-"))
os.environ.update(FOOD_DB=str(TMP / "food.db"), FOOD_BACKUP_THREAD="0")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import app as api
from fastapi.testclient import TestClient

fails = []


def check(name, ok, extra=""):
    print(("ok   " if ok else "FAIL ") + name + ("" if ok else "  " + str(extra)))
    if not ok:
        fails.append(name)


phone = api.add_token("me")
web = api.add_token("me")          # a second client for the same person
other = api.add_token("goat")
P, W, O = ({"Authorization": "Bearer " + t} for t in (phone, web, other))
c = TestClient(api.app)


def sync(h, cursor=0, changes=()):
    r = c.post("/v1/sync", headers=h, json={"cursor": cursor, "changes": list(changes)})
    assert r.status_code == 200, r.text
    return r.json()


def ch(kind, rid, updated, data=None, deleted=False):
    return {"kind": kind, "id": rid, "updated": updated, "data": data, "deleted": deleted}


check("health", c.get("/health").json() == {"ok": True})
check("no token 401", c.post("/v1/sync", json={}).status_code == 401)
check("bad token 401", c.post("/v1/sync", headers={"Authorization": "Bearer nope"}, json={}).status_code == 401)
check("unknown kind 422", c.post("/v1/sync", headers=P, json={"changes": [ch("x", "1", 1)]}).status_code == 422)
check("future time 422", c.post("/v1/sync", headers=P, json={"changes": [ch("entry", "1", time.time() + 999999)]}).status_code == 422)

# Phone pushes two entries: accepted, nothing echoed back.
r = sync(P, 0, [ch("entry", "a", 100, {"kcal": 300}), ch("entry", "b", 100, {"kcal": 50})])
check("phone push accepted", r["accepted"] == 2 and r["changes"] == [], r)
pc = r["cursor"]
check("cursor advanced past own", pc == 2, pc)

# The web (same person) pulls both.
r = sync(W, 0)
check("web pulls both", sorted(x["id"] for x in r["changes"]) == ["a", "b"], r)
check("data kept as JSON", r["changes"][0]["data"] in ({"kcal": 300}, {"kcal": 50}))
wc = r["cursor"]

# Another person sees nothing.
check("other person isolated", sync(O, 0)["changes"] == [])

# Web edits a, deletes b; phone gets both.
r = sync(W, wc, [ch("entry", "a", 200, {"kcal": 350}), ch("entry", "b", 200, deleted=True)])
wc = r["cursor"]
r = sync(P, pc)
got = {x["id"]: x for x in r["changes"]}
check("phone gets the edit", got.get("a", {}).get("data") == {"kcal": 350}, r)
check("phone gets the delete", got.get("b", {}).get("deleted") is True and got["b"]["data"] is None, r)
pc = r["cursor"]

# An older change is turned down and the server copy comes back.
r = sync(P, pc, [ch("entry", "a", 150, {"kcal": 1})])
check("older change turned down", r["turned_down"] == 1 and r["accepted"] == 0, r)
check("server copy returned", [x["data"] for x in r["changes"]] == [{"kcal": 350}], r)
check("same time is turned down too", sync(P, pc, [ch("entry", "a", 200, {"kcal": 2})])["turned_down"] == 1)

# A newer one wins; undelete works.
r = sync(P, pc, [ch("entry", "b", 300, {"kcal": 60})])
check("undelete accepted", r["accepted"] == 1)
check("export has a and b", sorted(x["id"] for x in c.get("/v1/export", headers=W).json()["records"]) == ["a", "b"])

# Paging.
api.PAGE = 5
sync(P, 0, [ch("food", "f%02d" % i, 400, {"n": i}) for i in range(12)])
seen, cur, calls = set(), wc, 0
while True:
    r = sync(W, cur)
    seen |= {x["id"] for x in r["changes"]}
    cur, calls = r["cursor"], calls + 1
    if not r["more"]:
        break
check("paging gets all", {"f%02d" % i for i in range(12)} <= seen and calls >= 3, (len(seen), calls))
api.PAGE = 1000

check("too many changes 413",
      c.post("/v1/sync", headers=P, json={"changes": [ch("food", str(i), 1, {}) for i in range(1001)]}).status_code == 413)
check("stats", c.get("/v1/stats", headers=P).json()["counts"].get("food") == 12)

# The web page and its scripts, with the security headers.
r = c.get("/")
check("page served", r.status_code == 200 and "Food Diary" in r.text and "text/html" in r.headers["content-type"])
check("page has CSP", "default-src 'self'" in r.headers.get("content-security-policy", ""))
check("scripts served", c.get("/app.js").status_code == 200 and c.get("/calc.js").status_code == 200)
check("other files 404", c.get("/app.py.js").status_code == 404 and c.get("/x.js").status_code == 404)
check("export needs token", c.get("/v1/export").status_code == 401)

# Export gives the cursor to sync on from.
ex = c.get("/v1/export", headers=P).json()
check("export has cursor", ex["cursor"] == sync(P, 0)["cursor"] or ex["cursor"] > 0, ex.get("cursor"))

# Food search: built-in ranking like the app, saved foods first, branded needs a key.
def names(q):
    return [f["name"] for f in c.get("/v1/foods/search", headers=P, params={"q": q}).json()["builtin"]]
check("egg finds eggs, not eggplant", names("egg")[0].lower().startswith("egg,"), names("egg")[:3])
check("apple first is apples", names("apple")[0].lower().startswith("apples"), names("apple")[:3])
check("no words, no hits", names("  ") == [])
r = c.get("/v1/foods/search", headers=P, params={"q": "chicken breast"}).json()
b = r["builtin"][0]
check("built-in shape", b["id"].startswith("usda:") and "kcal" in b["per100g"]["values"] and isinstance(b["servings"], list), b)
check("branded note without key", r["note"] and "USDA_KEY" in r["note"] and r["branded"] == [])
sync(P, 0, [ch("food", "custom:bar", 500, {"id": "custom:bar", "name": "Protein bar", "brand": "Acme", "servings": [],
                                            "perServing": {"values": {"kcal": 200}}, "servingLabel": "1 bar"}),
            ch("favorite", "custom:bar", 500, {})])
r = c.get("/v1/foods/search", headers=P, params={"q": "acme"}).json()
check("saved foods found by brand", [f["id"] for f in r["saved"]] == ["custom:bar"], r["saved"])
check("search needs token", c.get("/v1/foods/search", params={"q": "egg"}).status_code == 401)
u = api.usda_food({"fdcId": 5, "description": "DIET COKE", "brandName": "BEN & JERRY'S", "gtinUpc": "049000028911",
                   "servingSize": 360, "servingSizeUnit": "MLT", "householdServingFullText": "12 fl oz",
                   "foodNutrients": [{"nutrientId": 1008, "value": 0}, {"nutrientId": 1003, "value": 0.5}]})
check("USDA food mapped like the app", u["name"] == "Diet Coke" and u["brand"] == "Ben & Jerry's" and
      u["servings"] == [{"label": "12 fl oz (360 ml)", "grams": 360.0}] and u["per100g"]["values"] == {"kcal": 0.0, "prot": 0.5}, u)
check("USDA food without calories skipped", api.usda_food({"fdcId": 6, "description": "x", "foodNutrients": []}) is None)

# Backups: one a day, 30 kept.
day = 86400
base = time.mktime((2026, 1, 1, 12, 0, 0, 0, 0, -1))
check("backup written", api.backup_once(base) is not None)
check("backup once a day", api.backup_once(base + 60) is None)
for i in range(1, 35):
    api.backup_once(base + i * day)
files = sorted(os.listdir(api.BACKUP_DIR))
check("30 backups kept", len(files) == 30 and files[-1] == "food-2026-02-04.db", files[-3:])

print("\n%d failed" % len(fails) if fails else "\nall ok")
sys.exit(1 if fails else 0)
