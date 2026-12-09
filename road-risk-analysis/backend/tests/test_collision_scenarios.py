"""
Collision prevention on the road: simulated units drive real situations second after second through
the whole chain (tests/collision_sim.py) and the alerts are compared with what truly happens.

  C…  a collision is coming: an alert must come, early enough to brake
  Q…  nothing dangerous happens: no WARNING or more may come
  R…  robustness: missing data, silence, load

EXPECT says what each situation must give. KNOWN lists the situations where the chain does not give
it yet (strict xfail: the day one is fixed, its line must be removed).
"""
import json
import math
import os

import pytest

from app.modules.m10_collision import (
    alert_service, collision_service, context_service, road_state_service, staleness_guard, trajectory_service,
    vehicle_service,
)
from app.modules.m10_collision.collision import thresholds
from app.modules.m10_collision.routes import alerts as alert_routes
from tests.collision_sim import LANE, RANK, Sim, TtlRedis, Unit, arc, east, north, straight
from tests.test_collision_pipeline import KAMBO, Road, collision_cfg

REDIS_MODULES = (vehicle_service, road_state_service, trajectory_service, collision_service, alert_service,
                 staleness_guard, context_service, alert_routes)
KMH = 1 / 3.6


@pytest.fixture
def sim(monkeypatch):
    redis = TtlRedis()
    for m in REDIS_MODULES:
        monkeypatch.setattr(m, "get_redis", lambda: redis.aio)
    thresholds.set_current(collision_cfg())

    async def no_reload(db=None, force=False):
        return thresholds.current()
    monkeypatch.setattr(thresholds, "refresh", no_reload)
    context_service.reset_meta_cache()
    yield Sim(monkeypatch, redis)
    thresholds.set_current(None)
    context_service.reset_meta_cache()


# ── roads ────────────────────────────────────────────────────────────────────

def ew(x0, x1, y=0.0):
    return straight(north(y, east(x0)), north(y, east(x1)), 25.0)


def ns(y0, y1, x=0.0):
    return straight(east(x, north(y0)), east(x, north(y1)), 25.0)


MAIN = Road("N3", ew(-1500, 1500))
CROSS = Road("Rue B", ns(-1500, 1500))
PARALLEL = Road("Rue C", ew(-1500, 1500, y=40.0))
DIV_E = Road("Boulevard X", ew(-1500, 1500, y=-6.0), oneway=True)
DIV_W = Road("Boulevard X", ew(1500, -1500, y=6.0), oneway=True)
ONEWAY2 = Road("Autoroute", ew(-1500, 1500), oneway=True)            # two lanes, one direction
_C = north(150.0)                                                    # centre of the bend
BEND = ew(-600, 0)[:-1] + arc(_C, 150.0, 180.0, 90.0) + ns(150, 750, x=150.0)[1:]
CURVE = Road("N5", BEND)
RIGHT_TURN = ew(-400, 0)[:-1] + ns(0, -400)                         # east, then south at the junction


def ramp(t0, v0, a, v_end):
    """Speed v0 until t0, then changing by a (m/s²) down / up to v_end."""
    def f(t):
        if t <= t0:
            return v0
        v = v0 + a * (t - t0)
        return max(v_end, v) if a < 0 else min(v_end, v)
    return f


def out_and_back(t0, t1, t2, t3):
    """In its lane, moving to the oncoming lane between t0 and t1, back between t2 and t3."""
    def f(t):
        if t <= t0 or t >= t3:
            return LANE
        if t1 <= t <= t2:
            return -LANE
        return LANE - 2 * LANE * (t - t0) / (t1 - t0) if t < t1 else -LANE + 2 * LANE * (t - t2) / (t3 - t2)
    return f


def lane_change(t0, t1, a=LANE, b=-LANE):
    return lambda t: a if t <= t0 else b if t >= t1 else a + (b - a) * (t - t0) / (t1 - t0)


# ── situations ───────────────────────────────────────────────────────────────
# name → (roads, units, seconds, pair looked at)

def situations():
    S = {}

    # ── C: a collision is coming ────────────────────────────────────────────
    S["C01 head-on, same lane, 50 km/h each"] = (
        [MAIN], [Unit("A", ew(-400, 900), 50 * KMH), Unit("B", ew(400, -900), 50 * KMH, lateral=-LANE)], 40, ("A", "B"))
    S["C02 head-on, same lane, 90 km/h each"] = (
        [MAIN], [Unit("A", ew(-900, 900), 90 * KMH), Unit("B", ew(900, -900), 90 * KMH, lateral=-LANE)], 45, ("A", "B"))
    S["C03 head-on, same lane, poor GPS (±6 m, accuracy 15)"] = (
        [MAIN], [Unit("A", ew(-400, 900), 50 * KMH, noise_m=6, accuracy_m=15, seed=1),
                 Unit("B", ew(400, -900), 50 * KMH, lateral=-LANE, noise_m=6, accuracy_m=15, seed=2)], 40, ("A", "B"))
    S["C04 fast unit (90) catches a slow one (30), same lane"] = (
        [MAIN], [Unit("A", ew(-300, 1400), 90 * KMH), Unit("B", ew(0, 1400), 30 * KMH)], 30, ("A", "B"))
    S["C05 unit stopped in the lane, another arrives at 90 km/h"] = (
        [MAIN], [Unit("A", ew(-500, 900), 90 * KMH), Unit("B", ew(0, 100), 0.0)], 30, ("A", "B"))
    S["C06 unit stopped in the lane, another arrives at 50 km/h"] = (
        [MAIN], [Unit("A", ew(-300, 900), 50 * KMH), Unit("B", ew(0, 100), 0.0)], 32, ("A", "B"))
    S["C07 stopped unit silent for 33 s (app closed), another arrives at 72 km/h"] = (
        [MAIN], [Unit("A", ew(-700, 900), 72 * KMH), Unit("B", ew(0, 100), 0.0, silent=[(2.5, 999)])], 45, ("A", "B"))
    S["C08 stopped unit silent for 58 s, another arrives at 72 km/h"] = (
        [MAIN], [Unit("A", ew(-1200, 900), 72 * KMH), Unit("B", ew(0, 100), 0.0, silent=[(2.5, 999)])], 70, ("A", "B"))
    S["C09 crossing, both 50 km/h, same moment"] = (
        [MAIN, CROSS], [Unit("A", ew(-250, 900), 50 * KMH, lateral=1.0), Unit("B", ns(-250, 900), 50 * KMH, lateral=1.0)], 30, ("A", "B"))
    S["C10 crossing, 90 km/h on the main road, 20 km/h from the side"] = (
        [MAIN, CROSS], [Unit("A", ew(-450, 900), 90 * KMH, lateral=1.0), Unit("B", ns(-100, 900), 20 * KMH, lateral=1.0)], 30, ("A", "B"))
    S["C11 leader brakes hard (6 m/s²), follower 25 m behind at 72 km/h does not"] = (
        [MAIN], [Unit("A", ew(-25, 900), 72 * KMH), Unit("B", ew(0, 900), ramp(5.0, 72 * KMH, -6.0, 0.0))], 16, ("A", "B"))
    S["C12 overtaking into an oncoming unit (80 km/h each)"] = (
        [MAIN], [Unit("A", ew(-140, 900), 80 * KMH, lateral=lane_change(3.0, 5.0)),
                 Unit("T", ew(-80, 900), 50 * KMH), Unit("C", ew(420, -900), 80 * KMH)], 25, ("A", "C"))
    S["C13 head-on in a bend (radius 150 m), 50 km/h each, same lane"] = (
        [CURVE], [Unit("A", BEND, 50 * KMH, start_m=300), Unit("B", list(reversed(BEND)), 50 * KMH, start_m=300, lateral=-LANE)], 40, ("A", "B"))
    S["C14 unit pulls out of a side road in front of one at 90 km/h"] = (
        [MAIN, CROSS], [Unit("A", ew(-400, 900), 90 * KMH, lateral=1.0),
                        Unit("B", ns(-8, 900), ramp(13.5, 0.0, 2.5, 12.0), lateral=0.0)], 24, ("A", "B"))
    S["C15 slow unit (18 km/h) on the wrong side, facing one at 90 km/h"] = (
        [MAIN], [Unit("A", ew(-600, 900), 90 * KMH), Unit("B", ew(120, -900), 18 * KMH, lateral=-LANE)], 35, ("A", "B"))
    S["C16 head-on, same lane, 1 s of network delay on both"] = (
        [MAIN], [Unit("A", ew(-400, 900), 50 * KMH, lag_s=1.0), Unit("B", ew(400, -900), 50 * KMH, lateral=-LANE, lag_s=1.0)], 40, ("A", "B"))
    S["C17 head-on, same lane, one unit silent 6 s before the meeting"] = (
        [MAIN], [Unit("A", ew(-400, 900), 50 * KMH), Unit("B", ew(400, -900), 50 * KMH, lateral=-LANE, silent=[(20.5, 26.5)])], 40, ("A", "B"))

    # ── Q: nothing dangerous ────────────────────────────────────────────────
    S["Q01 meeting on a two-way road, each in its lane, 50 km/h"] = (
        [MAIN], [Unit("A", ew(-400, 900), 50 * KMH), Unit("B", ew(400, -900), 50 * KMH)], 40, ("A", "B"))
    S["Q02 same meeting, GPS ±3 m (accuracy 6)"] = (
        [MAIN], [Unit("A", ew(-400, 900), 50 * KMH, noise_m=3, accuracy_m=6, seed=3),
                 Unit("B", ew(400, -900), 50 * KMH, noise_m=3, accuracy_m=6, seed=4)], 40, ("A", "B"))
    S["Q03 same meeting, poor GPS ±6 m (accuracy 15)"] = (
        [MAIN], [Unit("A", ew(-400, 900), 50 * KMH, noise_m=6, accuracy_m=15, seed=5),
                 Unit("B", ew(400, -900), 50 * KMH, noise_m=6, accuracy_m=15, seed=6)], 40, ("A", "B"))
    S["Q04 same meeting at 90 km/h each"] = (
        [MAIN], [Unit("A", ew(-900, 900), 90 * KMH), Unit("B", ew(900, -900), 90 * KMH)], 45, ("A", "B"))
    S["Q05 same meeting, accuracy not reported by the phones"] = (
        [MAIN], [Unit("A", ew(-400, 900), 50 * KMH, accuracy_m=None), Unit("B", ew(400, -900), 50 * KMH, accuracy_m=None)], 40, ("A", "B"))
    S["Q06 following at the same speed, 30 m behind, 72 km/h"] = (
        [MAIN], [Unit("A", ew(-30, 1400), 72 * KMH), Unit("B", ew(0, 1400), 72 * KMH)], 30, ("A", "B"))
    S["Q07 following very close, 10 m behind, 90 km/h"] = (
        [MAIN], [Unit("A", ew(-10, 1400), 90 * KMH), Unit("B", ew(0, 1400), 90 * KMH)], 30, ("A", "B"))
    S["Q08 parallel road 40 m away, opposite directions"] = (
        [MAIN, PARALLEL], [Unit("A", ew(-400, 900), 50 * KMH), Unit("B", ew(400, -900, y=40.0), 50 * KMH)], 40, ("A", "B"))
    S["Q09 divided road, opposite carriageways"] = (
        [DIV_E, DIV_W], [Unit("A", ew(-400, 900, y=-6.0), 72 * KMH, lateral=0.0), Unit("B", ew(400, -900, y=6.0), 72 * KMH, lateral=0.0)], 35, ("A", "B"))
    S["Q10 slowing down and stopping 8 m behind a stopped unit"] = (
        [MAIN], [Unit("A", ew(-150, -8), ramp(4.0, 36 * KMH, -1.0, 2.0)), Unit("B", ew(0, 100), 0.0)], 40, ("A", "B"))
    S["Q11 unit parked on the shoulder, another passes at 72 km/h"] = (
        [MAIN], [Unit("A", ew(-400, 900), 72 * KMH), Unit("B", ew(0, 100), 0.0, lateral=5.5)], 35, ("A", "B"))
    S["Q12 same, the parked phone has a poor GPS (±5 m, accuracy 15)"] = (
        [MAIN], [Unit("A", ew(-400, 900), 72 * KMH), Unit("B", ew(0, 100), 0.0, lateral=5.5, noise_m=5, accuracy_m=15, seed=7)], 35, ("A", "B"))
    S["Q13 crossing, the second unit arrives 6 s after the first"] = (
        [MAIN, CROSS], [Unit("A", ew(-250, 900), 50 * KMH, lateral=1.0), Unit("B", ns(-333, 900), 50 * KMH, lateral=1.0)], 35, ("A", "B"))
    S["Q14 unit turns right at the junction, an oncoming one goes straight"] = (
        [MAIN, CROSS], [Unit("A", RIGHT_TURN, 40 * KMH), Unit("B", ew(300, -900), 50 * KMH)], 40, ("A", "B"))
    S["Q15 meeting in a bend, each in its lane"] = (
        [CURVE], [Unit("A", BEND, 50 * KMH, start_m=300), Unit("B", list(reversed(BEND)), 50 * KMH, start_m=300)], 40, ("A", "B"))
    S["Q16 two lanes, same direction: 90 km/h passes 54 km/h in the other lane"] = (
        [ONEWAY2], [Unit("A", ew(-250, 1400), 90 * KMH, lateral=-LANE), Unit("B", ew(0, 1400), 54 * KMH, lateral=LANE)], 40, ("A", "B"))
    S["Q17 overtaking a slow unit on a clear two-way road"] = (
        [MAIN], [Unit("A", ew(-180, 1400), 80 * KMH, lateral=out_and_back(3.0, 5.0, 19.0, 21.0)),
                 Unit("T", ew(-80, 1400), 50 * KMH)], 34, ("A", "T"))
    S["Q21 unit waiting at the stop line of a side road, one passes on the main road at 72 km/h"] = (
        [MAIN, CROSS], [Unit("A", ew(-400, 900), 72 * KMH), Unit("B", ns(-8, 100), 0.0, lateral=0.0)], 35, ("A", "B"))
    S["Q18 two stopped units 30 m apart, GPS drifting ±8 m"] = (
        [MAIN], [Unit("A", ew(-30, 100), 0.0, noise_m=8, accuracy_m=12, seed=8), Unit("B", ew(0, 100), 0.0, noise_m=8, accuracy_m=12, seed=9)], 60, ("A", "B"))

    # ── R: robustness ───────────────────────────────────────────────────────
    S["R01 head-on, same lane, one phone sends no speed and no heading"] = (
        [MAIN], [Unit("A", ew(-400, 900), 50 * KMH), Unit("B", ew(400, -900), 50 * KMH, lateral=-LANE, send_speed=False, send_heading=False)], 40, ("A", "B"))
    S["R02 head-on avoided: the oncoming unit leaves the road and goes silent"] = (
        [MAIN, CROSS], [Unit("A", ew(-600, 900), 50 * KMH),
                        Unit("B", ew(300, 0)[:-1] + ns(0, 600), 50 * KMH, lateral=-LANE, silent=[(15.0, 999)])], 60, ("A", "B"))
    return S


def jam():
    """Four units in a stop-and-go queue, 9 m apart, 60 s."""
    def wave(i):
        return lambda t: max(0.0, 2.0 + 2.2 * math.sin(2 * math.pi * (t - 2.0 * i) / 20.0))
    return [MAIN], [Unit(f"J{i}", ew(-9.0 * i, 900), wave(i), noise_m=1.5, accuracy_m=5, seed=20 + i) for i in range(4)], 60


def convoy():
    return [MAIN], [Unit(f"V{i}", ew(-25.0 * i, 1400), 72 * KMH, noise_m=3, accuracy_m=6, seed=30 + i) for i in range(3)], 30


def traffic(n=40):
    """n units on 1.2 km of a two-way road, each in its lane, half each way, 30–70 km/h."""
    units = []
    for i in range(n):
        eastbound = i % 2 == 0
        x = -600 + (1200.0 / n) * i
        v = (30 + (i * 7) % 41) * KMH
        units.append(Unit(f"U{i:02d}", ew(x, 1400) if eastbound else ew(x, -1400), v, noise_m=2, accuracy_m=5, seed=100 + i))
    return [MAIN], units, 20


# ── what each situation must give ────────────────────────────────────────────

MIN_LEAD_S = 3.0          # a WARNING-or-more this long before the meeting …
MAX_BRAKE = 6.0           # … and early enough to stop with emergency braking (m/s²) after the reaction

KNOWN = {
    # Limits that remain after the fixes of 2026-12-09. Prefix of the situation → why.
    "C03": "GPS accuracy over lateral_max_accuracy_m: the lanes cannot be told, and an oncoming pair whose lanes "
           "are unknown is held at lane_unknown_level (MONITOR) — a true head-on in such conditions is not announced",
    "C14": "a unit that pulls out from rest is seen moving at its next fix (up to 3 s later under 30 km/h): the alert "
           "comes under a second before the other arrives",
}

# Situations where an advisory is the right answer: (level that must be reached or None, highest level allowed)
ADVISORY = {
    "Q07": ("WARNING", "WARNING"),      # following 0.4 s behind at 90 km/h: following-distance warning
    "Q12": (None, "WARNING"),           # stopped unit with a poor GPS, perhaps on the edge of the lane
    "Q17": (None, "WARNING"),           # catching a slower unit before pulling out
}


def known(name):
    return next((why for key, why in KNOWN.items() if name.startswith(key)), None)


def settle(name, problems, detail):
    """A known gap must still fail (strict): fixed → remove its line from KNOWN."""
    why = known(name)
    if why and problems:
        pytest.xfail(why)
    assert not (why and not problems), f"{name} now behaves: remove it from KNOWN"
    assert not problems, f"{name}: {problems} — {detail}"

REPORT = {}
TRACES = {}


def _check_conflict(res):
    problems = []
    if res.impact_s is None:
        problems.append("the simulation has no impact (scenario error)")
        return problems
    if res.first.get("WARNING") is None or res.first["WARNING"] >= res.impact_s:
        problems.append("no alert before the impact")
        return problems
    if res.lead_s < MIN_LEAD_S:
        problems.append(f"alert only {res.lead_s:.1f} s before the impact")
    if res.brake is not None and res.brake > MAX_BRAKE:
        problems.append("too late to stop" if math.isinf(res.brake) else f"needs {res.brake:.1f} m/s² to stop")
    return problems


def _check_quiet(res, name=""):
    need, allowed = next((v for k, v in ADVISORY.items() if name.startswith(k)), (None, "MONITOR"))
    problems = [f"false alert: {res.max_level}"] if RANK[res.max_level] > RANK[allowed] else []
    if need and RANK[res.max_level] < RANK[need]:
        problems.append(f"no {need} (max {res.max_level})")
    return problems


def _check_hard_braking(res, braking_starts_s=5.0, within_s=1.5):
    """The leader brakes at 6 m/s² 25 m ahead: nothing can announce it before the first fix that shows
    it. What is asked: the alert within within_s of the braking, and CRITICAL at once."""
    first = res.first.get("CRITICAL")
    if first is None or first > braking_starts_s + within_s:
        return [f"CRITICAL at {first} s, braking started at {braking_starts_s} s"]
    return []


@pytest.mark.parametrize("name", list(situations()))
async def test_situation(sim, name):
    roads, units, seconds, pair = situations()[name]
    res = (await sim.run(roads, units, seconds, pairs=[pair]))[pair]
    if os.environ.get("COLLISION_SIM_TRACE"):
        TRACES[name] = sim.trace
    problems = (_check_quiet(res, name) if name.startswith("Q") else _check_hard_braking(res) if name.startswith("C11")
                else _check_conflict(res) if name.startswith("C") or name.startswith("R01") else
                _check_quiet(res, "Q12") if name.startswith("R02") else [])
    REPORT[name] = {**res.row(), "problems": problems}
    settle(name, problems, res.row())


# The same situations on roads as the real map matcher gives most of them: no name, and another segment
# id at every piece of road (found on the test stack on 2026-12-09: the lane rules never applied there).
ANONYMOUS = ["C01", "C04", "C05", "C12", "Q01", "Q02", "Q06", "Q07", "Q11", "Q16", "Q17"]


@pytest.mark.parametrize("prefix", ANONYMOUS)
async def test_situation_on_unnamed_roads(sim, prefix):
    name = next(n for n in situations() if n.startswith(prefix))
    roads, units, seconds, pair = situations()[name]
    res = (await sim.run(roads, units, seconds, pairs=[pair], anonymous=True))[pair]
    problems = _check_quiet(res, name) if name.startswith("Q") else _check_conflict(res)
    REPORT[f"{name} — unnamed road"] = {**res.row(), "problems": problems}
    assert not problems, f"{name} (unnamed road): {problems} — {res.row()}"


async def test_stop_and_go_queue_stays_quiet(sim):
    roads, units, seconds = jam()
    out = await sim.run(roads, units, seconds)
    worst = max(out.values(), key=lambda r: RANK[r.max_level])
    REPORT["Q19 stop-and-go queue of four units"] = {**worst.row(), "pairs": len(out),
                                                    "pairs_alerting": sum(RANK[r.max_level] >= RANK["WARNING"] for r in out.values())}
    settle("Q19", _check_quiet(worst), worst.row())


async def test_convoy_stays_quiet(sim):
    roads, units, seconds = convoy()
    out = await sim.run(roads, units, seconds)
    worst = max(out.values(), key=lambda r: RANK[r.max_level])
    REPORT["Q20 convoy of three units, 25 m apart, GPS ±3 m"] = {**worst.row(), "pairs": len(out),
                                                                "pairs_alerting": sum(RANK[r.max_level] >= RANK["WARNING"] for r in out.values())}
    settle("Q20", _check_quiet(worst), worst.row())


async def test_dense_traffic_load_and_false_alerts(sim):
    roads, units, seconds = traffic(40)
    out = await sim.run(roads, units, seconds, dt=1.0)
    ms = sorted(sim.chain_ms)
    # every unit keeps its lane: units going opposite ways never conflict; the only true conflicts are a
    # faster unit catching a slower one ahead in its lane
    same_way = lambda r: int(r.a[1:]) % 2 == int(r.b[1:]) % 2
    alerting = [r for r in out.values() if RANK[r.max_level] >= RANK["WARNING"]]
    opposite = [r for r in out.values() if not same_way(r)]
    REPORT["R03 forty units on 1.2 km, each in its lane"] = {
        "pings": len(ms), "chain_ms_median": round(ms[len(ms) // 2], 1), "chain_ms_p95": round(ms[int(len(ms) * 0.95)], 1),
        "chain_ms_max": round(ms[-1], 1), "pairs": len(out),
        "opposite_way_pairs_that_met": sum(r.min_distance_m < 20 for r in opposite),
        "opposite_way_pairs_alerting": sum(RANK[r.max_level] >= RANK["WARNING"] for r in opposite),
        "same_way_pairs_alerting": sum(same_way(r) for r in alerting),
        "same_way_pairs_truly_catching_up": sum(same_way(r) and r.min_distance_m <= 6.0 for r in out.values())}
    assert ms[int(len(ms) * 0.95)] < 1000.0          # one ping's chain well under the 1 s ping interval


@pytest.mark.skipif(not os.environ.get("COLLISION_SIM_SWEEP"), reason="measurement, run on demand (COLLISION_SIM_SWEEP=1)")
@pytest.mark.parametrize("noise_m", [0.0, 1.0, 2.0, 3.0, 5.0])
async def test_gps_error_sweep(sim, noise_m):
    """How often two units meeting on a two-way road raise a WARNING or more, each in its lane (false
    alert) and both in the same lane (true head-on), for a GPS error of ±noise_m — 8 runs each."""
    out = {"false_alerts": 0, "false_critical": 0, "head_on_missed": 0, "head_on_lead_s": []}
    runs = 8
    for k in range(runs):
        acc = max(3.0, 2.0 * noise_m)
        for same_lane in (False, True):
            sim.redis.__init__()
            units = [Unit("A", ew(-400, 900), 50 * KMH, noise_m=noise_m, accuracy_m=acc, seed=k),
                     Unit("B", ew(400, -900), 50 * KMH, lateral=-LANE if same_lane else LANE, noise_m=noise_m, accuracy_m=acc, seed=100 + k)]
            res = (await sim.run([MAIN], units, 36, pairs=[("A", "B")]))[("A", "B")]
            if same_lane:
                if res.lead_s is None or res.lead_s < MIN_LEAD_S:
                    out["head_on_missed"] += 1
                else:
                    out["head_on_lead_s"].append(round(res.lead_s, 1))
            else:
                out["false_alerts"] += RANK[res.max_level] >= RANK["WARNING"]
                out["false_critical"] += res.max_level == "CRITICAL"
    out["runs"] = runs
    REPORT[f"sweep ±{noise_m:g} m"] = out


def test_zz_write_report():
    path = os.environ.get("COLLISION_SIM_REPORT")
    if path:
        with open(path, "w") as fh:
            json.dump(REPORT, fh, indent=1, ensure_ascii=False)
    path = os.environ.get("COLLISION_SIM_TRACE")
    if path:
        with open(path, "w") as fh:
            json.dump(TRACES, fh, ensure_ascii=False)
