"""
Road simulator for the collision-prevention chain (tests/test_collision_scenarios.py).

Units drive along road polylines second after second and ping the way the phone does (every second
from 30 km/h, every 3 s below — mobile/app/home/map.tsx — or a fixed interval), each ping running the
real chain: record_ping → road state → trajectory → collision → alert engine. Time is a frozen clock
moved step by step, Redis is tests/fake_redis.py with key expiry added (the live set, the cached
trajectories and reports depend on it), the map matcher snaps onto the scenario's roads.

What a run measures for a pair of units, against the true positions:
  levels      the alert level second after second
  impact_s    when the two truly meet (centres within IMPACT_M), None when they never do
  first       first time each level was reached
  lead_s      seconds between the first WARNING-or-more and the impact
  brake       deceleration the faster unit needs from that first alert to stop short of the meeting
              point, after REACTION_S of reaction (inf = cannot stop any more)
  changes     how many times the level changed (flicker)
"""
from __future__ import annotations

import math
import os
import random
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Callable, Optional, Sequence, Union

import pytest

pytest.importorskip("freezegun", reason="pip install -r requirements-dev.txt")
from freezegun import freeze_time                                    # noqa: E402
import freezegun.api as _real          # noqa: E402  its real_perf_counter: a name imported here would be frozen too

from app.modules.m03_maps.osrm import geo
from app.modules.m03_maps.osrm.models import (
    MapMatchQuality, RoadAwareVehicleState, RoadContext, RoadDirection, RoadGeometry, stable_segment_id,
)
from app.modules.m10_collision import alert_service, collision_service, road_state_service, trajectory_service, vehicle_service
from app.modules.m10_collision.alerts.models import AlertLifecycleStatus
from app.modules.m10_collision.collision import detector
from app.modules.m10_collision.models.vehicle import VehicleType
from tests.fake_redis import FakeRedis
from tests.test_collision_pipeline import KAMBO, FakeDb, Road, _project

LatLon = tuple
ORDER = ["SAFE", "MONITOR", "WARNING", "HIGH_WARNING", "CRITICAL"]
RANK = {name: i for i, name in enumerate(ORDER)}
IMPACT_M = 2.5            # centres this close = the two units have met
REACTION_S = 1.5          # alert delivery + driver reaction
# How the phone pings (mobile/app/home/map.tsx). "new" (app 1.1.3): every second while it moves (from
# 2 m/s), every 3 s while stopped, and at once when it starts moving. "old" (apps up to 1.1.2): every
# second from 30 km/h, every 3 s below. COLLISION_SIM_PHONE=old runs the situations the old way.
PHONE = os.environ.get("COLLISION_SIM_PHONE", "new")
FAST_PING_SPEED_MPS = 2.0 if PHONE == "new" else 8.3
LANE = 1.75               # centre of the right-hand lane of a 7 m road, from the centreline


# ── Redis with key expiry ────────────────────────────────────────────────────

class TtlRedis(FakeRedis):
    """tests/fake_redis.py ignores `ex` / `expire`: here keys die at their time (clock of `time.time`,
    so of the frozen clock). The geo index keeps its members, as Redis does."""

    def __init__(self):
        super().__init__()
        self.exp: dict = {}

    def _alive(self, key):
        at = self.exp.get(key)
        if at is not None and time.time() >= at:
            for d in (self.kv, self.h, self.sets, self.lists):
                d.pop(key, None)
            self.exp.pop(key, None)

    def set(self, key, value, nx=False, ex=None):
        self._alive(key)
        ok = super().set(key, value, nx=nx)
        if ok:
            if ex:
                self.exp[key] = time.time() + float(ex)
            else:
                self.exp.pop(key, None)
        return ok

    def expire(self, key, ttl):
        self.exp[key] = time.time() + float(ttl)
        return True

    def delete(self, *keys):
        for k in keys:
            self.exp.pop(k, None)
        return super().delete(*keys)

    def get(self, key):
        self._alive(key)
        return super().get(key)

    def hgetall(self, key):
        self._alive(key)
        return super().hgetall(key)

    def hmget(self, key, fields):
        self._alive(key)
        return super().hmget(key, fields)

    def hset(self, key, field=None, value=None, mapping=None):
        self._alive(key)
        return super().hset(key, field, value, mapping)

    def smembers(self, key):
        self._alive(key)
        return super().smembers(key)

    def sadd(self, key, *members):
        self._alive(key)
        return super().sadd(key, *members)

    def lrange(self, key, start, end):
        self._alive(key)
        return super().lrange(key, start, end)

    def lpush(self, key, *values):
        self._alive(key)
        return super().lpush(key, *values)


# ── roads ────────────────────────────────────────────────────────────────────

def east(d, base=KAMBO):
    return geo.destination(*base, 90.0 if d >= 0 else 270.0, abs(d))


def north(d, base=KAMBO):
    return geo.destination(*base, 0.0 if d >= 0 else 180.0, abs(d))


def straight(a: LatLon, b: LatLon, step_m: float = 50.0) -> list:
    n = max(1, int(geo.haversine_m(*a, *b) / step_m))
    return [(a[0] + (b[0] - a[0]) * i / n, a[1] + (b[1] - a[1]) * i / n) for i in range(n + 1)]


def arc(centre: LatLon, radius_m: float, from_deg: float, to_deg: float, step_deg: float = 4.0) -> list:
    """Points of a circle arc: bearings from the centre, from_deg to to_deg (either way round)."""
    n = max(1, int(abs(to_deg - from_deg) / step_deg))
    return [geo.destination(*centre, (from_deg + (to_deg - from_deg) * i / n) % 360, radius_m) for i in range(n + 1)]


def sim_matcher(roads: Sequence[Road], anonymous: bool = False):
    """Snaps a fix onto the nearest road of the scenario; a moving unit prefers a road it is aligned
    with (at a junction the nearest centreline may be the crossing road). One segment per road — or,
    with `anonymous`, what the real matcher gives on most roads: no name, and a segment id that
    changes from one piece of road to the next."""
    async def match(telemetry, previous=None, client=None):
        p = (telemetry.latitude, telemetry.longitude)
        moving = telemetry.heading is not None and (telemetry.speed_mps or 0.0) > 1.0

        def score(road):
            d, _, _, bearing = _project(road.coords, p)
            if not moving:
                return d
            diff = geo.heading_diff_deg(telemetry.heading, bearing)
            off_axis = min(diff, 180.0 - diff) if not road.oneway else diff
            return d + (0.0 if off_axis <= 45.0 else 25.0)

        road = min(roads, key=score)
        coords = road.coords
        d, along, point, bearing = _project(coords, p)
        if not road.oneway and telemetry.heading is not None and geo.heading_diff_deg(telemetry.heading, bearing) > 90:
            coords = list(reversed(coords))
            d, along, point, bearing = _project(coords, p)
        total = sum(geo.haversine_m(*a, *b) for a, b in zip(coords, coords[1:]))
        if anonymous:
            piece = int(along // 40.0)
            segment, name = stable_segment_id("", coords[0], (piece, round(telemetry.heading or 0.0, -1))), None
        else:
            segment, name = stable_segment_id(road.name, coords[0], coords[-1]), road.name
        rc = RoadContext(
            road_segment_id=segment, road_name=name,
            direction=RoadDirection.FORWARD, road_bearing_deg=bearing,
            matched_latitude=point[0], matched_longitude=point[1], raw_to_matched_distance_m=d,
            distance_along_segment_m=along, distance_to_segment_end_m=total - along, segment_length_m=total,
            geometry=RoadGeometry(coordinates=[(lon, lat) for lat, lon in coords]),
        )
        return RoadAwareVehicleState(vehicle_id=telemetry.vehicle_id, telemetry=telemetry, road_context=rc,
                                     match_quality=MapMatchQuality.GOOD, match_confidence=0.9,
                                     computed_at=datetime.now(timezone.utc))
    return match


# ── units ────────────────────────────────────────────────────────────────────

Num = Union[float, Callable[[float], float]]


@dataclass
class Unit:
    """A simulated vehicle. `path`: the centreline it follows; `speed`: m/s, constant or a function of
    the time; `lateral`: metres to the right of its direction of travel (keeping right on a two-way
    road = +LANE; in the oncoming lane = −LANE), constant or a function of the time."""
    id: str
    path: list
    speed: Num = 10.0
    lateral: Num = LANE
    start_m: float = 0.0
    ping_s: Optional[float] = None            # None = like the phone (1 s fast, 3 s slow)
    first_ping_s: float = 0.0
    accuracy_m: Optional[float] = 5.0         # reported with each fix (None = not reported)
    noise_m: float = 0.0                      # standard deviation of the position error, each axis
    lag_s: float = 0.0                        # the fix is this old when the server gets it
    silent: Sequence[tuple] = ()              # (from, to) windows without any ping
    frozen: Sequence[tuple] = ()              # (from, to) windows where the GPS gives nothing new: the last fix is sent again
    send_age: bool = False                    # the app says how old its fix is (fix_age_s, apps from 1.1.5)
    send_speed: bool = True
    send_heading: bool = True
    stopped_heading_noise: bool = True        # a stopped phone reports any heading
    seed: int = 0
    _cum: list = field(default_factory=list, repr=False)
    _table: list = field(default_factory=list, repr=False)

    STEP = 0.1

    def prepare(self, duration_s: float):
        self._cum = geo.cumulative_distances_m(self.path)
        s, table = self.start_m, []
        for i in range(int(duration_s / self.STEP) + 2):
            table.append(s)
            v = self.speed_at(i * self.STEP)
            s = min(self._cum[-1], s + max(0.0, v) * self.STEP)
        self._table = table
        self._rng = random.Random(f"{self.id}:{self.seed}")

    def speed_at(self, t: float) -> float:
        v = self.speed(t) if callable(self.speed) else self.speed
        if self._table and self._along(t) >= self._cum[-1] - 1e-6:
            return 0.0                         # end of its road
        return max(0.0, v)

    def _along(self, t: float) -> float:
        x = max(0.0, t / self.STEP)
        i = min(len(self._table) - 1, int(x))
        j = min(len(self._table) - 1, i + 1)
        return self._table[i] + (self._table[j] - self._table[i]) * (x - int(x))

    def bearing_at(self, t: float) -> float:
        s = self._along(t)
        a = geo.point_at_distance(self.path, self._cum, max(0.0, min(self._cum[-1] - 1.0, s)))
        b = geo.point_at_distance(self.path, self._cum, min(self._cum[-1], max(1.0, s + 1.0)))
        return geo.bearing_deg(*a, *b)

    def true_pos(self, t: float) -> LatLon:
        centre = geo.point_at_distance(self.path, self._cum, self._along(t))
        lat = self.lateral(t) if callable(self.lateral) else self.lateral
        if abs(lat) < 1e-6:
            return centre
        return geo.destination(*centre, (self.bearing_at(t) + (90.0 if lat > 0 else -90.0)) % 360, abs(lat))

    def fix_time(self, t: float) -> float:
        """When the fix sent at time t was taken."""
        for a, b in self.frozen:
            if a <= t < b:
                t = a
        return max(0.0, t - self.lag_s)

    def fix(self, t: float):
        """(point, speed, heading, accuracy) as the phone would send it at time t."""
        t = self.fix_time(t)
        if getattr(self, "_sent", None) is not None and self._sent[0] == t:
            return self._sent[1]                 # the same fix again: the very same values
        out = self._fix_at(t)
        self._sent = (t, out)
        return out

    def _fix_at(self, t: float):
        p = self.true_pos(t)
        if self.noise_m:
            p = geo.destination(*p, 0.0, self._rng.gauss(0.0, self.noise_m))
            p = geo.destination(*p, 90.0, self._rng.gauss(0.0, self.noise_m))
        v = self.speed_at(t)
        heading = self.bearing_at(t)
        if v < 0.3 and self.stopped_heading_noise:
            heading = self._rng.uniform(0.0, 360.0)
        return p, (v if self.send_speed else None), (heading if self.send_heading else None), self.accuracy_m

    def interval(self, t: float) -> float:
        if self.ping_s is not None:
            return self.ping_s
        return 1.0 if self.speed_at(t) >= FAST_PING_SPEED_MPS else 3.0

    def is_silent(self, t: float) -> bool:
        return any(a <= t < b for a, b in self.silent)


# ── a run ────────────────────────────────────────────────────────────────────

@dataclass
class PairResult:
    a: str
    b: str
    times: list
    distance: list
    levels: list
    impact_s: Optional[float]
    min_distance_m: float
    min_distance_s: float
    first: dict
    lead_s: Optional[float]
    brake: Optional[float]
    changes: int
    max_level: str
    level_at_impact: Optional[str]
    after_pass_s: float            # how long an alert stayed once the units were moving apart
    ghost: bool = False

    def row(self) -> dict:
        r = lambda v: None if v is None else (round(v, 1) if not math.isinf(v) else "inf")
        return {"max": self.max_level, "first_warning_s": r(self.first.get("WARNING")),
                "first_high_s": r(self.first.get("HIGH_WARNING")), "first_critical_s": r(self.first.get("CRITICAL")),
                "impact_s": r(self.impact_s), "lead_s": r(self.lead_s), "brake_mps2": r(self.brake),
                "min_distance_m": r(self.min_distance_m), "changes": self.changes, "after_pass_s": r(self.after_pass_s),
                "level_at_impact": self.level_at_impact}


class Sim:
    def __init__(self, monkeypatch, redis: TtlRedis, db=None):
        self.monkeypatch, self.redis, self.db = monkeypatch, redis, db or FakeDb()
        self.chain_ms: list = []
        self.trace: list = []                 # one line per pair assessment: why the detector answered what
        self._t = 0.0
        real = detector.assess_conflict

        def traced(own_id, own, other_id, other, **kw):
            out = real(own_id, own, other_id, other, **kw)
            if out is not None:
                now = datetime.now(timezone.utc)
                self.trace.append({
                    "t": self._t, "own": own_id, "other": other_id, "risk": out.risk_level.value, "reason": out.reason,
                    "encounter": out.encounter, "relation": out.road_relation,
                    "lateral": None if out.lateral_separation_m is None else round(out.lateral_separation_m, 1),
                    "cpa_m": None if out.distance_at_closest_approach_m is None else round(out.distance_at_closest_approach_m, 1),
                    "ttc_s": None if out.time_to_closest_approach_s is None else round(out.time_to_closest_approach_s, 1),
                    "decel": out.required_decel_mps2, "status": out.status.value, "confidence": round(out.confidence, 2),
                    "other_age_s": round((now - other.generated_at).total_seconds(), 1),
                    "other_status": other.status.value,
                })
            return out
        monkeypatch.setattr(detector, "assess_conflict", traced)

    async def _chain(self, vid: str):
        started = _real.real_perf_counter()
        state = await road_state_service.compute_and_store(vid, self.db)
        traj = await trajectory_service.compute_and_store(vid, state)
        await collision_service.compute_and_store(vid, self.db, own_trajectory=traj)
        await alert_service.process_vehicle(vid, self.db)
        self.chain_ms.append((_real.real_perf_counter() - started) * 1000)

    async def _level(self, a: str, b: str) -> str:
        # an alert is pushed to both units the moment either one's ping reveals it: either list counts
        best = "SAFE"
        for unit in (a, b):
            for alert in await alert_service.get_alerts(unit):
                if alert.status == AlertLifecycleStatus.RESOLVED:
                    continue
                if {alert.vehicle_a_id, alert.vehicle_b_id} == {a, b} and RANK[alert.level.value] > RANK[best]:
                    best = alert.level.value
        return best

    async def run(self, roads: Sequence[Road], units: Sequence[Unit], duration_s: float,
                  pairs: Optional[Sequence[tuple]] = None, dt: float = 0.5, anonymous: bool = False) -> dict:
        """Drives the units for duration_s; returns {(a, b): PairResult} for `pairs` (default: all)."""
        self.monkeypatch.setattr(road_state_service.map_matching, "match_vehicle_to_road",
                                 sim_matcher(list(roads), anonymous))
        for u in units:
            u.prepare(duration_s)
        by_id = {u.id: u for u in units}
        ids = [u.id for u in units]
        pairs = list(pairs) if pairs is not None else [(a, b) for i, a in enumerate(ids) for b in ids[i + 1:]]
        log = {p: {"t": [], "d": [], "lvl": [], "impact": None} for p in pairs}
        fine = max(1, int(round(dt / 0.02)))             # the true distance is followed every 20 ms
        t0 = datetime(2026, 6, 1, 9, 0, 0, tzinfo=timezone.utc)      # a weekday morning: no night factor
        due = {u.id: u.first_ping_s for u in units}
        was_still: dict = {}
        with freeze_time(t0, real_asyncio=True) as clock:
            for step in range(int(duration_s / dt) + 1):
                t = step * dt
                self._t = t
                clock.move_to(t0 + timedelta(seconds=t))
                for u in units:
                    started = PHONE == "new" and was_still.get(u.id) and u.speed_at(t) >= 1.0 and t == int(t)
                    if t + 1e-9 < due[u.id] and not started:
                        continue
                    due[u.id] = t + u.interval(t)
                    was_still[u.id] = u.speed_at(t) < 1.0
                    if u.is_silent(t):
                        continue
                    p, v, h, acc = u.fix(t)
                    age = (t - u.fix_time(t)) if u.send_age else None
                    await vehicle_service.record_ping(self.db, u.id, VehicleType.private, p[0], p[1], v, h, None, acc, None,
                                                      **({"fix_age_s": age} if age is not None else {}))
                    await self._chain(u.id)
                for a, b in pairs:
                    rec = log[(a, b)]
                    rec["t"].append(t)
                    closest = float("inf")
                    for k in range(fine):
                        tt = t + k * dt / fine
                        d = geo.haversine_m(*by_id[a].true_pos(tt), *by_id[b].true_pos(tt))
                        closest = min(closest, d)
                        if d <= IMPACT_M and rec["impact"] is None:
                            rec["impact"] = tt
                    rec["d"].append(closest)
                    rec["lvl"].append(await self._level(a, b))
        return {p: self._summarise(p, log[p], by_id) for p in pairs}

    @staticmethod
    def _summarise(pair, rec, by_id) -> PairResult:
        a, b = pair
        ts, ds, lv = rec["t"], rec["d"], rec["lvl"]
        i_min = min(range(len(ds)), key=ds.__getitem__)
        impact = rec["impact"]
        first = {}
        for t, level in zip(ts, lv):
            for name in ORDER[1:]:
                if RANK[level] >= RANK[name] and name not in first:
                    first[name] = t
        changes = sum(1 for x, y in zip(lv, lv[1:]) if x != y)
        warn = first.get("WARNING")
        lead = (impact - warn) if (impact is not None and warn is not None) else None
        brake = None
        if impact is not None and warn is not None and warn < impact:
            # the faster unit, from the first WARNING: room to the meeting point, less the reaction
            ua, ub = by_id[a], by_id[b]
            u = ua if ua.speed_at(warn) >= ub.speed_at(warn) else ub
            v = u.speed_at(warn)
            room = geo.haversine_m(*u.true_pos(warn), *u.true_pos(impact)) - v * REACTION_S
            brake = float("inf") if room <= 0.5 else v * v / (2.0 * room)
        # alert still shown while the true distance grows again (after the closest moment)
        after = sum((ts[1] - ts[0]) for t, level in zip(ts, lv) if t > ts[i_min] + 1.0 and RANK[level] >= RANK["WARNING"])
        at_impact = next((level for t, level in zip(reversed(ts), reversed(lv)) if t <= impact), None) if impact is not None else None
        return PairResult(a, b, ts, ds, lv, impact, ds[i_min], ts[i_min], first, lead, brake, changes,
                          max(lv, key=RANK.__getitem__), at_impact, after)
