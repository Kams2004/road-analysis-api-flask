"""
Road analysis of the journey videos — storage, places, runs.

run_for_job()   one video: its track points → road_events.detect() → pictures (when the video file
                is there) → events stored (the previous run's events of that video replaced) → merged
                into places → RoadRun updated, job history entry "road_analysis".
merge()         an event joins the place of the same kind, same direction (± HEADING_DEG), apex within
                PLACE_M[kind]; otherwise it starts a new place. A place's figures are recomputed
                from all its events (passes, median radius / speeds, highest sideways acceleration,
                latest pictures). A reviewed place (confirmed / rejected) keeps its status.
along_route()   places and views near an ARR route, in its direction of travel.
"""
from __future__ import annotations

import logging
import math
import statistics as st
from collections import Counter
from datetime import datetime
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

import httpx
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.modules.m15_road_risk import road_events as RE
from app.modules.m15_road_risk.models.road import RoadEvent, RoadLocation, RoadRun

log = logging.getLogger(__name__)

KINDS = ("bend", "series", "bridge_after_bend")
PLACE_M = {"bend": 50.0, "series": 120.0, "bridge_after_bend": 100.0}
HEADING_DEG = 45.0
MERGE_LOCK = 7_412_309_015


def _hdiff(a: float, b: float) -> float:
    return abs((a - b + 180) % 360 - 180)


def _dist(a, b) -> float:
    return RE._dist(a, b)


# ── matching through the routing service ────────────────────────────────────────────────────

async def osrm_match(points: List[Tuple[float, float]], timestamps: List[int]) -> Optional[dict]:
    coords = ";".join(f"{lon:.6f},{lat:.6f}" for lat, lon in points)
    params = ("geometries=geojson&overview=full&steps=true&gaps=split&tidy=true"
              f"&timestamps={';'.join(str(t) for t in timestamps)}"
              f"&radiuses={';'.join(f'{RE.MATCH_RADIUS_M:.0f}' for _ in points)}")
    url = f"{settings.OSRM_BASE_URL.rstrip('/')}/match/v1/{settings.OSRM_PROFILE}/{coords}?{params}"
    async with httpx.AsyncClient(timeout=30) as c:
        r = await c.get(url)
    return r.json()


async def osrm_route(points: List[Tuple[float, float]], bearings: Optional[List[int]] = None) -> Optional[dict]:
    """The road through these points, in order (fills the gaps of the matching, checks bends). With
    `bearings`, each point is snapped onto a road going that way (± RE.ROAD_BEARING_DEG)."""
    coords = ";".join(f"{lon:.6f},{lat:.6f}" for lat, lon in points)
    url = (f"{settings.OSRM_BASE_URL.rstrip('/')}/route/v1/{settings.OSRM_PROFILE}/{coords}"
           "?overview=full&geometries=geojson&continue_straight=true")
    if bearings:
        url += "&bearings=" + ";".join(f"{int(b) % 360},{RE.ROAD_BEARING_DEG}" for b in bearings)
        url += "&radiuses=" + ";".join(f"{RE.ROAD_MAX_SNAP_M:.0f}" for _ in points)
    async with httpx.AsyncClient(timeout=30) as c:
        r = await c.get(url)
    return r.json()


# ── runs ────────────────────────────────────────────────────────────────────────────────────

async def settings_of(db):
    from app.core.settings_service import get_section
    return await get_section(db, "road_analysis")


async def get_run(db: AsyncSession, job_id: str) -> Optional[RoadRun]:
    return await db.get(RoadRun, job_id)


async def set_choice(db: AsyncSession, job_id: str, enabled: Optional[bool]) -> None:
    """The upload's choice (None = the default setting applies when the job is processed)."""
    if enabled is None:
        return
    run = await db.get(RoadRun, job_id)
    if run is None:
        db.add(RoadRun(job_id=job_id, enabled=enabled, status="pending" if enabled else "off"))
    else:
        run.enabled = enabled
        run.status = "pending" if enabled else "off"


async def wanted(db: AsyncSession, job_id: str) -> bool:
    run = await db.get(RoadRun, job_id)
    if run is not None:
        return bool(run.enabled)
    return bool((await settings_of(db)).enabled_by_default)


async def _track(db: AsyncSession, job) -> List[RE.TrackPoint]:
    from app.modules.m07_ingestion.models.job_track_point import JobTrackPoint as T
    rows = (await db.execute(select(T.video_time_s, T.frame_number, T.latitude, T.longitude, T.speed_kmh, T.recorded_at)
                             .where(T.job_id == job.id).order_by(T.frame_number))).all()
    fps = job.fps or 25.0
    return [RE.TrackPoint(float(s) if s is not None else (fn or 0) / fps, la, lo, v, at)
            for s, fn, la, lo, v, at in rows]


async def run_for_job(db: AsyncSession, job, video_path: Optional[str], requested_by: Optional[str] = None,
                      match=osrm_match, route=osrm_route) -> RoadRun:
    """Analyse one processed job. Never raises: a failure is recorded on its RoadRun."""
    import asyncio
    from app.modules.m07_ingestion import job_service
    from app.modules.m15_road_risk import service as S

    cfg = await settings_of(db)
    run = await db.get(RoadRun, job.id)
    if run is None:
        run = RoadRun(job_id=job.id, enabled=True)
        db.add(run)
    run.enabled = True
    run.status, run.error, run.started_at, run.finished_at = "running", None, datetime.utcnow(), None
    run.runs = (run.runs or 0) + 1
    if requested_by:
        run.requested_by = requested_by
    await db.commit()
    try:
        points = await _track(db, job)
        osm = None
        try:
            osm = S.osm_index()
        except Exception:
            log.warning("road analysis: OpenStreetMap extract unreadable", exc_info=True)
        events, matched = await RE.detect(points, match, osm, route=route, bends=cfg.bends, series=cfg.series,
                                          bridges=cfg.bridge_after_bend, views=cfg.views,
                                          view_every_m=cfg.view_every_km * 1000)
        n_frames = 0
        reused = False
        if video_path and cfg.frames:
            shots = sorted({s for e in events for _, s in e.shots})
            pics = await asyncio.to_thread(RE.grab_frames, video_path, shots)
            n_frames = await asyncio.to_thread(_store_frames, job.id, events, pics)
        elif cfg.frames:
            # no video now: the pictures of the previous run, for the events found again
            old = (await db.execute(select(RoadEvent).where(RoadEvent.job_id == job.id))).scalars().all()
            n_frames = reuse_frames(events, old)
            reused = n_frames > 0
        # replace this video's previous events
        old_locs = set((await db.execute(select(RoadEvent.location_id).where(
            RoadEvent.job_id == job.id, RoadEvent.location_id.is_not(None)))).scalars())
        await db.execute(delete(RoadEvent).where(RoadEvent.job_id == job.id))
        rows = [RoadEvent(job_id=job.id, kind=e.kind, heading=e.heading, lat=e.apex[0], lon=e.apex[1],
                          start_lat=e.start[0], start_lon=e.start[1], end_lat=e.end[0], end_lon=e.end[1],
                          start_s=e.start_s, apex_s=e.apex_s, end_s=e.end_s,
                          recorded_at=e.at.replace(tzinfo=None) if e.at and e.at.tzinfo else e.at,
                          length_m=e.length_m, measures=e.measures, frames=e.frames, matched=e.matched)
                for e in events]
        db.add_all(rows)
        await db.flush()
        touched = await merge(db, [r for r in rows if r.kind in KINDS])
        for lid in old_locs | touched:
            await recompute(db, lid)
        counts = Counter(e.kind for e in events)
        counts["sharp"] = sum(1 for e in events if e.kind == "bend" and e.measures.get("sharp"))
        counts["frames"] = n_frames
        run.counts = dict(counts)
        run.mode = "video" if video_path else "reused" if reused else "positions"
        run.matched = matched
        run.status, run.finished_at = "done", datetime.utcnow()
        job_service.record_event(db, job.id, "road_analysis", actor=requested_by, details={
            "mode": run.mode, "matched": matched, **run.counts})
        await db.commit()
    except Exception as e:                                       # pragma: no cover - recorded, not raised
        log.exception("road analysis of job %s failed", job.id)
        await db.rollback()
        run = await db.get(RoadRun, job.id) or run
        run.status, run.error, run.finished_at = "failed", str(e)[:2000], datetime.utcnow()
        job_service.record_event(db, job.id, "road_analysis_failed", actor=requested_by, details={"error": str(e)[:500]})
        await db.commit()
    return run


REUSE_M = {"bend": 50.0, "series": 120.0, "bridge_after_bend": 100.0, "view": 300.0}


def reuse_frames(events: Sequence[RE.Event], old: Sequence[RoadEvent]) -> int:
    """Re-measured without the video: each event takes the pictures of the previous run's event of the
    same kind at the same spot and direction (their map positions updated). Returns the pictures reused."""
    n = 0
    pool = [o for o in old if o.frames]

    def same_moment(o: RoadEvent, e: RE.Event) -> bool:
        """The same stretch of the same video (re-measuring can move a bend's apex by tens of metres)."""
        if None in (o.start_s, o.end_s, e.start_s, e.end_s):
            return False
        return min(o.end_s, e.end_s) - max(o.start_s, e.start_s) > -2.0

    for e in events:
        cands = [o for o in pool if o.kind == e.kind and _hdiff(o.heading, e.heading) <= HEADING_DEG
                 and (same_moment(o, e) or _dist((o.lat, o.lon), e.apex) <= REUSE_M.get(e.kind, 50.0))]
        if not cands:
            continue
        o = min(cands, key=lambda o: _dist((o.lat, o.lon), e.apex))
        pool.remove(o)
        shots = e.measures.get("shots") or {}
        for f in o.frames:
            g = dict(f)
            if shots.get(f.get("role")):
                g["pos"] = shots[f["role"]]
            e.frames.append(g)
            n += 1
    return n


def _store_frames(job_id: str, events: List[RE.Event], pics: Dict[float, bytes]) -> int:
    from app.core.storage.minio_service import upload_image
    n = 0
    for i, e in enumerate(events):
        for role, s in e.shots:
            data = pics.get(round(float(s), 2))
            if not data:
                continue
            try:
                url = upload_image(data, f"{job_id}/road/{e.kind}-{i:04d}-{role}.jpg")
            except Exception:
                log.warning("road analysis: picture upload failed", exc_info=True)
                continue
            frame = {"role": role, "url": url, "s": round(float(s), 2)}
            pos = (e.measures.get("shots") or {}).get(role)
            if pos:
                frame["pos"] = pos                              # where it was taken (map)
            e.frames.append(frame)
            n += 1
    return n


# ── places ──────────────────────────────────────────────────────────────────────────────────

async def _lock(db: AsyncSession) -> None:
    if db.bind is not None and db.bind.dialect.name == "postgresql":
        from sqlalchemy import text
        await db.execute(text("SELECT pg_advisory_xact_lock(:k)"), {"k": MERGE_LOCK})


async def merge(db: AsyncSession, events: Sequence[RoadEvent]) -> set:
    """Attach each event to its place (created when none); returns the places touched."""
    await _lock(db)
    touched: set = set()
    for e in events:
        r = PLACE_M[e.kind]
        d = r / 111_000 + 0.0005
        cands = (await db.execute(select(RoadLocation).where(
            RoadLocation.kind == e.kind, RoadLocation.lat.between(e.lat - d, e.lat + d),
            RoadLocation.lon.between(e.lon - d, e.lon + d)))).scalars().all()
        best = None
        for c in cands:
            dist = _dist((c.lat, c.lon), (e.lat, e.lon))
            if dist <= r and _hdiff(c.heading, e.heading) <= HEADING_DEG and (best is None or dist < best[0]):
                best = (dist, c)
        if best:
            loc = best[1]
        else:
            loc = RoadLocation(kind=e.kind, heading=e.heading, lat=e.lat, lon=e.lon, start_lat=e.start_lat,
                               start_lon=e.start_lon, end_lat=e.end_lat, end_lon=e.end_lon)
            db.add(loc)
            await db.flush()
        e.location_id = loc.id
        touched.add(loc.id)
    await db.flush()
    return touched


def _video_key(e: RoadEvent) -> str:
    return getattr(e, "_video", None) or e.job_id


async def one_per_pass(db: AsyncSession, evs: Sequence[RoadEvent]) -> List[RoadEvent]:
    """The same video processed twice (two jobs of one file) is one pass, not two: keep the latest
    event per (video file, moment in the video). Tags each event with its video file name."""
    if not evs:
        return []
    from app.modules.m07_ingestion.models.job import Job
    names = dict((await db.execute(select(Job.id, Job.filename).where(Job.id.in_({e.job_id for e in evs})))).all())
    out: Dict[tuple, RoadEvent] = {}
    for e in sorted(evs, key=lambda e: (e.created_at or datetime.min)):
        e._video = names.get(e.job_id) or e.job_id          # type: ignore[attr-defined]
        out[(e._video, round(e.apex_s or 0))] = e           # type: ignore[attr-defined]
    return list(out.values())


def _median(xs: Iterable) -> Optional[float]:
    v = [x for x in xs if x is not None]
    return round(st.median(v), 1) if v else None


def _circular_mean(deg: Sequence[float]) -> float:
    s = sum(math.sin(math.radians(d)) for d in deg)
    c = sum(math.cos(math.radians(d)) for d in deg)
    return round((math.degrees(math.atan2(s, c)) + 360) % 360, 1)


async def recompute(db: AsyncSession, loc_id: Optional[str]) -> None:
    if not loc_id:
        return
    loc = await db.get(RoadLocation, loc_id)
    if loc is None:
        return
    evs = (await db.execute(select(RoadEvent).where(RoadEvent.location_id == loc_id))).scalars().all()
    evs = await one_per_pass(db, evs)
    if not evs:
        if loc.status == "candidate":
            await db.delete(loc)
        else:
            loc.passes, loc.jobs = 0, 0
        return
    evs = sorted(evs, key=lambda e: (e.recorded_at or datetime.min, e.created_at or datetime.min))
    last = evs[-1]
    loc.lat = round(st.mean(e.lat for e in evs), 7)
    loc.lon = round(st.mean(e.lon for e in evs), 7)
    loc.heading = _circular_mean([e.heading for e in evs])
    loc.start_lat, loc.start_lon, loc.end_lat, loc.end_lon = last.start_lat, last.start_lon, last.end_lat, last.end_lon
    loc.passes = len(evs)
    loc.jobs = len({_video_key(e) for e in evs})
    with_frames = [e for e in evs if e.frames]
    loc.frames = with_frames[-1].frames if with_frames else []
    seen = [e.recorded_at for e in evs if e.recorded_at]
    loc.first_seen, loc.last_seen = (min(seen), max(seen)) if seen else (None, None)
    m = [e.measures or {} for e in evs]
    with_path = [e for e in evs if (e.measures or {}).get("path")]
    s: Dict[str, object] = {
        # the latest pass's road and picture positions, drawn on the review map
        "path": with_path[-1].measures["path"] if with_path else None,
        "shots": with_path[-1].measures.get("shots") if with_path else None,
        # False: the track is not on a mapped road there (new or unmapped road, or poor positions)
        "on_map": last.measures.get("on_map") if last.measures else None,
        "entry_kmh": _median(x.get("entry_kmh") for x in m),
        "min_kmh": _median(x.get("min_kmh") for x in m),
        "length_m": _median(e.length_m for e in evs),
    }
    if loc.kind == "bend":
        dirs = Counter(x.get("direction") for x in m if x.get("direction"))
        s.update(radius_m=_median(x.get("radius_m") for x in m),
                 min_radius_m=min((x["min_radius_m"] for x in m if x.get("min_radius_m") is not None), default=None),
                 deflection_deg=_median(x.get("deflection_deg") for x in m),
                 direction=dirs.most_common(1)[0][0] if dirs else None,
                 sharp=sum(1 for x in m if x.get("sharp")) * 2 >= len(m),
                 fast=any(x.get("fast") for x in m),
                 lateral_g=max((x["lateral_g"] for x in m if x.get("lateral_g") is not None), default=None))
    elif loc.kind == "series":
        firsts = Counter(x.get("first") for x in m if x.get("first"))
        s.update(bends=_median(x.get("bends") for x in m), first=firsts.most_common(1)[0][0] if firsts else None,
                 min_radius_m=min((x["min_radius_m"] for x in m if x.get("min_radius_m") is not None), default=None))
    elif loc.kind == "bridge_after_bend":
        s.update(gap_m=_median(x.get("gap_m") for x in m), bend_radius_m=_median(x.get("bend_radius_m") for x in m),
                 bridge_name=next((x.get("bridge_name") for x in m if x.get("bridge_name")), None),
                 bridge_lanes=next((x.get("bridge_lanes") for x in m if x.get("bridge_lanes")), None),
                 bridge_width=next((x.get("bridge_width") for x in m if x.get("bridge_width")), None))
    loc.stats = s


# ── along an ARR route ──────────────────────────────────────────────────────────────────────

async def along_route(db: AsyncSession, line, corridor_m: float = 40.0) -> Tuple[List[dict], List[dict]]:
    """(places, views) near the route and in its direction of travel: each with `along_m`."""
    s_, n_, w_, e_ = (float(line.lat.min()), float(line.lat.max()), float(line.lon.min()), float(line.lon.max()))
    pad = corridor_m / 111_000 + 0.001

    def ok(lat, lon, heading):
        hit = line.nearest(lat, lon, corridor_m)
        if not hit:
            return None
        route_h = (math.degrees(float(line.heading[hit[2]])) + 360) % 360
        return hit[0] if _hdiff(route_h, heading) <= 60 else None

    places = []
    for loc in (await db.execute(select(RoadLocation).where(
            RoadLocation.lat.between(s_ - pad, n_ + pad), RoadLocation.lon.between(w_ - pad, e_ + pad)))).scalars():
        m = ok(loc.lat, loc.lon, loc.heading)
        if m is None:
            continue
        a = line.nearest(loc.start_lat, loc.start_lon, corridor_m * 3)
        b = line.nearest(loc.end_lat, loc.end_lon, corridor_m * 3)
        places.append({"id": loc.id, "kind": loc.kind, "status": loc.status, "along_m": m,
                       "from_m": a[0] if a else m, "to_m": b[0] if b else m, "lat": loc.lat, "lon": loc.lon,
                       "start": (loc.start_lat, loc.start_lon), "end": (loc.end_lat, loc.end_lon),
                       "passes": loc.passes, "jobs": loc.jobs, "stats": loc.stats or {}, "frames": loc.frames or [],
                       "note": loc.note})
    views = []
    for ev in (await db.execute(select(RoadEvent).where(
            RoadEvent.kind == "view", RoadEvent.lat.between(s_ - pad, n_ + pad),
            RoadEvent.lon.between(w_ - pad, e_ + pad)).order_by(RoadEvent.recorded_at.desc()).limit(5000))).scalars():
        if not ev.frames:
            continue
        m = ok(ev.lat, ev.lon, ev.heading)
        if m is not None:
            views.append({"along_m": m, "url": ev.frames[0]["url"], "at": ev.recorded_at.isoformat() if ev.recorded_at else None})
    return places, views


def place_out(loc: RoadLocation) -> dict:
    return {"id": loc.id, "kind": loc.kind, "status": loc.status, "heading": loc.heading, "lat": loc.lat, "lon": loc.lon,
            "start": [loc.start_lat, loc.start_lon], "end": [loc.end_lat, loc.end_lon], "passes": loc.passes,
            "jobs": loc.jobs, "stats": loc.stats or {}, "frames": loc.frames or [], "note": loc.note,
            "reviewed_by": loc.reviewed_by, "reviewed_at": loc.reviewed_at.isoformat() if loc.reviewed_at else None,
            "first_seen": loc.first_seen.isoformat() if loc.first_seen else None,
            "last_seen": loc.last_seen.isoformat() if loc.last_seen else None}


def run_out(run: Optional[RoadRun], default_on: bool) -> dict:
    if run is None:
        return {"status": "not_run", "enabled": default_on}
    return {"status": run.status, "enabled": run.enabled, "mode": run.mode, "matched": run.matched,
            "counts": run.counts or {}, "error": run.error, "runs": run.runs, "requested_by": run.requested_by,
            "started_at": run.started_at.isoformat() if run.started_at else None,
            "finished_at": run.finished_at.isoformat() if run.finished_at else None}
