"""One drive's summary from its JSON-lines log (the Pi's drivelog format).

Records: {"kind": "poll", "t": unix time, "v": {standard OBD values, metric}, "volts": 12 V at the adapter,
"gm": {GM mode-22 values}, "mil": [on, count], "stored": [...], "pending": [...]}; plus "start" (vin, ecus) and
"lost"/"done". Speed is km/h; 255 means no data. Shown in US units (mph, miles, F) for the owner.
"""
import json

KMH_TO_MPH = 0.621371
CELL = "HV battery module "          # GM cell names: "HV battery module 01 voltage" ... 96


def _f(x):
    return x if isinstance(x, (int, float)) and not isinstance(x, bool) else None


def summarize(lines):
    polls, vin, codes, mil_on, ecus = [], None, set(), False, None
    for ln in lines:
        ln = ln.strip()
        if not ln:
            continue
        try:
            r = json.loads(ln)
        except ValueError:
            continue
        if r.get("kind") == "start":
            vin = r.get("vin") or vin
            ecus = r.get("ecus") or ecus
        if r.get("kind") != "poll" or _f(r.get("t")) is None:
            continue
        polls.append(r)
        for k in ("stored", "pending"):
            for c in r.get(k) or []:
                codes.add(c if isinstance(c, str) else json.dumps(c))
        m = r.get("mil")
        if isinstance(m, list) and m and m[0]:
            mil_on = True
    out = {"vin": vin, "ecus": ecus, "polls": len(polls), "codes": sorted(codes), "check_engine": mil_on}
    if not polls:
        return out
    t0, t1 = polls[0]["t"], polls[-1]["t"]
    out.update(start=t0, end=t1, minutes=round((t1 - t0) / 60, 1))
    km = top = 0.0
    engine_s = moving_s = 0.0
    v12, hv_a, hv_v, soc, cell_now, cell_min, spread = [], [], [], [], {}, None, None
    prev = None
    for r in polls:
        v, gm = r.get("v") or {}, r.get("gm") or {}
        spd = _f(v.get("Speed"))
        if spd is not None and spd > 250:
            spd = None
        if prev is not None:
            dt = r["t"] - prev["t"]
            if 0 < dt < 30:
                ps = _f((prev.get("v") or {}).get("Speed"))
                if spd is not None and ps is not None and ps <= 250:
                    km += (spd + ps) / 2 * dt / 3600
                if (_f(v.get("RPM")) or 0) > 0:
                    engine_s += dt
                if (spd or 0) > 0:
                    moving_s += dt
        if spd is not None:
            top = max(top, spd)
        for x in (_f(r.get("volts")), _f(gm.get("M control module voltage"))):
            if x and 5 < x < 20:
                v12.append(x)
        if _f(gm.get("HV battery current")) is not None:
            hv_a.append(gm["HV battery current"])
        if _f(gm.get("HV battery voltage")) is not None:
            hv_v.append(gm["HV battery voltage"])
        if _f(gm.get("HV battery charge")) is not None:
            soc.append(gm["HV battery charge"])
        for k, x in gm.items():
            if k.startswith(CELL) and _f(x) is not None and 2.0 < x < 4.5:
                cell_now[k] = x
                cell_min = x if cell_min is None else min(cell_min, x)
        if len(cell_now) >= 96:
            s = max(cell_now.values()) - min(cell_now.values())
            spread = s if spread is None else max(spread, s)
        prev = r
    rnd = lambda x, n=2: None if x is None else round(x, n)
    out.update(
        miles=rnd(km * KMH_TO_MPH, 1), top_mph=rnd(top * KMH_TO_MPH, 0),
        moving_minutes=rnd(moving_s / 60, 1), engine_minutes=rnd(engine_s / 60, 1),
        v12_min=rnd(min(v12) if v12 else None), v12_max=rnd(max(v12) if v12 else None),
        hv_amps_min=rnd(min(hv_a) if hv_a else None, 1), hv_amps_max=rnd(max(hv_a) if hv_a else None, 1),
        hv_volts_min=rnd(min(hv_v) if hv_v else None, 1), hv_volts_max=rnd(max(hv_v) if hv_v else None, 1),
        charge_start=rnd(soc[0] if soc else None, 1), charge_end=rnd(soc[-1] if soc else None, 1),
        cell_min_volts=rnd(cell_min, 3), cell_spread_mv=None if spread is None else round(spread * 1000),
    )
    return out
