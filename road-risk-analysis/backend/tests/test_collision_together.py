"""
Units that ride together (tests/collision_sim.py): several phones in one vehicle, or a vehicle that
closes up to the one ahead and stays behind it. Their positions differ by the error of each GPS and
by what each phone sends late — never by a real approach: no alert may come from it.

The phones behave as in the field test of 2026-12-14: positions a few metres off, one phone whose
GPS gives nothing new for ten seconds and sends its last position again, one that stays silent for
ten seconds, one whose positions arrive a second late.
"""
import math

import pytest

from tests.collision_sim import LANE, RANK, Unit
from tests.test_collision_scenarios import BEND, CURVE, KMH, MAIN, ew, ramp, sim  # noqa: F401  (sim: the fixture)

WARM_UP_S = 14.0          # the time it takes to know that two units ride together


def town(t):
    """A town drive: 15 … 35 km/h, never steady."""
    return (25 + 10 * math.sin(t / 7.0) + 3 * math.sin(t / 2.3)) * KMH


def stop_and_go(t):
    """Town drive with a red light: stopped from 30 s to 42 s."""
    if 26 <= t < 30:
        return max(0.0, town(26) * (30 - t) / 4)
    if 30 <= t < 42:
        return 0.0
    if 42 <= t < 47:
        return town(47) * (t - 42) / 5
    return town(t)


def after_warm_up(res, since=WARM_UP_S):
    """Highest level of a pair once the two have been seen together long enough."""
    levels = [lvl for t, lvl in zip(res.times, res.levels) if t >= since]
    return max(levels, key=RANK.__getitem__) if levels else "SAFE"


def loud(out, allowed="SAFE", since=WARM_UP_S):
    return {f"{a}-{b}": after_warm_up(r, since) for (a, b), r in out.items() if RANK[after_warm_up(r, since)] > RANK[allowed]}


def riders(n, speed, path=None, **kw):
    """n phones in one vehicle: the same place within a metre, each with its own GPS."""
    path = path or ew(-600, 1400)
    return [Unit(f"U{i}", path, speed, start_m=0.4 * i, seed=100 + i, **{k: (v[i] if isinstance(v, list) else v) for k, v in kw.items()})
            for i in range(n)]


async def test_two_phones_in_one_vehicle(sim):
    out = await sim.run([MAIN], riders(2, town, noise_m=3, accuracy_m=6), 90)
    assert loud(out) == {}
    assert all(RANK[r.max_level] <= RANK["MONITOR"] for r in out.values())


async def test_three_phones_one_gps_freezes_one_goes_silent(sim):
    units = riders(3, town, noise_m=4, accuracy_m=8,
                   frozen=[(), [(20, 31), (55, 65)], ()],
                   silent=[(), (), [(36, 46), (70, 79)]],
                   lag_s=[0.0, 0.6, 1.2])
    out = await sim.run([MAIN], units, 100)
    assert loud(out) == {}


async def test_three_phones_through_a_red_light_and_a_bend(sim):
    units = riders(3, stop_and_go, path=BEND, noise_m=4, accuracy_m=8, lag_s=[0.0, 0.8, 0.3],
                   frozen=[(), [(44, 52)], ()])
    out = await sim.run([CURVE], units, 100)
    assert loud(out) == {}


async def test_two_phones_poor_gps_on_the_open_road(sim):
    out = await sim.run([MAIN], riders(2, lambda t: (70 + 15 * math.sin(t / 9.0)) * KMH, path=ew(-1400, 1400),
                                       noise_m=7, accuracy_m=15, lag_s=[0.0, 1.0]), 90)
    assert loud(out) == {}


async def test_two_phones_that_send_neither_speed_nor_heading(sim):
    out = await sim.run([MAIN], riders(2, town, noise_m=3, accuracy_m=6, send_speed=False, send_heading=False), 90)
    assert loud(out, since=20.0) == {}


async def test_phones_that_say_how_old_their_position_is(sim):
    units = riders(3, town, noise_m=4, accuracy_m=8, send_age=True, lag_s=[0.2, 2.0, 0.8],
                   frozen=[(), [(20, 31), (55, 65)], ()])
    out = await sim.run([MAIN], units, 100)
    assert loud(out) == {}


async def test_closing_up_behind_a_vehicle_then_following_it_in_town(sim):
    lead = Unit("L", ew(0, 1400), 30 * KMH, noise_m=3, accuracy_m=6, seed=1)
    # arrives 5 km/h faster, settles 10 m behind
    follow = Unit("F", ew(-40, 1400), ramp(21.0, 35 * KMH, -1.0, 30 * KMH), noise_m=3, accuracy_m=6, seed=2)
    out = await sim.run([MAIN], [lead, follow], 90)
    assert loud(out, since=40.0) == {}


# ── what riding together must not hide ───────────────────────────────────────

async def test_riding_together_then_falling_back_and_racing_up_is_announced(sim):
    lead = Unit("L", ew(0, 1900), 36 * KMH, noise_m=2, accuracy_m=5, seed=3)

    def speed(t):                         # 10 m behind for 30 s, drops back for 15 s, then comes back fast
        if t < 30:
            return 36 * KMH
        if t < 45:
            return 14 * KMH
        return 90 * KMH
    chase = Unit("C", ew(-10, 1900), speed, noise_m=2, accuracy_m=5, seed=4)
    res = (await sim.run([MAIN], [lead, chase], 75))[("L", "C")]
    assert res.impact_s is not None and res.impact_s > 45
    assert res.first.get("WARNING") is not None and res.first["WARNING"] > 30, res.row()
    assert res.lead_s is not None and res.lead_s >= 2.0, res.row()


async def test_vehicle_ahead_brakes_hard_while_followed_closely(sim):
    # 14 m apart at 50 km/h for 30 s (taken for one group), then the one ahead brakes at 6 m/s²
    lead = Unit("L", ew(0, 1900), ramp(30.0, 50 * KMH, -6.0, 0.0), noise_m=2, accuracy_m=5, seed=5)
    follow = Unit("F", ew(-14, 1900), ramp(32.5, 50 * KMH, -6.0, 0.0), noise_m=2, accuracy_m=5, seed=6)
    res = (await sim.run([MAIN], [lead, follow], 45))[("L", "F")]
    told = [t for t, lvl in zip(res.times, res.levels) if t >= 30 and RANK[lvl] >= RANK["WARNING"]]
    assert told and told[0] <= 33.0, res.row()


async def test_a_unit_leaves_the_vehicle_and_the_vehicle_comes_back_at_it(sim):
    # together for 30 s, U1 gets out and stays on the road; the vehicle turns round later — here:
    # another pass at speed on the same road is a stopped unit in the path, announced
    stay = Unit("S", ew(0, 1900), ramp(30.0, 36 * KMH, -3.0, 0.0), lateral=LANE, noise_m=2, accuracy_m=5, seed=7)

    def speed(t):
        return 36 * KMH
    ride = Unit("R", ew(-1, 1900), speed, noise_m=2, accuracy_m=5, seed=8)
    back = Unit("B", ew(-900, 1900), 80 * KMH, noise_m=2, accuracy_m=5, seed=9)      # another vehicle, later
    out = await sim.run([MAIN], [stay, ride, back], 75, pairs=[("S", "B"), ("S", "R")])
    assert out[("S", "B")].first.get("WARNING") is not None, out[("S", "B")].row()


@pytest.mark.parametrize("seed", [1, 4])
async def test_a_parked_unit_in_the_lane_is_said_with_a_poor_gps(sim, seed):
    # a unit that never moved reports any heading: read as "facing, in the other lane" or "same way,
    # in the next lane", it was dropped for seconds at a time while a vehicle drove up to it
    parked = Unit("S", ew(400, 1900), 0.0, noise_m=4, accuracy_m=8, seed=50 + seed)
    mover = Unit("M", ew(0, 1900), 25 * KMH, noise_m=4, accuracy_m=8, seed=70 + seed)
    reach = 400 / (25 * KMH)
    res = (await sim.run([MAIN], [parked, mover], reach + 2))[("S", "M")]
    before = [lvl for t, lvl in zip(res.times, res.levels) if reach - 5.0 <= t <= reach - 1.0]
    assert before and all(RANK[lvl] >= RANK["MONITOR"] for lvl in before), res.row()
