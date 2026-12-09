"""
Position of a detection from the vehicle's own trajectory.

The position of a detection used to be the single GPS read of its frame, and when that frame gave
none, the median of the last five reads. Measured on production (2026-12-09, 18 730 detections
against the 368 717 fixes of their videos):

  - a read of the frame itself: 3 m from the trajectory at the frame's time (median), 11 m at the
    90th percentile — the overlay is read once per `osd.read_interval_s`, so the fix kept can be up
    to that old — but 0.3 % more than 50 m away, up to 1 km: one digit of the overlay misread
    (0.8 % of all fixes are such isolated jumps; the voter only refuses jumps over about 1 km);
  - the median of the last five reads ("interpolated"): 46 m away (median), 3.7 s of driving BEHIND
    the vehicle — it is the position of two or three reads ago, not an interpolation.

A detection is stored when its track ends, a few frames after its best sighting, so the fixes on
both sides of that frame are known by then. `position_at()` uses them:

  1. fixes that jump away from the line between their two neighbours (which agree with each other)
     are dropped — a misread digit;
  2. the position at the frame's time is interpolated between the nearest fix before and the nearest
     fix after, when both are within `max_side_s`.

Nothing on one of the two sides (start / end of the video, a long unreadable stretch): no answer,
the read of the frame is kept as it is. Left out of a fix removed from it, the trajectory gives that
fix back within 0.4 m (median), 6 m at the 90th percentile, 18 m at the 99th (55 587 fixes): the
overlay itself only changes once a second. `refine()` is what the processor calls. Pure code.
"""
from __future__ import annotations

import math
from typing import Optional, Sequence

Fix = tuple[float, float, float]             # video time (s), latitude, longitude

OUTLIER_M = 30.0            # a fix this far from the line between its neighbours is a misread
NEIGHBOURS_MAX_GAP_S = 6.0  # … when those neighbours are this close in time
MAX_SPEED_MPS = 50.0        # … and agree with each other (180 km/h between them at most)
MAX_SIDE_S = 4.0            # a fix is used up to this far before / after the frame


def distance_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    p = math.pi / 180
    a = (math.sin((lat2 - lat1) * p / 2) ** 2
         + math.cos(lat1 * p) * math.cos(lat2 * p) * math.sin((lon2 - lon1) * p / 2) ** 2)
    return 2 * 6_371_000 * math.asin(math.sqrt(a))


def _between(a: Fix, b: Fix, t: float) -> tuple[float, float]:
    w = (t - a[0]) / (b[0] - a[0]) if b[0] > a[0] else 0.0
    return a[1] + w * (b[1] - a[1]), a[2] + w * (b[2] - a[2])


def drop_jumps(fixes: Sequence[Fix], outlier_m: float = OUTLIER_M) -> list[Fix]:
    """The fixes without the isolated jumps: one that lies more than `outlier_m` from where its two
    neighbours put it, while those two are close in time and consistent with each other."""
    pts = sorted(fixes)
    keep: list[Fix] = []
    for i, p in enumerate(pts):
        if 0 < i < len(pts) - 1:
            a, b = pts[i - 1], pts[i + 1]
            dt = b[0] - a[0]
            if 0 < dt <= NEIGHBOURS_MAX_GAP_S and distance_m(a[1], a[2], b[1], b[2]) <= MAX_SPEED_MPS * dt:
                lat, lon = _between(a, b, p[0])
                if distance_m(p[1], p[2], lat, lon) > outlier_m:
                    continue
        keep.append(p)
    return keep


def position_at(fixes: Sequence[Fix], t: float, *, max_side_s: float = MAX_SIDE_S,
                outlier_m: float = OUTLIER_M) -> Optional[tuple[float, float]]:
    """(latitude, longitude) of the vehicle at video time `t` from the fixes around it, or None when
    the trajectory does not hold a fix on each side within `max_side_s`."""
    pts = drop_jumps(fixes, outlier_m)
    before = [p for p in pts if p[0] <= t and t - p[0] <= max_side_s]
    after = [p for p in pts if p[0] >= t and p[0] - t <= max_side_s]
    if not before or not after:
        return None
    a, b = before[-1], after[0]
    if distance_m(a[1], a[2], b[1], b[2]) > MAX_SPEED_MPS * max(b[0] - a[0], 1.0):
        return None                     # the two sides disagree: no trajectory to trust here
    lat, lon = _between(a, b, t)
    return round(lat, 6), round(lon, 6)


OCR, OCR_NEIGHBOUR = "ocr", "ocr_neighbour"          # LocationSource values of a position read on the video


def refine(lat: Optional[float], lon: Optional[float], interpolated: bool, source: Optional[str],
           fixes: Sequence[Fix], t: float) -> Optional[tuple[float, float, str]]:
    """What the trajectory says of a frame's position, as (latitude, longitude, source), or None to
    keep the frame's own read.

      - the frame has its own read and the trajectory agrees within `OUTLIER_M`: the trajectory's
        position at the frame's exact time, source unchanged (the read is at most one read interval
        old; this removes that delay);
      - the frame has no read of its own (it was given the median of earlier reads), or its read is
        a jump away from the trajectory: the trajectory's position, source `ocr_neighbour` — read
        on the frames around, as when the overlay is hidden on the frame itself.
    """
    pos = position_at(fixes, t)
    if pos is None:
        return None
    own = lat is not None and lon is not None and not interpolated
    if own and distance_m(lat, lon, pos[0], pos[1]) <= OUTLIER_M:
        return pos[0], pos[1], source or OCR
    return pos[0], pos[1], OCR_NEIGHBOUR
