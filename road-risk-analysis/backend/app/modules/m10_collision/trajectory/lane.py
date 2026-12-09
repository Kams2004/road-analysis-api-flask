"""
Lane position of a vehicle from several fixes (pure, no I/O).

One GPS fix cannot tell a lane: its error is as large as the lane itself. The detector used to read
the lane separation of two vehicles from one fix each, so two vehicles simply meeting on a two-way
road looked, every other second, like a head-on. Here the offset from the centreline
(+ = right of the direction of travel) is the mean of the fixes of the last `lane_window_s` driven
in the same direction (each fix is measured against the road it was matched to: the map matcher
names a different segment at almost every fix, so the segment cannot be the test — a turn onto
another road changes the direction), with its standard error:

    error = max(spread of the fixes / √n,  lane_accuracy_floor × reported accuracy)

the second term being the part of a GPS error that consecutive fixes share and averaging cannot
remove. The spread of two or three fixes says little (they can agree by luck): it is pulled, with
the weight of PRIOR_FIXES fixes, toward the noise of this very phone — measured on the steps between
its consecutive fixes over the whole window (a change of lane does not disturb it) — or, with fewer
than NOISE_MIN_FIXES fixes, toward what the reported accuracy announces (accuracy / 2 per fix).

A change of lane restarts the mean, so an overtaking vehicle is seen in its new lane within a fix or
two instead of half a window later: a jump (the newest fixes agree with each other and not with the
older ones), or a steady drift across the window (the vehicle is moving over).
"""
from __future__ import annotations

import math
import statistics
from dataclasses import dataclass
from datetime import datetime
from typing import List, Optional, Sequence

from app.modules.m03_maps.osrm import geo

HEADING_TOLERANCE_DEG = 45.0
JUMP_M = 1.0                    # smallest step away from the newest fixes taken for a change of lane
DRIFT_M = 2.5                   # offset gained steadily across the window: the vehicle is changing lane
SLOW_PINGER_FIXES = 6           # a phone that pings every 3 s: the window stretches (3× at most) to this many fixes
PRIOR_FIXES = 2.0               # weight of the expected noise against the measured spread
NOISE_MIN_FIXES = 4             # fixes needed to measure the phone's own noise


@dataclass
class LaneSample:
    ts: datetime
    offset_m: Optional[float]
    bearing_deg: Optional[float]
    segment_id: Optional[str]
    accuracy_m: float
    latitude: float
    longitude: float
    speed_mps: float

    def dump(self) -> dict:
        return {"ts": self.ts.isoformat(), "off": self.offset_m, "brg": self.bearing_deg, "seg": self.segment_id,
                "acc": self.accuracy_m, "lat": self.latitude, "lon": self.longitude, "v": self.speed_mps}

    @staticmethod
    def load(d: dict) -> "LaneSample":
        return LaneSample(datetime.fromisoformat(d["ts"]), d.get("off"), d.get("brg"), d.get("seg"),
                          float(d.get("acc") or 0.0), float(d["lat"]), float(d["lon"]), float(d.get("v") or 0.0))


@dataclass
class LaneEstimate:
    offset_m: Optional[float]
    samples: int                 # 0: no fix precise enough — the lane is unknown
    error_m: Optional[float]


def estimate(samples: Sequence[LaneSample], window_s: float, max_accuracy_m: float, accuracy_floor: float) -> LaneEstimate:
    """`samples`: newest first, the first one being the current fix."""
    if not samples:
        return LaneEstimate(None, 0, None)
    now = samples[0]
    if now.offset_m is None or now.bearing_deg is None:
        return LaneEstimate(now.offset_m, 0, None)
    usable: List[LaneSample] = []
    for s in samples:
        age = (now.ts - s.ts).total_seconds()
        if age > window_s and (age > 3.0 * window_s or len(usable) >= SLOW_PINGER_FIXES):
            break
        if s.offset_m is None or s.bearing_deg is None:
            continue
        if geo.heading_diff_deg(s.bearing_deg, now.bearing_deg) > HEADING_TOLERANCE_DEG:
            continue                                   # the road was matched the other way round
        if s.accuracy_m > max_accuracy_m:
            continue
        usable.append(s)
    if not usable or usable[0] is not now:
        return LaneEstimate(now.offset_m, 0, None)     # the current fix itself is too imprecise

    # this phone's noise per fix, from the steps between consecutive fixes (robust to one big step)
    noise: Optional[float] = None
    if len(usable) >= NOISE_MIN_FIXES:
        steps = [a.offset_m - b.offset_m for a, b in zip(usable, usable[1:])]
        mid = statistics.median(steps)
        noise = 1.4826 * statistics.median(abs(x - mid) for x in steps) / math.sqrt(2.0)

    # change of lane: keep the newest run that stays together
    head = [s.offset_m for s in usable[:3]]
    base = statistics.median(head)
    spread = 1.4826 * statistics.median(abs(x - base) for x in head)
    # with a quiet GPS a fix 1 m away from the newest ones belongs to the lane the vehicle has left
    # (or to the move between the two); with a noisy one it is noise, and stays
    tolerance = max(JUMP_M, 2.5 * spread, 3.0 * (noise or 0.0))
    run: List[LaneSample] = []
    for s in usable:
        if abs(s.offset_m - base) <= tolerance:
            run.append(s)
        elif run:
            break                                      # the lane the vehicle was in before
        # else: the newest fix itself is the odd one out among the newest three — passed over
    if not run:
        run = [now]

    # moving over: the offsets drift one way, well beyond what their noise explains — only the two
    # newest fixes say where the vehicle is now
    if len(run) >= 4:
        xs = [(now.ts - s.ts).total_seconds() for s in run]
        ys = [s.offset_m for s in run]
        mx, my = sum(xs) / len(xs), sum(ys) / len(ys)
        sxx = sum((x - mx) ** 2 for x in xs)
        if sxx > 0:
            slope = sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / sxx
            resid = math.sqrt(sum((y - (my + slope * (x - mx))) ** 2 for x, y in zip(xs, ys)) / (len(xs) - 2))
            drift = abs(slope) * (max(xs) - min(xs))
            if drift >= DRIFT_M and drift >= 3.0 * resid:
                run = run[:2]

    n = len(run)
    mean = sum(s.offset_m for s in run) / n
    accuracy = sum(s.accuracy_m for s in run) / n
    prior = noise if noise is not None else accuracy / 2.0
    spread2 = statistics.variance([s.offset_m for s in run]) if n >= 2 else 0.0
    sigma = math.sqrt(((n - 1) * spread2 + PRIOR_FIXES * prior * prior) / (n - 1 + PRIOR_FIXES))
    return LaneEstimate(mean, n, max(sigma / math.sqrt(n), accuracy_floor * accuracy))


def stopped_position(samples: Sequence[LaneSample], window_s: float, stationary_speed_mps: float):
    """Mean position of the newest fixes while the vehicle has been standing (a stopped phone's GPS
    wanders by metres): (lat, lon), or None when the newest fix is moving."""
    if not samples or samples[0].speed_mps > stationary_speed_mps:
        return None
    still = []
    for s in samples:
        if (samples[0].ts - s.ts).total_seconds() > window_s or s.speed_mps > stationary_speed_mps:
            break
        still.append(s)
    return (sum(s.latitude for s in still) / len(still), sum(s.longitude for s in still) / len(still), len(still))
