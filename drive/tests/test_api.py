#!/usr/bin/env python3
"""Checks for the drive logs API (nothing leaves the machine):
    python3 tests/test_api.py   (needs fastapi + httpx)"""
import gzip
import hashlib
import json
import os
import sys
import tempfile
from pathlib import Path

TMP = Path(tempfile.mkdtemp(prefix="drive-api-"))
os.environ["DRIVE_DATA"] = str(TMP)
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import app as api
from fastapi.testclient import TestClient

fails = []


def check(name, ok, extra=""):
    print(("ok   " if ok else "FAIL ") + name + ("" if ok else "  " + str(extra)))
    if not ok:
        fails.append(name)


VIN = "1G1RH6E47EU162649"
DID = "20261231T175903Z-bathub-6ff4"
pi = api.add_token("bathub-6ff4")
H = {"Authorization": "Bearer " + pi}
c = TestClient(api.app)


def log(n=120, vin=VIN, cells=True):
    rows = [{"kind": "start", "t": 1000.0, "vin": vin, "ecus": ["7E8"]}]
    for i in range(n):
        gm = {"HV battery current": 10.0 + i % 7, "HV battery voltage": 380.0 - i % 5, "HV battery charge": 90 - i / 100,
              "M control module voltage": 14.8 if i % 20 < 10 else 12.7}
        if cells:
            for k in range(8):
                cell = (i * 8 + k) % 96 + 1
                gm["HV battery module %02d voltage" % cell] = 4.07 - (0.012 if cell == 40 else 0)
        rows.append({"kind": "poll", "t": 1000.0 + i * 2, "n": i,
                     "v": {"Speed": 0 if i < 10 else 100, "RPM": 1200 if i > 100 else 0}, "volts": 13.0, "gm": gm,
                     **({"mil": [False, 0], "stored": ["P0496"] if i == 60 else [], "pending": []} if i % 30 == 0 else {})})
    rows.append({"kind": "poll", "t": 1000.0 + n * 2, "v": {"Speed": 255}})
    return gzip.compress("\n".join(json.dumps(r) for r in rows).encode())


def put(body, vin=VIN, did=DID, h=H, sha=None):
    return c.put("/v1/drives/%s/%s" % (vin, did), content=body,
                 headers={**h, "X-Sha256": sha or hashlib.sha256(body).hexdigest()})


body = log()
check("health", c.get("/health").json() == {"ok": True})
check("no token 401", c.put("/v1/drives/%s/%s" % (VIN, DID), content=body).status_code == 401)
check("bad token 401", put(body, h={"Authorization": "Bearer nope"}).status_code == 401)
check("bad VIN 422", put(body, vin="NOTAVIN").status_code == 422)
check("VIN with I 422", put(body, vin="1G1RH6E47EU16264I").status_code == 422)
check("bad id 422", put(body, did="../../etc").status_code in (404, 422))
check("bad id form 422", put(body, did="2026-12-31-x").status_code == 422)
check("sha mismatch 422", put(body, sha="0" * 64).status_code == 422)
check("not gzip 422", put(b"hello").status_code == 422)
check("VIN mismatch 422", put(log(vin="1G1RH6E47EU000000")).status_code == 422)

r = put(body)
check("stored", r.status_code == 200 and r.json()["status"] == "stored", r.text)
s = r.json()["summary"]
check("summary vin/device", s["vin"] == VIN and s["device"] == "bathub-6ff4", s)
check("minutes", s["minutes"] == 4.0, s["minutes"])
# 110 polls at 100 km/h, 2 s apart, after the first 10 at 0: ~ 100 km/h * 219 s (incl. ramp) -> ~3.78 mi
check("miles", 3.6 < s["miles"] < 3.9, s["miles"])
check("top mph ignores 255", s["top_mph"] == 62, s["top_mph"])
check("engine minutes", 0.5 < s["engine_minutes"] < 0.7, s["engine_minutes"])
check("12 V low/high", s["v12_min"] == 12.7 and s["v12_max"] == 14.8, s)
check("cell min + spread", s["cell_min_volts"] == 4.058 and s["cell_spread_mv"] == 12, s)
check("codes", s["codes"] == ["P0496"], s["codes"])
check("charge start/end", s["charge_start"] == 90 and s["charge_end"] == 88.8, s)

gz = TMP / "vehicles" / VIN / "2026" / "12" / (DID + ".jsonl.gz")
check("file stored by vin/year/month", gz.read_bytes() == body)
check("summary file", json.loads((gz.parent / (DID + ".summary.json")).read_text())["id"] == DID)
check("same again: exists", put(body).json()["status"] == "exists")
body2 = log(n=130)
check("new bytes: replaced", put(body2).json()["status"] == "replaced")
check("one drive listed", len(c.get("/v1/drives", headers=H).json()) == 1)
check("list by vin", c.get("/v1/drives?vin=" + VIN, headers=H).json()[0]["polls"] == 131)
check("list other vin empty", c.get("/v1/drives?vin=1G1RH6E47EU000000", headers=H).json() == [])
check("download", c.get("/v1/drives/%s/%s" % (VIN, DID), headers=H).content == body2)
check("summary get", c.get("/v1/drives/%s/%s/summary" % (VIN, DID), headers=H).json()["id"] == DID)
check("missing 404", c.get("/v1/drives/%s/20261231T000000Z-x" % VIN, headers=H).status_code == 404)
v = c.get("/v1/vehicles", headers=H).json()
check("vehicle listed", v and v[0]["vin"] == VIN and v[0]["drives"] == 1, v)
# Marks (from BatBelt): one inside the drive (t 1000..1260), one far away
import time as _t
now = _t.time()
check("mark bad kind 422", c.post("/v1/marks", headers=H, json={"id": "abcdefgh1", "t": now, "kind": "x"}).status_code == 422)
check("mark implausible time 422", c.post("/v1/marks", headers=H, json={"id": "abcdefgh1", "t": 5}).status_code == 422)
check("mark bad id 422", c.post("/v1/marks", headers=H, json={"id": "../x", "t": now}).status_code == 422)
m = {"id": "mark-0001", "t": now, "kind": "reduced_propulsion", "note": "on the hill", "lat": 36.68, "lon": -121.8}
check("mark stored", c.post("/v1/marks", headers=H, json=m).json()["status"] == "stored")
check("mark again: exists", c.post("/v1/marks", headers=H, json=m).json()["status"] == "exists")
check("mark listed", [x["id"] for x in c.get("/v1/marks", headers=H).json()] == ["mark-0001"])
check("marks need a token", c.get("/v1/marks").status_code == 401)
with api._write:   # put the mark inside the test drive (its times are 1000-1260)
    api.db().execute("UPDATE marks SET t = 1100 WHERE id = 'mark-0001'")
s1 = c.get("/v1/drives/%s/%s/summary" % (VIN, DID), headers=H).json()
check("drive summary carries the mark", [x["kind"] for x in s1["marks"]] == ["reduced_propulsion"], s1.get("marks"))
check("drive list carries the mark", c.get("/v1/drives", headers=H).json()[0]["marks"][0]["note"] == "on the hill")
with api._write:
    api.db().execute("UPDATE marks SET t = 5000 WHERE id = 'mark-0001'")
check("mark outside the drive: none", c.get("/v1/drives/%s/%s/summary" % (VIN, DID), headers=H).json()["marks"] == [])

api.main(["vehicle", VIN, "Volt"])

# Alerts (from the car Pi), polled by RV TV
check("alerts empty", c.get("/v1/alerts", headers=H).json() == {"alerts": [], "last": 0})
a = {"id": "alert-0001", "t": 1100, "vin": VIN, "rule": "check_engine", "message": "Check-engine light ON (P0AFA)"}
check("alert bad rule 422", c.post("/v1/alerts", headers=H, json={**a, "rule": "Bad Rule"}).status_code == 422)
check("alert bad VIN 422", c.post("/v1/alerts", headers=H, json={**a, "vin": "X"}).status_code == 422)
check("alert stored", c.post("/v1/alerts", headers=H, json=a).json()["status"] == "stored")
check("alert again: exists", c.post("/v1/alerts", headers=H, json=a).json()["status"] == "exists")
c.post("/v1/alerts", headers=H, json={**a, "id": "alert-0002", "t": 9999, "rule": "v12_low", "message": "12 V low", "value": 11.8})
r = c.get("/v1/alerts", headers=H).json()
check("alerts in order with car name", [(x["rule"], x["car"]) for x in r["alerts"]] == [("check_engine", "Volt"), ("v12_low", "Volt")], r)
s1seq = r["alerts"][0]["seq"]
check("alerts after cursor", [x["id"] for x in c.get("/v1/alerts?after=%d" % s1seq, headers=H).json()["alerts"]] == ["alert-0002"])
check("alerts last", r["last"] == r["alerts"][-1]["seq"])
check("alerts need a token", c.get("/v1/alerts").status_code == 401)
s2 = c.get("/v1/drives/%s/%s/summary" % (VIN, DID), headers=H).json()
check("drive summary carries its alert only", [x["rule"] for x in s2["alerts"]] == ["check_engine"], s2.get("alerts"))
check("nickname", c.get("/v1/vehicles", headers=H).json()[0]["nickname"] == "Volt")
api.main(["token", "revoke", "bathub-6ff4"])
check("revoked 401", put(body).status_code == 401)

print("\n%d failed" % len(fails) if fails else "\nall passed")
sys.exit(1 if fails else 0)
