"""
Units that travel together (pure, no I/O): several phones in one vehicle, or a vehicle that has
closed up to the one ahead and stays behind it.

Two such units are never more than a few metres apart, yet their fixes say otherwise every other
second: each GPS is off by its own metres, one phone's fix reaches the server a second after the
other's, one GPS gives nothing new for ten seconds. Read fix by fix, the one that seems to lag is
"catching up with the vehicle ahead" at the next fix — an emergency alert between two phones on the
same seat (field test of 2026-12-14: six of them in twenty minutes, all between three units of one
vehicle). One fix cannot tell; the last seconds can: the two units have been at the same place, at
the same speed, the same way.

  observation   the offset between the two units at one instant: a fix of one, and the position of
                the other at that very time, between its two fixes around it (never a fix compared
                with a position taken a second earlier or later — at 50 km/h that is 14 m).
  together      over the last seconds (at least `min_s`, MIN_OBS observations, both moving):
                  · the mean offset is within  gap_m + slack_s × speed   (the part of the offset a
                    difference in timing explains grows with the speed; slack_s is small when both
                    phones say how old their fixes are)
                  · four observations in five are within that plus the two GPS accuracies
                  · and the two do not move against each other, said one of two ways: the speeds
                    agree (mean difference ≤ SPEED_BIAS_MPS — a unit catching up, even slowly, is
                    faster on average — median difference ≤ SPEED_SPREAD_MPS, headings alike when
                    known), or the offset itself stays put over the period (its drift, fitted
                    through the observations, within DRIFT_SHARE of that distance) — the only
                    evidence from phones that send no speed, whose speed is read from their fixes
  stays so      until two observations in a row say otherwise — farther than twice that distance,
                or measured speeds apart by BREAK_SPEED_MPS (the one ahead braking hard) — or `hold_s` pass
                without any observation agreeing (a phone whose GPS pauses stays with its group
                meanwhile; a unit that leaves the vehicle is seen apart within two fixes).

What it costs: a vehicle that follows another within that distance (bumper to bumper in town, about
a second behind on the open road) is taken for its group and the slow closing-up between the two is
no longer announced; a hard braking ahead is, two fixes later (the speeds part).
"""
from __future__ import annotations

import math
import statistics
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import List, Optional, Sequence

from app.modules.m03_maps.osrm import geo

MAX_BRACKET_S = 4.0          # two fixes farther apart in time do not say where the unit was in between
WINDOW_S = 20.0              # observations older than this are not looked at
MIN_OBS = 4
NEAR_SHARE = 0.8
SPEED_BIAS_MPS = 0.8
SPEED_SPREAD_MPS = 2.0
HEADING_TOLERANCE_DEG = 45.0
HEADING_SHARE = 0.75
DRIFT_SHARE = 0.5
DRIFT_MIN_M = 5.0
BREAK_FACTOR = 2.0
BREAK_SPEED_MPS = 3.5
BREAK_AFTER = 2              # observations in a row
EXACT_SLACK_S = 0.3          # both phones say how old their fixes are


def _aware(t: datetime) -> datetime:
    return t if t.tzinfo else t.replace(tzinfo=timezone.utc)


@dataclass
class Fix:
    ts: datetime
    latitude: float
    longitude: float
    speed_mps: float
    bearing_deg: Optional[float] = None


@dataclass
class Observation:
    t: datetime
    dx: float                    # the second unit minus the first, metres east
    dy: float                    # metres north
    speed_a: float
    speed_b: float
    heading_diff: Optional[float]

    @property
    def gap(self) -> float:
        return math.hypot(self.dx, self.dy)


@dataclass
class State:
    since: datetime              # together since
    seen: datetime               # last observation that agreed
    last: datetime               # newest observation already counted
    far: int = 0                 # observations in a row that disagreed

    def dump(self) -> dict:
        return {"since": self.since.isoformat(), "seen": self.seen.isoformat(), "last": self.last.isoformat(), "far": self.far}

    @staticmethod
    def load(d: dict) -> "State":
        return State(datetime.fromisoformat(d["since"]), datetime.fromisoformat(d["seen"]),
                     datetime.fromisoformat(d["last"]), int(d.get("far") or 0))


def _at(fixes: Sequence[Fix], ts: datetime) -> Optional[Fix]:
    """Where a unit was at `ts`: between its two fixes around it. `fixes` oldest first."""
    for a, b in zip(fixes, fixes[1:]):
        if a.ts <= ts <= b.ts:
            span = (b.ts - a.ts).total_seconds()
            if span > MAX_BRACKET_S:
                return None
            f = (ts - a.ts).total_seconds() / span if span > 0 else 0.0
            bearing = b.bearing_deg if f >= 0.5 else a.bearing_deg
            return Fix(ts, a.latitude + (b.latitude - a.latitude) * f, a.longitude + (b.longitude - a.longitude) * f,
                       a.speed_mps + (b.speed_mps - a.speed_mps) * f, bearing if bearing is not None else (a.bearing_deg or b.bearing_deg))
    if fixes and fixes[-1].ts == ts:
        return fixes[-1]
    return None


def _clean(fixes: Sequence[Fix]) -> List[Fix]:
    by_ts = {}
    for f in fixes:
        by_ts[_aware(f.ts)] = Fix(_aware(f.ts), f.latitude, f.longitude, f.speed_mps, f.bearing_deg)
    return [by_ts[t] for t in sorted(by_ts)]


def observe(fixes_a: Sequence[Fix], fixes_b: Sequence[Fix]) -> List[Observation]:
    """Offsets between two units at the instants one of them was fixed and the other can be placed
    (between two of its fixes), oldest first. Any order in; fixes with the same time count once."""
    fa, fb = _clean(fixes_a), _clean(fixes_b)
    out = {}

    def add(a: Fix, b: Fix):
        dx, dy = geo.local_xy_m(b.latitude, b.longitude, a.latitude)
        ax, ay = geo.local_xy_m(a.latitude, a.longitude, a.latitude)
        diff = (geo.heading_diff_deg(a.bearing_deg, b.bearing_deg)
                if a.bearing_deg is not None and b.bearing_deg is not None else None)
        out[a.ts] = Observation(a.ts, dx - ax, dy - ay, a.speed_mps, b.speed_mps, diff)

    for b in fb:
        a = _at(fa, b.ts)
        if a is not None:
            add(a, b)
    for a in fa:
        if a.ts in out:
            continue
        b = _at(fb, a.ts)
        if b is not None:
            add(a, b)
    return [out[t] for t in sorted(out)]


def reach_m(speed_mps: float, gap_m: float, slack_s: float) -> float:
    """How far apart the fixes of two units riding together may be, at that speed."""
    return gap_m + slack_s * max(0.0, speed_mps)


def _drift_m(moving: Sequence[Observation]) -> float:
    """How far the offset moved over the observations: the slope of a straight fit through them
    (east and north apart), times the period."""
    t0 = moving[0].t
    xs = [(o.t - t0).total_seconds() for o in moving]
    mean_t = sum(xs) / len(xs)
    sxx = sum((x - mean_t) ** 2 for x in xs)
    if sxx <= 0:
        return float("inf")
    slope = []
    for values in ([o.dx for o in moving], [o.dy for o in moving]):
        mean_v = sum(values) / len(values)
        slope.append(sum((x - mean_t) * (v - mean_v) for x, v in zip(xs, values)) / sxx)
    return math.hypot(*slope) * (xs[-1] - xs[0])


def _enters(recent: Sequence[Observation], gap_m: float, slack_s: float, min_s: float,
            stationary_mps: float, accuracy_m: float, speeds_measured: bool) -> bool:
    moving = [o for o in recent if o.speed_a > stationary_mps and o.speed_b > stationary_mps]
    if len(moving) < MIN_OBS or (moving[-1].t - moving[0].t).total_seconds() < min_s:
        return False
    n = len(moving)
    speed = sum((o.speed_a + o.speed_b) / 2.0 for o in moving) / n
    tol = reach_m(speed, gap_m, slack_s)
    if math.hypot(sum(o.dx for o in moving) / n, sum(o.dy for o in moving) / n) > tol:
        return False
    if sum(o.gap <= tol + accuracy_m for o in moving) < NEAR_SHARE * n:
        return False
    if speeds_measured:
        diffs = [o.speed_a - o.speed_b for o in moving]
        known = [o.heading_diff for o in moving if o.heading_diff is not None]
        if (abs(sum(diffs) / n) <= SPEED_BIAS_MPS and statistics.median(abs(d) for d in diffs) <= SPEED_SPREAD_MPS
                and not (known and sum(d <= HEADING_TOLERANCE_DEG for d in known) < HEADING_SHARE * len(known))):
            return True
    return _drift_m(moving) <= max(DRIFT_MIN_M, DRIFT_SHARE * tol)


def update(state: Optional[State], observations: Sequence[Observation], now: datetime, *,
           gap_m: float, slack_s: float, min_s: float, hold_s: float,
           stationary_mps: float, accuracy_m: float, speeds_measured: bool = True) -> Optional[State]:
    """The pair's state after these observations (oldest first): a State while the two travel
    together, None otherwise. `accuracy_m`: the two GPS accuracies added. `speeds_measured`: both
    phones send their GPS speed (one read from the fixes is too rough to compare)."""
    if gap_m <= 0:
        return None
    now = _aware(now)
    recent = [o for o in observations if (now - o.t).total_seconds() <= WINDOW_S]

    if state is not None and (now - _aware(state.seen)).total_seconds() > hold_s:
        state = None
    if state is not None:
        seen, last, far = _aware(state.seen), _aware(state.last), state.far
        for o in recent:
            if o.t <= last:
                continue
            last = o.t
            speed = (o.speed_a + o.speed_b) / 2.0
            both_moving = o.speed_a > stationary_mps and o.speed_b > stationary_mps
            apart = (o.gap > BREAK_FACTOR * reach_m(speed, gap_m, slack_s) + accuracy_m
                     or (speeds_measured and both_moving and abs(o.speed_a - o.speed_b) >= BREAK_SPEED_MPS))
            far = far + 1 if apart else 0
            if far >= BREAK_AFTER:
                return None
            if not apart:
                seen = o.t
        return State(_aware(state.since), seen, last, far)

    if not recent or not _enters(recent, gap_m, slack_s, min_s, stationary_mps, accuracy_m, speeds_measured):
        return None
    return State(recent[-1].t, recent[-1].t, recent[-1].t, 0)
