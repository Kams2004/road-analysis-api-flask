"""
A route drawn on the road as Google's map shows it.

The platform's routes come from OpenStreetMap (OSRM). Its roads and Google's are drawn a few metres
apart: on the Google map the line of a route cut through the middle of roundabouts and junctions
(10 to 20 m off, up to 60 m at a few). `follow(key, line)` asks Google Routes for the same road and
gives the line back on Google's drawing of it.

  1. the line is cut in parts of ≤ CHUNK_M; each part is one request, held on the road by points of
     the line every VIA_M (no traffic asked: the cheapest request)
  2. `merge()` walks both lines together: an anchor every ANCHOR_M where Google's road is within
     NEAR_M and runs the same way; between two anchors Google's drawing is kept when it is as long as
     the platform's — around a roundabout, along a bend. Anywhere else (another road chosen, a road
     Google does not know) the platform's line stays as it was
  3. every point of the result carries its distance along the platform's line: sections, black spots
     and segments, placed by that distance, are cut from the new line at the same places

Only for an account on the Google map. Google lets positions of its routes be kept 30 days:
whoever stores a line drops it after KEEP_DAYS.
"""
from __future__ import annotations

import asyncio
import hashlib
import math
from collections import OrderedDict
from datetime import date
from typing import List, Sequence, Tuple

import numpy as np

from app.modules.m03_maps import google_maps

LatLon = Tuple[float, float]
Point = Tuple[float, float, float]         # lat, lon, metres along the platform's line

KEEP_DAYS = 29
CHUNK_M = 90_000.0
VIA_M = 10_000.0                # 8 points between the ends of a part at most (Google takes 10 at this price)
ANCHOR_M = 25.0
NEAR_M = 30.0                   # two drawings of the same road are closer than this
SAME_WAY_DEG = 40.0
GAP_MAX_M = 1_200.0             # no anchor on a longer stretch: not the same road
PARALLEL = 4                    # requests at the same time

_M_LAT = 110_574.0
_M_LON = 111_320.0


def _measure(pts: np.ndarray) -> np.ndarray:
    """Metres along the line at each point."""
    if len(pts) < 2:
        return np.zeros(len(pts))
    la = pts[:, 0]
    dy = np.diff(la) * _M_LAT
    dx = np.diff(pts[:, 1]) * _M_LON * np.cos(np.radians((la[1:] + la[:-1]) / 2))
    return np.concatenate(([0.0], np.cumsum(np.hypot(dx, dy))))


def _clean(line: Sequence[LatLon]) -> np.ndarray:
    a = np.asarray([(float(p[0]), float(p[1])) for p in line], dtype=float).reshape(-1, 2)
    if len(a) < 2:
        return a
    keep = np.ones(len(a), bool)
    keep[1:] = np.any(np.abs(np.diff(a, axis=0)) > 1e-7, axis=1)
    return a[keep]


def merge(base: Sequence[LatLon], other: Sequence[LatLon], start_m: float = 0.0) -> Tuple[List[Point], float]:
    """(`base` redrawn on `other` wherever they are the same road, share of it redrawn). Distances count
    from `start_m` along `base`."""
    p, g = _clean(base), _clean(other)
    sp = _measure(p)
    own = [(float(a), float(b), float(m + start_m)) for (a, b), m in zip(p, sp)]
    if len(p) < 2 or len(g) < 2 or sp[-1] < 1:
        return own, 0.0
    sg = _measure(g)
    kx = _M_LON * math.cos(math.radians(float(p[:, 0].mean())))
    gx, gy = g[:, 1] * kx, g[:, 0] * _M_LAT
    dx, dy = np.diff(gx), np.diff(gy)
    l2 = np.maximum(dx * dx + dy * dy, 1e-9)
    heading_g = np.arctan2(dx, dy)

    at = np.unique(np.concatenate((np.arange(0.0, sp[-1], ANCHOR_M), [sp[-1]])))
    ax, ay = np.interp(at, sp, p[:, 1]) * kx, np.interp(at, sp, p[:, 0]) * _M_LAT
    # the way the line runs around each anchor (12 m before to 12 m after)
    before, after = np.maximum(at - 12, 0), np.minimum(at + 12, sp[-1])
    heading_p = np.arctan2((np.interp(after, sp, p[:, 1]) - np.interp(before, sp, p[:, 1])) * kx,
                           (np.interp(after, sp, p[:, 0]) - np.interp(before, sp, p[:, 0])) * _M_LAT)
    max_turn = math.radians(SAME_WAY_DEG)

    anchors: List[Tuple[float, float]] = []          # (metres along base, metres along other)
    last_p, last_g = 0.0, 0.0
    for i, s in enumerate(at):
        ahead = s - last_p                           # what Google's line can have covered since the last anchor
        lo = int(np.searchsorted(sg, last_g, side="right")) - 1
        hi = int(np.searchsorted(sg, last_g + ahead * 1.6 + 150.0, side="left"))
        lo, hi = max(lo, 0), min(max(hi, lo + 1), len(dx))
        if lo >= hi:
            continue
        k = slice(lo, hi)
        t = np.clip(((ax[i] - gx[k]) * dx[k] + (ay[i] - gy[k]) * dy[k]) / l2[k], 0, 1)
        d = np.hypot(gx[k] + t * dx[k] - ax[i], gy[k] + t * dy[k] - ay[i])
        turn = np.abs((heading_g[k] - heading_p[i] + np.pi) % (2 * np.pi) - np.pi)
        along = sg[k] + t * (sg[lo + 1:hi + 1] - sg[k])
        ok = (d <= NEAR_M) & (turn <= max_turn) & (along >= last_g - 0.01)
        if not ok.any():
            continue
        # the nearest; of two passes on the same road (a loop, a way back), the one expected by distance
        score = np.where(ok, d + 0.05 * np.abs(along - (last_g + ahead)), np.inf)
        j = int(np.argmin(score))
        last_p, last_g = float(s), float(along[j])
        anchors.append((last_p, last_g))
    if len(anchors) < 2:
        return own, 0.0

    def cut(line: np.ndarray, s: np.ndarray, a: float, b: float) -> List[Tuple[float, float, float]]:
        """(lat, lon, metres on that line) of the points strictly between a and b."""
        i, j = np.searchsorted(s, a, side="right"), np.searchsorted(s, b, side="left")
        return [(float(line[k, 0]), float(line[k, 1]), float(s[k])) for k in range(i, j)]

    def on_google(m: float) -> LatLon:
        return float(np.interp(m, sg, g[:, 0])), float(np.interp(m, sg, g[:, 1]))

    out: List[Point] = [(la, lo, m + start_m) for la, lo, m in
                        [(float(p[0, 0]), float(p[0, 1]), 0.0)] * (anchors[0][0] > 0) + cut(p, sp, 0.0, anchors[0][0])]
    out.append((*on_google(anchors[0][1]), anchors[0][0] + start_m))
    redrawn = 0.0
    for (pa, ga), (pb, gb) in zip(anchors, anchors[1:]):
        lp, lg = pb - pa, gb - ga
        same = lp <= GAP_MAX_M and abs(lg - lp) <= max(40.0 if lp <= 400 else 0.0, 0.25 * lp)
        if same:
            f = lp / lg if lg > 0 else 0.0
            out += [(la, lo, pa + (m - ga) * f + start_m) for la, lo, m in cut(g, sg, ga, gb)]
            redrawn += lp
        else:
            out += [(la, lo, m + start_m) for la, lo, m in cut(p, sp, pa, pb)]
        out.append((*on_google(gb), pb + start_m))
    end = anchors[-1][0]
    if end < sp[-1]:
        out += [(la, lo, m + start_m) for la, lo, m in cut(p, sp, end, float(sp[-1])) + [(float(p[-1, 0]), float(p[-1, 1]), float(sp[-1]))]]
    return out, redrawn / float(sp[-1])


async def _road(key: str, pts: List[LatLon], headings: List[float]) -> List[LatLon]:
    """Google's road through `pts` (stops to pass by, not to stop at), each crossed in its direction."""
    def way(p: LatLon, h: float, via: bool) -> dict:
        w: dict = {"location": {"latLng": {"latitude": round(p[0], 6), "longitude": round(p[1], 6)},
                                "heading": int(round(h)) % 360}}
        if via:
            w["via"] = True
        return w
    body = {"origin": way(pts[0], headings[0], False), "destination": way(pts[-1], headings[-1], False),
            "intermediates": [way(p, h, True) for p, h in zip(pts[1:-1], headings[1:-1])],
            "travelMode": "DRIVE", "routingPreference": "TRAFFIC_UNAWARE",
            "polylineQuality": "HIGH_QUALITY", "polylineEncoding": "ENCODED_POLYLINE"}
    data = await google_maps._call("routes", key, "POST", google_maps._ROUTES, json=body,
                                   headers={"X-Goog-Api-Key": key, "X-Goog-FieldMask": "routes.polyline.encodedPolyline"})
    found = data.get("routes") or []
    return google_maps.decode_polyline((found[0].get("polyline") or {}).get("encodedPolyline") or "") if found else []


async def follow(key: str, line: Sequence[LatLon]) -> Tuple[List[Point], float]:
    """`line` on Google's drawing of its road, and the share of it found there (0: the line as it was).
    Raises GoogleUnavailable when Google does not answer at all."""
    p = _clean(line)
    if len(p) < 2:
        return [(float(a), float(b), 0.0) for a, b in p], 0.0
    s = _measure(p)
    total = float(s[-1])
    parts = max(1, math.ceil(total / CHUNK_M))
    gate = asyncio.Semaphore(PARALLEL)
    failed: List[google_maps.GoogleUnavailable] = []

    def pos(m: float) -> LatLon:
        return float(np.interp(m, s, p[:, 0])), float(np.interp(m, s, p[:, 1]))

    def heading(m: float) -> float:
        return google_maps._bearing(pos(max(m - 15, 0)), pos(min(m + 15, total)))

    async def part(i: int) -> Tuple[List[Point], float]:
        a, b = total * i / parts, total * (i + 1) / parts
        n = max(1, math.ceil((b - a) / VIA_M))
        at = [a + (b - a) * k / n for k in range(n + 1)]
        ia, ib = np.searchsorted(s, a, side="right"), np.searchsorted(s, b, side="left")
        own = [pos(a)] + [(float(p[k, 0]), float(p[k, 1])) for k in range(ia, ib)] + [pos(b)]
        road: List[LatLon] = []
        async with gate:
            try:
                road = await _road(key, [pos(m) for m in at], [heading(m) for m in at])
            except google_maps.GoogleUnavailable as exc:
                failed.append(exc)
        return await asyncio.to_thread(merge, own, road, a)

    done = await asyncio.gather(*(part(i) for i in range(parts)))
    if len(failed) == parts:
        raise failed[0]
    out: List[Point] = []
    for pts, _ in done:
        out += pts[1:] if out and pts else pts           # a part begins where the one before ends
    return out, sum(share for _, share in done) / parts


# ── a route shown once (preview) ────────────────────────────────────────────────────────────

REDRAW_MAX_M = 1_500_000.0
REDRAW_WAIT_S = 6.0
REDRAW_PER_DAY = 600              # requests for previews, per server process
_shown: "OrderedDict[str, List[LatLon]]" = OrderedDict()
_spent = {"day": None, "n": 0}


async def redraw(key: str, line: Sequence[LatLon]) -> List[LatLon]:
    """`line` on Google's road, or as it is when Google does not answer in time: never an error."""
    own = [(float(a), float(b)) for a, b in line]
    if len(own) < 2 or not google_maps.available(key, "routes"):
        return own
    length = float(_measure(np.asarray(own))[-1])
    mark = hashlib.sha256(repr((len(own), own[0], own[len(own) // 3], own[len(own) // 2], own[-1], round(length))).encode()).hexdigest()
    if mark in _shown:
        _shown.move_to_end(mark)
        return _shown[mark]
    today, n = date.today(), max(1, math.ceil(length / CHUNK_M))
    if _spent["day"] != today:
        _spent.update(day=today, n=0)
    if length > REDRAW_MAX_M or _spent["n"] + n > REDRAW_PER_DAY:
        return own
    _spent["n"] += n
    try:
        pts, share = await asyncio.wait_for(follow(key, own), REDRAW_WAIT_S)
    except (google_maps.GoogleUnavailable, asyncio.TimeoutError):
        return own
    out = [(round(a, 6), round(b, 6)) for a, b, _ in thin(pts, 1.0)] if share > 0 else own
    _shown[mark] = out
    while len(_shown) > 60:
        _shown.popitem(last=False)
    return out


def thin(points: Sequence[Point], tolerance_m: float) -> List[Point]:
    """Fewer points, the road's shape kept (within `tolerance_m`)."""
    from app.modules.m15_road_risk.geometry import keep_shape
    keep = keep_shape([(a, b) for a, b, _ in points], tolerance_m)
    return [p for p, k in zip(points, keep) if k]
