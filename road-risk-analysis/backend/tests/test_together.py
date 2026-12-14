"""
Units travelling together (collision/together.py): what the last fixes of two units say, and what
the ping does with a fix sent late or sent again (vehicle_service.record_ping).
"""
import random
from datetime import datetime, timedelta, timezone

import pytest

from app.modules.m03_maps.osrm import geo
from app.modules.m10_collision import vehicle_service
from app.modules.m10_collision.collision import thresholds, together
from app.modules.m10_collision.collision.together import Fix
from app.modules.m10_collision.models.vehicle import VehicleType
from tests.fake_redis import FakeRedis
from tests.test_collision_pipeline import KAMBO, FakeDb

T0 = datetime(2026, 12, 14, 8, 0, 0, tzinfo=timezone.utc)
RULE = dict(gap_m=10.0, slack_s=1.0, min_s=8.0, hold_s=30.0, stationary_mps=1.0, accuracy_m=10.0)


def drive(seconds, speed=8.0, start_m=0.0, noise_m=0.0, every=1.0, offset_s=0.0, seed=1, bearing=90.0, speed_of=None):
    """Fixes of a unit driving east: one every `every` s, the first at offset_s."""
    rng, out, along, t = random.Random(seed), [], start_m, offset_s
    last = 0.0
    while t <= seconds:
        v = speed_of(t) if speed_of else speed
        along += v * (t - last)
        last = t
        p = geo.destination(*KAMBO, bearing, along)
        if noise_m:
            p = geo.destination(*geo.destination(*p, 0.0, rng.gauss(0, noise_m)), 90.0, rng.gauss(0, noise_m))
        out.append(Fix(T0 + timedelta(seconds=t), p[0], p[1], v, bearing))
        t += every
    return out


def state_after(a, b, state=None, at=None, **kw):
    obs = together.observe(a, b)
    now = at or max(f.ts for f in a + b)
    return together.update(state, obs, now, **{**RULE, **kw})


def test_an_observation_compares_the_two_units_at_the_same_instant():
    # B is fixed half a second after A, at the same place on the road: no offset, not 4 m
    a, b = drive(10), drive(10, offset_s=0.5)
    obs = together.observe(a, b)
    assert len(obs) >= 15 and max(o.gap for o in obs) < 0.5


def test_two_phones_in_one_vehicle_are_together():
    s = state_after(drive(12, noise_m=3, seed=1), drive(12, noise_m=3, seed=2, offset_s=0.4, start_m=0.5))
    assert s is not None and s.far == 0


def test_too_little_time_together_says_nothing():
    assert state_after(drive(5, noise_m=2, seed=1), drive(5, noise_m=2, seed=2)) is None


def test_a_vehicle_60_m_behind_is_not_together():
    assert state_after(drive(12, noise_m=2, seed=1), drive(12, noise_m=2, seed=2, start_m=-60)) is None


def test_a_unit_catching_up_is_not_together():
    # 2 m/s faster, from 20 m behind to 4 m ahead: close all along, never together
    assert state_after(drive(12, noise_m=1, seed=1), drive(12, speed=10.0, start_m=-20, noise_m=1, seed=2)) is None


def test_a_unit_passing_the_other_way_is_not_together():
    a = drive(12, noise_m=1, seed=1)
    b = drive(12, start_m=96, bearing=90.0, speed_of=lambda t: -8.0, noise_m=1, seed=2)
    for f in b:
        f.speed_mps, f.bearing_deg = 8.0, 270.0
    assert state_after(a, b) is None


def test_phones_that_send_no_speed_are_judged_on_their_positions():
    a, b = drive(14, noise_m=3, seed=1), drive(14, noise_m=3, seed=2)
    rng = random.Random(5)
    for f in a + b:
        f.speed_mps = max(1.2, 8.0 + rng.gauss(0, 4.0))      # speed read from the fixes: very rough
    assert state_after(a, b, speeds_measured=False) is not None
    # and a unit catching up at 2 m/s is still told apart
    c = drive(14, speed=10.0, start_m=-22, noise_m=3, seed=3)
    assert state_after(a, c, speeds_measured=False) is None


def test_together_survives_a_phone_whose_gps_pauses_and_ends_after_the_hold():
    a, b = drive(40, noise_m=2, seed=1), drive(12, noise_m=2, seed=2)       # B: nothing new after 12 s
    s = state_after(a[:13], b)
    assert s is not None
    later = state_after([f for f in a if f.ts <= T0 + timedelta(seconds=30)], b, state=s, at=T0 + timedelta(seconds=30))
    assert later is not None
    assert state_after(a, b, state=later, at=T0 + timedelta(seconds=44)) is None        # 30 s without news


def test_together_ends_when_one_unit_stays_behind():
    a = drive(30, noise_m=2, seed=1)
    b = drive(30, noise_m=2, seed=2, speed_of=lambda t: 8.0 if t < 14 else 0.0)        # gets out at 14 s
    s = state_after([f for f in a if f.ts <= T0 + timedelta(seconds=12)], [f for f in b if f.ts <= T0 + timedelta(seconds=12)])
    assert s is not None
    ended = None
    for t in range(13, 31):
        cut = T0 + timedelta(seconds=t)
        s = state_after([f for f in a if f.ts <= cut], [f for f in b if f.ts <= cut], state=s, at=cut)
        if s is None:
            ended = t
            break
    assert ended is not None and ended <= 22          # 8 m/s apart: seen within a few fixes


def test_together_ends_when_the_one_ahead_brakes_hard():
    lead = drive(20, noise_m=1, seed=1, start_m=12, speed_of=lambda t: 14.0 if t < 12 else max(0.0, 14.0 - 6.0 * (t - 12)))
    follow = drive(20, noise_m=1, seed=2, speed=14.0)
    s = state_after([f for f in lead if f.ts <= T0 + timedelta(seconds=11)], [f for f in follow if f.ts <= T0 + timedelta(seconds=11)])
    assert s is not None
    ended = None
    for t in range(12, 17):
        cut = T0 + timedelta(seconds=t)
        s = state_after([f for f in lead if f.ts <= cut], [f for f in follow if f.ts <= cut], state=s, at=cut)
        if s is None:
            ended = t
            break
    assert ended is not None and ended <= 15          # two fixes after the braking shows in the speeds


def test_the_rule_can_be_switched_off():
    assert state_after(drive(12), drive(12), gap_m=0.0) is None


def test_state_round_trip():
    s = together.State(T0, T0 + timedelta(seconds=5), T0 + timedelta(seconds=6), 1)
    assert together.State.load(s.dump()) == s


# ── the ping: when a fix was taken ───────────────────────────────────────────

@pytest.fixture
def live(monkeypatch):
    redis = FakeRedis()
    monkeypatch.setattr(vehicle_service, "get_redis", lambda: redis.aio)
    thresholds.set_current(None)
    return redis


async def _ping(lat, lon, speed, **kw):
    await vehicle_service.record_ping(FakeDb(), "V", VehicleType.private, lat, lon, speed, 90.0, None, 5.0, None, **kw)
    return await vehicle_service.get_live("V")


async def test_a_fix_is_dated_by_its_age(live):
    before = datetime.now(timezone.utc)
    got = await _ping(KAMBO[0], KAMBO[1], 8.0, fix_age_s=3.0)
    age = (before - datetime.fromisoformat(got["ts"])).total_seconds()
    assert 2.9 <= age <= 3.2 and got["ts_exact"] is True


async def test_a_fix_without_age_is_dated_at_reception(live):
    got = await _ping(KAMBO[0], KAMBO[1], 8.0)
    assert (datetime.now(timezone.utc) - datetime.fromisoformat(got["ts"])).total_seconds() < 1.0
    assert got["ts_exact"] is False


async def test_the_same_fix_sent_again_keeps_its_time(live):
    first = await _ping(KAMBO[0], KAMBO[1], 8.0)
    again = await _ping(KAMBO[0], KAMBO[1], 8.0)
    assert again["ts"] == first["ts"]
    moved = geo.destination(*KAMBO, 90.0, 8.0)
    new = await _ping(moved[0], moved[1], 8.0)
    assert new["ts"] > first["ts"]


async def test_a_stopped_unit_at_the_same_place_is_a_new_fix_each_time(live):
    first = await _ping(KAMBO[0], KAMBO[1], 0.0)
    again = await _ping(KAMBO[0], KAMBO[1], 0.0)
    assert again["ts"] >= first["ts"] and again["speed_mps"] == 0.0
