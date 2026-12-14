"""
Orchestrates Step 3: a Step 2 RoadAwareVehicleState → predict_trajectory()
→ a cached Trajectory, ready for a future collision engine (or the debug
endpoint) to read without touching OSRM, Redis, or the kinematic model
directly — see app/modules/m10_collision/trajectory/predictor.py for the actual math.

Mirrors app/modules/m10_collision/road_state_service.py's shape deliberately: cache-first
reads, a throttle-free write path (trajectories are cheap to recompute and
change every ping, so — unlike Step 2's Postgres summary — nothing here is
persisted to Postgres at all; there is no lasting value in storing a
15-second-old prediction once a fresher one exists).
"""
import json
import logging
import time
from datetime import datetime, timezone
from typing import Optional, Tuple

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.modules.m10_collision import road_state_service, staleness_guard, vehicle_service
from app.modules.m03_maps.osrm.models import RoadAwareVehicleState
from app.core.storage.redis_client import get_redis
from app.modules.m10_collision.trajectory import lane
from app.modules.m10_collision.trajectory.models import AccelerationSource, Trajectory, TrajectoryStatus
from app.modules.m10_collision.trajectory.predictor import predict_trajectory
from app.modules.m10_collision.collision import thresholds

logger = logging.getLogger(__name__)


def _cache_key(vehicle_id: str) -> str:
    return f"trajectory:{vehicle_id}"


def _prev_speed_key(vehicle_id: str) -> str:
    return f"trajectory:prev_speed:{vehicle_id}"


def _lane_key(vehicle_id: str) -> str:
    return f"trajectory:lane:{vehicle_id}"


lane_key = _lane_key          # collision_service reads the same fixes (units travelling together)

LANE_SAMPLES = 16
REBASE_MIN_AGE_S = 0.2


async def _with_lane(trajectory: Trajectory) -> Trajectory:
    """The trajectory with its lane position taken over the last fixes (trajectory/lane.py) and, for a
    stopped vehicle, its position averaged over them. Any trouble keeps the single-fix values."""
    if trajectory.raw_latitude is None or trajectory.raw_longitude is None:
        return trajectory
    cfg = thresholds.current()
    try:
        r = get_redis()
        key = _lane_key(trajectory.vehicle_id)
        ts = trajectory.telemetry_timestamp
        now = lane.LaneSample(ts if ts.tzinfo else ts.replace(tzinfo=timezone.utc), trajectory.lateral_offset_m,
                              trajectory.travel_bearing_deg, trajectory.road_segment_id,
                              trajectory.gps_accuracy_m if trajectory.gps_accuracy_m is not None else cfg.assumed_accuracy_m,
                              trajectory.raw_latitude, trajectory.raw_longitude, trajectory.initial_speed_mps)
        older, seen = [], []
        for raw in await r.lrange(key, 0, LANE_SAMPLES - 1):
            try:
                s = lane.LaneSample.load(json.loads(raw))
            except (ValueError, KeyError, TypeError):
                continue
            seen.append(s)
            if s.ts < now.ts:                           # a late (out-of-order) fix does not rewrite the past
                older.append(s)
        if now.ts not in {s.ts for s in seen}:           # the same fix predicted again is not a new sample
            await r.lpush(key, json.dumps(now.dump()))
            await r.ltrim(key, 0, LANE_SAMPLES - 1)
        await r.expire(key, int(cfg.lane_window_s) + 30)
        samples = [now] + sorted(older, key=lambda s: s.ts, reverse=True)
        est = lane.estimate(samples, cfg.lane_window_s, cfg.lateral_max_accuracy_m, cfg.lane_accuracy_floor)
        update = {"lateral_offset_m": est.offset_m, "lateral_samples": est.samples, "lateral_error_m": est.error_m}
        still = lane.stopped_position(samples, max(cfg.lane_window_s, 15.0), cfg.stationary_speed_mps)
        if still is not None:
            update.update(raw_latitude=still[0], raw_longitude=still[1], position_samples=still[2])
            update["recently_moving"] = any(s.speed_mps > cfg.stationary_speed_mps and (now.ts - s.ts).total_seconds() <= 30.0
                                            for s in samples)
        return trajectory.model_copy(update=update)
    except Exception:
        logger.warning("[TRAJECTORY] lane position not averaged for %s", trajectory.vehicle_id, exc_info=True)
        return trajectory


def _staleness_key(vehicle_id: str) -> str:
    return f"trajectory:ts_guard:{vehicle_id}"


async def _load_cached(vehicle_id: str) -> Optional[Trajectory]:
    r = get_redis()
    raw = await r.get(_cache_key(vehicle_id))
    if not raw:
        return None
    try:
        return Trajectory.model_validate_json(raw)
    except ValueError:
        logger.warning("Discarding unparseable cached trajectory for %s", vehicle_id)
        return None


async def _store_cached(trajectory: Trajectory) -> None:
    skip = await staleness_guard.skip_if_stale(
        _staleness_key(trajectory.vehicle_id), trajectory.telemetry_timestamp, settings.TRAJECTORY_TTL_S
    )
    if skip:
        logger.info(
            "[TRAJECTORY] vehicle=%s skipped stale write (telemetry older than what's already cached)",
            trajectory.vehicle_id,
        )
        return
    r = get_redis()
    await r.set(_cache_key(trajectory.vehicle_id), trajectory.model_dump_json(), ex=settings.TRAJECTORY_TTL_S)


async def _load_prev_speed_sample(vehicle_id: str) -> Optional[Tuple[float, datetime]]:
    """The last (speed, timestamp) pair this vehicle reported — used to
    derive acceleration when the device doesn't report it directly. Kept
    here rather than in road_state_service since it's purely a Step 3
    concern (Step 2 has no notion of acceleration)."""
    r = get_redis()
    raw = await r.hgetall(_prev_speed_key(vehicle_id))
    if not raw or "speed_mps" not in raw or "ts" not in raw:
        return None
    try:
        return float(raw["speed_mps"]), datetime.fromisoformat(raw["ts"])
    except ValueError:
        return None


async def _store_speed_sample(vehicle_id: str, speed_mps: Optional[float], ts: datetime) -> None:
    if speed_mps is None:
        return
    r = get_redis()
    key = _prev_speed_key(vehicle_id)
    await r.hset(key, mapping={"speed_mps": speed_mps, "ts": ts.isoformat()})
    await r.expire(key, int(settings.TRAJECTORY_ACCEL_SAMPLE_MAX_AGE_S) + 5)


async def compute_and_store(vehicle_id: str, road_state: RoadAwareVehicleState) -> Trajectory:
    """Given an already-computed Step 2 state (the ping-triggered background
    task has one on hand already, at no extra OSRM cost), predict and cache
    this vehicle's trajectory."""
    started = time.monotonic()
    await thresholds.refresh()

    live = await vehicle_service.get_live(vehicle_id)
    vehicle_type = live.get("vehicle_type") if live else None

    prev_sample = await _load_prev_speed_sample(vehicle_id)
    trajectory = predict_trajectory(road_state, vehicle_type=vehicle_type, prev_speed_sample=prev_sample)
    trajectory = await _with_lane(trajectory)

    await _store_cached(trajectory)
    await _store_speed_sample(vehicle_id, road_state.telemetry.speed_mps, trajectory.telemetry_timestamp)

    processing_ms = (time.monotonic() - started) * 1000
    logger.info(
        "[TRAJECTORY] vehicle=%s speed=%.1fkm/h heading=%s roadSegment=%s horizon=%ss points=%d "
        "status=%s confidence=%.2f processingTime=%.1fms",
        vehicle_id,
        (road_state.telemetry.speed_mps or 0.0) * 3.6,
        road_state.telemetry.heading,
        trajectory.road_segment_id,
        trajectory.prediction_horizon_s,
        len(trajectory.points),
        trajectory.status.value,
        trajectory.confidence,
        processing_ms,
    )
    return trajectory


async def get_trajectory(vehicle_id: str, db: AsyncSession, force: bool = False) -> Trajectory:
    """Read path for API consumers — cache-first, mirroring
    road_state_service.get_road_state. May raise
    road_state_service.NoTelemetryError if the vehicle isn't live at all."""
    if not force:
        cached = await _load_cached(vehicle_id)
        if cached is not None:
            return cached

    road_state = await road_state_service.get_road_state(vehicle_id, db, force=force)
    return await compute_and_store(vehicle_id, road_state)


async def at_now(vehicle_id: str, db: AsyncSession, now: Optional[datetime] = None) -> Trajectory:
    """A vehicle's trajectory as seen NOW. The cached one was predicted when its last fix arrived: its
    "1 s ahead" is one second after that fix, not after now — compared as it is with a trajectory
    predicted this instant, the vehicle sits where it was up to a ping interval ago (1 s, 3 s at low
    speed), which made a vehicle ahead look closer and an oncoming one farther than they are. The
    prediction is redone from the same fix and the same acceleration with the time elapsed since
    (pure calculation, no map matching); what the fixes gave — lane position, stopped position — is
    kept. Falls back to the cached trajectory when the road state is gone."""
    cached = await get_trajectory(vehicle_id, db)
    now = now or datetime.now(timezone.utc)
    generated = cached.generated_at if cached.generated_at.tzinfo else cached.generated_at.replace(tzinfo=timezone.utc)
    if (now - generated).total_seconds() < REBASE_MIN_AGE_S or cached.status == TrajectoryStatus.UNAVAILABLE:
        return cached
    state = await road_state_service.load_cached(vehicle_id)
    aware = lambda t: t if t.tzinfo else t.replace(tzinfo=timezone.utc)
    if state is None or aware(state.telemetry.timestamp) != aware(cached.telemetry_timestamp):
        return cached
    telemetry = state.telemetry
    if cached.acceleration_source != AccelerationSource.ASSUMED_ZERO and telemetry.acceleration_mps2 is None:
        telemetry = telemetry.model_copy(update={"acceleration_mps2": cached.acceleration_mps2})
    live = await vehicle_service.get_live(vehicle_id)
    fresh = predict_trajectory(state.model_copy(update={"telemetry": telemetry}),
                               vehicle_type=live.get("vehicle_type") if live else None, now=now)
    return fresh.model_copy(update={
        "lateral_offset_m": cached.lateral_offset_m, "lateral_samples": cached.lateral_samples,
        "lateral_error_m": cached.lateral_error_m, "raw_latitude": cached.raw_latitude,
        "raw_longitude": cached.raw_longitude, "position_samples": cached.position_samples,
        "recently_moving": cached.recently_moving,
        "acceleration_source": cached.acceleration_source,
    })
