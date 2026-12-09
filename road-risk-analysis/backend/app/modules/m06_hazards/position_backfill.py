"""
Positions of stored detections, put right from the trajectory of their video.

Detections processed before 2026-12-09 kept the single GPS read of their frame — sometimes with a
misread digit, up to 1 km away — or, when the frame gave none, the median of the last five reads,
about 46 m behind the vehicle (see app.modules.m05_ai_detection.gps_path). The fixes of every video
are stored (job_track_points): this gives those detections the position the processor now computes.

Changed: a detection whose position came from the video (location source ocr, ocr_neighbour,
interpolated, or none) and

  - has no read of its own (approximate / missing position), or
  - whose read lies more than `gps_path.OUTLIER_M` from the trajectory at its frame's time.

Left alone: positions the trajectory agrees with (within 30 m; refining them by a few metres would
move every hazard for nothing), positions set by a person (map pin, trajectory point, typed GPS
text), detections whose video has no fix on each side of the frame.

What a change does, by review status:

  location_pending / pending   the standard location fix, by the system: position confirmed (source
                               ocr_neighbour), address looked up, history `location_fix`, cluster
                               re-evaluated, and location_pending → pending as after a reviewer's fix;
  validated / corrected /      position, address and history; its hazard follows it when it is the
  resolved                     only member, otherwise the detection leaves for the right cluster
                               (no automatic decision on other detections);
  rejected                     position, address and history only.

    python -m app.modules.m06_hazards.position_backfill            # report only
    python -m app.modules.m06_hazards.position_backfill --apply    # change (one transaction per video)

Prints one JSON document: counts and, for every change, the previous and the new values.
"""
from __future__ import annotations

import asyncio
import bisect
import json
import sys
from datetime import datetime
from typing import Any, Optional

from sqlalchemy import select

from app.modules.m03_maps.geocoding import has_address, reverse_geocode_details
from app.modules.m05_ai_detection import gps_path
from app.modules.m06_hazards import detection_workflow as wf, hazard_service, object_position
from app.modules.m06_hazards.models.detection import Detection, LocationSource, LocationStatus, ReviewStatus
from app.modules.m07_ingestion.models.job import Job, JobStatus
from app.modules.m07_ingestion.models.job_track_point import JobTrackPoint

VIDEO_SOURCES = (LocationSource.ocr.value, LocationSource.ocr_neighbour.value, LocationSource.interpolated.value,
                 LocationSource.none.value, None)
UNREVIEWED = (ReviewStatus.pending.value, ReviewStatus.location_pending.value)
WINDOW_S = 10.0
NOTE = "position recomputed from the video's trajectory"


def _status(det: Detection) -> str:
    rs = det.review_status
    return rs.value if isinstance(rs, ReviewStatus) else rs


def wanted(det: Detection, fixes: list[gps_path.Fix]) -> Optional[tuple[float, float]]:
    """The trajectory's position for this detection when it must replace the stored one, else None."""
    if det.video_time_s is None or det.location_source not in VIDEO_SOURCES:
        return None
    pos = gps_path.position_at(fixes, det.video_time_s)
    if pos is None:
        return None
    own = det.latitude is not None and det.longitude is not None and not det.gps_interpolated
    if own and gps_path.distance_m(det.latitude, det.longitude, pos[0], pos[1]) <= gps_path.OUTLIER_M:
        return None
    return pos


async def _apply(db, det: Detection, pos: tuple[float, float], ctx) -> dict[str, Any]:
    status = _status(det)
    previous = {"latitude": det.latitude, "longitude": det.longitude, "location_status": det.location_status,
                "location_source": det.location_source, "gps_interpolated": det.gps_interpolated,
                "object_latitude": det.object_latitude, "object_longitude": det.object_longitude,
                "object_position_source": det.object_position_source, "review_status": status,
                "hazard_id": det.hazard_id, "display_location": det.display_location}
    old_lat, old_lon = det.latitude, det.longitude
    det.latitude, det.longitude = pos
    object_position.on_location_fix(det, old_lat, old_lon, "trajectory_path")
    det.location_status = LocationStatus.confirmed.value
    det.location_source = LocationSource.ocr_neighbour.value
    det.gps_interpolated = False
    geo = await asyncio.to_thread(reverse_geocode_details, pos[0], pos[1])
    if has_address(geo):
        det.location_name = geo["location_name"] or det.location_name
        det.city, det.country = geo["city"], geo["country"]
        for key in ("road", "locality", "district", "town", "region"):
            setattr(det, key, geo[key])
        det.display_location = geo["display"]
        det.geocoded_at = datetime.utcnow()
    else:
        # No answer from the address service (it takes one request a second): the address of the old
        # position, some tens of metres away, stays until `python -m app.cli geocode-backfill` looks
        # the new one up — never an empty address.
        det.geocoded_at = None
    details = {"method": "trajectory_path", "previous": {k: previous[k] for k in ("latitude", "longitude", "location_status", "location_source")},
               "new": {"latitude": pos[0], "longitude": pos[1], "location_source": det.location_source}}
    if status in UNREVIEWED:
        await wf._enter(db, det, ReviewStatus.pending.value, "location_fix", wf.SYSTEM, note=NOTE, details=details, ctx=ctx)
    else:
        wf._history(db, det, status, status, "location_fix", wf.SYSTEM, NOTE, details)
        if status != ReviewStatus.rejected.value and det.hazard_id:
            others = [m for m in await hazard_service.members_of(db, det.hazard_id) if m.id != det.id]
            if others:
                await hazard_service.reattach(db, det, ctx, auto=False)
            else:
                await hazard_service.recompute_ids(db, [det.hazard_id])
    return {"id": det.id, "job_id": det.job_id, "type": det.type, "moved_m": None if old_lat is None else round(
        gps_path.distance_m(old_lat, old_lon, pos[0], pos[1]), 1), "previous": previous,
        "new": {"latitude": pos[0], "longitude": pos[1], "review_status": _status(det), "hazard_id": det.hazard_id,
                "display_location": det.display_location}}


async def run(db, *, apply: bool = False) -> dict[str, Any]:
    ctx = await hazard_service.load_context(db)
    # Videos still being processed are left for a later run: their trajectory is not complete.
    running = set((await db.execute(select(Job.id).where(Job.status.in_([JobStatus.processing, JobStatus.pending])))).scalars().all())
    jobs = [j for j in (await db.execute(select(Detection.job_id).where(
        Detection.video_time_s.isnot(None)).distinct())).scalars().all() if j not in running]
    out: dict[str, Any] = {"applied": apply, "videos": 0, "checked": 0, "changed": 0, "by_status": {}, "changes": []}
    for job_id in jobs:
        rows = (await db.execute(select(JobTrackPoint.video_time_s, JobTrackPoint.latitude, JobTrackPoint.longitude)
                                 .where(JobTrackPoint.job_id == job_id, JobTrackPoint.video_time_s.isnot(None))
                                 .order_by(JobTrackPoint.video_time_s))).all()
        if len(rows) < 2:
            continue
        fixes = [(float(t), float(la), float(lo)) for t, la, lo in rows]
        times = [f[0] for f in fixes]
        q = select(Detection).where(Detection.job_id == job_id, Detection.video_time_s.isnot(None))
        dets = (await db.execute(q.with_for_update() if apply else q)).scalars().all()
        out["videos"] += 1
        touched = False
        for det in dets:
            out["checked"] += 1
            t = det.video_time_s
            near = fixes[bisect.bisect_left(times, t - WINDOW_S):bisect.bisect_right(times, t + WINDOW_S)]
            pos = wanted(det, near)
            if pos is None:
                continue
            key = f"{det.location_source or 'none'} / {_status(det)}"
            out["by_status"][key] = out["by_status"].get(key, 0) + 1
            out["changed"] += 1
            if apply:
                out["changes"].append(await _apply(db, det, pos, ctx))
                touched = True
            else:
                out["changes"].append({"id": det.id, "job_id": det.job_id, "type": det.type,
                                       "previous": {"latitude": det.latitude, "longitude": det.longitude,
                                                    "location_source": det.location_source, "review_status": _status(det),
                                                    "hazard_id": det.hazard_id},
                                       "new": {"latitude": pos[0], "longitude": pos[1]},
                                       "moved_m": None if det.latitude is None else round(
                                           gps_path.distance_m(det.latitude, det.longitude, pos[0], pos[1]), 1)})
        if apply and touched:
            await db.commit()
        else:
            await db.rollback()
    return out


async def _main(apply: bool) -> None:
    from app.core.db.session import AsyncSessionLocal
    async with AsyncSessionLocal() as db:
        report = await run(db, apply=apply)
    json.dump(report, sys.stdout, default=str)


if __name__ == "__main__":       # pragma: no cover - maintenance command
    asyncio.run(_main("--apply" in sys.argv[1:]))
