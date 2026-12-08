"""Road analysis of journey videos (app/modules/m15_road_risk/road_events.py, road_service.py):
cleaning the overlay positions, bends / series / views with speeds and video times, places merged over
passes and directions — synthetic tracks, no routing service."""
import math

import numpy as np
from datetime import datetime, timedelta

import pytest

from app.modules.m15_road_risk import road_events as RE
from tests.test_road_risk_arr import _walk


def _track(legs, kmh=50.0, start=(4.0, 9.7), slow_in_bends=None, t0=0.0, every_s=1.0):
    """1 position per second along the walked line at `kmh`."""
    line = _walk(start, legs)                      # points every 5 m
    step = kmh / 3.6 * every_s
    cum = [0.0]
    for a, b in zip(line, line[1:]):
        cum.append(cum[-1] + RE._dist(a, b))
    out, m, s = [], 0.0, t0
    k = 0
    base = datetime(2026, 11, 2, 8, 0, 0)
    while m <= cum[-1]:
        while k + 1 < len(cum) and cum[k + 1] < m:
            k += 1
        la, lo = line[k]
        v = kmh if not slow_in_bends or not slow_in_bends(m) else kmh * 0.6
        out.append(RE.TrackPoint(s, la, lo, v, base + timedelta(seconds=s)))
        m += v / 3.6 * every_s
        s += every_s
    return out


LEGS = [("S", 800), ("R", 45, 100), ("S", 600)] + [("L" if i % 2 else "R", 120, 50) for i in range(4)] + [("S", 800)]


def test_clean_drops_spikes_jumps_and_splits_on_gaps():
    pts = _track([("S", 2000)])
    bad = list(pts)
    bad[20] = RE.TrackPoint(bad[20].s, bad[20].lat + 0.01, bad[20].lon, 50)          # 1 km spike
    bad = bad[:60] + [RE.TrackPoint(p.s + 40, p.lat, p.lon, p.speed) for p in bad[60:]]   # 40 s gap
    pieces = RE.clean(bad)
    assert len(pieces) == 2 and len(pieces[0]) == 59                 # the 1 km spike is gone
    assert all(abs(p.lat - (pts[20].lat + 0.01)) > 0.001 for p in pieces[0])


async def test_events_from_positions_only():
    pts = _track(LEGS, slow_in_bends=None)
    events, matched = await RE.detect(pts, None, None, views=True, view_every_m=500)
    assert matched == "gps"
    kinds = [e.kind for e in events]
    assert kinds.count("series") == 1 and "bend" in kinds and kinds.count("view") >= 4
    sharp = [e for e in events if e.kind == "bend" and e.measures["sharp"]]
    assert sharp, [e.measures for e in events if e.kind == "bend"]
    b = sharp[0]
    assert b.measures["direction"] == "right" and b.measures["entry_kmh"] == pytest.approx(50, abs=1)
    assert b.start_s < b.apex_s < b.end_s and b.at is not None
    assert [r for r, _ in b.shots] == ["approach", "middle", "exit"] and b.shots[0][1] < b.start_s


async def test_snap_falls_back_to_positions_when_routing_fails():
    async def failing(points, ts):
        raise RuntimeError("down")
    events, matched = await RE.detect(_track(LEGS), failing, None)
    assert matched == "gps" and any(e.kind == "bend" for e in events)


async def test_places_merge_passes_and_directions(tmp_path):
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
    from app.core import settings_service
    from app.core.db.session import Base
    from app.modules.m07_ingestion.models.job import Job
    from app.modules.m07_ingestion.models.job_event import JobEvent
    from app.modules.m07_ingestion.models.job_track_point import JobTrackPoint
    from app.modules.m13_admin.models.system_setting import SystemSetting
    from app.modules.m15_road_risk import road_service as RS
    from app.modules.m15_road_risk import service as S
    from app.modules.m15_road_risk.models.road import RoadEvent, RoadLocation, RoadRun

    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(lambda c: Base.metadata.create_all(c, tables=[
            t.__table__ for t in (Job, JobEvent, JobTrackPoint, SystemSetting, RoadRun, RoadEvent, RoadLocation)]))
    Session = async_sessionmaker(engine, expire_on_commit=False)
    settings_service.clear_cache()
    S._osm.clear()
    import os
    os.environ["ARR_OSM_PATH"] = str(tmp_path / "none.sqlite")
    out = pts_back = None
    async with Session() as db:
        fwd = _track(LEGS)
        back = list(reversed(_track(LEGS)))
        back = [RE.TrackPoint(i * 1.0, p.lat, p.lon, p.speed, p.at) for i, p in enumerate(back)]
        for jid, pts in (("j1", fwd), ("j2", fwd), ("j3", back)):
            db.add(Job(id=jid, filename=f"{jid}.mp4", fps=25.0))
            for i, p in enumerate(pts):
                db.add(JobTrackPoint(job_id=jid, frame_number=i * 25, video_time_s=p.s, latitude=p.lat,
                                     longitude=p.lon, speed_kmh=p.speed, recorded_at=p.at))
        await db.commit()
        for jid in ("j1", "j2", "j3"):
            run = await RS.run_for_job(db, await db.get(Job, jid), None, match=None, route=None)
            assert run.status == "done" and run.mode == "positions" and run.counts["bend"] >= 1, run.error
        locs = (await db.execute(__import__("sqlalchemy").select(RoadLocation))).scalars().all()
        series = [l for l in locs if l.kind == "series"]
        assert len(series) == 2                                     # one per direction
        assert sorted(l.passes for l in series) == [1, 2]
        two = next(l for l in series if l.passes == 2)
        assert two.jobs == 2 and two.stats["bends"] == 4
        # re-running a video replaces its events: passes unchanged
        await RS.run_for_job(db, await db.get(Job, "j1"), None, match=None, route=None)
        await db.refresh(two)
        assert two.passes == 2
        # the same video file processed again as another job: still one pass of that video
        db.add(Job(id="j4", filename="j1.mp4", fps=25.0))
        for i, p in enumerate(fwd):
            db.add(JobTrackPoint(job_id="j4", frame_number=i * 25, video_time_s=p.s, latitude=p.lat,
                                 longitude=p.lon, speed_kmh=p.speed, recorded_at=p.at))
        await db.commit()
        await RS.run_for_job(db, await db.get(Job, "j4"), None, match=None, route=None)
        await db.refresh(two)
        assert two.passes == 2 and two.jobs == 2
        # a reviewed place survives when its videos are gone
        two.status = "rejected"
        await db.commit()
    await engine.dispose()
    settings_service.clear_cache()


async def test_road_endpoints(monkeypatch, tmp_path):
    import httpx
    import sqlalchemy as sa
    from fastapi import FastAPI
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
    from app.api.deps import Principal, get_principal
    from app.core import settings_service
    from app.core.db.session import Base, get_db
    from app.modules.m07_ingestion.models.cloud_connection import CloudConnection
    from app.modules.m07_ingestion.models.job import Job, JobStatus
    from app.modules.m07_ingestion.models.job_event import JobEvent
    from app.modules.m07_ingestion.models.job_track_point import JobTrackPoint
    from app.modules.m13_admin.models.system_setting import SystemSetting
    from app.modules.m15_road_risk import road_service as RS
    from app.modules.m15_road_risk import service as S
    from app.modules.m15_road_risk.models.road import RoadEvent, RoadLocation, RoadRun
    from app.modules.m15_road_risk.routes.road_risk import router
    import app.workers.road_tasks as rt

    queued = []
    monkeypatch.setattr(rt.road_analysis, "apply_async", lambda args, queue: queued.append(args))
    import os
    os.environ["ARR_OSM_PATH"] = str(tmp_path / "none.sqlite")
    S._osm.clear()
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(lambda c: Base.metadata.create_all(c, tables=[
            t.__table__ for t in (Job, JobEvent, JobTrackPoint, SystemSetting, CloudConnection, RoadRun, RoadEvent, RoadLocation)]))
    Session = async_sessionmaker(engine, expire_on_commit=False)
    settings_service.clear_cache()
    async with Session() as db:
        db.add(Job(id="j1", filename="a.mp4", fps=25.0, status=JobStatus.done))
        db.add(Job(id="j2", filename="b.mp4", fps=25.0, status=JobStatus.processing))
        for i, p in enumerate(_track(LEGS)):
            db.add(JobTrackPoint(job_id="j1", frame_number=i * 25, video_time_s=p.s, latitude=p.lat, longitude=p.lon,
                                 speed_kmh=p.speed, recorded_at=p.at))
        await db.commit()
        await RS.run_for_job(db, await db.get(Job, "j1"), None, match=None, route=None)

    async def _db():
        async with Session() as s:
            yield s
    app = FastAPI()
    app.include_router(router, prefix="/road-risk")
    app.dependency_overrides[get_db] = _db
    app.dependency_overrides[get_principal] = lambda: Principal(kind="user", id="u1", label="qa@example.com",
                                                                permissions={"road_risk": {"view", "edit"}})
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
        r = (await c.get("/road-risk/jobs/j1/road-analysis")).json()
        assert r["status"] == "done" and r["mode"] == "positions" and r["video_available"] is False
        assert (await c.get("/road-risk/jobs/j2/road-analysis")).json()["status"] == "not_run"
        assert (await c.post("/road-risk/jobs/j2/road-analysis")).status_code == 409          # not processed yet
        r = (await c.post("/road-risk/jobs/j1/road-analysis")).json()
        assert r["status"] == "queued" and queued == [["j1", "qa@example.com", True]]
        runs = (await c.get("/road-risk/road-analysis/runs", params={"job_ids": "j1,j2"})).json()
        assert runs["j1"]["status"] == "queued" and runs["j2"]["status"] == "not_run"
        assert (await c.post("/road-risk/road-analysis/run-all")).json() == {"queued": 0, "videos": 1}
        obs = (await c.get("/road-risk/observed", params={"kind": "series"})).json()
        assert obs["total"] == 1 and obs["items"][0]["passes"] == 1
        pid = obs["items"][0]["id"]
        p = (await c.patch(f"/road-risk/observed/{pid}", json={"status": "rejected", "note": "pas un virage"})).json()
        assert p["status"] == "rejected" and p["reviewed_by"] == "qa@example.com"
        assert (await c.get("/road-risk/observed", params={"status": "rejected"})).json()["total"] == 1
        passes = (await c.get(f"/road-risk/observed/{pid}/passes")).json()["items"]
        assert passes[0]["video"] == "a.mp4" and passes[0]["start_s"] < passes[0]["end_s"]
    await engine.dispose()
    settings_service.clear_cache()


def _straight_with_detour(off_m=20.0, idx=range(50, 56), n=120, step=14.0):
    """A straight road north; positions `idx` read `off_m` metres east of it (a poor overlay reading)."""
    dl = step / 111_320
    pts = []
    for i in range(n):
        la, lo = 4.0 + i * dl, 9.7
        if i in idx:
            lo += off_m / (111_320 * math.cos(math.radians(la)))
        pts.append(RE.TrackPoint(float(i), la, lo, 50.0))
    return pts


async def _match_on_road(points, ts):
    """Matches the positions on the road; the ones read off it are left unmatched (as OSRM does)."""
    on = [abs(lo - 9.7) < 1e-7 for _, lo in points]
    geom = [[9.7, points[0][0]], [9.7, points[-1][0]]]
    return {"code": "Ok", "matchings": [{"geometry": {"coordinates": geom}, "legs": []}],
            "tracepoints": [{"matchings_index": 0, "location": [9.7, la]} if o else None
                            for (la, _), o in zip(points, on)]}


async def _route_straight(points, **kw):
    a, b = points[0], points[-1]
    return {"code": "Ok", "routes": [{"distance": RE._dist(a, b), "geometry": {"coordinates": [[a[1], a[0]], [b[1], b[0]]]}}]}


async def test_unmatched_positions_do_not_make_bends_on_a_straight_road():
    pts = _straight_with_detour()
    zigzag, _ = await RE.detect(pts, _match_on_road, None)
    assert any(e.kind == "bend" for e in zigzag)                     # the old way: false bends
    routed, _ = await RE.detect(pts, _match_on_road, None, route=_route_straight)
    assert not [e for e in routed if e.kind == "bend"]


async def test_a_routed_detour_is_not_used():
    async def detour(points, **kw):
        a, b = points[0], points[-1]
        return {"code": "Ok", "routes": [{"distance": 5 * RE._dist(a, b) + 500,
                                          "geometry": {"coordinates": [[a[1], a[0]], [b[1], b[0]]]}}]}
    pts = _straight_with_detour()
    piece = RE.clean(pts)[0]
    data = await _match_on_road([(p.lat, p.lon) for p in piece[:RE.CHUNK]], list(range(RE.CHUNK)))
    pair = RE._pairs_from_match(data)
    assert await RE._fill_gaps(piece[:RE.CHUNK], pair, detour) == {}
    assert await RE._fill_gaps(piece[:RE.CHUNK], pair, _route_straight)    # a plausible road is used


def test_standing_still_is_one_position():
    pts = _track([("S", 600)])
    still = [RE.TrackPoint(pts[20].s + 1 + i, pts[20].lat + (i % 3) * 5e-6, pts[20].lon, 0.0) for i in range(40)]
    moved = [RE.TrackPoint(p.s + 41, p.lat, p.lon, p.speed) for p in pts[21:]]
    pieces = RE.clean(pts[:21] + still + moved)
    assert len(pieces) == 1 and len(pieces[0]) == len(pts)            # the 40 positions at a stop are gone


async def test_events_carry_their_road_and_picture_positions():
    events, _ = await RE.detect(_track(LEGS), None, None, views=True, view_every_m=500)
    b = next(e for e in events if e.kind == "bend")
    path, shots = b.measures["path"], b.measures["shots"]
    assert len(path) >= 5 and set(shots) == {"approach", "middle", "exit"}
    first, last = tuple(path[0]), tuple(path[-1])
    assert RE._dist(first, b.apex) > RE._dist(b.start, b.apex)       # the trace starts before the bend …
    assert RE._dist(last, b.apex) > RE._dist(b.end, b.apex) - 1       # … and ends after it
    assert RE._dist(tuple(shots["middle"]), b.apex) < 1
    assert all("path" not in e.measures for e in events if e.kind == "view")


def _road_router(road):
    """A routing service that knows one road (a list of points): the stretch between the first and
    last points asked for."""
    async def route(points, **kw):
        def nearest(p):
            return min(range(len(road)), key=lambda i: RE._dist(road[i], p))
        i, j = nearest(points[0]), nearest(points[-1])
        seg = road[i:j + 1] if i <= j else road[j:i + 1][::-1]
        d = sum(RE._dist(a, b) for a, b in zip(seg, seg[1:]))
        return {"code": "Ok", "routes": [{"distance": d, "geometry": {"coordinates": [[lo, la] for la, lo in seg]}}],
                "waypoints": [{"distance": RE._dist(p, road[nearest(p)])} for p in points]}
    return route


async def test_bends_are_checked_on_the_mapped_road():
    from tests.test_road_risk_arr import _walk
    # positions read 20 m off a straight road, gaps not routed: the zigzag reads as bends …
    zig = _straight_with_detour()
    ln = (await RE.snap(RE.clean(zig)[0], _match_on_road))[0]
    cands = RE.bend_candidates(ln)
    assert cands
    # … that the mapped road (straight, north from 4.0, 9.7) does not have: all left out
    road = [(4.0 + i * 5 / 111_320, 9.7) for i in range(400)]
    assert await RE.check_on_road(ln, cands, _road_router(road)) == {}
    # the mapped road is the one driven: bends kept, measured on the road, the road is their trace
    pts = _track(LEGS)
    events, _ = await RE.detect(pts, None, None, route=_road_router(_walk((4.0, 9.7), LEGS)))
    bends = [e for e in events if e.kind == "bend"]
    assert bends and all(e.measures["on_map"] is True for e in bends)
    assert any(e.kind == "series" for e in events)
    # the road is the one driven: measured on it, each bend turns as on the track (within a few degrees)
    unchecked, _ = await RE.detect(pts, None, None)
    plain = sorted((e for e in unchecked if e.kind == "bend"), key=lambda e: e.apex_s)
    assert len(plain) == len(bends)
    for x, y in zip(plain, sorted(bends, key=lambda e: e.apex_s)):
        assert x.measures["direction"] == y.measures["direction"]
        assert y.measures["deflection_deg"] == pytest.approx(x.measures["deflection_deg"], abs=8)
    assert all(len(e.measures["path"]) >= 5 for e in bends)


async def test_a_track_off_the_map_is_kept_and_flagged():
    from tests.test_road_risk_arr import _walk
    far = _walk((4.3, 10.2), [("S", 6000)])                               # the only mapped road: 50 km away
    events, _ = await RE.detect(_track(LEGS), None, None, route=_road_router(far))
    bends = [e for e in events if e.kind == "bend"]
    assert bends and all(e.measures["on_map"] is False for e in bends)
    # off the map and turning more than 90° (LEGS' first turn is ~100°): a manoeuvre, left out
    assert all(e.measures["deflection_deg"] <= RE.OFFMAP_MAX_DEFLECTION_DEG for e in bends)
    # the same track at walking pace: manoeuvring or drifting positions, nothing kept
    slow, _ = await RE.detect(_track(LEGS, kmh=10.0), None, None, route=_road_router(far))
    assert not [e for e in slow if e.kind == "bend"]


def test_re_measuring_without_the_video_keeps_the_pictures():
    from app.modules.m15_road_risk import road_service as RS
    from app.modules.m15_road_risk.models.road import RoadEvent
    old = RoadEvent(job_id="j", kind="bend", heading=90.0, lat=4.0, lon=9.7, frames=[
        {"role": "approach", "url": "j/road/bend-0000-approach.jpg", "s": 10.0},
        {"role": "middle", "url": "j/road/bend-0000-middle.jpg", "s": 14.0}])
    near = RE.Event("bend", 95.0, (4.0002, 9.7), (4.0, 9.699), (4.0, 9.701), 9.0, 14.0, 18.0, None, 80.0,
                    {"shots": {"middle": [4.0002, 9.7]}}, [("middle", 14.0)], "osrm")
    elsewhere = RE.Event("bend", 90.0, (4.01, 9.7), (4.01, 9.699), (4.01, 9.701), 50.0, 54.0, 58.0, None, 80.0,
                         {}, [], "osrm")
    assert RS.reuse_frames([near, elsewhere], [old]) == 2
    assert [f["role"] for f in near.frames] == ["approach", "middle"] and elsewhere.frames == []
    assert near.frames[1]["pos"] == [4.0002, 9.7] and "pos" not in near.frames[0]   # new spot where known
    assert old.frames[1].get("pos") is None                                          # the old rows untouched


def test_re_measured_bend_keeps_its_pictures_when_its_apex_moved():
    from app.modules.m15_road_risk import road_service as RS
    from app.modules.m15_road_risk.models.road import RoadEvent
    old = RoadEvent(job_id="j", kind="bend", heading=90.0, lat=4.0, lon=9.7, start_s=100.0, end_s=112.0,
                    frames=[{"role": "middle", "url": "j/road/bend-0003-middle.jpg", "s": 106.0}])
    moved = RE.Event("bend", 92.0, (4.0009, 9.7), (4.0, 9.699), (4.0, 9.701), 104.0, 108.0, 115.0, None, 90.0,
                     {}, [], "osrm")                                  # apex 100 m away, same stretch of video
    assert RS.reuse_frames([moved], [old]) == 1 and moved.frames[0]["url"].endswith("middle.jpg")


async def test_no_road_going_that_way_is_not_on_the_map():
    async def no_segment(points, **kw):
        return {"code": "NoSegment", "message": "Could not find a matching segment for coordinate 1"}
    async def down(points, **kw):
        raise RuntimeError("routing service down")
    events, _ = await RE.detect(_track(LEGS), None, None, route=no_segment)
    bends = [e for e in events if e.kind == "bend"]
    assert bends and all(e.measures["on_map"] is False for e in bends)          # driven at 50 km/h: kept, flagged
    events, _ = await RE.detect(_track(LEGS), None, None, route=down)
    assert all(e.measures["on_map"] is None for e in events if e.kind == "bend")  # not checked


async def test_positions_stay_in_drive_order_where_the_road_comes_back_close_to_itself():
    """Out north on one lane, back south 20 m east; the outbound positions read 15 m east of their lane
    are nearer the return lane — they must not be placed there (an along jump of ~800 m: one video
    moment for a whole stretch, the same picture for approach, middle and exit, false bends)."""
    dl = 14.0 / 111_320
    east = 20.0 / (111_320 * math.cos(math.radians(4.0)))
    off = 15.0 / (111_320 * math.cos(math.radians(4.0)))
    out_lane = [(4.0 + i * dl, 9.7) for i in range(60)]
    back_lane = [(4.0 + (59 - i) * dl, 9.7 + east) for i in range(60)]
    road = out_lane + back_lane
    pts = [RE.TrackPoint(float(i), la, lo + (off if i < 60 else 0.0), 50.0) for i, (la, lo) in enumerate(road)]

    async def match_on_road(points, ts):
        # every position matched onto its own lane (as OSRM would with the right direction)
        idx = [min(range(len(road)), key=lambda j: RE._dist(road[j], (la, lo - (off if lo > 9.7 + off / 2 and lo < 9.7 + east - 1e-9 else 0))))
               for la, lo in points]
        geom = [[lo, la] for la, lo in road[idx[0]:idx[-1] + 1]]
        return {"code": "Ok", "matchings": [{"geometry": {"coordinates": geom}, "legs": []}],
                "tracepoints": [{"matchings_index": 0, "location": [road[j][1], road[j][0]]} for j in idx]}

    ln = (await RE.snap(RE.clean(pts)[0], match_on_road))[0]
    steps = np.diff(ln.along)
    assert len(ln.along) >= 110 and steps.max() < 100            # no jump to the other lane
