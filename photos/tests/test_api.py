#!/usr/bin/env python3
"""Checks for the photos API with a stand-in for R2 (nothing leaves the machine):
    python3 tests/test_api.py   (needs fastapi + httpx)"""
import os
import sys
import tempfile
from pathlib import Path

TMP = Path(tempfile.mkdtemp(prefix="photos-api-"))
os.environ.update(PHOTOS_DB=str(TMP / "photos.db"), R2_BUCKET="test")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import app as api
from fastapi.testclient import TestClient

fails = []


def check(name, ok, extra=""):
    print(("ok   " if ok else "FAIL ") + name + ("" if ok else "  " + str(extra)))
    if not ok:
        fails.append(name)


class FakeR2:
    def __init__(self):
        self.objects, self.links = set(), []

    def put_link(self, key, content_type):
        self.links.append((key, content_type))
        return "https://r2.example/%s?sig=x" % key

    def exists(self, key):
        return key in self.objects


api.storage = fake = FakeR2()
goat = api.add_token("goat")
bat = api.add_token("devon")
G, B = {"Authorization": "Bearer " + goat}, {"Authorization": "Bearer " + bat}
c = TestClient(api.app)

check("health needs no token", c.get("/health").json() == {"ok": True})
check("no token: 401", c.get("/v1/me").status_code == 401)
check("a bad token: 401", c.get("/v1/me", headers={"Authorization": "Bearer nope"}).status_code == 401)
check("me names the person", c.get("/v1/me", headers=G).json() == {"person": "goat"})
check("only a hash of the token is stored", goat not in (TMP / "photos.db").read_bytes().decode("latin-1"))

a = {"client_id": "day-2026-11-29", "kind": "day", "title": "Nov 29", "start": 1795939200}
r1 = c.post("/v1/activities", headers=G, json=a).json()
r2 = c.post("/v1/activities", headers=G, json=dict(a, title="Sunday")).json()
check("an activity is made once per client id (a retry finds it)", r1["new"] and not r2["new"] and r1["id"] == r2["id"])
aid = r1["id"]
check("another person cannot add photos to it",
      c.post("/v1/activities/%s/media" % aid, headers=B, json={"client_id": "x", "sha256": "a" * 64, "original_ext": "heic"}).status_code == 404)

m = {"client_id": "PH-1", "sha256": "ab" * 32, "original_ext": "HEIC", "taken_at": 1795950000, "lat": 38.84, "lon": -123.02}
r = c.post("/v1/activities/%s/media" % aid, headers=G, json=m).json()
check("a photo gets two upload links: original (its own type) and display (JPEG)",
      r["original"]["content_type"] == "image/heic" and r["display"]["content_type"] == "image/jpeg"
      and fake.links[-2][0].endswith("/original.heic") and fake.links[-1][0].endswith("/display.jpg")
      and fake.links[-1][0].startswith("goat/%s/" % aid), (r, fake.links))
check("bad sha256 and unknown types are refused",
      c.post("/v1/activities/%s/media" % aid, headers=G, json=dict(m, sha256="zz")).status_code == 400
      and c.post("/v1/activities/%s/media" % aid, headers=G, json=dict(m, original_ext="gif")).status_code == 400)
mid = r["id"]
check("done before the files are there: 409", c.post("/v1/media/%s/done" % mid, headers=G).status_code == 409)
fake.objects.update(k for k, _ in fake.links[-2:])
check("done once both files are there", c.post("/v1/media/%s/done" % mid, headers=G).json()["state"] == "uploaded")
again = c.post("/v1/activities/%s/media" % aid, headers=G, json=dict(m, client_id="PH-1-copy")).json()
check("the same file again: already uploaded, no new links", again == {"id": mid, "already": True}, again)
retry = c.post("/v1/activities/%s/media" % aid, headers=G, json=dict(m, sha256="cd" * 32, client_id="PH-2")).json()
retry2 = c.post("/v1/activities/%s/media" % aid, headers=G, json=dict(m, sha256="cd" * 32, client_id="PH-2")).json()
check("a photo not finished yet gets fresh links for the same keys", retry["id"] == retry2["id"] and not retry2["already"])
lst = c.get("/v1/activities", headers=G).json()["activities"]
check("the list shows the activity with only finished photos", len(lst) == 1 and lst[0]["title"] == "Sunday"
      and [x["id"] for x in lst[0]["media"]] == [mid], lst)
check("another person sees none of it", c.get("/v1/activities", headers=B).json()["activities"] == [])

walk = {"client_id": "walk-1795950000", "kind": "walk", "title": "Fern Canyon", "start": 1795950000, "end": 1795953600}
check("walk and other activities are allowed, unknown kinds are not",
      c.post("/v1/activities", headers=G, json=walk).status_code == 200
      and c.post("/v1/activities", headers=G, json=dict(walk, client_id="other-2026-11-29", kind="other")).status_code == 200
      and c.post("/v1/activities", headers=G, json=dict(walk, client_id="z", kind="party")).status_code == 422)

print("\n%d failed" % len(fails) if fails else "\nall passed")
sys.exit(1 if fails else 0)
