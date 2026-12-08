"""
Bends from the route line (OSRM geometry = OpenStreetMap road nodes, accurate to a few metres).

The line is resampled every `STEP_M`; the heading change over a short window gives the curvature.
Consecutive points curving the same way (radius under `MAX_RADIUS_M`) form a bend:

  deflection   total heading change through the bend (degrees, + = to the right)
  radius_m     length ÷ |deflection in radians| (the mean radius); min_radius_m the tightest part
  direction    "left" / "right" for the driver travelling along the line

Turns made at a junction (leaving one road for another, from the OSRM manoeuvres) are not bends
and are dropped. A series (succession de virages) = ≥ `SERIES_MIN` bends of radius < `WINDING_RADIUS_M`
alternating left / right, each starting ≤ `SERIES_GAP_M` after the previous one ends.

ARR scales (annex 1): radius < 150 m tight, 150 – 250 m medium, > 250 m gentle; "virage serré à plus
de 50°".
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import List, Sequence, Tuple

import numpy as np

LatLon = Tuple[float, float]
R_EARTH = 6_371_000.0

STEP_M = 10.0
WINDOW = 2                      # ± samples for the curvature (40 m)
MAX_RADIUS_M = 400.0            # flatter than this: straight
MIN_DEFLECTION_DEG = 15.0       # smaller heading changes are not bends
WINDING_RADIUS_M = 250.0
TIGHT_RADIUS_M = 150.0
SHARP_RADIUS_M = 60.0           # "virage dangereux et très aigu" whatever its angle
SHARP_DEFLECTION_DEG = 50.0     # … or tighter than TIGHT_RADIUS_M and turning more than this
SERIES_MIN = 3
SERIES_GAP_M = 200.0
JUNCTION_TURN_M = 25.0          # a manoeuvre this close to a bend: a turn at a junction


@dataclass
class Bend:
    start_m: float
    end_m: float
    apex_m: float
    deflection_deg: float
    radius_m: float
    min_radius_m: float
    apex: LatLon = (0.0, 0.0)

    @property
    def direction(self) -> str:
        return "right" if self.deflection_deg > 0 else "left"

    @property
    def sharp(self) -> bool:
        return self.min_radius_m < SHARP_RADIUS_M or (
            abs(self.deflection_deg) >= SHARP_DEFLECTION_DEG and self.radius_m < TIGHT_RADIUS_M)

    @property
    def radius_class(self) -> str:
        r = self.radius_m
        return "tight" if r < TIGHT_RADIUS_M else "medium" if r < WINDING_RADIUS_M else "gentle"

    def as_dict(self) -> dict:
        return {"from_km": round(self.start_m / 1000, 3), "to_km": round(self.end_m / 1000, 3),
                "km": round(self.apex_m / 1000, 3), "latitude": round(self.apex[0], 6),
                "longitude": round(self.apex[1], 6), "direction": self.direction,
                "deflection_deg": round(abs(self.deflection_deg), 1), "radius_m": round(self.radius_m),
                "min_radius_m": round(self.min_radius_m), "class": self.radius_class, "sharp": self.sharp}


@dataclass
class Series:
    bends: List[Bend] = field(default_factory=list)

    @property
    def start_m(self) -> float:
        return self.bends[0].start_m

    @property
    def end_m(self) -> float:
        return self.bends[-1].end_m


def _xy(points: Sequence[LatLon]) -> np.ndarray:
    a = np.asarray(points, dtype=float)
    lat0 = math.radians(float(a[:, 0].mean()))
    return np.column_stack((np.radians(a[:, 1]) * math.cos(lat0) * R_EARTH, np.radians(a[:, 0]) * R_EARTH))


def resample(points: Sequence[LatLon], step: float = STEP_M) -> Tuple[np.ndarray, np.ndarray, np.ndarray]:
    """(along_m, lat, lon) every `step` metres along the line (local projection, fine for headings)."""
    a = np.asarray(points, dtype=float)
    keep = np.ones(len(a), bool)
    keep[1:] = np.any(np.diff(a, axis=0) != 0, axis=1)
    a = a[keep]
    if len(a) < 2:
        return np.zeros(1), a[:1, 0], a[:1, 1]
    # per-segment local scale (long routes cross several degrees of latitude)
    lat_r = np.radians(a[:, 0])
    dy = np.diff(lat_r) * R_EARTH
    dx = np.diff(np.radians(a[:, 1])) * np.cos((lat_r[1:] + lat_r[:-1]) / 2) * R_EARTH
    cum = np.concatenate(([0.0], np.cumsum(np.hypot(dx, dy))))
    s = np.arange(0.0, cum[-1], step)
    return s, np.interp(s, cum, a[:, 0]), np.interp(s, cum, a[:, 1])


def keep_shape(pts: Sequence[LatLon], tolerance_m: float) -> List[bool]:
    """Which points to keep so the line keeps the road's shape (Douglas–Peucker): a point is dropped only
    when the line without it stays within `tolerance_m` — a straight road keeps 2 points, a bend all the
    points it needs. (A point every N metres cut across bends: the line ran across the fields.)"""
    n = len(pts)
    keep = [True] * n
    if n < 3:
        return keep
    keep = [False] * n
    keep[0] = keep[-1] = True
    stack = [(0, n - 1)]
    while stack:
        i, j = stack.pop()
        if j <= i + 1:
            continue
        k = math.cos(math.radians(pts[i][0]))
        ax, ay = pts[i][1] * k, pts[i][0]
        bx, by = pts[j][1] * k, pts[j][0]
        dx, dy = bx - ax, by - ay
        l2 = dx * dx + dy * dy
        far, at = -1.0, -1
        for m in range(i + 1, j):
            px, py = pts[m][1] * k, pts[m][0]
            t = 0.0 if l2 == 0 else max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / l2))
            d = math.hypot(ax + t * dx - px, ay + t * dy - py)
            if d > far:
                far, at = d, m
        if far * math.pi / 180 * R_EARTH > tolerance_m:
            keep[at] = True
            stack.append((i, at))
            stack.append((at, j))
    return keep


def _headings(lat: np.ndarray, lon: np.ndarray) -> np.ndarray:
    lat_r = np.radians(lat)
    dy = np.diff(lat_r)
    dx = np.diff(np.radians(lon)) * np.cos((lat_r[1:] + lat_r[:-1]) / 2)
    return np.arctan2(dx, dy)                      # clockwise from north, radians


def _wrap(a: np.ndarray) -> np.ndarray:
    return (a + np.pi) % (2 * np.pi) - np.pi


def find_bends(points: Sequence[LatLon], junction_turns_m: Sequence[float] = (),
               step: float = STEP_M) -> List[Bend]:
    s, lat, lon = resample(points, step)
    if len(s) < 2 * WINDOW + 3:
        return []
    h = np.unwrap(_headings(lat, lon))             # heading of sample i → i+1
    n = len(h)
    k = np.zeros(n)
    k[WINDOW:n - WINDOW] = (h[2 * WINDOW:] - h[:n - 2 * WINDOW]) / (2 * WINDOW * step)   # rad / m
    curving = np.abs(k) > 1.0 / MAX_RADIUS_M
    sign = np.sign(k)
    bends: List[Bend] = []
    i = 0
    turns = sorted(junction_turns_m)
    while i < n:
        if not curving[i]:
            i += 1
            continue
        j = i
        while j + 1 < n and curving[j + 1] and sign[j + 1] == sign[i]:
            j += 1
        a, b = max(i - WINDOW, 0), min(j + WINDOW, n - 1)
        defl = float(h[b] - h[a])
        # the curvature window spreads the bend by WINDOW samples at each end: arc ≈ span − 2·WINDOW·step
        length = max((b - a) * step - 2 * WINDOW * step, step)
        if abs(math.degrees(defl)) >= MIN_DEFLECTION_DEG:
            start_m, end_m = float(s[a]), float(s[min(b + 1, len(s) - 1)])
            if not any(start_m - JUNCTION_TURN_M <= t <= end_m + JUNCTION_TURN_M for t in turns):
                kmax = float(np.max(np.abs(k[i:j + 1])))
                apex = i + int(np.argmax(np.abs(k[i:j + 1])))
                rmin = 1.0 / kmax if kmax > 0 else float("inf")
                bends.append(Bend(start_m, end_m, float(s[apex]), math.degrees(defl),
                                  max(length / abs(defl), rmin), rmin,
                                  (float(lat[apex]), float(lon[apex]))))
        i = j + 1
    return bends


def find_series(bends: Sequence[Bend]) -> List[Series]:
    """Runs of ≥ SERIES_MIN bends tighter than WINDING_RADIUS_M, alternating left / right."""
    out: List[Series] = []
    cur: List[Bend] = []
    for b in bends:
        if b.radius_m >= WINDING_RADIUS_M:
            if len(cur) >= SERIES_MIN:
                out.append(Series(cur))
            cur = []
            continue
        if cur and (b.start_m - cur[-1].end_m <= SERIES_GAP_M) and b.direction != cur[-1].direction:
            cur.append(b)
        else:
            if len(cur) >= SERIES_MIN:
                out.append(Series(cur))
            cur = [b]
    if len(cur) >= SERIES_MIN:
        out.append(Series(cur))
    return out
