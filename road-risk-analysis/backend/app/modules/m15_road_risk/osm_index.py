"""
The route matched on the OpenStreetMap extract (osm_extract.py):

  roads      every SAMPLE_M along the route: the nearest road segment within MATCH_M running the
             same way (± MAX_ANGLE_DEG) → its road id; `ways()` gives the tags
  features   bridges, tunnels, roundabouts (their nodes placed on the route: exact even for a 15 m
             bridge), junctions with their side roads, and points near the route (places, schools,
             markets, bus stops, crossings, lights, level crossings, guard rails) with their
             distance along the route and their offset from it
  buildings  buildings / shops within ≈ 110 m of a stretch

All positions are metres along the route (`along_m`).
"""
from __future__ import annotations

import math
import os
import sqlite3
from collections import defaultdict
from dataclasses import dataclass, field
from typing import Dict, Iterable, List, Optional, Sequence, Set, Tuple

import numpy as np

from app.modules.m15_road_risk.osm_extract import CELL, SMALL, cell_of

LatLon = Tuple[float, float]
R = 6_371_000.0
SAMPLE_M = 25.0
MATCH_M = 20.0
MAX_ANGLE_DEG = 35.0
FEATURE_M = 20.0                 # a bridge / junction node this close to the route is on it
POI_RADIUS_M = {"place": 1500.0, "school": 150.0, "market": 150.0, "bus_stop": 30.0, "crossing": 20.0,
                "traffic_signals": 25.0, "level_crossing": 25.0, "guard_rail": 15.0}


FLYOVER_MAX_M = 200.0            # a longer bridge over a road also crosses a river or a valley (the road runs along its bank)
FLYOVER_RANK = 7                 # the road passed over: an ordinary road (osm_extract.HIGHWAY_RANK), not a track
BRIDGE_WIDTH_MAX_M = 60.0        # a wider "width" tag is a typing error


@dataclass
class Feature:
    kind: str
    along_m: float
    lat: float
    lon: float
    offset_m: float = 0.0
    end_m: Optional[float] = None
    name: Optional[str] = None
    info: Dict[str, object] = field(default_factory=dict)


def is_flyover(f: "Feature") -> bool:
    """The bridge of an interchange (échangeur): a ramp, or a short bridge passing over another road.
    Its bend is the interchange's own design, not a bridge that surprises the driver after a bend."""
    if f.kind != "bridge":
        return False
    if f.info.get("ramp"):
        return True
    return bool(f.info.get("over_road")) and (f.end_m or f.along_m) - f.along_m <= FLYOVER_MAX_M


def _crosses(a, b, c, d) -> bool:
    """Segments a–b and c–d cut each other away from their ends (two roads meeting at a node do not)."""
    def side(p, q, r):
        return (q[0] - p[0]) * (r[1] - p[1]) - (q[1] - p[1]) * (r[0] - p[0])
    return side(a, b, c) * side(a, b, d) < 0 and side(c, d, a) * side(c, d, b) < 0


class RouteLine:
    """The route as dense samples (local metric projection per sample) for nearest-point lookups."""

    def __init__(self, points: Sequence[LatLon], step: float = 10.0):
        from app.modules.m15_road_risk.geometry import resample
        self.s, self.lat, self.lon = resample(points, step)
        self.step = step
        self.length_m = float(self.s[-1]) + step if len(self.s) else 0.0
        lat_r = np.radians(self.lat)
        self.y = lat_r * R
        self.cos = np.cos(lat_r)
        self.x = np.radians(self.lon) * R * self.cos
        hd = np.arctan2(np.diff(np.radians(self.lon)) * self.cos[:-1], np.diff(lat_r))
        self.heading = np.append(hd, hd[-1] if len(hd) else 0.0)
        self._grid: Dict[Tuple[int, int], List[int]] = defaultdict(list)
        self.g = 0.002                                               # ≈ 220 m buckets
        for i, (la, lo) in enumerate(zip(self.lat, self.lon)):
            self._grid[(int(la / self.g), int(lo / self.g))].append(i)

    def nearest(self, lat: float, lon: float, radius_m: float) -> Optional[Tuple[float, float, int]]:
        """(along_m, offset_m, sample index) of the closest sample within radius_m, else None."""
        r_cells = int(math.ceil(radius_m / (self.g * 111_000))) + 1
        ci, cj = int(lat / self.g), int(lon / self.g)
        idx: List[int] = []
        for di in range(-r_cells, r_cells + 1):
            for dj in range(-r_cells, r_cells + 1):
                idx.extend(self._grid.get((ci + di, cj + dj), ()))
        if not idx:
            return None
        ia = np.asarray(idx)
        c = math.cos(math.radians(lat))
        dx = (math.radians(lon) * R * c) - np.radians(self.lon[ia]) * R * c
        dy = math.radians(lat) * R - self.y[ia]
        d = np.hypot(dx, dy)
        k = int(np.argmin(d))
        if d[k] > radius_m:
            return None
        return float(self.s[ia[k]]), float(d[k]), int(ia[k])

    def cells(self, size: float, pad: int = 1) -> Set[int]:
        out: Set[int] = set()
        for la, lo in zip(self.lat[::5], self.lon[::5]):
            base = cell_of(la, lo, size)
            for di in range(-pad, pad + 1):
                for dj in range(-pad, pad + 1):
                    out.add(base + di * 100_000 + dj)
        return out


class OsmIndex:
    def __init__(self, path: str):
        if not os.path.exists(path):
            raise FileNotFoundError(path)
        self.path = path
        self.db = sqlite3.connect(f"file:{path}?mode=ro", uri=True, check_same_thread=False)

    def meta(self) -> Dict[str, str]:
        return dict(self.db.execute("SELECT key, value FROM meta").fetchall())

    def close(self):
        self.db.close()

    # ── roads along the route ────────────────────────────────────────────────────────────────
    def _segments(self, cells: Iterable[int]) -> Tuple[np.ndarray, np.ndarray, Dict[int, np.ndarray]]:
        cl = list(cells)
        rows: list = []
        for k in range(0, len(cl), 500):
            part = cl[k:k + 500]
            rows += self.db.execute(
                f"SELECT cell, way, lat1, lon1, lat2, lon2 FROM segs WHERE cell IN ({','.join('?' * len(part))})",
                part).fetchall()
        if not rows:
            return np.zeros((0, 4)), np.zeros(0, dtype=np.int64), {}
        a = np.asarray(rows, dtype=float)
        by_cell: Dict[int, list] = defaultdict(list)
        for i, c in enumerate(a[:, 0].astype(np.int64)):
            by_cell[int(c)].append(i)
        return a[:, 2:6], a[:, 1].astype(np.int64), {c: np.asarray(v) for c, v in by_cell.items()}

    def match(self, line: RouteLine, every_m: float = SAMPLE_M) -> Tuple[np.ndarray, np.ndarray]:
        """(along_m, way id or −1) every `every_m` metres."""
        seg, way, by_cell = self._segments(line.cells(CELL))
        stride = max(1, int(round(every_m / line.step)))
        idx = np.arange(0, len(line.s), stride)
        out = np.full(len(idx), -1, dtype=np.int64)
        if not len(seg):
            return line.s[idx], out
        lat1, lon1, lat2, lon2 = (np.radians(seg[:, i]) for i in range(4))
        sh = np.arctan2((lon2 - lon1) * np.cos((lat1 + lat2) / 2), lat2 - lat1)
        cache: Dict[int, np.ndarray] = {}
        for n, i in enumerate(idx):
            la, lo = float(line.lat[i]), float(line.lon[i])
            base = cell_of(la, lo, CELL)
            cand = cache.get(base)
            if cand is None:
                parts = [by_cell[c] for c in (base + di * 100_000 + dj for di in (-1, 0, 1) for dj in (-1, 0, 1))
                         if c in by_cell]
                cand = np.concatenate(parts) if parts else np.zeros(0, dtype=int)
                cache[base] = cand
            if not len(cand):
                continue
            c = math.cos(math.radians(la))
            px, py = math.radians(lo) * R * c, math.radians(la) * R
            ax, ay = lon1[cand] * R * c, lat1[cand] * R
            bx, by = lon2[cand] * R * c, lat2[cand] * R
            dx, dy = bx - ax, by - ay
            l2 = dx * dx + dy * dy
            t = np.clip(np.where(l2 > 0, ((px - ax) * dx + (py - ay) * dy) / np.where(l2 > 0, l2, 1), 0), 0, 1)
            d = np.hypot(ax + t * dx - px, ay + t * dy - py)
            ang = np.abs((sh[cand] - line.heading[i] + np.pi) % (2 * np.pi) - np.pi)
            ang = np.minimum(ang, np.pi - ang)                     # a road's nodes may run either way
            ok = (d <= MATCH_M) & (ang <= math.radians(MAX_ANGLE_DEG))
            if ok.any():
                k = np.where(ok)[0][np.argmin(d[ok])]
                out[n] = way[cand[k]]
        return line.s[idx], out

    def ways(self, ids: Iterable[int]) -> Dict[int, dict]:
        ids = [int(i) for i in set(ids) if i >= 0]
        out: Dict[int, dict] = {}
        cols = ("id", "highway", "rank", "name", "ref", "surface", "lanes", "width", "lit", "maxspeed",
                "oneway", "bridge", "tunnel", "roundabout", "sidewalk")
        for k in range(0, len(ids), 500):
            part = ids[k:k + 500]
            for r in self.db.execute(f"SELECT {','.join(cols)} FROM ways WHERE id IN ({','.join('?' * len(part))})",
                                     part):
                out[r[0]] = dict(zip(cols, r))
        return out

    def passes_over_road(self, way: int, segs: Sequence[Tuple[float, float, float, float]]) -> bool:
        """True when the bridge `way` (its segments) cuts another road that is not a bridge itself and
        does not meet it: that road runs underneath."""
        cells: Set[int] = set()
        for la1, lo1, la2, lo2 in segs:
            for la, lo in ((la1, lo1), ((la1 + la2) / 2, (lo1 + lo2) / 2), (la2, lo2)):
                base = cell_of(la, lo, CELL)
                cells.update(base + di * 100_000 + dj for di in (-1, 0, 1) for dj in (-1, 0, 1))
        cl = list(cells)
        for k in range(0, len(cl), 500):
            part = cl[k:k + 500]
            others = self.db.execute(
                "SELECT s.lat1, s.lon1, s.lat2, s.lon2 FROM segs s JOIN ways w ON w.id = s.way "
                f"WHERE s.cell IN ({','.join('?' * len(part))}) AND s.way != ? AND w.rank <= ? "
                "AND COALESCE(w.bridge, 0) = 0", part + [way, FLYOVER_RANK]).fetchall()
            for o in others:
                if any(_crosses(b[:2], b[2:], o[:2], o[2:]) for b in segs):
                    return True
        return False

    def flyover_at(self, lat: float, lon: float, radius_m: float = 60.0) -> bool:
        """True when the bridge nearest to a position (within `radius_m`) belongs to an interchange."""
        base = cell_of(lat, lon, CELL)
        cells = [base + di * 100_000 + dj for di in (-1, 0, 1) for dj in (-1, 0, 1)]
        rows = self.db.execute(
            "SELECT DISTINCT s.way, w.highway FROM segs s JOIN ways w ON w.id = s.way "
            f"WHERE s.cell IN ({','.join('?' * len(cells))}) AND w.bridge = 1", cells).fetchall()
        kx = 111_320 * math.cos(math.radians(lat))
        best: Optional[Tuple[float, int, str, list]] = None
        for wid, highway in rows:
            segs = self.db.execute("SELECT DISTINCT lat1, lon1, lat2, lon2 FROM segs WHERE way=?", (wid,)).fetchall()
            for la1, lo1, la2, lo2 in segs:
                ax, ay, bx, by = (lo1 - lon) * kx, (la1 - lat) * 110_540, (lo2 - lon) * kx, (la2 - lat) * 110_540
                l2 = (bx - ax) ** 2 + (by - ay) ** 2
                t = 0.0 if l2 == 0 else max(0.0, min(1.0, -(ax * (bx - ax) + ay * (by - ay)) / l2))
                d = math.hypot(ax + t * (bx - ax), ay + t * (by - ay))
                if d <= radius_m and (best is None or d < best[0]):
                    best = (d, wid, highway or "", segs)
        if best is None:
            return False
        _, wid, highway, segs = best
        length = sum(math.hypot((lo2 - lo1) * kx, (la2 - la1) * 110_540) for la1, lo1, la2, lo2 in segs)
        return is_flyover(Feature("bridge", 0.0, lat, lon, end_m=length, info={
            "ramp": highway.endswith("_link"), "over_road": self.passes_over_road(wid, segs)}))

    # ── features ─────────────────────────────────────────────────────────────────────────────
    def structures(self, line: RouteLine, route_ways: Set[int]) -> List[Feature]:
        """Bridges / tunnels / roundabouts the route goes over or through: their road nodes placed on
        the route (from the first to the last node within FEATURE_M)."""
        out: List[Feature] = []
        if not route_ways:
            return out
        ids = list(route_ways)
        flagged = []
        for k in range(0, len(ids), 500):
            part = ids[k:k + 500]
            flagged += self.db.execute(
                f"SELECT id, bridge, tunnel, roundabout, lanes, width, name, highway FROM ways "
                f"WHERE id IN ({','.join('?' * len(part))}) AND (bridge=1 OR tunnel=1 OR roundabout=1)", part).fetchall()
        for wid, bridge, tunnel, rb, lanes, width, name, highway in flagged:
            pts = self.db.execute("SELECT lat1, lon1, lat2, lon2 FROM segs WHERE way=?", (wid,)).fetchall()
            along = []
            for la1, lo1, la2, lo2 in pts:
                for la, lo in ((la1, lo1), (la2, lo2)):
                    hit = line.nearest(la, lo, FEATURE_M)
                    if hit:
                        along.append((hit[0], la, lo))
            if not along:
                continue
            along.sort()
            a, b = along[0], along[-1]
            kind = "bridge" if bridge else "tunnel" if tunnel else "roundabout"
            info = {"lanes": lanes, "width": width if width and width <= BRIDGE_WIDTH_MAX_M else None, "way": wid}
            if kind == "bridge":
                info["ramp"] = str(highway or "").endswith("_link")
                info["over_road"] = self.passes_over_road(wid, pts)
            out.append(Feature(kind, a[0], a[1], a[2], end_m=b[0], name=name, info=info))
        # one way can be split in several pieces; merge pieces of the same kind that touch
        out.sort(key=lambda f: (f.kind, f.along_m))
        merged: List[Feature] = []
        for f in out:
            m = merged[-1] if merged else None
            if m and m.kind == f.kind and f.along_m <= (m.end_m or m.along_m) + 30:
                m.end_m = max(m.end_m or m.along_m, f.end_m or f.along_m)
                if f.info.get("lanes") and not m.info.get("lanes"):
                    m.info["lanes"] = f.info["lanes"]
                if f.info.get("width") and not m.info.get("width"):
                    m.info["width"] = f.info["width"]
                for k in ("ramp", "over_road"):
                    if f.info.get(k):
                        m.info[k] = True
            else:
                merged.append(f)
        return sorted(merged, key=lambda f: f.along_m)

    def points(self, line: RouteLine, kinds: Sequence[str]) -> List[Feature]:
        """Points of `kinds` within POI_RADIUS_M[kind] of the route."""
        cells = list(line.cells(CELL, pad=2 if "place" in kinds else 1))
        out: List[Feature] = []
        for k in range(0, len(cells), 500):
            part = cells[k:k + 500]
            q = (f"SELECT kind, lat, lon, name, info FROM pois WHERE cell IN ({','.join('?' * len(part))}) "
                 f"AND kind IN ({','.join('?' * len(kinds))})")
            for kind, la, lo, name, info in self.db.execute(q, part + list(kinds)):
                hit = line.nearest(la, lo, POI_RADIUS_M.get(kind, 50.0))
                if hit:
                    out.append(Feature(kind, hit[0], la, lo, offset_m=hit[1], name=name, info={"raw": info}))
        return sorted(out, key=lambda f: f.along_m)

    def junctions(self, line: RouteLine, route_ways_near) -> List[Feature]:
        """Junctions on the route with at least one side road: side road class, branches, layout.

        `route_ways_near(along_m)` → the road ids the route uses around that point."""
        out: List[Feature] = []
        cells = list(line.cells(CELL))
        rows = []
        for k in range(0, len(cells), 500):
            part = cells[k:k + 500]
            rows += self.db.execute(
                f"SELECT lat, lon, info FROM pois WHERE kind='junction' AND cell IN ({','.join('?' * len(part))})",
                part).fetchall()
        for la, lo, info in rows:
            hit = line.nearest(la, lo, FEATURE_M)
            if not hit:
                continue
            branches_s, _, ways_s = (info or "").partition("|")
            ways = {}
            for p in ways_s.split(";"):
                w, _, r = p.partition(":")
                if w and r:
                    ways[int(w)] = int(r)
            own = route_ways_near(hit[0])
            side = {w: r for w, r in ways.items() if w not in own}
            if not side:
                continue
            branches = int(branches_s or 0)
            layout = "four_way" if branches >= 4 else self._layout(la, lo, side, float(line.heading[hit[2]]))
            out.append(Feature("junction", hit[0], la, lo, offset_m=hit[1],
                               info={"branches": branches, "side_rank": min(side.values()), "layout": layout}))
        return sorted(out, key=lambda f: f.along_m)

    def _layout(self, lat: float, lon: float, side: Dict[int, int], route_heading: float) -> str:
        """Three-way junction: Y when the side road leaves at less than 45° from the route, else T."""
        best = 90.0
        for wid in side:
            for la1, lo1, la2, lo2 in self.db.execute("SELECT lat1, lon1, lat2, lon2 FROM segs WHERE way=?", (wid,)):
                if abs(la1 - lat) < 1e-7 and abs(lo1 - lon) < 1e-7:
                    far = (la2, lo2)
                elif abs(la2 - lat) < 1e-7 and abs(lo2 - lon) < 1e-7:
                    far = (la1, lo1)
                else:
                    continue
                h = math.atan2(math.radians(far[1] - lon) * math.cos(math.radians(lat)), math.radians(far[0] - lat))
                d = abs((h - route_heading + math.pi) % (2 * math.pi) - math.pi)
                best = min(best, math.degrees(min(d, math.pi - d)))
        return "y" if best < 45.0 else "t"

    def building_density(self, line: RouteLine, starts_m: Sequence[float], ends_m: Sequence[float]) -> List[dict]:
        """Buildings and shops within ≈ 110 m of each stretch [start, end)."""
        cells = list(line.cells(SMALL, pad=1))
        counts: Dict[Tuple[int, str], int] = {}
        for k in range(0, len(cells), 500):
            part = cells[k:k + 500]
            for c, kind, n in self.db.execute(
                    f"SELECT cell, kind, n FROM counts WHERE cell IN ({','.join('?' * len(part))})", part):
                counts[(c, kind)] = n
        out = []
        for a, b in zip(starts_m, ends_m):
            sel = (line.s >= a) & (line.s < b)
            near: Set[int] = set()
            for la, lo in zip(line.lat[sel][::3], line.lon[sel][::3]):
                base = cell_of(la, lo, SMALL)
                near.update(base + di * 100_000 + dj for di in (-1, 0, 1) for dj in (-1, 0, 1))
            out.append({"buildings": sum(counts.get((c, "building"), 0) for c in near),
                        "shops": sum(counts.get((c, "shop"), 0) for c in near)})
        return out
