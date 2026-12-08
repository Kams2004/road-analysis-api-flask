"""The analyst's segments of a route (ARR): a named stretch A → A′ placed on the map, not tied to the
sections. Each one shows what lies inside it — the parts of the specification's sections it covers
and, from them, its risk index (annex 4 formula on the covered km: Σ(level × km) ÷ (4 × km), level by
the same grid), the black spots, the validated hazards, accident reports, fleet black spots and fleet
exceptions by type, the bends / series / bridges of the map and of the journey videos.

Pure functions on a computed result (analysis.analyse + rescore); nothing here reads the database."""
from __future__ import annotations

import math
import uuid
from collections import Counter
from typing import Dict, List, Optional, Sequence, Tuple

from app.modules.m15_road_risk import criteria as K

R_EARTH = 6_371_000.0
MAX_OFF_ROUTE_M = 2_000.0          # a point placed further than this from the route is refused
MIN_LENGTH_KM = 0.05

KmPoint = Tuple[float, float, float]   # (km, lat, lon)


class SegmentError(ValueError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def _dist(a: Tuple[float, float], b: Tuple[float, float]) -> float:
    la1, la2 = math.radians(a[0]), math.radians(b[0])
    dx = math.radians(b[1] - a[1]) * math.cos((la1 + la2) / 2)
    return math.hypot(dx, la2 - la1) * R_EARTH


def line_of(result: dict) -> List[KmPoint]:
    """The route line with its km, from the sections' geometry (each point's km in geometry_km; results
    computed before it had a point every 100 m, the last at the end)."""
    out: List[KmPoint] = []
    for s in result.get("sections") or []:
        g = s.get("geometry") or []
        kms = s.get("geometry_km")
        for i, (la, lo) in enumerate(g):
            if kms and len(kms) == len(g):
                km = kms[i]
            else:
                km = s["to_km"] if i == len(g) - 1 else s["from_km"] + 0.1 * i
            if out and abs(out[-1][0] - km) < 1e-6:
                continue
            out.append((min(km, s["to_km"]), float(la), float(lo)))
    return out


def locate(lat: float, lon: float, line: Sequence[KmPoint]) -> Tuple[float, float, Tuple[float, float]]:
    """(km, distance m, point on the route) of the route point nearest to (lat, lon)."""
    if not line:
        raise SegmentError("not_computed", "Compute the route first: segments are placed on its line.")
    k = math.cos(math.radians(lat))
    best = (float("inf"), line[0][0], (line[0][1], line[0][2]))
    for (ka, la, lo), (kb, lb, mb) in zip(line, line[1:]):
        ax, ay = (lo - lon) * k, la - lat
        bx, by = (mb - lon) * k, lb - lat
        dx, dy = bx - ax, by - ay
        l2 = dx * dx + dy * dy
        f = 0.0 if l2 == 0 else min(1.0, max(0.0, -(ax * dx + ay * dy) / l2))
        d = math.hypot(ax + f * dx, ay + f * dy) * math.pi / 180 * R_EARTH
        if d < best[0]:
            best = (d, ka + f * (kb - ka), (la + f * (lb - la), lo + f * (mb - lo)))
    if len(line) == 1:
        best = (_dist((lat, lon), (line[0][1], line[0][2])), line[0][0], (line[0][1], line[0][2]))
    return round(best[1], 3), round(best[0], 1), (round(best[2][0], 6), round(best[2][1], 6))


def end_name(p: dict) -> str:
    """A segment end in words: the place, its letter on the map in brackets (« Édéa (A′) »)."""
    place, letter = p.get("place"), p.get("label")
    if place and letter:
        return f"{place} ({letter})"
    return place or letter or "km %.1f" % p["km"]


def clean(raw: Sequence[dict], result: Optional[dict]) -> List[dict]:
    """The analyst's list as saved: names, labels, points placed on the route line (km), start before end
    in the direction of travel. Raises SegmentError for a point off the route or a segment too short."""
    line = line_of(result or {})
    out = []
    for s in raw:
        ends = []
        for side in ("from", "to"):
            p = s.get(side) or {}
            try:
                lat, lon = float(p["lat"]), float(p["lon"])
            except (KeyError, TypeError, ValueError):
                raise SegmentError("bad_point", f"Segment '{s.get('name') or ''}': the {side} point needs lat and lon.")
            km, off, on = locate(lat, lon, line)
            if off > MAX_OFF_ROUTE_M:
                raise SegmentError("point_off_route", f"A point is {off / 1000:.1f} km from the route: place it on the route.")
            ends.append({"label": (p.get("label") or "").strip()[:20] or None,
                         "place": (p.get("place") or "").strip()[:120] or None, "lat": on[0], "lon": on[1], "km": km})
        a, b = ends
        if a["km"] > b["km"]:                     # placed against the direction of travel: start first
            a, b = b, a
        if b["km"] - a["km"] < MIN_LENGTH_KM:
            raise SegmentError("segment_too_short", "A segment must be at least 50 m long.")
        name = (s.get("name") or "").strip()[:120] or f"{end_name(a)} → {end_name(b)}"
        out.append({"id": (s.get("id") or uuid.uuid4().hex[:10])[:40], "name": name,
                    "note": ((s.get("note") or "").strip()[:2000] or None), "from": a, "to": b})
    return out


def replace(segments: Sequence[dict], result: dict) -> List[dict]:
    """After a new computation (the route line may have moved): each end placed again on the line.
    A segment that no longer fits is kept as it was, flagged."""
    line = line_of(result)
    out = []
    for s in segments:
        s = {**s, "from": dict(s["from"]), "to": dict(s["to"])}
        try:
            for side in ("from", "to"):
                km, off, on = locate(s[side]["lat"], s[side]["lon"], line)
                s[side].update(km=km, lat=on[0], lon=on[1])
                if off > MAX_OFF_ROUTE_M:
                    raise SegmentError("point_off_route", "off the route")
            if s["from"]["km"] > s["to"]["km"]:
                s["from"], s["to"] = s["to"], s["from"]
            s.pop("off_route", None)
        except SegmentError:
            s["off_route"] = True
        out.append(s)
    return out


def _overlap(a0: float, a1: float, b0: float, b1: float) -> float:
    return max(0.0, min(a1, b1) - max(a0, b0))


def stats(seg: dict, result: dict) -> dict:
    """What lies inside a segment, and its risk index (annex 4 formula on the km of sections it covers)."""
    k0, k1 = seg["from"]["km"], seg["to"]["km"]
    length = max(k1 - k0, 0.0)
    covered = []
    for s in result.get("sections") or []:
        o = _overlap(k0, k1, s["from_km"], s["to_km"])
        if o > 0:
            covered.append({"index": s["index"], "key": s["key"], "from_km": s["from_km"], "to_km": s["to_km"],
                            "overlap_km": round(o, 2), "level": s.get("level"), "pct": s.get("pct"),
                            "provisional": bool(s.get("provisional")), "road": s.get("road"),
                            "places": (s.get("places") or [])[:6]})
    # by the sections it covers (annex 4 formula on their km) — the segment's own grid (below) comes first
    by_sections = K.route_score([{"level": c["level"], "length_km": c["overlap_km"], "provisional": c["provisional"]}
                                 for c in covered])
    grid = (result.get("segment_grids") or {}).get(seg["id"])

    def inside(km: float) -> bool:
        return k0 <= km <= k1

    events = [e for e in result.get("events") or [] if inside(e["km"])]
    kinds = Counter(e["kind"] for e in events)
    sharp_observed = sum(1 for e in events if e["kind"] == "observed_bend" and e.get("sub") == "sharp")
    spots = [s for s in result.get("black_spots") or [] if not s.get("hidden") and inside(s["km"])]
    bends = [b for b in result.get("bends") or [] if inside(b["km"])]
    series = [s for s in result.get("series") or [] if _overlap(k0, k1, s["from_km"], s["to_km"]) > 0]
    bridges = [b for b in result.get("bridges") or [] if inside(b["km"])]
    fleet_events, by_type, fleet_score = 0.0, Counter(), 0.0
    for f in result.get("fleet") or []:
        o = _overlap(k0, k1, f["from_km"], f["to_km"])
        if o <= 0:
            continue
        share = o / max(f["to_km"] - f["from_km"], 1e-6)      # a stretch partly inside: its share of events
        fleet_events += f["events"] * share
        for t, n in (f.get("by_type") or {}).items():
            by_type[t] += n * share
        fleet_score = max(fleet_score, float(f.get("score") or 0))
    return {
        "length_km": round(length, 2), "sections": covered,
        # the segment's risk level: its own annex 3 grid (what lies inside it, field survey of its main
        # section); before its first computation, the index of the sections it covers
        "score": ({k: grid[k] for k in ("total", "max", "pct", "level", "provisional", "grid_filled", "grid_total")}
                  | {"method": "grid", "survey_section": grid.get("survey_section")}) if grid
                 else (by_sections | {"method": "sections"}),
        "by_sections": by_sections,
        "grid": grid["values"] if grid else None,
        "counts": {
            "black_spots": len(spots), "potholes": kinds["pothole"], "traffic_signs": kinds["traffic_sign"],
            "parked_vehicles": kinds["parked_vehicle"], "speed_bumps": kinds["speed_bump"],
            "accidents": kinds["accident"], "fleet_black_spots": kinds["hotspot"],
            "bends": len(bends), "sharp_bends": sum(1 for b in bends if b.get("sharp")), "bend_series": len(series),
            "bridges": len(bridges), "observed_bends": kinds["observed_bend"], "observed_sharp_bends": sharp_observed,
            "observed_series": kinds["observed_series"], "observed_bridges": kinds["observed_bridge_after_bend"],
            "fleet_events": round(fleet_events),
        },
        "fleet": {"events": round(fleet_events), "max_score": round(fleet_score, 4),
                  "by_type": {t: round(n) for t, n in by_type.most_common() if round(n) > 0}},
        "black_spots": [s["id"] for s in spots],
    }


def geometry(seg: dict, line: Sequence[KmPoint]) -> List[Tuple[float, float]]:
    """The segment's road on the map."""
    k0, k1 = seg["from"]["km"], seg["to"]["km"]
    pts = [(seg["from"]["lat"], seg["from"]["lon"])]
    pts += [(la, lo) for km, la, lo in line if k0 < km < k1]
    pts.append((seg["to"]["lat"], seg["to"]["lon"]))
    return pts


def out(segments: Optional[Sequence[dict]], result: Optional[dict]) -> List[dict]:
    """The segments as the console shows them: as saved, with what lies inside and their road."""
    if not segments:
        return []
    if not result:
        return [dict(s) for s in segments]
    line = line_of(result)
    return [{**s, **stats(s, result), "geometry": geometry(s, line)} for s in segments]
