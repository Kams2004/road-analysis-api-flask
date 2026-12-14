"""
Step 4 core: pairwise conflict/risk assessment between two vehicles'
predicted trajectories (Step 3 output). Pure, no I/O — takes two Trajectory
objects plus settings-driven thresholds, returns a VehicleConflict or None.
Testable in isolation the same way Steps 2/3's core logic is; nothing here
calls OSRM, Redis, or Postgres (see app/modules/m10_collision/collision_service.py for
the orchestration that feeds this from live state).

Closest point of approach (CPA)
────────────────────────────────
Each trajectory is a handful of discrete (t, position) samples at the
shared TRAJECTORY_HORIZONS_S offsets (fewer if one side truncated — see
Step 3's map_matching/predictor). Snapping "time/distance of closest
approach" to whichever discrete sample happens to be smallest would be
coarse — two vehicles converging *between* two samples could have their
true closest moment missed entirely, and their distance at that moment
underestimated as "not a conflict" when it actually is one.

Instead, for each interval between a pair of samples both trajectories
share, this treats each vehicle's motion over that short interval as
locally linear (constant velocity — a fair approximation over a few
seconds) and solves the closed-form time of minimum relative distance
between two moving points — standard closest-point-of-approach kinematics,
the same idea used for ship/aircraft conflict detection. The best
(smallest-distance) interval across the whole shared horizon is reported.

Genuine-conflict gates (added after false red alerts for vehicles moving
away / on another road / passing in the opposite lane)
─────────────────────────────────────────────────────────────────────────
Proximity alone is not a conflict. A pair is only rated when ALL hold:
  1. the CPA lies strictly in the future (within max_horizon_s) and the
     vehicles approach it at ≥ min_closing_speed_mps — a pair whose
     separation is not decreasing is `separating` → NONE;
  2. their predicted road paths are connected (same road name / shared
     segment / paths within road_link_margin_m, i.e. same road or a junction)
     when both are reliably map-matched — otherwise `unrelated` → NONE
     (MONITOR at most if the CPA is within unrelated_monitor_distance_m);
  3. an opposite-direction pair on the same road is not simply passing in its
     own lane: lateral separation (raw GPS vs centreline, trusted only with
     good GPS accuracy — a fix without accuracy counts as assumed_accuracy_m)
     ≥ lateral_margin_m → NONE; nor on the two carriageways of a divided road
     (opposite headings, predicted paths ≥ divided_min_separation_m apart);
  4. two stopped vehicles never conflict; a vehicle closing on a STOPPED one
     ahead (queue, red light) is rated by the deceleration it needs to stop
     queue_safety_gap_m short of it — v² / (2·(gap − safety gap)) — not by
     the CPA (which is always ~0 there): below queue_comfort_decel_mps2 it is
     ordinary braking, no alert;
then severity needs BOTH distance-at-CPA and TTC within a level's limits.

"Same road" (road_relation) is geometric: predicted paths within
road_link_margin_m AND compatible headings (same or opposite direction within
heading_tolerance_deg) AND a supporting signal — a shared map-matched segment,
or the same road name (paths then accepted up to same_road_name_margin_m apart).
A shared name alone (two streets of one long avenue name, a parallel service
road) no longer makes two vehicles "same road".

Context (layer 2, collision/context.py) never runs here: apply_context()
takes a physically-rated conflict and the Context Risk Index C and widens the
thresholds by up to max_widening·C, then raises the level by at most one step
when C ≥ boost_threshold — a pair physically rated NONE stays NONE.
"""
import logging
import math
from typing import List, Optional, Set, Tuple

from app.modules.m10_collision.collision import context as ctx
from app.modules.m10_collision.collision import thresholds
from app.modules.m10_collision.collision.models import ConflictRiskLevel, ConflictStatus, VehicleConflict
from app.modules.m03_maps.osrm import geo
from app.modules.m10_collision.trajectory.models import Trajectory, TrajectoryStatus

logger = logging.getLogger(__name__)

LatLon = Tuple[float, float]

_UNUSABLE_STATUSES = (TrajectoryStatus.UNAVAILABLE,)
_DEGRADING_STATUSES = (TrajectoryStatus.DEGRADED, TrajectoryStatus.STALE)

_SEVERITY_RANK = {
    ConflictRiskLevel.NONE: 0,
    ConflictRiskLevel.LOW: 1,
    ConflictRiskLevel.MODERATE: 2,
    ConflictRiskLevel.HIGH: 3,
    ConflictRiskLevel.CRITICAL: 4,
}
_TRUSTED_MATCH = (None, "GOOD", "DEGRADED")   # None = trajectory predates the field
HEADWAY_MIN_GAP_M = 5.0                         # closer than this along the road: alongside, not behind
CATCHING_MIN_MPS = 1.0                          # the one behind must be this much faster now to be "catching up"
_FUTURE_EPS_S = 0.05


def _cpa_in_interval(
    a1: LatLon, a2: LatLon, b1: LatLon, b2: LatLon, dt: float, ref_lat: float,
) -> Tuple[float, float, LatLon, float]:
    """Locally-linear closest point of approach within [0, dt] seconds of the
    interval's start. Returns (t_offset_s, distance_m, approx_conflict_point,
    closing_speed_mps) — the last is the magnitude of the relative velocity
    over this interval, a free byproduct of the same calculation (see
    VehicleConflict.closing_speed_mps)."""
    ax1, ay1 = geo.local_xy_m(*a1, ref_lat)
    ax2, ay2 = geo.local_xy_m(*a2, ref_lat)
    bx1, by1 = geo.local_xy_m(*b1, ref_lat)
    bx2, by2 = geo.local_xy_m(*b2, ref_lat)

    rel_x0, rel_y0 = ax1 - bx1, ay1 - by1
    vel_ax, vel_ay = (ax2 - ax1) / dt, (ay2 - ay1) / dt
    vel_bx, vel_by = (bx2 - bx1) / dt, (by2 - by1) / dt
    rel_vx, rel_vy = vel_ax - vel_bx, vel_ay - vel_by

    rel_speed2 = rel_vx * rel_vx + rel_vy * rel_vy
    closing_speed = rel_speed2 ** 0.5
    if rel_speed2 < 1e-6:
        # Near-matching velocity over this interval — relative distance is
        # ~constant, so "closest" is just the start of the interval.
        t_star = 0.0
    else:
        t_star = -(rel_x0 * rel_vx + rel_y0 * rel_vy) / rel_speed2
        t_star = max(0.0, min(dt, t_star))

    cx = rel_x0 + t_star * rel_vx
    cy = rel_y0 + t_star * rel_vy
    distance = (cx * cx + cy * cy) ** 0.5

    frac = t_star / dt if dt > 0 else 0.0
    point = (a1[0] + (a2[0] - a1[0]) * frac, a1[1] + (a2[1] - a1[1]) * frac)
    return t_star, distance, point, closing_speed


def _segment_ids(trajectory: Trajectory) -> Set[str]:
    ids = {p.road_segment_id for p in trajectory.points}
    ids.add(trajectory.road_segment_id)
    ids.discard(None)
    return ids


_LEVEL_TO_RISK = {
    "CRITICAL": ConflictRiskLevel.CRITICAL,
    "HIGH_WARNING": ConflictRiskLevel.HIGH,
    "WARNING": ConflictRiskLevel.MODERATE,
    "MONITOR": ConflictRiskLevel.LOW,
}
_RANK_TO_RISK = {v: k for k, v in _SEVERITY_RANK.items()}


def _classify(
    distance_m: Optional[float], ttc_s: Optional[float], relative_heading_deg: Optional[float] = None,
    scale: float = 1.0,
) -> ConflictRiskLevel:
    """The most severe level whose distance-at-CPA AND TTC limits both hold
    (runtime per-level thresholds, scaled by the encounter scenario's
    multiplier and by `scale` — the context widening, 1 … 1.5). A level with
    no TTC limit accepts any TTC within the horizon (the horizon gate is
    applied before this is called)."""
    if distance_m is None:
        return ConflictRiskLevel.NONE
    cfg = thresholds.current()
    mult = cfg.multiplier(relative_heading_deg) * scale
    for name in thresholds.LEVELS:
        level = cfg.levels[name]
        if distance_m > level.max_distance_m * mult:
            continue
        ttc_limits = [v for v in (level.max_ttc_s, level.distance_ttc_s) if v is not None]
        if ttc_limits and (ttc_s is None or ttc_s > max(ttc_limits) * mult):
            continue
        return _LEVEL_TO_RISK[name]
    return ConflictRiskLevel.NONE


def _unavailable(vehicle_a_id: str, vehicle_b_id: str, reason: str) -> VehicleConflict:
    return VehicleConflict(
        vehicle_a_id=vehicle_a_id,
        vehicle_b_id=vehicle_b_id,
        risk_level=ConflictRiskLevel.NONE,
        status=ConflictStatus.UNAVAILABLE,
        confidence=0.0,
        reason=reason,
    )


def _path(trajectory: Trajectory) -> List[LatLon]:
    pts: List[LatLon] = []
    if trajectory.matched_latitude is not None and trajectory.matched_longitude is not None:
        pts.append((trajectory.matched_latitude, trajectory.matched_longitude))
    pts.extend((p.latitude, p.longitude) for p in sorted(trajectory.points, key=lambda p: p.t_s))
    return pts


def _segments_intersect(p1, p2, q1, q2) -> bool:
    def orient(a, b, c):
        return (b[0] - a[0]) * (c[1] - a[1]) - (b[1] - a[1]) * (c[0] - a[0])
    d1, d2 = orient(q1, q2, p1), orient(q1, q2, p2)
    d3, d4 = orient(p1, p2, q1), orient(p1, p2, q2)
    return (d1 * d2 < 0) and (d3 * d4 < 0)


def path_distance_m(path_a: List[LatLon], path_b: List[LatLon]) -> Optional[float]:
    """Minimum distance between two polylines (0 if they cross)."""
    if not path_a or not path_b:
        return None
    ref_lat = path_a[0][0]
    xa = [geo.local_xy_m(*p, ref_lat) for p in path_a]
    xb = [geo.local_xy_m(*p, ref_lat) for p in path_b]

    def pt_seg(p, a, b):
        dx, dy = b[0] - a[0], b[1] - a[1]
        l2 = dx * dx + dy * dy
        t = 0.0 if l2 == 0 else max(0.0, min(1.0, ((p[0] - a[0]) * dx + (p[1] - a[1]) * dy) / l2))
        return math.hypot(p[0] - (a[0] + t * dx), p[1] - (a[1] + t * dy))

    segs_a = list(zip(xa, xa[1:])) or [(xa[0], xa[0])]
    segs_b = list(zip(xb, xb[1:])) or [(xb[0], xb[0])]
    best = float("inf")
    for a1, a2 in segs_a:
        for b1, b2 in segs_b:
            if _segments_intersect(a1, a2, b1, b2):
                return 0.0
            best = min(best, pt_seg(a1, b1, b2), pt_seg(a2, b1, b2), pt_seg(b1, a1, a2), pt_seg(b2, a1, a2))
    return best


def _lane_error(t: Trajectory) -> Optional[float]:
    """Standard error of a vehicle's lane position (its offset from the centreline), metres; None when
    its lane is unknown — no offset, or no fix precise enough (lateral_max_accuracy_m)."""
    cfg = thresholds.current()
    if t.lateral_offset_m is None or t.lateral_samples < 1:
        return None
    if t.lateral_error_m is not None:
        return t.lateral_error_m
    acc = t.gps_accuracy_m if t.gps_accuracy_m is not None else cfg.assumed_accuracy_m
    if acc > cfg.lateral_max_accuracy_m:
        return None
    return max(acc / 2.0, cfg.lane_accuracy_floor * acc)        # a single fix


def lane_relation(ta: Trajectory, tb: Trajectory, relative_heading: Optional[float]) -> Tuple[str, Optional[float]]:
    """(`same` | `separate` | `unknown`, lane separation in metres) for two vehicles on the same road.
    The separation comes from each one's lane position (signed offset to the centreline, + = right of
    its own direction, the mean of its last fixes): opposite directions, each keeping right, are
    |offA + offB| apart; same direction |offA − offB|. `same` / `separate` are only said when the
    separation is on that side of lane_split_m by lane_confidence_z standard errors."""
    cfg = thresholds.current()
    ea, eb = _lane_error(ta), _lane_error(tb)
    if relative_heading is None or ta.lateral_offset_m is None or tb.lateral_offset_m is None:
        return "unknown", None
    if relative_heading >= 90:
        sep = abs(ta.lateral_offset_m + tb.lateral_offset_m)
    else:
        sep = abs(ta.lateral_offset_m - tb.lateral_offset_m)
    if ea is None or eb is None:
        return "unknown", sep
    err = math.hypot(ea, eb)
    if sep - cfg.lane_confidence_z * err >= cfg.lane_split_m:
        return "separate", sep
    # facing each other, "same lane" is a head-on: it takes more evidence than "not surely apart"
    same_z = cfg.lane_same_z if relative_heading >= 90 else cfg.lane_confidence_z
    if sep + same_z * err <= cfg.lane_split_m:
        return "same", sep
    return "unknown", sep


def cross_track_m(point: LatLon, path: List[LatLon]) -> Optional[float]:
    """Signed distance from `point` to the polyline `path`, metres: + = right of the direction of the
    path, − = left. None for a path without direction."""
    if len(path) < 2:
        return None
    ref = point[0]
    px, py = geo.local_xy_m(*point, ref)
    best: Optional[Tuple[float, float]] = None
    for a, b in zip(path, path[1:]):
        ax, ay = geo.local_xy_m(*a, ref)
        bx, by = geo.local_xy_m(*b, ref)
        dx, dy = bx - ax, by - ay
        l2 = dx * dx + dy * dy
        if l2 < 1e-6:
            continue
        t = max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / l2))
        d = math.hypot(px - (ax + t * dx), py - (ay + t * dy))
        if best is None or d < best[0]:
            side = dx * (py - ay) - dy * (px - ax)          # > 0: the point is left of a → b
            best = (d, -d if side > 0 else d)
    return None if best is None else best[1]


def crossing_gap_s(points_a: dict, points_b: dict, step_s: float = 0.5) -> Optional[Tuple[float, float]]:
    """For two predicted tracks {t: (lat, lon)}: (seconds between the two vehicles at the place where
    their tracks come closest, that closest distance in metres). None with too few points."""
    def dense(pts):
        ts = sorted(pts)
        if len(ts) < 2:
            return []
        out, k, t = [], 0, ts[0]
        while t <= ts[-1] + 1e-9:
            while k < len(ts) - 2 and t > ts[k + 1]:
                k += 1
            t1, t2 = ts[k], ts[k + 1]
            f = (t - t1) / (t2 - t1) if t2 > t1 else 0.0
            (la1, lo1), (la2, lo2) = pts[t1], pts[t2]
            out.append((t, la1 + (la2 - la1) * f, lo1 + (lo2 - lo1) * f))
            t += step_s
        return out
    da, db = dense(points_a), dense(points_b)
    if not da or not db:
        return None
    ref = da[0][1]
    xa = [(t, *geo.local_xy_m(la, lo, ref)) for t, la, lo in da]
    xb = [(t, *geo.local_xy_m(la, lo, ref)) for t, la, lo in db]
    best = None
    for ta_, ax, ay in xa:
        for tb_, bx, by in xb:
            d2 = (ax - bx) ** 2 + (ay - by) ** 2
            if best is None or d2 < best[0]:
                best = (d2, abs(ta_ - tb_))
    return best[1], best[0] ** 0.5


def _norm_name(name: Optional[str]) -> Optional[str]:
    n = (name or "").strip().lower()
    return n or None


def road_relation(
    path_gap_m: Optional[float],
    relative_heading_deg: Optional[float],
    shared_segment: bool,
    same_name: bool,
    road_trusted: bool,
) -> Tuple[str, bool]:
    """(relation, divided_carriageway). relation: `same_road` (close paths, compatible
    headings and a supporting segment / name signal), `connected` (paths within
    road_link_margin_m — a junction, or the same line without other signal), `unrelated`
    (far apart and both reliably map-matched) or `unknown`. divided_carriageway: opposite
    headings on connected paths at least divided_min_separation_m apart."""
    cfg = thresholds.current()
    tol = cfg.heading_tolerance_deg
    aligned = relative_heading_deg is None or relative_heading_deg <= tol or relative_heading_deg >= 180.0 - tol
    opposite = relative_heading_deg is not None and relative_heading_deg >= 180.0 - tol
    if path_gap_m is None:
        same_road = aligned and shared_segment
        connected = same_road
    else:
        close = path_gap_m <= cfg.road_link_margin_m
        name_close = same_name and path_gap_m <= max(cfg.road_link_margin_m, cfg.same_road_name_margin_m)
        same_road = aligned and ((shared_segment and close) or name_close)
        connected = same_road or close
    divided = bool(opposite and connected and path_gap_m is not None
                   and path_gap_m >= cfg.divided_min_separation_m)
    if same_road:
        return "same_road", divided
    if connected:
        return "connected", divided
    return ("unrelated" if road_trusted else "unknown"), False


def required_deceleration(speed_mps: float, gap_m: float, safety_gap_m: float, reaction_s: float = 0.0) -> float:
    """Constant deceleration (m/s²) needed to stop from speed_mps `safety_gap_m` short of an
    obstacle `gap_m` ahead when braking starts `reaction_s` from now (alert delivery + driver
    reaction, at full speed): v² / (2·(gap − safety gap − v·reaction)); infinite when it cannot."""
    if speed_mps <= 0:
        return 0.0
    room = gap_m - safety_gap_m - speed_mps * reaction_s
    if room <= 0.1:
        return float("inf")
    return speed_mps * speed_mps / (2.0 * room)


def queue_risk(decel_mps2: float) -> ConflictRiskLevel:
    """Level of a vehicle closing on a stopped one, from the deceleration it needs."""
    cfg = thresholds.current()
    if decel_mps2 >= cfg.queue_critical_decel_mps2:
        return ConflictRiskLevel.CRITICAL
    if decel_mps2 >= cfg.queue_high_decel_mps2:
        return ConflictRiskLevel.HIGH
    if decel_mps2 >= cfg.queue_comfort_decel_mps2:
        return ConflictRiskLevel.MODERATE
    return ConflictRiskLevel.NONE


def apply_context(conflict: VehicleConflict, result: "ctx.ContextResult") -> VehicleConflict:
    """Layer 2: the physically-rated conflict with the Context Risk Index applied. The
    distance / TTC thresholds widen by max_widening·C, then C ≥ boost_threshold raises the level
    by at most one step (CRITICAL is the ceiling). A pair physically rated NONE, or rated by
    the stopped-vehicle rule's own scale, keeps physics' answer for the widening part; the
    index and reasons are recorded either way."""
    cfg = thresholds.current().context
    physical = conflict.physical_risk_level or conflict.risk_level
    p_rank = _SEVERITY_RANK[physical]
    if conflict.level_rule == "ceiling":
        # held down on purpose (ordinary driving, almost always): the context records, it does not raise
        return conflict.model_copy(update={
            "physical_risk_level": physical, "context_index": result.index, "context_level_boost": 0,
            "context_reasons": result.reasons, "context_factors": result.factors,
        })
    if conflict.required_decel_mps2 is not None or conflict.level_rule == "following":
        widened = p_rank            # rated by deceleration / following distance, not by distance / TTC thresholds
    else:
        widened = _SEVERITY_RANK[_classify(conflict.distance_at_closest_approach_m,
                                           conflict.time_to_closest_approach_s,
                                           conflict.relative_heading_deg, ctx.widening(result.index, cfg))]
    rank, boost = ctx.raise_level(p_rank, widened, result.index, cfg)
    return conflict.model_copy(update={
        "risk_level": _RANK_TO_RISK[rank],
        "physical_risk_level": physical,
        "context_index": result.index,
        "context_level_boost": boost,
        "context_reasons": result.reasons,
        "context_factors": result.factors,
    })


def assess_conflict(
    vehicle_a_id: str,
    trajectory_a: Trajectory,
    vehicle_b_id: str,
    trajectory_b: Trajectory,
    together_s: Optional[float] = None,
) -> Optional[VehicleConflict]:
    """The Step 4 entrypoint. Returns None only for the degenerate
    self-comparison case; every other outcome (including "no conflict") is a
    VehicleConflict so callers can see *why* something wasn't flagged.
    `together_s`: for how long the two have been travelling together (collision/together.py —
    several phones in one vehicle, a vehicle staying right behind another), None when they do not:
    such a pair is never a conflict."""
    if vehicle_a_id == vehicle_b_id:
        return None

    if (
        not trajectory_a.points
        or not trajectory_b.points
        or trajectory_a.status in _UNUSABLE_STATUSES
        or trajectory_b.status in _UNUSABLE_STATUSES
    ):
        return _unavailable(vehicle_a_id, vehicle_b_id, "one or both vehicles have no usable predicted trajectory")

    points_a = {p.t_s: (p.latitude, p.longitude) for p in trajectory_a.points}
    points_b = {p.t_s: (p.latitude, p.longitude) for p in trajectory_b.points}
    shared_ts = sorted(set(points_a) & set(points_b))

    if not shared_ts:
        return _unavailable(vehicle_a_id, vehicle_b_id, "trajectories share no common predicted time offset")

    cfg = thresholds.current()
    ref_lat = points_a[shared_ts[0]][0]
    relative_speed = abs(trajectory_a.initial_speed_mps - trajectory_b.initial_speed_mps)

    # "Now" sample (t=0): the first horizon is usually 1 s ahead — without
    # it, two vehicles meeting within the next second would already look
    # like they are separating. Linear back-extrapolation of the first
    # interval (same constant-velocity assumption as the CPA math).
    if len(shared_ts) >= 2 and shared_ts[0] > 0:
        t1, t2 = shared_ts[0], shared_ts[1]
        k = t1 / (t2 - t1)
        for pts in (points_a, points_b):
            (la1, lo1), (la2, lo2) = pts[t1], pts[t2]
            pts[0.0] = (la1 - (la2 - la1) * k, lo1 - (lo2 - lo1) * k)
        shared_ts = [0.0] + shared_ts

    def dist_at(t):
        return geo.haversine_m(*points_a[t], *points_b[t])

    best_heading_a: Optional[float] = None
    best_heading_b: Optional[float] = None
    best_closing_speed: Optional[float] = None
    if len(shared_ts) == 1:
        t = shared_ts[0]
        pa, pb = points_a[t], points_b[t]
        best_distance = dist_at(t)
        best_ttc = float(t)
        best_point = ((pa[0] + pb[0]) / 2, (pa[1] + pb[1]) / 2)
    else:
        best_distance = None
        best_ttc = None
        best_point = None
        for t1, t2 in zip(shared_ts, shared_ts[1:]):
            dt = t2 - t1
            if dt <= 0:
                continue
            t_star, distance, point, _rel = _cpa_in_interval(
                points_a[t1], points_a[t2], points_b[t1], points_b[t2], dt, ref_lat,
            )
            if best_distance is None or distance < best_distance - 1e-6:
                best_distance = distance
                best_ttc = t1 + t_star
                best_point = point
                # a (near-)stationary vehicle has no meaningful motion bearing
                best_heading_a = (
                    geo.bearing_deg(*points_a[t1], *points_a[t2])
                    if geo.haversine_m(*points_a[t1], *points_a[t2]) > 0.2 else trajectory_a.travel_bearing_deg
                )
                best_heading_b = (
                    geo.bearing_deg(*points_b[t1], *points_b[t2])
                    if geo.haversine_m(*points_b[t1], *points_b[t2]) > 0.2 else trajectory_b.travel_bearing_deg
                )

    if best_distance is None:
        return _unavailable(vehicle_a_id, vehicle_b_id, "no valid interval to compare (degenerate time samples)")

    # Headings: prefer the road travel bearings at the current position (a
    # stationary vehicle has no motion vector over the CPA interval).
    if trajectory_a.travel_bearing_deg is not None and best_heading_a is None:
        best_heading_a = trajectory_a.travel_bearing_deg
    if trajectory_b.travel_bearing_deg is not None and best_heading_b is None:
        best_heading_b = trajectory_b.travel_bearing_deg
    relative_heading = (
        geo.heading_diff_deg(best_heading_a, best_heading_b)
        if best_heading_a is not None and best_heading_b is not None
        else None
    )
    encounter = thresholds.scenario(relative_heading)

    # ── gate 1: closing, CPA in the future, within the horizon ─────────────
    t0 = shared_ts[0]
    d0 = dist_at(t0)
    in_future = best_ttc is not None and best_ttc > t0 + _FUTURE_EPS_S
    if in_future:
        best_closing_speed = max(0.0, (d0 - best_distance) / (best_ttc - t0))
    else:
        best_closing_speed = 0.0
    separating = (not in_future) or best_closing_speed < cfg.min_closing_speed_mps
    beyond_horizon = best_ttc is not None and best_ttc > cfg.max_horizon_s

    confidence = min(trajectory_a.confidence, trajectory_b.confidence)
    degraded = trajectory_a.status in _DEGRADING_STATUSES or trajectory_b.status in _DEGRADING_STATUSES

    # ── gate 2: road context ───────────────────────────────────────────────
    ids_a, ids_b = _segment_ids(trajectory_a), _segment_ids(trajectory_b)
    same_current_segment = (
        trajectory_a.road_segment_id is not None
        and trajectory_a.road_segment_id == trajectory_b.road_segment_id
    )
    segment_overlap_ahead = bool(ids_a & ids_b)
    name_a, name_b = _norm_name(trajectory_a.road_name), _norm_name(trajectory_b.road_name)
    gap = path_distance_m(_path(trajectory_a), _path(trajectory_b))
    road_trusted = (
        trajectory_a.match_quality in _TRUSTED_MATCH
        and trajectory_b.match_quality in _TRUSTED_MATCH
        and confidence >= cfg.segment_trust_confidence
    )
    relation, divided = road_relation(
        gap, relative_heading, same_current_segment or segment_overlap_ahead,
        name_a is not None and name_a == name_b, road_trusted,
    )
    connected = relation in ("same_road", "connected")

    # ── gate 3: lanes ──────────────────────────────────────────────────────
    # Opposite directions on the same road: in different lanes they are simply meeting; in the same
    # lane it is a head-on; when the fixes cannot tell (ordinary GPS), the pair is one of the two —
    # almost always the first — and is held at lane_unknown_level. Same direction: clearly in the
    # next lane is passing, anything else is rated (a vehicle catching another is worth saying).
    lane_state, lateral = lane_relation(trajectory_a, trajectory_b, relative_heading)
    # "Along the same line": connected paths driven in opposite / the same direction within
    # heading_tolerance_deg. Not `same_road`: on the real map most roads have no name and the matcher
    # names a different segment at every fix, so two vehicles of one road are usually only `connected`.
    tol = cfg.heading_tolerance_deg
    facing = connected and relative_heading is not None and relative_heading >= 180.0 - tol
    same_way = connected and relative_heading is not None and relative_heading <= tol
    passing = encounter == "head_on" and connected and lane_state == "separate"
    lanes_unknown = facing and lane_state == "unknown"
    next_lane = same_way and lane_state == "separate"

    # ── gate 4: stopped vehicles ───────────────────────────────────────────
    speed_a, speed_b = trajectory_a.initial_speed_mps, trajectory_b.initial_speed_mps
    stopped_a = speed_a <= cfg.stationary_speed_mps
    stopped_b = speed_b <= cfg.stationary_speed_mps
    required_decel = None
    beside_path = False
    beside_unsure = False
    silent_stopped = False
    offset: Optional[float] = None
    if stopped_a != stopped_b:
        # A stopped vehicle's heading is GPS noise (a parked phone reports any direction), and it may
        # stand on another road (a side road's stop line): its lane position on its own road says
        # nothing about the mover's. What matters is where it stands across the MOVER's path — to
        # the right or left of the line the mover drives — against the mover's own lane position.
        mover, still = (trajectory_b, trajectory_a) if stopped_a else (trajectory_a, trajectory_b)
        silent_stopped = still.status == TrajectoryStatus.STALE
        if not still.recently_moving:
            # stopped for a while (parked, broken down, or never seen moving): the direction it is
            # said to face is the phone's noise, so "the lane of the other direction" / "the next
            # lane" are not known from it — only its place across the mover's path, below
            passing = next_lane = False
        acc_still = still.gps_accuracy_m if still.gps_accuracy_m is not None else cfg.assumed_accuracy_m
        acc_mover = mover.gps_accuracy_m if mover.gps_accuracy_m is not None else cfg.assumed_accuracy_m
        cross = (cross_track_m((still.raw_latitude, still.raw_longitude), _path(mover))
                 if still.raw_latitude is not None and still.raw_longitude is not None else None)
        if cross is not None:
            mover_err = _lane_error(mover)
            mover_off = mover.lateral_offset_m if mover_err is not None else 0.0
            offset = abs(cross - mover_off)
            err = math.hypot(max(acc_still / 2.0 / math.sqrt(max(1, still.position_samples)), cfg.lane_accuracy_floor * acc_still),
                             mover_err if mover_err is not None else acc_mover / 2.0)
            margin = cfg.lane_confidence_z * err
            if offset - margin >= cfg.lane_split_m:
                beside_path = True
            else:
                beside_unsure = offset + margin > cfg.lane_split_m
        else:
            # no position to place across the path (older cached trajectory): the matched path gap
            offset = gap
            beside_path = offset is not None and offset > cfg.lateral_margin_m + min(acc_still, acc_mover) / 2
        if not beside_path:
            required_decel = required_deceleration(speed_b if stopped_a else speed_a, d0, cfg.queue_safety_gap_m,
                                                   cfg.queue_reaction_time_s)
        encounter = "stationary"

    # ── same way: who is behind, and is it catching up now ─────────────────
    catching_now: Optional[float] = None
    if same_way and not stopped_a and not stopped_b and trajectory_a.travel_bearing_deg is not None:
        b_ahead = geo.heading_diff_deg(geo.bearing_deg(*points_a[t0], *points_b[t0]), trajectory_a.travel_bearing_deg) < 90
        catching_now = (speed_a - speed_b) if b_ahead else (speed_b - speed_a)

    # ── following distance: same lane, same way, at speed, too close ───────
    headway_s: Optional[float] = None
    if (cfg.headway_min_s > 0 and same_way and lane_state != "separate"
            and not stopped_a and not stopped_b and trajectory_a.travel_bearing_deg is not None):
        off_axis = geo.heading_diff_deg(geo.bearing_deg(*points_a[t0], *points_b[t0]), trajectory_a.travel_bearing_deg)
        ahead_b = off_axis < 90
        # the gap along the road, not the straight distance: two vehicles side by side in two lanes are
        # 3.5 m apart and nobody follows anybody (a vehicle's length apart at least)
        along = d0 * abs(math.cos(math.radians(off_axis)))
        follower, leader = (speed_a, speed_b) if ahead_b else (speed_b, speed_a)
        # surely too close: the gap of one pair of fixes is uncertain by the two GPS errors (a convoy
        # 25 m apart read 13 m once in 30 s with ±3 m) — the warning is for a gap short even so
        acc_a = trajectory_a.gps_accuracy_m if trajectory_a.gps_accuracy_m is not None else cfg.assumed_accuracy_m
        acc_b = trajectory_b.gps_accuracy_m if trajectory_b.gps_accuracy_m is not None else cfg.assumed_accuracy_m
        gap_err = math.hypot(acc_a, acc_b) / 2.0
        if (along >= HEADWAY_MIN_GAP_M and follower >= cfg.headway_min_speed_mps and leader - follower <= 1.0
                and (along + gap_err) / follower < cfg.headway_min_s):
            headway_s = along / follower

    # ── crossing: who is at the crossing point when ────────────────────────
    cross_gap: Optional[float] = None
    if encounter == "crossing" and cfg.crossing_clear_gap_s > 0:
        found = crossing_gap_s({t: points_a[t] for t in shared_ts}, {t: points_b[t] for t in shared_ts})
        if found is not None and found[1] <= max(cfg.road_link_margin_m, 10.0):
            cross_gap = found[0]

    reason = None
    clear_now = False
    level_rule: Optional[str] = None
    notice_s: Optional[float] = None
    if together_s is not None:
        risk, reason, clear_now = ConflictRiskLevel.NONE, f"travelling together for {together_s:.0f} s", True
    elif stopped_a and stopped_b:
        risk, reason, clear_now = ConflictRiskLevel.NONE, "both vehicles are stopped", True
    elif headway_s is not None and separating:
        risk, reason, level_rule = ConflictRiskLevel.MODERATE, f"following distance {headway_s:.1f} s", "following"
    elif separating:
        risk, reason, clear_now = ConflictRiskLevel.NONE, "separation not decreasing — vehicles are not closing", True
    elif beyond_horizon:
        risk, reason = ConflictRiskLevel.NONE, "closest approach beyond the prediction horizon"
    elif relation == "unrelated":
        clear_now = True
        if best_distance <= cfg.unrelated_monitor_distance_m:
            risk, reason = ConflictRiskLevel.LOW, "very close, but on an unconnected road"
        else:
            risk, reason = ConflictRiskLevel.NONE, "different, unconnected roads"
    elif divided:
        risk, reason, clear_now = (
            ConflictRiskLevel.NONE, f"opposite carriageways of a divided road (paths {gap:.0f} m apart)", True,
        )
    elif passing:
        risk, reason, clear_now = (
            ConflictRiskLevel.NONE, f"opposite-direction passing, lateral separation {lateral:.1f} m", True,
        )
    elif next_lane:
        risk, reason, clear_now = (
            ConflictRiskLevel.NONE, f"same direction in the next lane, lateral separation {lateral:.1f} m", True,
        )
    elif beside_path:
        risk, reason, clear_now = (
            ConflictRiskLevel.NONE, f"stopped vehicle beside the path ({offset:.0f} m from it)", True,
        )
    elif required_decel is not None:
        # Closing on a stopped vehicle: rated by the braking it takes, capped by physics.
        by_decel = queue_risk(required_decel)
        by_cpa = _classify(best_distance, best_ttc, relative_heading)
        risk = by_decel if _SEVERITY_RANK[by_decel] <= _SEVERITY_RANK[by_cpa] else by_cpa
        decel_txt = "∞" if math.isinf(required_decel) else f"{required_decel:.1f}"
        if risk == ConflictRiskLevel.NONE:
            reason = f"stopped vehicle ahead, ordinary braking suffices ({decel_txt} m/s²)"
            # Still worth saying before braking gets hard: the mover is a few seconds from it
            # (the first level only, and not to a queue closing up at walking pace).
            mover_speed = speed_b if stopped_a else speed_a
            if (cfg.stopped_notice_s > 0 and mover_speed >= cfg.stopped_notice_min_speed_mps
                    and d0 / mover_speed <= cfg.stopped_notice_s):
                notice_s = d0 / mover_speed
                risk, level_rule = ConflictRiskLevel.LOW, "ceiling"
                reason = (f"stopped vehicle near the path ({offset:.1f} m from it), {notice_s:.0f} s ahead"
                          if beside_unsure and offset is not None else f"stopped vehicle ahead, {notice_s:.0f} s away")
        else:
            reason = f"stopped vehicle ahead, {decel_txt} m/s² needed to stop"
        # Not surely in the path (it may stand on the edge), or not heard from since it stopped:
        # said, as a warning — never as an emergency.
        if risk != ConflictRiskLevel.NONE and (beside_unsure or silent_stopped):
            level_rule = "ceiling"
            top = ConflictRiskLevel.MODERATE
            if beside_unsure and not silent_stopped:
                mover_speed = speed_b if stopped_a else speed_a
                still = trajectory_a if stopped_a else trajectory_b
                if facing and still.recently_moving and cfg.lane_unknown_level != "NONE":
                    # it was driving towards the mover a moment ago (a queue on the other side of the
                    # road): an oncoming vehicle whose lane is unknown, standing — same ceiling
                    top = ConflictRiskLevel.LOW if cfg.lane_unknown_level == "MONITOR" else ConflictRiskLevel.MODERATE
                elif mover_speed <= cfg.stopped_unsure_min_speed_mps:
                    top = ConflictRiskLevel.LOW          # town pace, a motorbike filtering past a queue
            if _SEVERITY_RANK[risk] > _SEVERITY_RANK[top]:
                risk = top
            if silent_stopped:
                age = (trajectory_a if stopped_a else trajectory_b).telemetry_age_s
                reason = f"vehicle stopped here {age:.0f} s ago, not heard from since"
            else:
                reason = f"stopped vehicle near the path ({offset:.1f} m from it)"
    else:
        risk = _classify(best_distance, best_ttc, relative_heading)
        if headway_s is not None and _SEVERITY_RANK[risk] < _SEVERITY_RANK[ConflictRiskLevel.MODERATE]:
            risk, reason, level_rule = ConflictRiskLevel.MODERATE, f"following distance {headway_s:.1f} s", "following"

    # ── ceilings: situations that are, almost always, ordinary driving ─────
    def ceiling(level: ConflictRiskLevel, why: str):
        nonlocal risk, reason, level_rule
        if risk != ConflictRiskLevel.NONE:
            level_rule = "ceiling"              # even when already under it: the context must not lift it
        if _SEVERITY_RANK[risk] > _SEVERITY_RANK[level]:
            risk, reason = level, why

    if lanes_unknown and cfg.lane_unknown_level != "NONE" and required_decel is None:
        ceiling(ConflictRiskLevel.LOW if cfg.lane_unknown_level == "MONITOR" else ConflictRiskLevel.MODERATE,
                "oncoming on the same road, lanes not told apart by the GPS")
    if cross_gap is not None and cross_gap >= cfg.crossing_clear_gap_s:
        ceiling(ConflictRiskLevel.LOW, f"crossing {cross_gap:.0f} s apart")
    if max(speed_a, speed_b) <= cfg.crawl_speed_mps:
        ceiling(ConflictRiskLevel.LOW, "both at walking pace (queue)")
    if catching_now is not None and catching_now < CATCHING_MIN_MPS and level_rule != "following":
        # the one behind is not the faster of the two: they only meet if it keeps accelerating and the
        # one ahead does not (a queue that starts moving, each vehicle a moment after the one ahead)
        ceiling(ConflictRiskLevel.LOW, "same direction, the one behind is not faster")

    common = dict(
        vehicle_a_id=vehicle_a_id,
        vehicle_b_id=vehicle_b_id,
        status=ConflictStatus.DEGRADED if degraded else ConflictStatus.ACTIVE,
        confidence=confidence,
        time_to_closest_approach_s=best_ttc,
        distance_at_closest_approach_m=best_distance,
        conflict_point=best_point,
        same_current_segment=same_current_segment,
        segment_overlap_ahead=segment_overlap_ahead,
        relative_speed_mps=relative_speed,
        closing_speed_mps=best_closing_speed,
        relative_heading_deg=relative_heading,
        encounter=encounter,
        road_relation=relation,
        lateral_separation_m=lateral,
        separating=separating,
        road_type_a=trajectory_a.road_type,
        road_type_b=trajectory_b.road_type,
        physical_risk_level=risk,
        level_rule=level_rule,
        required_decel_mps2=(None if required_decel is None else
                             (round(required_decel, 2) if not math.isinf(required_decel) else 99.0)),
        telemetry_timestamp=max(trajectory_a.telemetry_timestamp, trajectory_b.telemetry_timestamp),
    )

    if risk == ConflictRiskLevel.NONE:
        return VehicleConflict(**common, risk_level=risk, reason=reason, clear_immediately=clear_now)

    if confidence < cfg.min_confidence_to_report:
        return _unavailable(
            vehicle_a_id, vehicle_b_id,
            "predicted proximity found, but trajectory confidence too low to report reliably",
        )

    return VehicleConflict(**common, risk_level=risk, reason=reason, clear_immediately=clear_now)
