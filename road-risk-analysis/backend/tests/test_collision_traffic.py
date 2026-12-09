"""
Collision prevention with several units at once (tests/collision_sim.py): traffic jams, queues,
platoons, a roundabout, parked units on both sides, a motorbike filtering through a queue.

Each test drives its units through the whole chain and looks at every pair:
  quiet(out, …)      no pair above the level allowed (MONITOR unless said)
  announced(res, …)  a pair that truly meets was announced early enough to brake
"""
import json
import math
import os

import pytest

from app.modules.m03_maps.osrm import geo
from tests.collision_sim import LANE, RANK, Unit, arc
from tests.test_collision_pipeline import KAMBO, Road
from tests.test_collision_scenarios import (  # noqa: F401  (sim: the fixture)
    BEND, CROSS, CURVE, KMH, MAIN, MAX_BRAKE, MIN_LEAD_S, ONEWAY2, ew, ns, ramp, sim,
)

REPORT = {}


def quiet(out, allowed="MONITOR", pairs=None):
    """Pairs that went above `allowed`: [(a, b, level)]."""
    return [(a, b, r.max_level) for (a, b), r in out.items()
            if (pairs is None or (a, b) in pairs or (b, a) in pairs) and RANK[r.max_level] > RANK[allowed]]


def announced(res, min_lead_s=MIN_LEAD_S, max_brake=MAX_BRAKE):
    if res.impact_s is None:
        return ["no impact in the simulation"]
    if res.lead_s is None or res.lead_s < min_lead_s:
        return [f"alert {res.lead_s} s before the impact"]
    if res.brake is not None and res.brake > max_brake:
        return [f"needs {res.brake:.1f} m/s² to stop"]
    return []


def note(name, out, sim=None, **extra):
    worst = max(out.values(), key=lambda r: RANK[r.max_level])
    REPORT[name] = {"pairs": len(out), "pairs_warning_or_more": sum(RANK[r.max_level] >= RANK["WARNING"] for r in out.values()),
                    "worst": worst.max_level, **extra}
    if sim is not None:                      # what the detector said when it rated a pair WARNING or more
        why = {}
        for row in sim.trace:
            if row["risk"] in ("MODERATE", "HIGH", "CRITICAL"):
                key = f"{row['risk']} / {row['encounter']} / {(row['reason'] or 'distance and time')[:48]}"
                why[key] = why.get(key, 0) + 1
        REPORT[name]["why"] = dict(sorted(why.items(), key=lambda kv: -kv[1])[:5])


def crawl(i, period=20.0, top=4.2):
    """Stop-and-go: 0 … top m/s, each unit a little after the one ahead."""
    return lambda t: max(0.0, top / 2 + (top / 2 + 0.1) * math.sin(2 * math.pi * (t - 2.0 * i) / period))


# ── traffic jams ─────────────────────────────────────────────────────────────

async def test_jam_on_one_side_while_the_other_side_flows(sim):
    jam = [Unit(f"J{i}", ew(-9.0 * i, 900), crawl(i), noise_m=2, accuracy_m=5, seed=i) for i in range(4)]
    flow = [Unit(f"F{i}", ew(250 + 60.0 * i, -900), 60 * KMH, noise_m=2, accuracy_m=5, seed=10 + i) for i in range(3)]
    out = await sim.run([MAIN], jam + flow, 45)
    note("jam on one side, the other side flowing", out, sim)
    assert quiet(out) == []


async def test_jam_on_both_sides(sim):
    east = [Unit(f"E{i}", ew(-9.0 * i, 900), crawl(i), noise_m=2, accuracy_m=5, seed=i) for i in range(4)]
    west = [Unit(f"W{i}", ew(20 + 9.0 * i, -900), crawl(i + 1), noise_m=2, accuracy_m=5, seed=20 + i) for i in range(4)]
    out = await sim.run([MAIN], east + west, 60)
    note("jam on both sides", out, sim)
    assert quiet(out) == []


async def test_jam_with_poor_gps(sim):
    units = [Unit(f"J{i}", ew(-9.0 * i, 900), crawl(i), noise_m=6, accuracy_m=15, seed=40 + i) for i in range(5)]
    out = await sim.run([MAIN], units, 60)
    note("jam, GPS ±6 m", out, sim)
    assert quiet(out) == []


async def test_jam_dissolving(sim):
    # stopped 8 m apart; each starts 2 s after the one ahead and accelerates to 43 km/h
    units = [Unit(f"J{i}", ew(-8.0 * i, 900), ramp(3.0 + 2.0 * i, 0.0, 1.5, 12.0), noise_m=1.5, accuracy_m=5, seed=50 + i)
             for i in range(5)]
    out = await sim.run([MAIN], units, 40)
    note("jam dissolving", out, sim)
    assert quiet(out) == []


async def test_fast_unit_arrives_on_the_tail_of_a_stopped_queue(sim):
    queue = [Unit(f"Q{i}", ew(7.0 * i, 100 + 7.0 * i), 0.0) for i in range(6)]          # Q0 is the tail
    arriving = Unit("A", ew(-500, 900), 90 * KMH)
    out = await sim.run([MAIN], queue + [arriving], 30, pairs=[("A", f"Q{i}") for i in range(6)] +
                        [(f"Q{i}", f"Q{j}") for i in range(6) for j in range(i + 1, 6)])
    tail = out[("A", "Q0")]
    note("fast unit on the tail of a stopped queue", out, sim, lead_s=tail.lead_s, brake=tail.brake)
    assert announced(tail) == []
    assert quiet(out, pairs=[(f"Q{i}", f"Q{j}") for i in range(6) for j in range(i + 1, 6)]) == []


async def test_fast_unit_arrives_on_the_tail_of_a_creeping_queue(sim):
    queue = [Unit(f"Q{i}", ew(-9.0 * i, 900), crawl(i), noise_m=1.5, accuracy_m=5, seed=60 + i) for i in range(4)]   # Q3 is the tail
    arriving = Unit("A", ew(-460, 900), 72 * KMH)
    out = await sim.run([MAIN], queue + [arriving], 30, pairs=[("A", "Q3")])
    tail = out[("A", "Q3")]
    note("fast unit on the tail of a creeping queue", out, sim, lead_s=tail.lead_s, brake=tail.brake)
    assert announced(tail) == []


async def test_joining_a_slow_queue_with_ordinary_braking(sim):
    queue = [Unit(f"Q{i}", ew(-9.0 * i, 900), 3.0) for i in range(3)]                     # rolling at 11 km/h
    # 72 km/h, brakes at 2 m/s² from 9 s on (about 110 m behind the tail) down to the queue's speed
    joining = Unit("A", ew(-320, 900), ramp(9.0, 72 * KMH, -2.0, 3.0))
    out = await sim.run([MAIN], queue + [joining], 40, pairs=[("A", f"Q{i}") for i in range(3)])
    note("joining a slow queue with ordinary braking", out, sim)
    assert quiet(out, allowed="WARNING") == []          # said at most, never as an emergency


async def test_motorbike_filtering_past_a_stopped_queue(sim):
    # a line of stopped units in their lane; a motorbike rides the centre line past them at 25 km/h
    queue = [Unit(f"Q{i}", ew(8.0 * i, 100 + 8.0 * i), 0.0) for i in range(6)]
    moto = Unit("M", ew(-150, 900), 25 * KMH, lateral=0.0)
    out = await sim.run([MAIN], queue + [moto], 35, pairs=[("M", f"Q{i}") for i in range(6)])
    note("motorbike filtering past a stopped queue", out, sim)
    assert quiet(out, allowed="WARNING") == []


# ── several units at speed ───────────────────────────────────────────────────

async def test_platoon_when_the_leader_brakes_hard(sim):
    # five units 40 m apart at 72 km/h; the leader brakes at 6 m/s², each follower 1.5 s after the one ahead
    units = [Unit(f"P{i}", ew(-40.0 * i, 900), ramp(5.0 + 1.5 * i, 72 * KMH, -6.0, 0.0)) for i in range(5)]
    out = await sim.run([MAIN], units, 20, pairs=[(f"P{i + 1}", f"P{i}") for i in range(4)])
    late = []
    for i in range(4):
        res = out[(f"P{i + 1}", f"P{i}")]
        braking = 5.0 + 1.5 * i
        first = res.first.get("WARNING")
        if first is None or first > braking + 2.0:
            late.append((i, first, braking))
    note("platoon, the leader brakes hard", out, sim, first_warning_after_braking_s=[
        None if out[(f"P{i + 1}", f"P{i}")].first.get("WARNING") is None
        else round(out[(f"P{i + 1}", f"P{i}")].first["WARNING"] - (5.0 + 1.5 * i), 1) for i in range(4)])
    assert late == []                                    # each follower is told within 2 s of the braking ahead


async def test_side_by_side_on_two_lanes(sim):
    a = Unit("A", ew(0, 1400), 72 * KMH, lateral=-LANE, noise_m=2, accuracy_m=5, seed=70)
    b = Unit("B", ew(0, 1400), 72 * KMH, lateral=LANE, noise_m=2, accuracy_m=5, seed=71)
    out = await sim.run([ONEWAY2], [a, b], 25)
    note("side by side on two lanes, GPS ±2 m", out, sim)
    assert quiet(out) == []


async def test_overtaking_a_convoy(sim):
    convoy = [Unit(f"V{i}", ew(-25.0 * i, 1400), 50 * KMH) for i in range(3)]
    passing = Unit("A", ew(-160, 1400), 80 * KMH, lateral=-LANE)          # already out, in the other lane
    out = await sim.run([MAIN], convoy + [passing], 30)
    note("overtaking a convoy of three", out, sim)
    assert quiet(out) == []


async def test_three_units_at_a_junction(sim):
    # two arrive together on crossing roads (a true conflict); a third comes the other way in its lane
    a = Unit("A", ew(-250, 900), 50 * KMH, lateral=1.0)
    b = Unit("B", ns(-250, 900), 50 * KMH, lateral=1.0)
    c = Unit("C", ew(330, -900), 50 * KMH)
    out = await sim.run([MAIN, CROSS], [a, b, c], 30)
    note("three units at a junction", out, sim, lead_s=out[("A", "B")].lead_s)
    assert announced(out[("A", "B")]) == []
    assert quiet(out, pairs=[("A", "C")]) == []


async def test_stopped_unit_just_after_a_bend(sim):
    stopped = Unit("B", BEND, 0.0, start_m=780.0)                          # in the lane, three quarters round the bend
    arriving = Unit("A", BEND, 72 * KMH, start_m=300.0)
    out = await sim.run([CURVE], [arriving, stopped], 30)
    res = out[("A", "B")]
    note("stopped unit just after a bend", out, sim, lead_s=res.lead_s, brake=res.brake)
    assert announced(res) == []


# ── town ─────────────────────────────────────────────────────────────────────

async def test_parked_units_on_both_sides(sim):
    parked = [Unit(f"K{i}", ew(30.0 * i, 30.0 * i + 50), 0.0, lateral=5.5 if i % 2 == 0 else -5.5) for i in range(10)]
    passing = Unit("A", ew(-200, 900), 50 * KMH)
    out = await sim.run([MAIN], parked + [passing], 40, pairs=[("A", f"K{i}") for i in range(10)])
    note("parked units on both sides", out, sim)
    assert quiet(out) == []


async def test_roundabout(sim):
    centre = geo.destination(*KAMBO, 0.0, 400.0)
    ring = arc(centre, 25.0, 90.0, 90.0 - 1080.0, step_deg=10.0)          # three turns, anticlockwise
    road = Road("Rond-point", ring, oneway=True)
    units = [Unit(f"R{i}", ring, 22 * KMH, lateral=0.0, start_m=52.0 * i) for i in range(3)]
    out = await sim.run([road], units, 30)
    note("three units on a roundabout", out, sim)
    assert quiet(out) == []


def test_zz_write_traffic_report():
    path = os.environ.get("COLLISION_SIM_REPORT")
    if path:
        with open(path + ".traffic", "w") as fh:
            json.dump(REPORT, fh, indent=1, ensure_ascii=False)
