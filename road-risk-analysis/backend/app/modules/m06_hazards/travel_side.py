"""
Which direction of traffic a hazard concerns.

A driver was told to slow down for a pothole lying on the other side of the road: a hazard counted
as "on the route" as soon as it was within the route corridor (60 m), whatever its side. Each
detection now keeps what its video says about that:

  travel_heading    course of the recording vehicle at the frame (degrees from north), from its own
                    GPS fixes (object_position.heading_from_fixes);
  lateral_offset_m  how far the object lies right (+) or left (−) of the camera axis, on the ground
                    (the lateral part of the object position estimate; NULL without a camera
                    calibration);
  road_divided      at that place the opposite direction runs on a separate carriageway, or the road
                    is one-way (`road_divided()`, from the road map); False: one line carries both
                    directions (no divider); NULL: not known.

`affected_bearing()` derives the direction of travel whose lane holds the hazard:

  pothole, parked vehicle   in the recording vehicle's own lane or on its side of the road
                            (lateral ≥ OWN_SIDE_MIN_M) → its heading; clearly in the next lane to
                            the left (lateral ≤ OPPOSITE_MAX_M) → the opposite heading when the road
                            is known to be undivided (that lane is the oncoming one), the same
                            heading on a divided / one-way road (it is another lane of the same
                            carriageway); in between, or lane / road not known → None;
  traffic sign              the heading: a sign faces the traffic it applies to;
  speed bump                None: it crosses the whole road.

None means "every direction", as before. The mobile app compares it with the direction of the route
at the hazard: opposite → no "slow down" (a quiet "opposite lane" card on an undivided road, where
oncoming vehicles may swerve; nothing on a divided one — which is why `road_divided` is looked up
for every hazard that has a side, not only for those of the next lane).

Lane widths: Cameroon's two-lane roads are about 7 m wide, a lane 3.5 m; the camera sits near the
middle of its lane, so the centre line is about 1.75 m to its left. Measured on 2 475 validated
potholes (2026-12-14): 67 % at −1.3 m or more to the right (own lane), 17 % at −2.2 m or more to
the left (next lane), 15 % in between (not decided).
"""
from __future__ import annotations

import asyncio
import bisect
import json
import logging
import math
import sys
from typing import Any, Optional, Sequence

from app.modules.m03_maps.osrm.geo import haversine_m

logger = logging.getLogger(__name__)

OWN_SIDE_MIN_M = -1.3        # at or right of this: the recording vehicle's own lane / side
OPPOSITE_MAX_M = -2.2        # at or left of this: the next lane to the left
LANE_TYPES = frozenset({"pothole", "parked_vehicle"})
FACING_TYPES = frozenset({"traffic_sign", "traffic_light"})
SNAP_RADIUS_M = 25           # the road is looked for this far around the position
SNAP_BEARING_RANGE = 40      # ± degrees around the heading
SAME_LINE_M = 4.0            # both directions snapped within this of each other: one line, no divider


def lateral_of(lat: float, lon: float, obj_lat: float, obj_lon: float, heading_deg: float) -> float:
    """Metres the object lies right (+) / left (−) of a vehicle at (lat, lon) heading `heading_deg`."""
    north = (obj_lat - lat) * 111_320.0
    east = (obj_lon - lon) * 111_320.0 * math.cos(math.radians(lat))
    h = math.radians(heading_deg)
    return -north * math.sin(h) + east * math.cos(h)


def affected_bearing(det_type: Optional[str], heading: Optional[float], lateral_m: Optional[float],
                     road_divided: Optional[bool]) -> Optional[float]:
    """Direction of travel (degrees) of the traffic whose lane holds the hazard; None = every direction."""
    if heading is None:
        return None
    if det_type in FACING_TYPES:
        return round(heading % 360, 1)
    if det_type not in LANE_TYPES or lateral_m is None:
        return None
    if lateral_m >= OWN_SIDE_MIN_M:
        return round(heading % 360, 1)
    if lateral_m <= OPPOSITE_MAX_M and road_divided is not None:
        return round((heading if road_divided else heading + 180.0) % 360, 1)
    return None


def of_detection(det: Any) -> Optional[float]:
    return affected_bearing(det.type, getattr(det, "travel_heading", None), getattr(det, "lateral_offset_m", None),
                            getattr(det, "road_divided", None))


async def road_divided(lat: float, lon: float, heading: float, client=None) -> Optional[bool]:
    """True when traffic going the other way does not share the line the vehicle drove on (separate
    carriageway, one-way street); False when it does (no divider); None when the road map cannot say
    (no road near, routing service unreachable)."""
    from app.modules.m03_maps.osrm.client import OSRMUnavailableError, get_osrm_client
    client = client or get_osrm_client()

    async def snap(bearing: float) -> Optional[tuple[float, float]]:
        path = (f"/nearest/v1/{client.profile}/{lon:.6f},{lat:.6f}?number=1"
                f"&bearings={int(round(bearing)) % 360},{SNAP_BEARING_RANGE}&radiuses={SNAP_RADIUS_M}")
        data = (await client._get(path)).data
        points = data.get("waypoints") or []
        if data.get("code") != "Ok" or not points:
            return None
        return float(points[0]["location"][1]), float(points[0]["location"][0])

    try:
        forward = await snap(heading)
        if forward is None:
            return None
        reverse = await snap(heading + 180.0)
    except OSRMUnavailableError:
        return None
    except Exception:                                 # never fails the processing of a detection
        logger.warning("road_divided: road map answer not understood", exc_info=True)
        return None
    if reverse is None:
        return True
    return haversine_m(forward[0], forward[1], reverse[0], reverse[1]) > SAME_LINE_M


def needs_road(det_type: Optional[str], heading: Optional[float]) -> bool:
    """The divided-road flag is used for every hazard that has a side: it says which direction an
    object of the next lane concerns, and whether the other direction sees it at all."""
    return heading is not None and (det_type in LANE_TYPES or det_type in FACING_TYPES)


async def fill(det: Any, heading: Optional[float], lateral_m: Optional[float], client=None) -> None:
    """Set the three columns of a detection."""
    det.travel_heading = None if heading is None else round(heading % 360, 1)
    det.lateral_offset_m = None if lateral_m is None else round(lateral_m, 2)
    det.road_divided = None
    if needs_road(det.type, heading) and det.latitude is not None and det.longitude is not None:
        det.road_divided = await road_divided(det.latitude, det.longitude, heading, client)


# ── stored detections ────────────────────────────────────────────────────────

async def backfill(db, *, apply: bool = False, only_missing: bool = True) -> dict[str, Any]:
    """Heading, lateral offset and divided-road flag of the detections stored before these columns
    (python -m app.modules.m06_hazards.travel_side [--apply] [--all]). The heading comes from the
    video's own fixes; the lateral offset from the stored object position (vehicle fix + range along
    the heading + lateral: only the lateral part is across the heading). One transaction per video."""
    from sqlalchemy import select

    from app.modules.m06_hazards import object_position
    from app.modules.m06_hazards.models.detection import Detection
    from app.modules.m07_ingestion.models.job import Job, JobStatus
    from app.modules.m07_ingestion.models.job_track_point import JobTrackPoint

    running = set((await db.execute(select(Job.id).where(Job.status.in_([JobStatus.processing, JobStatus.pending])))).scalars().all())
    q = select(Detection.job_id).where(Detection.video_time_s.isnot(None), Detection.latitude.isnot(None))
    if only_missing:
        q = q.where(Detection.travel_heading.is_(None))
    jobs = [j for j in (await db.execute(q.distinct())).scalars().all() if j not in running]
    out: dict[str, Any] = {"applied": apply, "videos": 0, "checked": 0, "heading": 0, "lateral": 0,
                           "road_asked": 0, "road_divided": 0, "road_undivided": 0, "by_type": {}}
    for job_id in jobs:
        rows = (await db.execute(select(JobTrackPoint.video_time_s, JobTrackPoint.latitude, JobTrackPoint.longitude)
                                 .where(JobTrackPoint.job_id == job_id, JobTrackPoint.video_time_s.isnot(None))
                                 .order_by(JobTrackPoint.video_time_s))).all()
        if len(rows) < 2:
            continue
        fixes = [(float(t), float(la), float(lo)) for t, la, lo in rows]
        times = [f[0] for f in fixes]
        q = select(Detection).where(Detection.job_id == job_id, Detection.video_time_s.isnot(None),
                                    Detection.latitude.isnot(None))
        if only_missing:
            q = q.where(Detection.travel_heading.is_(None))
        dets = (await db.execute(q)).scalars().all()
        out["videos"] += 1
        for det in dets:
            out["checked"] += 1
            t = det.video_time_s
            w = object_position.HEADING_WINDOW_S
            near = fixes[bisect.bisect_left(times, t - w):bisect.bisect_right(times, t + w)]
            heading = object_position.heading_from_fixes(near, t)
            if heading is None:
                continue
            lateral = None
            if (det.object_position_source == object_position.ESTIMATED and det.object_latitude is not None
                    and det.object_longitude is not None and det.location_source != "map_pin"):
                lateral = lateral_of(det.latitude, det.longitude, det.object_latitude, det.object_longitude, heading)
            await fill(det, heading, lateral)
            out["heading"] += 1
            out["lateral"] += lateral is not None
            if needs_road(det.type, heading):
                out["road_asked"] += 1
                out["road_divided"] += det.road_divided is True
                out["road_undivided"] += det.road_divided is False
            side = of_detection(det)
            kind = ("every direction" if side is None else "own direction" if abs((side - heading + 180) % 360 - 180) < 90
                    else "opposite direction")
            per = out["by_type"].setdefault(det.type, {})
            per[kind] = per.get(kind, 0) + 1
        if apply:
            await db.commit()
        else:
            await db.rollback()
    return out


async def _main(apply: bool, only_missing: bool) -> None:
    from app.core.db.session import AsyncSessionLocal
    from app.modules.m06_hazards.models.hazard import Hazard  # noqa: F401  (registers the table)
    async with AsyncSessionLocal() as db:
        report = await backfill(db, apply=apply, only_missing=only_missing)
    json.dump(report, sys.stdout, default=str)


if __name__ == "__main__":       # pragma: no cover - maintenance command
    asyncio.run(_main("--apply" in sys.argv[1:], "--all" not in sys.argv[1:]))
