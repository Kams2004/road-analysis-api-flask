"""
ARR service: routes (itinéraires), their analysis per direction, the preliminary analysis.

compute()  route line from OSRM (all stops, full geometry + manoeuvres) → validated hazards
           (potholes, signs, parked vehicles), community accident reports, fleet exceptions
           (m08 path_risk), stretches filmed by the dashcams (job track points), the OpenStreetMap
           extract → analysis.analyse() → stored with the analyst's work.
rescore()  the analyst changed a value / hid a black spot: section and route scores recomputed
           from the stored automatic values, without re-reading the data.
"""
from __future__ import annotations

import asyncio
import copy
import logging
import os
import threading
from datetime import datetime
from typing import Dict, List, Optional, Sequence, Tuple

import httpx
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.modules.m03_maps import google_line
from app.modules.m15_road_risk import analysis as A
from app.modules.m15_road_risk import criteria as K
from app.modules.m15_road_risk import geometry as G
from app.modules.m15_road_risk import google_lines as GLS
from app.modules.m15_road_risk import segments as SEG
from app.modules.m15_road_risk.models.arr import ArrAnalysis, ArrPreliminary, ArrRoute
from app.modules.m15_road_risk.seed_routes import SEED_ROUTES

log = logging.getLogger(__name__)
LatLon = Tuple[float, float]

DIRECTIONS = ("forward", "reverse")
HAZARD_CORRIDOR_M = 40.0
FLEET_CORRIDOR_M = 60.0
TRACK_CELL = 0.001               # filmed: a track point in this ≈ 110 m cell (or a neighbour)
PHOTO_RADIUS_M = 150.0
TURN_TYPES = {"turn", "end of road", "fork", "on ramp", "off ramp", "roundabout", "rotary",
              "roundabout turn", "exit roundabout", "exit rotary"}


class ArrError(Exception):
    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status, self.code, self.message = status, code, message


# ── OpenStreetMap extract ───────────────────────────────────────────────────────────────────

def osm_path() -> str:
    return os.environ.get("ARR_OSM_PATH", "/tmp/road_analysis/arr/arr_osm.sqlite")


def osm_pbf() -> Optional[str]:
    p = os.environ.get("ARR_OSM_PBF", "/osm")
    if os.path.isfile(p):
        return p
    if os.path.isdir(p):
        files = sorted(f for f in os.listdir(p) if f.endswith(".osm.pbf"))
        return os.path.join(p, files[0]) if files else None
    return None


_osm_lock = threading.Lock()
_osm: Dict[str, object] = {}
_extract_state: Dict[str, object] = {"running": False, "error": None, "started_at": None, "finished_at": None}


def osm_index():
    """The extract, opened once and reopened when the file changes; None when not extracted yet."""
    from app.modules.m15_road_risk.osm_index import OsmIndex
    p = osm_path()
    if not os.path.exists(p):
        return None
    mtime = os.path.getmtime(p)
    with _osm_lock:
        if _osm.get("mtime") != mtime:
            old = _osm.get("index")
            _osm["index"], _osm["mtime"] = OsmIndex(p), mtime
            if old is not None:
                try:
                    old.close()
                except Exception:
                    pass
        return _osm["index"]


def osm_status() -> dict:
    idx = None
    try:
        idx = osm_index()
    except Exception as e:                                   # pragma: no cover - corrupt file
        log.warning("ARR OSM extract unreadable: %s", e)
    return {"available": idx is not None, "meta": idx.meta() if idx else None, "pbf": bool(osm_pbf()),
            **{k: (v.isoformat() if isinstance(v, datetime) else v) for k, v in _extract_state.items()}}


def _claim() -> bool:
    """Cross-process lock (several API workers): a lock file next to the extract, stale after 1 h."""
    import time
    lock = osm_path() + ".lock"
    os.makedirs(os.path.dirname(lock), exist_ok=True)
    try:
        if os.path.exists(lock) and time.time() - os.path.getmtime(lock) > 3600:
            os.remove(lock)
        fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        os.write(fd, str(os.getpid()).encode())
        os.close(fd)
        return True
    except FileExistsError:
        return False


def start_extract() -> dict:
    """Rebuild the extract from the .pbf in a background thread (a few minutes)."""
    from app.modules.m15_road_risk.osm_extract import extract
    pbf = osm_pbf()
    if not pbf:
        raise ArrError(409, "no_osm_file", "No OpenStreetMap .pbf file is mounted on the server (ARR_OSM_PBF).")
    with _osm_lock:
        if _extract_state["running"] or not _claim():
            raise ArrError(409, "extract_running", "The OpenStreetMap extraction is already running.")
        _extract_state.update(running=True, error=None, started_at=datetime.utcnow(), finished_at=None)

    def run():
        try:
            extract(pbf, osm_path(), log=log.info)
        except Exception as e:                                # pragma: no cover
            log.exception("ARR OSM extraction failed")
            _extract_state["error"] = str(e)
        finally:
            _extract_state.update(running=False, finished_at=datetime.utcnow())
            try:
                os.remove(osm_path() + ".lock")
            except OSError:
                pass

    threading.Thread(target=run, name="arr-osm-extract", daemon=True).start()
    return osm_status()


def extract_if_missing() -> None:
    """At start-up: build the extract once when the .pbf is mounted and no extract exists yet."""
    if os.path.exists(osm_path()) or not osm_pbf():
        return
    try:
        start_extract()
        log.info("ARR: OpenStreetMap extraction started in the background")
    except ArrError as e:
        log.info("ARR: OpenStreetMap extraction not started: %s", e.message)


# ── routes ──────────────────────────────────────────────────────────────────────────────────

async def seed(db: AsyncSession) -> None:
    """The specification's routes (§5.1.2), added once (an administrator may edit / delete them)."""
    have = set((await db.execute(select(ArrRoute.seed_key).where(ArrRoute.seed_key.is_not(None)))).scalars())
    pos = (await db.execute(select(func.coalesce(func.max(ArrRoute.position), 0)))).scalar() or 0
    added = False
    for r in SEED_ROUTES:
        if r["key"] in have:
            continue
        pos += 1
        db.add(ArrRoute(name=r["name"], region=r["region"], stops=r["stops"], seed_key=r["key"], position=pos,
                        notes=r.get("notes")))
        added = True
    if added:
        await db.commit()


async def list_routes(db: AsyncSession) -> List[dict]:
    await seed(db)
    routes = (await db.execute(select(ArrRoute).order_by(ArrRoute.position, ArrRoute.name))).scalars().all()
    # the stored results weigh up to 1.5 MB each: only these parts of them are read
    res = ArrAnalysis.result
    rows = (await db.execute(select(ArrAnalysis.route_id, ArrAnalysis.direction, res["length_km"], res["route_score"],
                                    res["counts"], ArrAnalysis.computed_at))).all()
    summ: Dict[str, dict] = {}
    for rid, d, length_km, score, counts, at in rows:
        if length_km is not None:
            summ.setdefault(rid, {})[d] = {
                "length_km": length_km, "level": (score or {}).get("level"), "pct": (score or {}).get("pct"),
                "black_spots": (counts or {}).get("black_spots"), "sections": (counts or {}).get("sections"),
                "computed_at": at.isoformat() if at else None}
    return [route_out(r, summ.get(r.id, {})) for r in routes]


OVERVIEW_TOLERANCE_M = 6.0     # maps: a route line keeps every bend that departs more than this from a chord
GEOMETRY_VERSION = 2           # cached ArrRoute.geometry lines older than this were cut every 300 m: redone


def _thin(line: Sequence[LatLon], tolerance_m: float = OVERVIEW_TOLERANCE_M) -> List[List[float]]:
    """The line with fewer points but the road's shape kept (Douglas–Peucker, see geometry.keep_shape)."""
    pts = [(float(la), float(lo)) for la, lo in line]
    keep = G.keep_shape(pts, tolerance_m)
    return [[round(a, 5), round(b, 5)] for (a, b), kept in zip(pts, keep) if kept]


# The national triangle (Douala – Yaoundé – Bafoussam – Douala: N3, N4, N5): the main axes the live map
# shows by default. Via points keep the routing on those roads.
TRIANGLE_STOPS: List[LatLon] = [
    (4.0511, 9.7679),    # Douala
    (3.8001, 10.1349),   # Édéa (N3)
    (3.8667, 11.5167),   # Yaoundé
    (4.7500, 11.2333),   # Bafia (N4)
    (5.4778, 10.4176),   # Bafoussam
    (4.9547, 9.9404),    # Nkongsamba (N5)
    (4.0511, 9.7679),    # Douala
]
_TRIANGLE: Dict[str, List[List[float]]] = {}


async def triangle_line(db: Optional[AsyncSession] = None, google_key: Optional[str] = None) -> List[List[float]]:
    """The national triangle's road (routed once per process; [] while routing is unavailable), on
    Google's drawing of it for an account on that map."""
    if db is not None and google_key:
        lines = await GLS.get_many(db, google_key, [TRIANGLE_STOPS], osrm_route, overview=True, wait_s=2.0)
        if lines:
            return next(iter(lines.values()))
    if "line" not in _TRIANGLE:
        try:
            pts, _ = await osrm_route(TRIANGLE_STOPS)
            _TRIANGLE["line"] = _thin(pts)
        except Exception:
            return []
    return _TRIANGLE["line"]


async def _osrm_json(url: str) -> dict:
    async with httpx.AsyncClient(timeout=60) as c:
        return (await c.get(url)).json()


async def route_preview(stops: Sequence[LatLon], google_key: Optional[str] = None) -> dict:
    """The road through the stops of a route being drawn: its line, length and time, leg by leg."""
    coords = ";".join(f"{lon:.6f},{lat:.6f}" for lat, lon in stops)
    url = (f"{settings.OSRM_BASE_URL.rstrip('/')}/route/v1/{settings.OSRM_PROFILE}/{coords}"
           "?overview=full&geometries=geojson&continue_straight=true")
    try:
        data = await _osrm_json(url)
    except Exception as e:
        raise ArrError(502, "routing_unavailable", f"Routing service unavailable: {e}")
    if data.get("code") != "Ok" or not data.get("routes"):
        raise ArrError(404, "no_route", data.get("message") or "No route found through these stops.")
    rt = data["routes"][0]
    line = [(lat, lon) for lon, lat in rt["geometry"]["coordinates"]]
    if google_key:
        line = await google_line.redraw(google_key, line)
    return {"line": _thin(line), "length_km": round(rt["distance"] / 1000, 1),
            "duration_min": round(rt["duration"] / 60),
            "legs": [{"km": round(l["distance"] / 1000, 1), "min": round(l["duration"] / 60)} for l in rt.get("legs", [])]}


async def routes_geometry(db: AsyncSession, google_key: Optional[str] = None) -> List[dict]:
    """Every route's road for the overview map: the road through its stops (routed once, kept until the
    stops change), else the line of its forward analysis. `google_key` (an account on the Google map):
    the road as Google's map draws it."""
    await seed(db)
    routes = (await db.execute(select(ArrRoute).order_by(ArrRoute.position, ArrRoute.name))).scalars().all()
    scores = dict((await db.execute(select(ArrAnalysis.route_id, ArrAnalysis.result["route_score"])
                                    .where(ArrAnalysis.direction == "forward"))).all())
    on_google = await GLS.get_many(db, google_key, [GLS.stops_of(r) for r in routes], osrm_route, overview=True)
    out, changed = [], False
    for r in routes:
        score = scores.get(r.id)
        line: List[List[float]] = on_google.get(GLS.key_of(GLS.stops_of(r))) or []
        # the road as routed through the stops (full detail, simplified), kept until the stops change;
        # else the analysis' line (a point every 100 m), else the stops only (routing down)
        key = ";".join(f"{float(x['lat']):.5f},{float(x['lon']):.5f}" for x in r.stops or [])
        g = r.geometry or {}
        if line:
            pass
        elif g.get("stops") == key and g.get("v") == GEOMETRY_VERSION and g.get("line"):
            line = g["line"]
        elif len(r.stops or []) >= 2:
            try:
                pts, _ = await osrm_route([(float(x["lat"]), float(x["lon"])) for x in r.stops])
                line = _thin(pts)
                r.geometry = {"stops": key, "v": GEOMETRY_VERSION, "line": line}
                changed = True
            except Exception:
                line = []
        if not line and score:
            a = await get_analysis(db, r.id, "forward")
            if a and a.result and a.result.get("sections"):
                line = _thin([(la, lo) for _, la, lo in SEG.line_of(a.result)])
        if not line:
            line = [[float(x["lat"]), float(x["lon"])] for x in r.stops or []]
        out.append({"id": r.id, "name": r.name, "region": r.region,
                    "level": (score or {}).get("level"), "computed": bool(score), "line": line})
    if changed:
        await db.commit()
    return out


async def all_segments(db: AsyncSession, google_key: Optional[str] = None) -> List[dict]:
    """Every analyst's segment of every route (live map): what lies inside, its level, its road."""
    # the results are heavy: only those of the analyses that have segments are loaded
    has = [i for i, sg in (await db.execute(select(ArrAnalysis.id, ArrAnalysis.segments))).all() if sg]
    rows = (await db.execute(select(ArrAnalysis, ArrRoute).join(ArrRoute, ArrRoute.id == ArrAnalysis.route_id)
                             .where(ArrAnalysis.id.in_(has)))).all() if has else []
    lines = await GLS.get_many(db, google_key, [GLS.stops_of(r, a.direction) for a, r in rows], osrm_route, wait_s=3.0)
    out = []
    for a, r in rows:
        if not a.result:
            continue
        segments = SEG.out(a.segments, a.result)
        pts = lines.get(GLS.key_of(GLS.stops_of(r, a.direction)))
        if pts:
            line = GLS.Line(pts, float(a.result.get("length_km") or 0))
            segments = GLS.draw_segments(segments, line) if line.fits else segments
        for sg in segments:
            sg = {k: v for k, v in sg.items() if k != "grid"}
            out.append({**sg, "route_id": a.route_id, "route_name": r.name, "direction": a.direction})
    return out


def route_out(r: ArrRoute, summary: Optional[dict] = None) -> dict:
    return {"id": r.id, "name": r.name, "region": r.region, "stops": r.stops, "notes": r.notes,
            "seeded": bool(r.seed_key), "updated_at": r.updated_at.isoformat() if r.updated_at else None,
            "analyses": summary or {}}


async def get_route(db: AsyncSession, route_id: str) -> ArrRoute:
    r = await db.get(ArrRoute, route_id)
    if not r:
        raise ArrError(404, "route_not_found", "Route not found.")
    return r


async def get_analysis(db: AsyncSession, route_id: str, direction: str, create: bool = False) -> Optional[ArrAnalysis]:
    if direction not in DIRECTIONS:
        raise ArrError(422, "bad_direction", "direction must be 'forward' or 'reverse'.")
    a = (await db.execute(select(ArrAnalysis).where(ArrAnalysis.route_id == route_id,
                                                    ArrAnalysis.direction == direction))).scalar_one_or_none()
    if a is None and create:
        a = ArrAnalysis(route_id=route_id, direction=direction, values={}, spot_notes={}, manual_spots=[])
        db.add(a)
        await db.flush()
    return a


# parts of a stored result that only the server reads (segments, road-book): a third of its weight
_KEPT_HERE = ("bends", "series", "events", "fleet", "segment_grids")


def analysis_out(r: ArrRoute, a: Optional[ArrAnalysis], direction: str) -> dict:
    return {"route": route_out(r), "direction": direction,
            "result": {k: v for k, v in a.result.items() if k not in _KEPT_HERE} if a and a.result else None,
            "cuts_km": a.cuts_km if a else None, "observation": a.observation if a else None,
            "manual_spots": a.manual_spots if a else [],
            "segments": SEG.out(a.segments, a.result) if a else [],
            "computed_at": a.computed_at.isoformat() if a and a.computed_at else None,
            "updated_by": a.updated_by if a else None,
            "updated_at": a.updated_at.isoformat() if a and a.updated_at else None}


async def drawn(db: AsyncSession, out: dict, route: ArrRoute, google_key: Optional[str]) -> dict:
    """The answer of an analysis, drawn on Google's road for an account on that map."""
    if not google_key or not out.get("result"):
        return out
    stops = GLS.stops_of(route, out["direction"])
    lines = await GLS.get_many(db, google_key, [stops], osrm_route)
    return await asyncio.to_thread(GLS.draw_analysis, out, lines.get(GLS.key_of(stops)))


# ── data along the route ────────────────────────────────────────────────────────────────────

async def osrm_route(stops: Sequence[LatLon]) -> Tuple[List[LatLon], List[LatLon]]:
    """(line, junction-turn positions) through all stops."""
    coords = ";".join(f"{lon:.6f},{lat:.6f}" for lat, lon in stops)
    url = (f"{settings.OSRM_BASE_URL.rstrip('/')}/route/v1/{settings.OSRM_PROFILE}/{coords}"
           "?overview=full&geometries=geojson&steps=true&continue_straight=true")
    try:
        async with httpx.AsyncClient(timeout=90) as c:
            resp = await c.get(url)
        data = resp.json()
    except Exception as e:
        raise ArrError(502, "routing_unavailable", f"Routing service unavailable: {e}")
    if data.get("code") != "Ok" or not data.get("routes"):
        raise ArrError(404, "no_route", data.get("message") or "No route found through these stops.")
    rt = data["routes"][0]
    line = [(lat, lon) for lon, lat in rt["geometry"]["coordinates"]]
    turns: List[LatLon] = []
    for leg in rt.get("legs", []):
        for st in leg.get("steps", []):
            m = st.get("maneuver") or {}
            typ, mod = m.get("type"), (m.get("modifier") or "")
            if typ in TURN_TYPES or (typ in ("continue", "new name", "merge") and mod in (
                    "left", "right", "sharp left", "sharp right", "uturn")):
                lon, lat = m["location"]
                turns.append((lat, lon))
    return line, turns


def _bbox(points: Sequence[LatLon], pad_m: float) -> Tuple[float, float, float, float]:
    pad = pad_m / 111_000 + 0.001
    lats = [p[0] for p in points]
    lons = [p[1] for p in points]
    return min(lats) - pad, max(lats) + pad, min(lons) - pad, max(lons) + pad


async def _items(db: AsyncSession, line, points: Sequence[LatLon]) -> Tuple[List[A.Point], list, list]:
    """Validated hazards and accident reports placed on the route; fleet sections and black spots."""
    from app.modules.m06_hazards.models.hazard import Hazard, HazardStatus
    from app.modules.m08_historical import path_risk as P
    from app.modules.m11_community.models.signalement import Signalement, SignalementStatus, SignalementType

    s, n, w, e = _bbox(points, HAZARD_CORRIDOR_M)
    items: List[A.Point] = []
    rows = (await db.execute(select(Hazard.type, Hazard.subtype, Hazard.code, Hazard.latitude, Hazard.longitude).where(
        Hazard.status == HazardStatus.active.value,
        Hazard.type.in_(["pothole", "degraded_road", "traffic_sign", "parked_vehicle", "speed_bump"]),
        Hazard.latitude.between(s, n), Hazard.longitude.between(w, e)))).all()
    for typ, sub, code, la, lo in rows:
        hit = line.nearest(la, lo, HAZARD_CORRIDOR_M)
        if hit:
            # a pothole detection accepted as "degraded road" (validation) counts as one
            kind = "degraded_road" if typ == "pothole" and sub == "degraded_road" else typ
            items.append(A.Point(hit[0], la, lo, kind, sub, code))
    rows = (await db.execute(select(Signalement.id, Signalement.latitude, Signalement.longitude,
                                    Signalement.description, Signalement.reported_at).where(
        Signalement.type == SignalementType.accident, Signalement.status != SignalementStatus.rejete,
        Signalement.latitude.between(s, n), Signalement.longitude.between(w, e)))).all()
    for sid, la, lo, desc, at in rows:
        hit = line.nearest(la, lo, HAZARD_CORRIDOR_M * 2)
        if hit:
            items.append(A.Point(hit[0], la, lo, "accident", ref=sid,
                                 info={"description": (desc or "")[:120], "date": at.date().isoformat() if at else None}))

    fleet_units: list = []
    fleet_detail: list = []                         # the same stretches with their exceptions (segments)
    try:
        # the fleet path risk on a simplified line (every ≈ 50 m is plenty for 60 m corridors)
        wp = [(float(a), float(b)) for a, b in zip(line.lat[::5], line.lon[::5])]
        if len(wp) >= 2:
            pr = await P.path_risk(db, wp, FLEET_CORRIDOR_M, 500.0)
            ratio = line.length_m / max(pr["length_km"] * 1000, 1)
            for sec in pr["sections"]:
                fleet_units.append((sec["from_km"] * 1000 * ratio, sec["to_km"] * 1000 * ratio,
                                    float(sec["score"]), bool(sec["has_data"])))
                if sec.get("has_data"):
                    fleet_detail.append({"from_m": sec["from_km"] * 1000 * ratio, "to_m": sec["to_km"] * 1000 * ratio,
                                         "score": round(float(sec["score"]), 4), "events": int(sec.get("events") or 0),
                                         "by_type": dict(sec.get("events_by_type") or {})})
            for h in pr["hotspots"]:
                items.append(A.Point(h["km"] * 1000 * ratio, h["latitude"], h["longitude"], "hotspot",
                                     ref=h["grid_cell_id"], info={"score": h["score"], "events": h["events"]}))
    except Exception:                                          # pragma: no cover - fleet data optional
        log.exception("ARR: fleet path risk failed")
    return items, fleet_units, fleet_detail


async def _filmed(db: AsyncSession, line, points: Sequence[LatLon]) -> List[Tuple[float, float]]:
    """Stretches of the route within ≈ 110 m of a dashcam track point."""
    from sqlalchemy import Numeric, cast
    from app.modules.m07_ingestion.models.job_track_point import JobTrackPoint as T

    s, n, w, e = _bbox(points, 200)
    rl = func.round(cast(T.latitude, Numeric), 3)
    ro = func.round(cast(T.longitude, Numeric), 3)
    cells = {(round(float(a) * 1000), round(float(b) * 1000)) for a, b in (await db.execute(
        select(rl, ro).where(T.latitude.between(s, n), T.longitude.between(w, e)).distinct())).all()}
    spans: List[Tuple[float, float]] = []
    if not cells:
        return spans
    cur = None
    for m, la, lo in zip(line.s[::10], line.lat[::10], line.lon[::10]):          # every 100 m
        ci, cj = round(la * 1000), round(lo * 1000)
        hit = any((ci + di, cj + dj) in cells for di in (-1, 0, 1) for dj in (-1, 0, 1))
        if hit and cur is None:
            cur = float(m)
        elif not hit and cur is not None:
            spans.append((cur, float(m)))
            cur = None
    if cur is not None:
        spans.append((cur, line.length_m))
    return spans


async def _photos(db: AsyncSession, spots: List[dict]) -> None:
    """Each black spot gets the closest dashcam picture within PHOTO_RADIUS_M (a detection's image)."""
    from app.modules.m03_maps.osrm import geo
    from app.modules.m06_hazards.models.detection import Detection as D

    for sp in spots:
        if sp.get("photo"):                                    # a video picture of the place itself
            continue
        la, lo = sp["latitude"], sp["longitude"]
        d = PHOTO_RADIUS_M / 111_000
        rows = (await db.execute(select(D.id, D.image_url, D.latitude, D.longitude).where(
            D.image_url.is_not(None), D.latitude.between(la - d, la + d), D.longitude.between(lo - d, lo + d)
        ).limit(50))).all()
        best = None
        for did, url, a, b in rows:
            dist = geo.haversine_m(la, lo, a, b)
            if dist <= PHOTO_RADIUS_M and (best is None or dist < best[0]):
                best = (dist, did, url)
        if best:
            sp["photo"] = {"detection_id": best[1], "image_url": best[2], "distance_m": round(best[0])}


async def compute(db: AsyncSession, route_id: str, direction: str, user: Optional[str]) -> dict:
    from app.modules.m15_road_risk.osm_index import RouteLine
    r = await get_route(db, route_id)
    stops = [(float(s["lat"]), float(s["lon"])) for s in r.stops or []]
    if len(stops) < 2:
        raise ArrError(422, "too_few_stops", "A route needs at least two stops.")
    if direction == "reverse":
        stops = stops[::-1]
    a = await get_analysis(db, route_id, direction, create=True)
    line_pts, turns = await osrm_route(stops)
    line = await asyncio.to_thread(RouteLine, line_pts, 10.0)
    turns_m = [h[0] for h in (line.nearest(la, lo, 30.0) for la, lo in turns) if h]
    items, fleet_units, fleet_detail = await _items(db, line, line_pts)
    filmed = await _filmed(db, line, line_pts)
    from app.modules.m15_road_risk import road_service
    observed, views = await road_service.along_route(db, line)
    spans = []
    for sg in a.segments or []:
        ha = line.nearest(sg["from"]["lat"], sg["from"]["lon"], SEG.MAX_OFF_ROUTE_M)
        hb = line.nearest(sg["to"]["lat"], sg["to"]["lon"], SEG.MAX_OFF_ROUTE_M)
        if ha and hb:
            spans.append((sg["id"], min(ha[0], hb[0]), max(ha[0], hb[0])))
    inp = A.Inputs(points=line_pts, junction_turns_m=turns_m, osm=osm_index(), items=items, segments=spans,
                   fleet_units=fleet_units, filmed_m=filmed, cuts_km=a.cuts_km, values=a.values or {},
                   spot_notes=a.spot_notes or {}, manual_spots=a.manual_spots or [],
                   observed=observed, views=views, fleet_detail=fleet_detail)
    result = await asyncio.to_thread(A.analyse, inp)
    await _photos(db, result["black_spots"])
    result["stops"] = [{"label": s.get("label"), "lat": s["lat"], "lon": s["lon"]}
                       for s in (r.stops if direction == "forward" else r.stops[::-1])]
    a.result = result
    if a.segments:                                    # the line may have moved: ends placed on it again
        a.segments = SEG.replace(a.segments, result)
    a.computed_at = datetime.utcnow()
    a.updated_by = user
    await db.commit()
    return analysis_out(r, a, direction)


def rescore(result: dict, values: dict, spot_notes: dict) -> dict:
    """Scores from the stored automatic values + the analyst's values and black-spot notes."""
    res = copy.deepcopy(result)
    for sp in res["black_spots"]:
        note = spot_notes.get(sp["id"]) or {}
        sp["note"], sp["hidden"] = note.get("note"), bool(note.get("hidden"))
    visible = {sp["id"] for sp in res["black_spots"] if not sp["hidden"]}
    by_id = {sp["id"]: sp for sp in res["black_spots"]}
    for sec in res["sections"]:
        mine = [by_id[i] for i in sec["black_spots"] if i in visible]
        n = len(mine)
        bs = sec["values"]["black_spot"]
        bs["auto"] = "several" if n > 1 else "one" if n else "none"
        bs["evidence"] = (f"{n} point(s) noir(s) : " + "; ".join(f"PK {s['km']:.1f} {s['label']}" for s in mine[:4])
                          ) if n else "Aucun point noir détecté"
        saved = values.get(sec["key"], {})
        for key, v in sec["values"].items():
            sv = saved.get(key)
            v["overridden"] = sv is not None and "value" in sv
            v["note"] = (sv or {}).get("note")
            v["value"] = sv["value"] if v["overridden"] else v["auto"]
        sec.update(K.section_score({k: v["value"] for k, v in sec["values"].items()}))
    # the analyst's segments: same black spots and field-survey values (from their survey section)
    for g in (res.get("segment_grids") or {}).values():
        mine = [s for s in res["black_spots"] if s["id"] in visible and g["from_m"] <= s["along_m"] <= g["to_m"]]
        n = len(mine)
        bs = g["values"]["black_spot"]
        bs["auto"] = "several" if n > 1 else "one" if n else "none"
        bs["evidence"] = (f"{n} point(s) noir(s) : " + "; ".join(f"PK {s['km']:.1f} {s['label']}" for s in mine[:4])
                          ) if n else "Aucun point noir détecté"
        saved = values.get(g.get("survey_key") or "", {})
        for key, v in g["values"].items():
            sv = saved.get(key)
            v["overridden"] = sv is not None and "value" in sv
            v["note"] = (sv or {}).get("note")
            v["value"] = sv["value"] if v["overridden"] else v["auto"]
        g.update(K.section_score({k: v["value"] for k, v in g["values"].items()}))
    res["route_score"] = K.route_score(res["sections"])
    res["counts"]["black_spots"] = len(visible)
    res["observation"] = A.observation(res)
    return res


async def update(db: AsyncSession, route_id: str, direction: str, body: dict, user: Optional[str]) -> dict:
    """Analyst's changes. Values / notes / observation: rescored at once; cuts or own black spots:
    the analysis is recomputed."""
    r = await get_route(db, route_id)
    a = await get_analysis(db, route_id, direction, create=True)
    recompute = False
    if "values" in body and body["values"] is not None:
        vals = copy.deepcopy(a.values or {})
        for sec_key, crit in body["values"].items():
            cur = vals.setdefault(sec_key, {})
            for key, v in (crit or {}).items():
                if key not in K.BY_KEY:
                    raise ArrError(422, "unknown_criterion", f"Unknown criterion '{key}'.")
                if v is None:                                  # back to the automatic value
                    cur.pop(key, None)
                    continue
                if "value" in v and v["value"] is not None and K.BY_KEY[key].score(v["value"]) is None:
                    raise ArrError(422, "bad_value", f"'{v['value']}' is not an option of '{key}'.")
                cur[key] = {k: v[k] for k in ("value", "note") if k in v}
            if not cur:
                vals.pop(sec_key, None)
        a.values = vals
    if "spot_notes" in body and body["spot_notes"] is not None:
        notes = copy.deepcopy(a.spot_notes or {})
        for sid, v in body["spot_notes"].items():
            if v is None:
                notes.pop(sid, None)
            else:
                notes[sid] = {"note": (v.get("note") or None), "hidden": bool(v.get("hidden"))}
        a.spot_notes = notes
    if "observation" in body:
        a.observation = (body.get("observation") or "").strip() or None
    if "segments" in body and body["segments"] is not None:
        if not a.result:
            raise ArrError(422, "not_computed", "Compute the route first: segments are placed on its line.")
        try:
            a.segments = SEG.clean(body["segments"], a.result) or None
        except SEG.SegmentError as e:
            raise ArrError(422, e.code, str(e))
        recompute = True                                  # each segment's own grid comes from the analysis
    if "cuts_km" in body:
        cuts = body["cuts_km"]
        a.cuts_km = sorted({round(float(c), 2) for c in cuts}) if cuts else None
        recompute = True
    if "manual_spots" in body and body["manual_spots"] is not None:
        a.manual_spots = [{"id": s.get("id") or f"manual@{float(s['km']) * 1000:.0f}", "km": float(s["km"]),
                           "label": (s.get("label") or "Point noir").strip()[:200],
                           "categories": [c for c in (s.get("categories") or []) if c in K.CATEGORIES],
                           "latitude": s.get("latitude"), "longitude": s.get("longitude")}
                          for s in body["manual_spots"]]
        recompute = True
    a.updated_by = user
    a.updated_at = datetime.utcnow()
    if recompute and a.result:
        await db.commit()
        return await compute(db, route_id, direction, user)
    if a.result:
        a.result = rescore(a.result, a.values or {}, a.spot_notes or {})
    await db.commit()
    return analysis_out(r, a, direction)


# ── preliminary analysis ────────────────────────────────────────────────────────────────────

async def get_preliminary(db: AsyncSession) -> ArrPreliminary:
    p = await db.get(ArrPreliminary, 1)
    if p is None:
        p = ArrPreliminary(id=1, values={})
        db.add(p)
        await db.commit()
    return p
