"""
Risk along a path, section by section — the ARR method (TOTAL "Cahier des charges ARR" 2022:
section % → level 1–4, route level weighted by km) applied to the platform's own data:

  fleet exceptions   anonymous historical events within `corridor_m` of the path, each weighing
                     type weight × severity multiplier × recency (same as the zone / route risk,
                     historical_service.current_profiles)
  hazards            validated (`active`) AI hazards within the corridor (HAZARD_WEIGHT)

The path is cut into units of `unit_m` (1 km by default). Per unit:

  density  = min(1, weighted points per km / HISTORICAL_RISK_SATURATION_WEIGHT)
  hotspot  = the riskiest 150 m cell of the unit (its historical score) — a black spot
  score    = max(density, hotspot)
  level    = 1 below 25 %, 2 from 25 %, 3 from 50 %, 4 from 75 %   (ARR section grid)

Consecutive units with the same level (and both with / both without data) are merged into
homogeneous sections. Route score = Σ(level × km) / (4 × route km) (ARR annex 4), and its level
uses the same grid (`arr_score`, `arr_level`) — as in the ARR, a path whose sections are all level 1
already scores 25 % (level 2). `score` is the plain risk: the km-weighted mean of the unit scores
(0 % when nothing happened there). A section without any event or hazard is level 1 with `has_data`
false: no data, not evidence of safety.
"""
from __future__ import annotations

import bisect
import math
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime
from typing import Dict, List, Optional, Sequence, Tuple

from app.core.config import settings
from app.modules.m03_maps.osrm import geo
from app.modules.m08_historical.grid import grid_cell_id, grid_cell_ids_along_route

LatLon = Tuple[float, float]

# Validated hazards: how much one weighs, in the same points as one exception (speeding = 1).
HAZARD_WEIGHT: Dict[str, float] = {"pothole": 2.0, "parked_vehicle": 1.5, "speed_bump": 0.5}
HOTSPOT_SCORE = 0.5      # a 150 m cell at / above this is a black spot


def level_of(score: float) -> int:
    return 4 if score >= 0.75 else 3 if score >= 0.5 else 2 if score >= 0.25 else 1


@dataclass
class Located:
    """Something placed on the path: metres from the start."""
    along_m: float
    item: object


@dataclass
class _Unit:
    start_m: float
    end_m: float
    points: float = 0.0
    events: int = 0
    by_type: Dict[str, int] = field(default_factory=lambda: defaultdict(int))
    hazards: Dict[str, int] = field(default_factory=lambda: defaultdict(int))
    by_severity: Dict[str, int] = field(default_factory=lambda: defaultdict(int))
    cells: Dict[str, list] = field(default_factory=dict)       # cell → [weighted points, metres along, events]


class PathIndex:
    """The path's legs per 150 m cell, to place a point on the path without scanning every leg."""

    def __init__(self, waypoints: Sequence[LatLon], corridor_m: float, cell_size_m: float):
        self.wp = list(waypoints)
        self.corridor_m = corridor_m
        self.cell_size_m = cell_size_m
        self.cum = geo.cumulative_distances_m(self.wp)
        self.length_m = self.cum[-1] if self.cum else 0.0
        self.legs: Dict[str, List[int]] = defaultdict(list)
        for i in range(len(self.wp) - 1):
            for cid in grid_cell_ids_along_route(self.wp[i:i + 2], corridor_m, cell_size_m):
                self.legs[cid].append(i)

    @property
    def cells(self):
        return self.legs.keys()

    def locate(self, lat: float, lon: float) -> Optional[float]:
        """Metres along the path of the closest point, or None when farther than the corridor."""
        best: Optional[Tuple[float, float]] = None
        for i in self.legs.get(grid_cell_id(lat, lon, self.cell_size_m), ()):
            (alat, alon), (blat, blon) = self.wp[i], self.wp[i + 1]
            ax, ay = geo.local_xy_m(alat, alon, lat)
            bx, by = geo.local_xy_m(blat, blon, lat)
            px, py = geo.local_xy_m(lat, lon, lat)
            dx, dy = bx - ax, by - ay
            l2 = dx * dx + dy * dy
            t = 0.0 if l2 == 0 else max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / l2))
            d = math.hypot(ax + t * dx - px, ay + t * dy - py)
            if d <= self.corridor_m and (best is None or d < best[0]):
                best = (d, self.cum[i] + t * (self.cum[i + 1] - self.cum[i]))
        return best[1] if best else None

    def slice(self, start_m: float, end_m: float) -> List[LatLon]:
        """The path between two distances, as a polyline."""
        pts = [geo.point_at_distance(self.wp, self.cum, start_m)]
        pts += self.wp[bisect.bisect_right(self.cum, start_m):bisect.bisect_left(self.cum, end_m)]
        pts.append(geo.point_at_distance(self.wp, self.cum, end_m))
        return [(round(a, 6), round(b, 6)) for a, b in pts]


SEVERITY_RANK = {"unknown": 0, "low": 1, "medium": 2, "high": 3}
ZONE_MIN_M = 150.0       # a zone drawn on the map is at least this long (one grid cell)


def severity_of(r, cfg) -> str:
    from app.modules.m09_exception_patterns.analytics import normalize_severity
    sev = normalize_severity(r, cfg)
    return sev if sev in SEVERITY_RANK else "unknown"


def event_weight(r, cfg, now: datetime, severity: Optional[str] = None) -> float:
    from app.modules.m08_historical.domain import HistoricalEventType
    from app.modules.m08_historical.historical_service import _EVENT_TYPE_WEIGHT, recency
    try:
        w = _EVENT_TYPE_WEIGHT[HistoricalEventType(r.event_type)]
    except (KeyError, ValueError):
        w = 0.5
    return w * cfg.multiplier(severity or severity_of(r, cfg)) * recency(
        r.occurred_at, now, settings.HISTORICAL_RISK_HALF_LIFE_DAYS)


def score_path(index: PathIndex, events: Sequence[Located], hazards: Sequence[Located], cfg, now: datetime,
               unit_m: float = 1000.0) -> dict:
    """events: Located(along_m, event row); hazards: Located(along_m, (type, code, lat, lon))."""
    length = index.length_m
    n = max(1, math.ceil(length / unit_m)) if length > 0 else 1
    step = length / n if length > 0 else 0.0
    units = [_Unit(i * step, (i + 1) * step) for i in range(n)]
    pick = (lambda m: min(n - 1, int(m / step))) if step > 0 else (lambda m: 0)
    sat = settings.HISTORICAL_RISK_SATURATION_WEIGHT

    # exception zones: the events of one 150 m cell, where they happened along the path, how many, how bad
    zones: Dict[str, dict] = {}
    for e in events:
        u = units[pick(e.along_m)]
        r = e.item
        sev = severity_of(r, cfg)
        w = event_weight(r, cfg, now, sev)
        u.points += w
        u.events += 1
        u.by_type[r.event_type] += 1
        u.by_severity[sev] += 1
        c = u.cells.setdefault(r.grid_cell_id, [0.0, e.along_m, 0])
        c[0] += w
        c[2] += 1
        c[1] = min(c[1], e.along_m)
        z = zones.get(r.grid_cell_id)
        if z is None:
            z = zones[r.grid_cell_id] = {"grid_cell_id": r.grid_cell_id, "_lo": e.along_m, "_hi": e.along_m,
                                         "events": 0, "points": 0.0, "by_type": defaultdict(int),
                                         "by_severity": defaultdict(int), "severity": "unknown"}
        z["_lo"], z["_hi"] = min(z["_lo"], e.along_m), max(z["_hi"], e.along_m)
        z["events"] += 1
        z["points"] += w
        z["by_type"][r.event_type] += 1
        z["by_severity"][sev] += 1
        if SEVERITY_RANK[sev] > SEVERITY_RANK[z["severity"]]:
            z["severity"] = sev
    hz_out = []
    for h in hazards:
        typ, code, lat, lon = h.item
        u = units[pick(h.along_m)]
        u.points += HAZARD_WEIGHT.get(typ, 1.0)
        u.hazards[typ] += 1
        hz_out.append({"type": typ, "code": code, "latitude": lat, "longitude": lon,
                       "km": round(h.along_m / 1000, 2)})

    hotspots: List[dict] = []
    scored = []
    for u in units:
        km = max((u.end_m - u.start_m) / 1000, 1e-6)
        density = min(1.0, u.points / km / sat)
        hot_cell, hot = None, 0.0
        for cid, (w, along, cnt) in u.cells.items():
            s = min(1.0, w / sat)
            if s > hot:
                hot_cell, hot = cid, s
            if s >= HOTSPOT_SCORE:
                hotspots.append({"grid_cell_id": cid, "score": round(s, 4), "km": round(along / 1000, 2),
                                 "events": cnt})
        score = max(density, hot)
        scored.append((u, score, density, hot, hot_cell))

    # Merge consecutive units of the same level and data state into homogeneous sections.
    sections: List[dict] = []
    for u, score, density, hot, hot_cell in scored:
        has = bool(u.events or u.hazards)
        lvl = level_of(score)
        last = sections[-1] if sections else None
        if last and last["level"] == lvl and last["has_data"] == has:
            last["_units"].append((u, score, density, hot, hot_cell))
            last["end_m"] = u.end_m
        else:
            sections.append({"level": lvl, "has_data": has, "start_m": u.start_m, "end_m": u.end_m,
                             "_units": [(u, score, density, hot, hot_cell)]})

    out_sections = []
    for i, s in enumerate(sections, 1):
        us = s.pop("_units")
        km = (s["end_m"] - s["start_m"]) / 1000
        by_type: Dict[str, int] = defaultdict(int)
        by_sev: Dict[str, int] = defaultdict(int)
        hz: Dict[str, int] = defaultdict(int)
        for u, *_ in us:
            for k, v in u.by_type.items():
                by_type[k] += v
            for k, v in u.by_severity.items():
                by_sev[k] += v
            for k, v in u.hazards.items():
                hz[k] += v
        top = max(us, key=lambda x: x[1])
        out_sections.append({
            "index": i, "from_km": round(s["start_m"] / 1000, 2), "to_km": round(s["end_m"] / 1000, 2),
            "length_km": round(km, 2), "score": round(top[1], 4), "level": s["level"], "has_data": s["has_data"],
            "events": sum(u.events for u, *_ in us), "events_by_type": dict(by_type), "events_by_severity": dict(by_sev), "hazards": dict(hz),
            "black_spots": sum(1 for u, *_ in us for w, *_ in u.cells.values() if min(1.0, w / sat) >= HOTSPOT_SCORE),
            "density_score": round(max(x[2] for x in us), 4), "hotspot_score": round(max(x[3] for x in us), 4),
            "geometry": index.slice(s["start_m"], s["end_m"]),
        })

    zone_out = []
    for z in zones.values():
        lo, hi = z.pop("_lo"), z.pop("_hi")
        mid, half = (lo + hi) / 2, max(hi - lo, ZONE_MIN_M) / 2
        a, b = max(0.0, mid - half), min(length, mid + half)
        zone_out.append({**z, "by_type": dict(z["by_type"]), "by_severity": dict(z["by_severity"]),
                         "points": round(z["points"], 3), "score": round(min(1.0, z["points"] / sat), 4),
                         "km": round(mid / 1000, 2), "from_km": round(a / 1000, 3), "to_km": round(b / 1000, 3),
                         "geometry": index.slice(a, b) if b > a else []})
    zone_out.sort(key=lambda z: z["km"])

    total_km = length / 1000
    weighted = sum(s["level"] * s["length_km"] for s in out_sections)
    arr = weighted / (4 * total_km) if total_km > 0 else 0.0
    risk = sum(score * (u.end_m - u.start_m) for u, score, *_ in scored) / length if length > 0 else 0.0
    return {
        "length_km": round(total_km, 2), "score": round(risk, 4), "level": level_of(risk),
        "arr_score": round(arr, 4), "arr_level": level_of(arr),
        "events": sum(s["events"] for s in out_sections), "hazards": len(hz_out),
        "black_spots": len(hotspots), "km_without_data": round(sum(s["length_km"] for s in out_sections
                                                                     if not s["has_data"]), 2),
        "sections": out_sections, "hotspots": hotspots, "hazard_list": hz_out, "zones": zone_out,
    }


async def path_risk(db, waypoints: Sequence[LatLon], corridor_m: float, unit_m: float) -> dict:
    """Read the exceptions and active hazards near the path, then score_path."""
    from sqlalchemy import select
    from app.core import settings_service
    from app.modules.m06_hazards.models.hazard import Hazard, HazardStatus
    from app.modules.m08_historical import historical_service as hs
    from app.modules.m08_historical.grid import grid_cell_center

    index = PathIndex(waypoints, corridor_m, settings.HISTORICAL_GRID_CELL_SIZE_M)
    cfg = await settings_service.get_cached(db, "driver_behaviour")
    now = datetime.utcnow()

    events = []
    for r in await hs._recent_rows(db, index.cells):
        m = index.locate(r.latitude, r.longitude)
        if m is not None:
            events.append(Located(m, r))

    lats = [p[0] for p in waypoints]
    lons = [p[1] for p in waypoints]
    pad = corridor_m / 111_320 * 2
    rows = (await db.execute(select(Hazard.type, Hazard.code, Hazard.latitude, Hazard.longitude).where(
        Hazard.status == HazardStatus.active.value, Hazard.type.in_(list(HAZARD_WEIGHT)),
        Hazard.latitude.between(min(lats) - pad, max(lats) + pad),
        Hazard.longitude.between(min(lons) - pad, max(lons) + pad)))).all()
    hazards = []
    for typ, code, lat, lon in rows:
        m = index.locate(lat, lon)
        if m is not None:
            hazards.append(Located(m, (typ, code, lat, lon)))

    out = score_path(index, events, hazards, cfg, now, unit_m)
    for h in out["hotspots"]:
        h["latitude"], h["longitude"] = grid_cell_center(h["grid_cell_id"])
    out["hotspots"].sort(key=lambda h: h["km"])
    out.update(corridor_m=corridor_m, unit_m=unit_m)
    return out
