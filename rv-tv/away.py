#!/usr/bin/env python3
"""Away mode: a nightly plan that switches the RV lights so it looks lived in, and the rules that run it.

tvserver.py owns the switch (Tools > Away), the state file and the loop; this file only decides. Standard library only.

A plan is a list of sessions, one light on from `start` to `end` (epoch seconds), picked once a day at random:
  outside      0-1 times, from 1 h after sunset to 21:30, 1-10 min
  living_room  2-6 times, from 1 h before sunset (3 h when the day is not sunny) to 22:30, 30 min-2 h
  bedroom      2-6 times, from sunset to midnight, 15 min-1 h. The last living room session always hands off to the
               bedroom 3-10 s after it goes dark; earlier ones do 1 time in 3. Then 1-3 short blinks (10 s-3 min).
  night blink  1 night in 5: the living room once between 23:00 and 05:00, 1-5 min
Sessions of one light never overlap; different lights may. Times are the Mac's local time, which is the RV's.
"""
import datetime
import random

LIVING, BEDROOM, OUTSIDE = "living_room", "bedroom", "outside_sides"
GAP = 5 * 60                    # at least this long dark between two sessions of the same light
NOT_SUNNY_FROM = 3              # Open-Meteo weather codes: 0-2 clear to partly cloudy, 3 overcast, 45+ fog, rain, snow


def _at(day, hh, mm=0, days=0):
    return datetime.datetime.combine(day + datetime.timedelta(days=days), datetime.time(hh, mm)).timestamp()


def _fit(rng, lo, hi, durs):
    """Lays sessions of the given lengths (seconds) end to end inside [lo, hi] with at least GAP between them and the
    spare time spread at random. Drops the longest until they fit. Returns [(start, end)]."""
    durs = list(durs)
    while durs and sum(durs) + GAP * (len(durs) - 1) > hi - lo:
        durs.remove(max(durs))
    if not durs:
        return []
    spare = (hi - lo) - sum(durs) - GAP * (len(durs) - 1)
    cuts = sorted(rng.uniform(0, spare) for _ in range(len(durs)))       # spare split into len+1 random pieces
    out, t, prev = [], lo, 0.0
    for d, c in zip(durs, cuts):
        t += c - prev
        prev = c
        out.append((t, t + d))
        t += d + GAP
    return out


def _free(sessions, s, e):
    """True when [s, e] keeps GAP away from every session in the list."""
    return all(e + GAP <= a or s >= b + GAP for a, b in sessions)


def _place(rng, sessions, lo, hi, dmin, dmax, tries=60):
    """One more session of dmin-dmax seconds somewhere free in [lo, hi], or None."""
    for _ in range(tries):
        d = rng.uniform(dmin, dmax)
        if hi - lo < d:
            return None
        s = rng.uniform(lo, hi - d)
        if _free(sessions, s, s + d):
            return (s, s + d)
    return None


def make_plan(night, sunset, not_sunny, lights, rng=None):
    """The plan for the evening of `night` (a date). sunset: epoch seconds. lights: the names that exist; a light that
    is missing is left out. Returns {"night", "sunset", "not_sunny", "sessions": [{"light", "start", "end", "why"}]}."""
    rng = rng or random.Random()
    out = []

    def add(light, s, e, why):
        out.append({"light": light, "start": round(s, 1), "end": round(e, 1), "why": why})

    living = []
    if LIVING in lights:
        lo = sunset - (3 if not_sunny else 1) * 3600
        living = _fit(rng, lo, _at(night, 22, 30), [rng.uniform(30, 120) * 60 for _ in range(rng.randint(2, 6))])
        for s, e in living:
            add(LIVING, s, e, "evening")
        if rng.random() < 0.2:
            s = rng.uniform(_at(night, 23), _at(night, 5, days=1) - 300)
            add(LIVING, s, s + rng.uniform(60, 300), "night blink")

    if BEDROOM in lights:
        lo, hi = sunset, _at(night, 0, days=1)
        bed = []
        # The last handoff first, so an earlier one can never block it; it may come before sunset on a dark day.
        for i in ([len(living) - 1] if living else []) + [i for i in range(len(living) - 1) if rng.random() < 1 / 3]:
            last = i == len(living) - 1
            s = living[i][1] + rng.uniform(3, 10)
            e = min(s + rng.uniform(15, 60) * 60, hi)
            if (last or s >= lo) and e - s > 60 and _free(bed, s, e):
                bed.append((s, e))
                add(BEDROOM, s, e, "after the living room" if last else "after the living room (early)")
        for _ in range(max(0, rng.randint(2, 6) - len(bed))):
            p = _place(rng, bed, lo, hi, 15 * 60, 60 * 60)
            if p:
                bed.append(p)
                add(BEDROOM, p[0], p[1], "evening")
        dark = living[-1][1] if living else lo
        for _ in range(rng.randint(1, 3)):
            p = _place(rng, bed, dark, hi, 10, 180)
            if p:
                bed.append(p)
                add(BEDROOM, p[0], p[1], "blink")

    if OUTSIDE in lights and rng.randint(0, 1):
        p = _place(rng, [], sunset + 3600, _at(night, 21, 30), 60, 600)
        if p:
            add(OUTSIDE, p[0], p[1], "evening")

    out.sort(key=lambda x: x["start"])
    return {"night": night.isoformat(), "sunset": sunset, "not_sunny": bool(not_sunny), "sessions": out}


def test_plan(now, lights):
    """A two-minute run of the same moves, starting now: living room, outside, the handoff to the bedroom, a blink."""
    p = []

    def add(light, a, b, why):
        if light in lights:
            p.append({"light": light, "start": now + a, "end": now + b, "why": why})
    add(LIVING, 0, 40, "test")
    add(OUTSIDE, 5, 20, "test")
    add(BEDROOM, 45, 90, "test: after the living room")
    add(BEDROOM, 100, 106, "test: blink")
    add(LIVING, 110, 116, "test: night blink")
    return {"night": "test", "sessions": p}


def late_start(plan, now):
    """A plan made after its evening began (Away came on late): sessions already over are left out instead of being
    listed as missed. A session still running stays (due() turns it on if a minute or more is left). Notes how many
    were dropped, and from when, in plan["late"]."""
    keep = [s for s in plan["sessions"] if s["end"] - now >= 60]
    gone = len(plan["sessions"]) - len(keep)
    if gone:
        plan["sessions"] = keep
        plan["late"] = {"at": now, "dropped": gone}
    return plan


def not_sunny(code):
    return code is not None and code >= NOT_SUNNY_FROM


def night_of(now_dt):
    """The evening a moment belongs to: before 06:00 it is still the night before."""
    return (now_dt - datetime.timedelta(hours=6)).date()


def due(sessions, now, late=60):
    """What to do now. Each session carries "state": None (waiting), "on", "done" or "skipped". Returns
    [(index, "on" | "off", seconds_left)] and updates states in place. A session that should have started more than
    `late` seconds ago (the Mac was asleep) still turns on if it has a minute or more left."""
    todo = []
    for i, s in enumerate(sessions):                    # starts first, so an end below sees a session that took over
        if s.get("state") is None and now >= s["start"]:
            left = s["end"] - now
            if left >= (1 if now - s["start"] <= late else 60):
                s["state"] = "on"
                todo.append((i, "on", left))
            else:
                s["state"] = "skipped"
    for i, s in enumerate(sessions):
        if s.get("state") == "on" and now >= s["end"]:
            s["state"] = "done"
            # another session of the same light may have it on now (one that starts as this ends)
            if not any(o is not s and o["light"] == s["light"] and o.get("state") == "on" for o in sessions):
                todo.append((i, "off", 0))
    return todo
