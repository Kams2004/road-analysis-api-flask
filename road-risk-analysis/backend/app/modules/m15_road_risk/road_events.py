"""
Road events of one journey video, from the positions / speeds read on its overlay every second
(job track points) and, when the video file is there, its frames:

1. clean     points sorted by video time; misread positions dropped (a jump faster than the truck
             can drive, a spike off the path); the journey cut where the reading stops > GAP_S
             or jumps > GAP_M (tunnel, unreadable overlay)
2. snap      each piece snapped onto the road network (OSRM /match, ≤ 100 points per request,
             overlapping chunks) → the road line actually driven + the junction turns (manoeuvres,
             not bends); when the routing service is unavailable, the smoothed positions are used
3. events    on each line (geometry.py rules):
               bend               radius < 250 m: start / apex / end positions and video times,
                                  radius, angle, left / right, entry speed (median over the 150 m
                                  before), lowest speed in the bend, sideways acceleration v² ÷ R
               series             ≥ 3 alternating bends
               bridge_after_bend  a bridge (OpenStreetMap extract) starting ≤ 100 m after a bend
                                  of radius < 200 m, in the direction driven; not the bridge of an
                                  interchange (a ramp, or a short bridge over another road)
               view               one point every `view_every_km` (section pictures)
4. frames    approach / middle / exit pictures of each event, one picture per view (grab_frames)

Pure functions; road_service.py stores the events and merges them into places.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Awaitable, Callable, Dict, List, Optional, Sequence, Tuple

import numpy as np

from app.modules.m15_road_risk import geometry as G

LatLon = Tuple[float, float]
R_EARTH = 6_371_000.0
MAX_SPEED_KMH = 150.0
GAP_S = 15.0
GAP_M = 600.0
SPIKE_M = 60.0
CHUNK = 90                    # positions per /match request (server limit 100)
OVERLAP = 15
MATCH_RADIUS_M = 25.0
ENTRY_WINDOW_M = 150.0
APPROACH_M = 80.0             # approach picture: this far before the event
BRIDGE_APPROACH_M = 40.0
MERGE_SAME_JOB_M = 40.0       # overlapping chunks report the same bend twice
MAX_LATERAL_G = 0.6           # above this at the measured speed: a matching / reading error, not a road
MAX_DEFLECTION_DEG = 150.0    # a U-turn (turning round, or snapped onto the other carriageway)
HIGH_LATERAL_G = 0.3          # bend taken fast: close to a loaded tanker's roll-over threshold
STILL_M = 3.0                 # truck standing still: positions this close, at …
STILL_KMH = 3.0               # … this speed or less, are one position (their jitter is not a road)
FILL_MAX_WAYPOINTS = 25       # routing a gap of the matching: at most this many raw positions as via points
FILL_MAX_DETOUR = 1.5         # a routed gap longer than this × the positions' own length is a wrong road
PATH_BEFORE_M = 90.0          # the trace kept with an event (map): this much road before (approach picture: 80 m) …
PATH_AFTER_M = 40.0           # … and after it
PATH_STEP_M = 5.0             # … one point every this many metres at most
ANCHOR_RADIUS_M = 60.0        # a position is placed on the part of the line built for it, within this
ROAD_BEFORE_M = 100.0         # road check of a bend: the mapped road from this far before it …
ROAD_AFTER_M = 50.0           # … to this far after it
ROAD_APEX_M = 60.0            # the road's bend must be this close to the one measured on the track
ROAD_MAX_DETOUR = 1.6         # a routed road longer than this × the track: not the road driven
ROAD_MAX_SNAP_M = 30.0        # track this far from any mapped road: not on the map
ROAD_BEARING_DEG = 45         # the road check snaps each point onto a road going the truck's way (± this)
OFFMAP_MAX_DEFLECTION_DEG = 90.0   # not on a mapped road and turning more than this: a manoeuvre
OFFMAP_MIN_KMH = 15.0              # … or slower than this inside it: a manoeuvre or drifting positions
NO_ROAD_CODES = {"NoSegment", "NoRoute"}  # the routing service's answer: no road there going the truck's way


@dataclass
class TrackPoint:
    s: float                  # video time (s)
    lat: float
    lon: float
    speed: Optional[float] = None
    at: Optional[datetime] = None


@dataclass
class Line:
    """A road line driven (snapped or raw) with the video time and speed along it."""
    points: List[LatLon]
    along: np.ndarray                        # metres along `points` of each track point used
    times: np.ndarray                        # their video times
    speeds: np.ndarray                       # their speeds (nan when unknown)
    ats: List[Optional[datetime]]
    turns_m: List[float] = field(default_factory=list)
    matched: str = "osrm"


@dataclass
class Event:
    kind: str
    heading: float
    apex: LatLon
    start: LatLon
    end: LatLon
    start_s: Optional[float]
    apex_s: Optional[float]
    end_s: Optional[float]
    at: Optional[datetime]
    length_m: float
    measures: Dict[str, object]
    shots: List[Tuple[str, float]]           # (role, video time) of the pictures to take
    matched: str
    frames: List[dict] = field(default_factory=list)


def _dist(a: LatLon, b: LatLon) -> float:
    la1, la2 = math.radians(a[0]), math.radians(b[0])
    dx = math.radians(b[1] - a[1]) * math.cos((la1 + la2) / 2)
    return math.hypot(dx, la2 - la1) * R_EARTH


def _bearing(a: LatLon, b: LatLon) -> float:
    la1, la2 = math.radians(a[0]), math.radians(b[0])
    dl = math.radians(b[1] - a[1])
    y = math.sin(dl) * math.cos(la2)
    x = math.cos(la1) * math.sin(la2) - math.sin(la1) * math.cos(la2) * math.cos(dl)
    return (math.degrees(math.atan2(y, x)) + 360) % 360


# ── 1. clean ────────────────────────────────────────────────────────────────────────────────

def clean(points: Sequence[TrackPoint]) -> List[List[TrackPoint]]:
    pts = sorted((p for p in points if p.lat is not None and p.lon is not None
                  and -90 <= p.lat <= 90 and -180 <= p.lon <= 180 and (p.lat, p.lon) != (0.0, 0.0)),
                 key=lambda p: p.s)
    # a spike: far from both neighbours that are close to each other
    keep = []
    for i, p in enumerate(pts):
        if 0 < i < len(pts) - 1:
            a, b = pts[i - 1], pts[i + 1]
            pa, pb, ab = _dist((a.lat, a.lon), (p.lat, p.lon)), _dist((p.lat, p.lon), (b.lat, b.lon)), \
                _dist((a.lat, a.lon), (b.lat, b.lon))
            if pa > SPIKE_M and pb > SPIKE_M and ab < 0.5 * min(pa, pb):
                continue
        keep.append(p)
    pieces: List[List[TrackPoint]] = []
    cur: List[TrackPoint] = []
    still_s: Optional[float] = None                     # last position dropped as standing still
    for p in keep:
        if cur:
            q = cur[-1]
            dt = p.s - q.s
            d = _dist((q.lat, q.lon), (p.lat, p.lon))
            if dt <= 0:
                continue
            if d / dt * 3.6 > MAX_SPEED_KMH and d > 30:      # misread position: skip it
                continue
            if d < STILL_M and (p.speed is None or p.speed <= STILL_KMH):   # standing still: same position
                still_s = p.s
                continue
            # a stop is not a hole in the reading: the time gap counts from the last position at the stop
            gap_s = p.s - max(q.s, still_s) if still_s is not None else dt
            still_s = None
            if gap_s > GAP_S or d > GAP_M:
                if len(cur) >= 5:
                    pieces.append(cur)
                cur = []
        cur.append(p)
    if len(cur) >= 5:
        pieces.append(cur)
    return pieces


# ── 2. snap ─────────────────────────────────────────────────────────────────────────────────

MatchFn = Callable[[List[LatLon], List[int]], Awaitable[Optional[dict]]]
RouteFn = Callable[..., Awaitable[Optional[dict]]]     # (points, bearings=None) → OSRM /route answer


def _project(line: Sequence[LatLon], pts: Sequence[LatLon], radius: float = 40.0) -> List[Optional[float]]:
    from app.modules.m15_road_risk.osm_index import RouteLine
    rl = RouteLine(line, 5.0)
    out: List[Optional[float]] = []
    for la, lo in pts:
        h = rl.nearest(la, lo, radius)
        out.append(h[0] if h else None)
    return out


def _monotone(along: List[Optional[float]], times: List[float], speeds, ats):
    """Keep the track points placed on the line in increasing order (a truck does not go back)."""
    a, t, v, w = [], [], [], []
    last = -1.0
    for m, s, sp, at in zip(along, times, speeds, ats):
        if m is None or m < last:
            continue
        a.append(m), t.append(s), v.append(np.nan if sp is None else sp), w.append(at)
        last = m
    return np.asarray(a), np.asarray(t), np.asarray(v, dtype=float), w


def raw_line(piece: Sequence[TrackPoint]) -> Optional[Line]:
    """The positions themselves, lightly smoothed (routing service unavailable)."""
    if len(piece) < 5:
        return None
    lat = np.convolve([p.lat for p in piece], np.ones(3) / 3, mode="same")
    lon = np.convolve([p.lon for p in piece], np.ones(3) / 3, mode="same")
    lat[0], lon[0], lat[-1], lon[-1] = piece[0].lat, piece[0].lon, piece[-1].lat, piece[-1].lon
    pts = list(zip(lat.tolist(), lon.tolist()))
    along = [0.0]
    for a, b in zip(pts, pts[1:]):
        along.append(along[-1] + _dist(a, b))
    return Line(pts, np.asarray(along), np.asarray([p.s for p in piece]),
                np.asarray([np.nan if p.speed is None else p.speed for p in piece], dtype=float),
                [p.at for p in piece], [], "gps")


async def _fill_gaps(piece: Sequence[TrackPoint], pair: Dict[int, List[LatLon]],
                     route: RouteFn) -> Dict[int, Tuple[int, List[LatLon]]]:
    """Positions the matching could not place: the road between the matched positions on either side,
    routed through the raw positions in between (snapped to their nearest road). Without it the line
    jumps from the road to each raw position (often 10–20 m off) and back, and those zigzags read as
    bends on a straight road. A routed gap much longer than the positions' own path took another road:
    it is not used. Returns gap start k0 → (k1, road geometry from position k0 to k1)."""
    n = len(piece)
    out: Dict[int, Tuple[int, List[LatLon]]] = {}
    k = 1
    while k < n - 1:
        if k in pair or (k - 1) not in pair:
            k += 1
            continue
        k1 = k
        while k1 < n - 1 and k1 not in pair:
            k1 += 1
        if k1 >= n - 1:                                   # no matched position after the gap
            break
        a, b = pair[k - 1][-1], pair[k1][0]
        inner = [(p.lat, p.lon) for p in piece[k + 1:k1]]
        own = sum(_dist(x, y) for x, y in zip([a] + inner, inner + [b]))
        if len(inner) > FILL_MAX_WAYPOINTS:
            step = len(inner) / FILL_MAX_WAYPOINTS
            inner = [inner[int(i * step)] for i in range(FILL_MAX_WAYPOINTS)]
        try:
            data = await route([a] + inner + [b])
        except Exception:
            data = None
        r = (data or {}).get("routes") or []
        if data and data.get("code") == "Ok" and r:
            geom = [(la, lo) for lo, la in (r[0].get("geometry") or {}).get("coordinates", [])]
            if len(geom) >= 2 and float(r[0].get("distance") or 0) <= FILL_MAX_DETOUR * own + 30:
                out[k] = (k1, geom)
        k = k1 + 1
    return out


async def snap(piece: Sequence[TrackPoint], match: Optional[MatchFn],
               route: Optional[RouteFn] = None) -> List[Line]:
    """The road driven during a piece, as ONE continuous line: the piece is matched in chunks of
    CHUNK positions (overlapping by OVERLAP); between two consecutive positions the road geometry
    of the matching is used, or a straight segment where the routing service could not match them.
    Junction turns (manoeuvres) are kept to tell them from bends."""
    if match is None:
        ln = raw_line(piece)
        return [ln] if ln else []
    n = len(piece)
    pair: Dict[int, List[LatLon]] = {}               # i → road geometry from position i to i + 1
    turns: List[LatLon] = []
    i = 0
    while i < n - 1:
        chunk = list(piece[i:i + CHUNK])
        if len(chunk) < 2:
            break
        ts, prev = [], -1
        for p in chunk:                                  # OSRM wants strictly increasing timestamps
            t = max(int(round(p.s)), prev + 1)
            ts.append(t)
            prev = t
        try:
            data = await match([(p.lat, p.lon) for p in chunk], ts)
        except Exception:
            data = None
        if data and data.get("code") == "Ok":
            for k, geom in _pairs_from_match(data).items():
                pair.setdefault(i + k, geom)
            turns += _turns_of(data)
        if i + CHUNK >= n:
            break
        i += CHUNK - OVERLAP
    if not pair:
        ln = raw_line(piece)
        return [ln] if ln else []
    fill = await _fill_gaps(piece, pair, route) if route is not None else {}
    pts: List[LatLon] = []
    along, times, speeds, ats = [], [], [], []
    matched = 0
    total = 0.0
    skip_to = -1
    idx: List[int] = []                                  # index in pts where each position's step starts
    gaps: List[Tuple[int, int]] = []                     # routed gaps (k0, k1)
    for k in range(n):
        p = piece[k]
        if k == 0:
            pts.append((p.lat, p.lon))
        idx.append(len(pts) - 1)
        along.append(total)
        times.append(p.s)
        speeds.append(np.nan if p.speed is None else p.speed)
        ats.append(p.at)
        if k == n - 1:
            break
        if k < skip_to:                                  # inside a routed gap
            continue
        if k in fill:
            skip_to, geom = fill[k]
            gaps.append((k, skip_to))
            matched += skip_to - k
            seg = geom[1:] if pts and _dist(pts[-1], geom[0]) < 1.0 else geom
        elif pair.get(k):
            geom = pair[k]
            matched += 1
            seg = geom[1:] if pts and _dist(pts[-1], geom[0]) < 1.0 else geom
        else:
            seg = [(piece[k + 1].lat, piece[k + 1].lon)]
        for q in seg:
            total += _dist(pts[-1], q)
            pts.append(q)
    # the snapped geometry starts at the snapped position: re-anchor the distances on the line — near
    # where each position falls in the order of the drive only: where the line passes close to itself
    # (a loop, a road driven twice), the nearest point can be hundreds of metres further on, and all the
    # video between would then share one moment (same picture for approach, middle and exit; false bends)
    cum = _cum(pts)
    lo = [idx[k - 1] if k > 0 else 0 for k in range(n)]
    hi = [idx[k + 1] if k < n - 1 else len(pts) - 1 for k in range(n)]
    for k0, k1 in gaps:                                  # inside a routed gap: anywhere on that stretch
        for k in range(k0 + 1, k1):
            lo[k], hi[k] = idx[k0], idx[k1]
    along = [_local_along(pts, cum, lo[k], hi[k], (piece[k].lat, piece[k].lon), along[k]) for k in range(n)]
    a, t, v, w = _monotone(along, times, [None if np.isnan(x) else x for x in speeds], ats)
    if len(a) < 3:
        return []
    turns_m = [x for x in _project(pts, turns, 30.0) if x is not None]
    kind = "osrm" if matched >= 0.9 * (n - 1) else "mixed"
    return [Line(pts, a, t, v, w, turns_m, kind)]


def _local_along(pts: Sequence[LatLon], cum: np.ndarray, lo: int, hi: int, p: LatLon, fallback: float,
                 radius: float = ANCHOR_RADIUS_M) -> float:
    """Distance along the line of the point nearest to `p`, looked for on pts[lo..hi] only (the part of
    the line built between the position's neighbours); `fallback` when none is within `radius`."""
    hi = min(hi, len(pts) - 1)
    if hi <= lo:
        return float(cum[lo]) if _dist(pts[lo], p) <= radius else fallback
    k = math.cos(math.radians(p[0]))
    best, best_d = fallback, radius
    for j in range(lo, hi):
        a, b = pts[j], pts[j + 1]
        ax, ay = (a[1] - p[1]) * k, a[0] - p[0]
        bx, by = (b[1] - p[1]) * k, b[0] - p[0]
        dx, dy = bx - ax, by - ay
        L2 = dx * dx + dy * dy
        f = 0.0 if L2 == 0 else min(1.0, max(0.0, -(ax * dx + ay * dy) / L2))
        d = math.hypot(ax + f * dx, ay + f * dy) * math.pi / 180 * R_EARTH
        if d < best_d:
            best_d, best = d, float(cum[j] + f * (cum[j + 1] - cum[j]))
    return best


def _sub(coords: List[LatLon], cum: np.ndarray, a: float, b: float) -> List[LatLon]:
    """The polyline between two distances along it."""
    out = [_point_at(coords, cum, a)]
    out += [coords[j] for j in range(len(coords)) if a < cum[j] < b]
    out.append(_point_at(coords, cum, b))
    return out


def _pairs_from_match(data: dict) -> Dict[int, List[LatLon]]:
    """Chunk index k → road geometry from position k to k + 1 (both matched in the same matching)."""
    tps = data.get("tracepoints") or []
    out: Dict[int, List[LatLon]] = {}
    for mi, m in enumerate(data.get("matchings") or []):
        coords = [(la, lo) for lo, la in (m.get("geometry") or {}).get("coordinates", [])]
        if len(coords) < 2:
            continue
        cum = _cum(coords)
        idx = [k for k, tp in enumerate(tps) if tp and tp.get("matchings_index") == mi]
        along = _project(coords, [(tps[k]["location"][1], tps[k]["location"][0]) for k in idx], 15.0)
        for (k1, a1), (k2, a2) in zip(zip(idx, along), list(zip(idx, along))[1:]):
            if k2 == k1 + 1 and a1 is not None and a2 is not None and a2 >= a1:
                out[k1] = _sub(coords, cum, a1, a2)
    return out


def _turns_of(data: dict) -> List[LatLon]:
    out: List[LatLon] = []
    for m in data.get("matchings") or []:
        for leg in m.get("legs") or []:
            for st in leg.get("steps") or []:
                man = st.get("maneuver") or {}
                typ, mod = man.get("type"), man.get("modifier") or ""
                if typ in TURN_TYPES or (typ in ("continue", "new name", "merge") and mod in (
                        "left", "right", "sharp left", "sharp right", "uturn")):
                    lo, la = man["location"]
                    out.append((la, lo))
    return out


TURN_TYPES = {"turn", "end of road", "fork", "on ramp", "off ramp", "roundabout", "rotary", "roundabout turn",
              "exit roundabout", "exit rotary"}


# ── 3. events ───────────────────────────────────────────────────────────────────────────────

def _cum(points: Sequence[LatLon]) -> np.ndarray:
    c = [0.0]
    for a, b in zip(points, points[1:]):
        c.append(c[-1] + _dist(a, b))
    return np.asarray(c)


def _point_at(points: Sequence[LatLon], cum: np.ndarray, m: float) -> LatLon:
    m = float(np.clip(m, 0, cum[-1]))
    k = int(np.searchsorted(cum, m))
    if k <= 0:
        return points[0]
    if k >= len(points):
        return points[-1]
    f = (m - cum[k - 1]) / max(cum[k] - cum[k - 1], 1e-9)
    a, b = points[k - 1], points[k]
    return (a[0] + f * (b[0] - a[0]), a[1] + f * (b[1] - a[1]))


class _Clock:
    """Video time, speed and recording time at a distance along a line."""

    def __init__(self, ln: Line):
        self.ln = ln

    def time(self, m: float) -> Optional[float]:
        a, t = self.ln.along, self.ln.times
        if len(a) < 2 or m < a[0] - 50 or m > a[-1] + 50:
            return None
        return float(np.interp(m, a, t))

    def at(self, m: float) -> Optional[datetime]:
        s = self.time(m)
        pairs = [(t, w) for t, w in zip(self.ln.times, self.ln.ats) if w is not None]
        if s is None or not pairs:
            return None
        t0, w0 = min(pairs, key=lambda x: abs(x[0] - s))
        return w0 + timedelta(seconds=s - t0)

    def speeds(self, a: float, b: float) -> np.ndarray:
        sel = (self.ln.along >= a) & (self.ln.along <= b)
        v = self.ln.speeds[sel]
        return v[~np.isnan(v)]

    def heading(self, m: float) -> float:
        pts, cum = self.ln.points, _cum(self.ln.points)
        return _bearing(_point_at(pts, cum, m - 15), _point_at(pts, cum, m + 15))


def _rounded(p: LatLon) -> List[float]:
    return [round(p[0], 6), round(p[1], 6)]


def trace(pts: Sequence[LatLon], cum: np.ndarray, a: float, b: float) -> List[List[float]]:
    """The line between two distances along it (clipped to the line), one point every PATH_STEP_M at most."""
    a, b = max(0.0, a), min(float(cum[-1]), b)
    if b <= a:
        return []
    raw = _sub(list(pts), cum, a, b)
    out = [raw[0]]
    for q in raw[1:-1]:
        if _dist(out[-1], q) >= PATH_STEP_M:
            out.append(q)
    out.append(raw[-1])
    return [_rounded(q) for q in out]


def _covered(ln: Line, a: float, b: float) -> bool:
    """The truck was really filmed over [a, b] (track points before and after)."""
    return len(ln.along) >= 2 and ln.along[0] <= a + 30 and ln.along[-1] >= b - 30


def bend_candidates(ln: Line) -> List[G.Bend]:
    """Bends measured on the line driven, before any check on the mapped road."""
    clock = _Clock(ln)
    out = []
    for b in G.find_bends(ln.points, ln.turns_m):
        if b.radius_m >= G.WINDING_RADIUS_M or not _covered(ln, b.start_m, b.end_m):
            continue
        if abs(b.deflection_deg) > MAX_DEFLECTION_DEG:
            continue
        v = clock.speeds(b.start_m, b.end_m)
        v_ref = float(np.min(v)) if len(v) else None
        if v_ref and (v_ref / 3.6) ** 2 / (max(b.radius_m, 1.0) * 9.81) > MAX_LATERAL_G:
            continue
        t0, t1 = clock.time(b.start_m), clock.time(b.end_m)
        if t0 is None or t1 is None or t1 <= t0 or (b.end_m - b.start_m) / (t1 - t0) * 3.6 > MAX_SPEED_KMH:
            continue                                     # the line and the video's clock disagree there
        out.append(b)
    return out


async def check_on_road(ln: Line, found: Sequence[G.Bend], route: RouteFn) -> Dict[int, Optional[dict]]:
    """Each bend measured on the track, checked on the mapped road (routing service) from ROAD_BEFORE_M
    before it to ROAD_AFTER_M after it. Returns index → None (routing unavailable: kept as measured),
    {"on_map": False} (track not on a mapped road: kept, flagged) or {"on_map": True, "road": the road's
    own bend, "line": the road}. A bend whose road does not turn there is left out (a reading error)."""
    pts, cum = ln.points, _cum(ln.points)
    clock = _Clock(ln)
    out: Dict[int, Optional[dict]] = {}
    for i, b in enumerate(found):
        a_m, z_m = max(0.0, b.start_m - ROAD_BEFORE_M), min(float(cum[-1]), b.end_m + ROAD_AFTER_M)
        way = [_point_at(pts, cum, a_m), _point_at(pts, cum, b.apex_m), _point_at(pts, cum, z_m)]
        # each point snapped onto a road going the truck's way: not a side street, not the other carriageway
        bearings = [round(clock.heading(m)) % 360 for m in (a_m, b.apex_m, z_m)]
        try:
            data = await route(way, bearings=bearings)
        except Exception:
            data = None
        r = (data or {}).get("routes") or []
        code = (data or {}).get("code")
        if not data or (code != "Ok" and code not in NO_ROAD_CODES) or (code == "Ok" and not r):
            out[i] = None                                 # routing unavailable: kept as measured
            continue
        line = [(la, lo) for lo, la in (r[0].get("geometry") or {}).get("coordinates", [])] if r else []
        snap = max((w.get("distance") or 0.0) for w in (data.get("waypoints") or [{}]))
        if (code in NO_ROAD_CODES or len(line) < 2 or snap > ROAD_MAX_SNAP_M
                or float(r[0].get("distance") or 0) > ROAD_MAX_DETOUR * (z_m - a_m) + 50):
            # not on a mapped road: a manoeuvre (turning round, into a depot or a station) or drifting
            # positions at walking pace are not road bends; driven at speed, it may be an unmapped road
            v = clock.speeds(b.start_m, b.end_m)
            slow = len(v) > 0 and float(np.min(v)) < OFFMAP_MIN_KMH
            if abs(b.deflection_deg) <= OFFMAP_MAX_DEFLECTION_DEG and not slow:
                out[i] = {"on_map": False}
            continue
        apex = _point_at(pts, cum, b.apex_m)
        near = [x for x in G.find_bends(line) if _dist(x.apex, apex) <= ROAD_APEX_M
                and (x.deflection_deg > 0) == (b.deflection_deg > 0)
                and abs(x.deflection_deg) <= MAX_DEFLECTION_DEG]       # a loop of the route is not the bend
        if near:
            out[i] = {"on_map": True, "road": min(near, key=lambda x: _dist(x.apex, apex)), "line": line}
        # else: the mapped road does not turn there — left out
    return out


def _on_road(ln: Line, b: G.Bend, info: Optional[dict]) -> Tuple[G.Bend, dict]:
    """A bend re-measured on the mapped road (angle, radius, start / apex / end), its times and speeds
    still read on the track; the road itself is its trace on the map."""
    if info is None:
        return b, {"on_map": None}
    if not info.get("on_map"):
        return b, {"on_map": False}
    rb, line = info["road"], info["line"]
    rc = _cum(line)
    pos = [_point_at(line, rc, m) for m in (rb.start_m, rb.apex_m, rb.end_m)]
    al = _project(ln.points, pos, 60.0)
    # a spot the truck passed (or stood at) several times can project onto another moment of the video:
    # only the stretch of the track around the bend measured on it counts
    lo, hi = b.start_m - ROAD_BEFORE_M - 50, b.end_m + ROAD_AFTER_M + 100
    if any(x is None or not (lo <= x <= hi) for x in al) or not (al[0] <= al[1] <= al[2]):
        al = [b.start_m, b.apex_m, b.end_m]
    nb = G.Bend(al[0], al[2], al[1], rb.deflection_deg, rb.radius_m, rb.min_radius_m, pos[1])
    return nb, {"on_map": True, "path": trace(line, rc, rb.start_m - PATH_BEFORE_M, rb.end_m + PATH_AFTER_M)}


def events_of_line(ln: Line, osm=None, *, bends: bool = True, series: bool = True, bridges: bool = True,
                   views: bool = False, view_every_m: float = 1000.0, view_offset_m: float = 0.0,
                   checked: Optional[Dict[int, Optional[dict]]] = None) -> List[Event]:
    pts = ln.points
    cum = _cum(pts)
    clock = _Clock(ln)
    out: List[Event] = []

    def speed_info(a, b):
        entry = clock.speeds(a - ENTRY_WINDOW_M, a)
        inside = clock.speeds(a, b)
        return (float(np.median(entry)) if len(entry) else None, float(np.min(inside)) if len(inside) else None)

    def lateral(b):
        v_in, v_min = speed_info(b.start_m, b.end_m)
        v = v_min if v_min is not None else v_in
        return v_in, v_min, ((v / 3.6) ** 2 / (max(b.radius_m, 1.0) * 9.81) if v else None)

    found = bend_candidates(ln)
    meta: Dict[int, dict] = {}
    if checked is not None:                       # checked on the mapped road: dropped, re-measured or flagged
        kept = []
        for i, b in enumerate(found):
            if i in checked:
                nb, m = _on_road(ln, b, checked[i])
                kept.append(nb)
                meta[id(nb)] = m
        found = kept

    def ev(kind, a, apex, b, measures, shots, path=None):
        """`shots`: (role, metres along the line) of the pictures to take."""
        timed = [(r, clock.time(m), m) for r, m in shots]
        timed = [(r, t, m) for r, t, m in timed if t is not None]
        if kind != "view":
            # the road of the event with some road before and after it, and where each picture is (map)
            measures["path"] = path or trace(pts, cum, a - PATH_BEFORE_M, b + PATH_AFTER_M)
            measures["shots"] = {r: _rounded(_point_at(pts, cum, m)) for r, _, m in timed}
        return Event(kind, round(clock.heading(apex), 1), _point_at(pts, cum, apex), _point_at(pts, cum, a),
                     _point_at(pts, cum, b), clock.time(a), clock.time(apex), clock.time(b), clock.at(apex),
                     round(b - a, 1), measures, [(r, t) for r, t, _ in timed], ln.matched)

    if bends:
        for b in found:
            v_in, v_min, lat_g = lateral(b)
            m = meta.get(id(b), {})
            out.append(ev("bend", b.start_m, b.apex_m, b.end_m, {
                "on_map": m.get("on_map"),
                "radius_m": round(b.radius_m), "min_radius_m": round(b.min_radius_m),
                "deflection_deg": round(abs(b.deflection_deg), 1), "direction": b.direction,
                "sharp": b.sharp, "class": b.radius_class,
                "entry_kmh": round(v_in, 1) if v_in is not None else None,
                "min_kmh": round(v_min, 1) if v_min is not None else None,
                "lateral_g": round(lat_g, 3) if lat_g is not None else None,
                "fast": bool(lat_g is not None and lat_g >= HIGH_LATERAL_G),
            }, [("approach", b.start_m - APPROACH_M), ("middle", b.apex_m), ("exit", b.end_m)], m.get("path")))
    if series:
        for sr in G.find_series(found):
            mid = (sr.start_m + sr.end_m) / 2
            v_in, v_min = speed_info(sr.start_m, sr.end_m)
            out.append(ev("series", sr.start_m, mid, sr.end_m, {
                "bends": len(sr.bends), "first": sr.bends[0].direction,
                "min_radius_m": round(min(x.radius_m for x in sr.bends)),
                "entry_kmh": round(v_in, 1) if v_in is not None else None,
                "min_kmh": round(v_min, 1) if v_min is not None else None,
            }, [("approach", sr.start_m - APPROACH_M), ("middle", mid), ("exit", sr.end_m)]))
    if bridges and osm is not None and found:
        from app.modules.m15_road_risk.analysis import BRIDGE_AFTER_BEND_M, BRIDGE_BEND_RADIUS_M
        from app.modules.m15_road_risk.osm_index import RouteLine, is_flyover
        rl = RouteLine(pts, 10.0)
        along, way = osm.match(rl)
        for f in osm.structures(rl, {int(w) for w in way if w >= 0}):
            if f.kind != "bridge" or is_flyover(f):         # an interchange is not a bridge after a bend
                continue
            before = [x for x in found if f.along_m - BRIDGE_AFTER_BEND_M <= x.end_m <= f.along_m + 10
                      and x.radius_m < BRIDGE_BEND_RADIUS_M]
            if not before or not _covered(ln, before[-1].start_m, f.end_m or f.along_m):
                continue
            x = before[-1]
            v_in, v_min = speed_info(x.start_m, f.along_m)
            out.append(ev("bridge_after_bend", x.start_m, f.along_m, f.end_m or f.along_m, {
                "gap_m": round(max(0.0, f.along_m - x.end_m)), "bend_radius_m": round(x.radius_m),
                "bend_direction": x.direction, "bridge_length_m": round((f.end_m or f.along_m) - f.along_m),
                "bridge_name": f.name, "bridge_lanes": f.info.get("lanes"), "bridge_width": f.info.get("width"),
                "entry_kmh": round(v_in, 1) if v_in is not None else None,
                "min_kmh": round(v_min, 1) if v_min is not None else None,
            }, [("approach", x.apex_m), ("bridge", f.along_m - BRIDGE_APPROACH_M),
                ("exit", (f.end_m or f.along_m) + 10)]))
    if views and len(ln.along) >= 2:
        m = view_offset_m
        while m <= ln.along[-1]:
            if m >= ln.along[0]:
                out.append(ev("view", m, m, m, {}, [("view", m)]))
            m += view_every_m
    return out


def dedupe(events: List[Event]) -> List[Event]:
    """Overlapping chunks report the same event twice: keep the first."""
    out: List[Event] = []
    for e in events:
        if e.kind != "view" and any(o.kind == e.kind and _dist(o.apex, e.apex) <= MERGE_SAME_JOB_M
                                    and abs((o.heading - e.heading + 180) % 360 - 180) <= 60 for o in out):
            continue
        out.append(e)
    return out


async def detect(points: Sequence[TrackPoint], match: Optional[MatchFn], osm=None, route: Optional[RouteFn] = None,
                 **opts) -> Tuple[List[Event], str]:
    """All events of a video (pictures not taken yet) and how its path was obtained."""
    events: List[Event] = []
    matched = set()
    view_every = float(opts.pop("view_every_m", 1000.0))
    driven = 0.0
    for piece in clean(points):
        for ln in await snap(piece, match, route):
            matched.add(ln.matched)
            # views every `view_every` metres of the whole journey, not of each piece
            offset = (view_every - driven % view_every) % view_every
            checked = await check_on_road(ln, bend_candidates(ln), route) if route is not None else None
            events += events_of_line(ln, osm, view_every_m=view_every, view_offset_m=offset, checked=checked, **opts)
            driven += float(_cum(ln.points)[-1])
    return dedupe(events), ("osrm" if matched == {"osrm"} else "gps" if matched == {"gps"} else "mixed" if matched else "none")


# ── 4. frames ───────────────────────────────────────────────────────────────────────────────

def grab_frames(video_path: str, times: Sequence[float], max_width: int = 1280, quality: int = 82) -> Dict[float, bytes]:
    """JPEG of the frame at each video time (seconds); unreadable times are left out."""
    import cv2
    out: Dict[float, bytes] = {}
    cap = cv2.VideoCapture(video_path)
    try:
        if not cap.isOpened():
            return out
        for s in sorted(set(round(float(t), 2) for t in times if t is not None and t >= 0)):
            cap.set(cv2.CAP_PROP_POS_MSEC, s * 1000.0)
            ok, frame = cap.read()
            if not ok or frame is None:
                continue
            h, w = frame.shape[:2]
            if w > max_width:
                frame = cv2.resize(frame, (max_width, int(h * max_width / w)), interpolation=cv2.INTER_AREA)
            ok, buf = cv2.imencode(".jpg", frame, [cv2.IMWRITE_JPEG_QUALITY, quality])
            if ok:
                out[s] = buf.tobytes()
    finally:
        cap.release()
    return out
