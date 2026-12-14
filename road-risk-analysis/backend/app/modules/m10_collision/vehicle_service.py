"""
Live vehicle telemetry — Step 1 of the Predictive Cooperative Collision
Prevention Module (see project docs): vehicles periodically push position,
speed and heading; the platform keeps a live, self-expiring picture of every
connected vehicle for later steps (broker, prediction engine) to consume.

Live state lives in Redis (GEO set + one hash per vehicle, both TTL'd) rather
than Postgres — it changes every few seconds and a vehicle that stops pinging
should simply disappear, with no watchdog job required. Postgres only keeps
the durable vehicle registry (id, type, last_seen) — no plate, no driver: a vehicle is an
anonymous device id.

Each ping also lands in a short motion history (`vehicle:motion:{id}`, the
last few samples): the live `speed_mps` / `heading` are smoothed over the
last 3 of them (trajectory/smoothing.py) so one jittery GPS fix does not
drive the prediction; the raw values stay in `raw_speed_mps` / `raw_heading`.

When a fix was taken
────────────────────
The time of a fix is what the predictions start from. An app that says how old its fix is
(`fix_age_s`) gives it exactly: reception time minus that age (the phone's clock is not used, a
wrong one cannot hurt). Without it the reception time stands. A phone whose GPS gives nothing new
sends its last fix again, second after second: the same position from a unit that was moving is the
same fix, and keeps its time — it used to be read as a unit standing still at full speed, which the
next real fix turned into a unit racing up behind the others (`ts_exact`: the time is exact).

Earlier versions kept a plate / driver id in the registry and the live hash;
forget_identities() removes what remains of them from Redis (start-up).
"""
import json
from datetime import datetime, timedelta, timezone
from typing import List, Optional

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.modules.m03_maps.osrm import geo
from app.modules.m10_collision.collision import thresholds
from app.modules.m10_collision.models.vehicle import Vehicle, VehicleType
from app.modules.m10_collision.trajectory.smoothing import smooth_motion
from app.core.storage.redis_client import get_redis

GEO_KEY = "vehicles:live:geo"
MOTION_SAMPLES = 5        # kept per vehicle (out-of-order pings are re-sorted); 3 are used
SMOOTHING_SAMPLES = 3


def _hash_key(vehicle_id: str) -> str:
    return f"vehicle:live:{vehicle_id}"


def _throttle_key(vehicle_id: str) -> str:
    return f"vehicle:lastseen_throttle:{vehicle_id}"


def _motion_key(vehicle_id: str) -> str:
    return f"vehicle:motion:{vehicle_id}"


async def register_vehicle(
    db: AsyncSession,
    vehicle_id: Optional[str],
    vehicle_type: VehicleType,
) -> Vehicle:
    vehicle = await db.get(Vehicle, vehicle_id) if vehicle_id else None
    if vehicle is None:
        vehicle = Vehicle(id=vehicle_id, vehicle_type=vehicle_type) if vehicle_id else Vehicle(vehicle_type=vehicle_type)
        db.add(vehicle)
    else:
        vehicle.vehicle_type = vehicle_type
    await db.commit()
    await db.refresh(vehicle)
    return vehicle


async def record_ping(
    db: AsyncSession,
    vehicle_id: str,
    vehicle_type: VehicleType,
    latitude: float,
    longitude: float,
    speed_mps: Optional[float],
    heading: Optional[float],
    ts: Optional[datetime],
    accuracy_m: Optional[float] = None,
    acceleration_mps2: Optional[float] = None,
    fix_age_s: Optional[float] = None,
) -> None:
    exact = ts is not None or fix_age_s is not None
    if ts is None:
        ts = datetime.now(timezone.utc)
        if fix_age_s is not None:
            ts -= timedelta(seconds=min(MAX_FIX_AGE_S, max(0.0, fix_age_s)))
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=timezone.utc)
    r = get_redis()

    previous = None
    try:
        previous = _parse_hash(vehicle_id, await r.hgetall(_hash_key(vehicle_id)))
    except Exception:
        previous = None
    if _same_fix(previous, latitude, longitude, speed_mps):
        # The last fix sent again (the GPS gave nothing new): the unit stays live, its fix keeps its time.
        await r.expire(_hash_key(vehicle_id), settings.VEHICLE_LIVE_TTL_S)
        await r.geoadd(GEO_KEY, [longitude, latitude, vehicle_id])
        return

    reported_speed, reported_heading = speed_mps, heading
    if speed_mps is None or heading is None:
        speed_mps, heading = await _from_positions(r, vehicle_id, ts, latitude, longitude, accuracy_m, speed_mps, heading)

    smoothed_speed, smoothed_heading = await _smoothed(r, vehicle_id, ts, speed_mps, heading)

    def opt(v):
        return v if v is not None else ""

    await r.geoadd(GEO_KEY, [longitude, latitude, vehicle_id])
    await r.hset(
        _hash_key(vehicle_id),
        mapping={
            "vehicle_type": vehicle_type.value,
            "latitude": latitude,
            "longitude": longitude,
            "speed_mps": opt(smoothed_speed),
            "heading": opt(smoothed_heading),
            "raw_speed_mps": opt(reported_speed),
            "raw_heading": opt(reported_heading),
            "accuracy_m": opt(accuracy_m),
            "acceleration_mps2": opt(acceleration_mps2),
            "ts": ts.isoformat(),
            "ts_exact": "1" if exact else "",
        },
    )
    # A vehicle that stops and then goes silent (app closed, phone asleep, broken down) is most likely
    # still where it stopped: it stays in the live set for stopped_hold_s, announced as a stopped
    # vehicle (WARNING at most — detector), instead of vanishing after VEHICLE_LIVE_TTL_S.
    cfg = thresholds.current()
    ttl = settings.VEHICLE_LIVE_TTL_S
    if smoothed_speed is not None and smoothed_speed <= cfg.stationary_speed_mps:
        ttl = max(ttl, int(cfg.stopped_hold_s))
    await r.expire(_hash_key(vehicle_id), ttl)

    # Throttle Postgres writes — last_seen doesn't need per-ping fidelity.
    throttled = await r.set(_throttle_key(vehicle_id), "1", ex=settings.VEHICLE_LAST_SEEN_THROTTLE_S, nx=True)
    if throttled:
        vehicle = await db.get(Vehicle, vehicle_id)
        if vehicle is not None:
            vehicle.last_seen = ts.replace(tzinfo=None)
            await db.commit()


MAX_FIX_AGE_S = 60.0          # an older fix is taken as that old (the unit is stale either way)
SAME_FIX_DEG = 1e-7           # about a centimetre: two fixes of a moving phone never agree that well


def _same_fix(previous: Optional[dict], latitude: float, longitude: float, speed_mps: Optional[float]) -> bool:
    """The fix just received is the previous one sent again: the very same position from a unit that
    reports a speed above standing still (a stopped unit's position may well not change)."""
    if not previous:
        return False
    moving = thresholds.current().stationary_speed_mps
    speed = speed_mps if speed_mps is not None else previous.get("raw_speed_mps")
    if speed is None or speed <= moving:
        return False
    return (abs(previous["latitude"] - latitude) < SAME_FIX_DEG and abs(previous["longitude"] - longitude) < SAME_FIX_DEG)


DERIVE_MIN_DT_S, DERIVE_MAX_DT_S = 0.5, 10.0
DERIVE_MAX_SPEED_MPS = 70.0


async def _from_positions(r, vehicle_id: str, ts: datetime, latitude: float, longitude: float,
                          accuracy_m: Optional[float], speed_mps: Optional[float], heading: Optional[float]) -> tuple:
    """Speed and / or heading a phone did not send, from its previous fix: distance over time, and the
    direction of the move. A vehicle without speed used to be taken for a stopped one — a head-on with
    it was announced a second before the meeting. A move smaller than the GPS error is no move."""
    try:
        prev = _parse_hash(vehicle_id, await r.hgetall(_hash_key(vehicle_id)))
        if not prev:
            return speed_mps, heading
        prev_ts = datetime.fromisoformat(prev["ts"])
        dt = (ts - (prev_ts if prev_ts.tzinfo else prev_ts.replace(tzinfo=timezone.utc))).total_seconds()
        if not DERIVE_MIN_DT_S <= dt <= DERIVE_MAX_DT_S:
            return speed_mps, heading
        moved = geo.haversine_m(prev["latitude"], prev["longitude"], latitude, longitude)
        noise = max(3.0, (accuracy_m if accuracy_m is not None else thresholds.current().assumed_accuracy_m) / 2.0)
        if speed_mps is None:
            speed_mps = 0.0 if moved < noise else min(DERIVE_MAX_SPEED_MPS, moved / dt)
        if heading is None and moved >= noise:
            heading = geo.bearing_deg(prev["latitude"], prev["longitude"], latitude, longitude)
        elif heading is None:
            heading = prev.get("heading")
        return speed_mps, heading
    except Exception:
        return speed_mps, heading


async def _smoothed(r, vehicle_id: str, ts: datetime, speed_mps: Optional[float],
                    heading: Optional[float]) -> tuple:
    """Append this sample to the motion history and smooth over the last ones. Any Redis
    trouble falls back to the raw values (smoothing is an improvement, never a dependency)."""
    key = _motion_key(vehicle_id)
    try:
        await r.lpush(key, json.dumps({"ts": ts.isoformat(), "s": speed_mps, "h": heading}))
        await r.ltrim(key, 0, MOTION_SAMPLES - 1)
        await r.expire(key, max(60, settings.VEHICLE_LIVE_TTL_S))
        samples = []
        for raw in await r.lrange(key, 0, MOTION_SAMPLES - 1):
            try:
                d = json.loads(raw)
                t = datetime.fromisoformat(d["ts"])
                samples.append((t if t.tzinfo else t.replace(tzinfo=timezone.utc), d.get("s"), d.get("h")))
            except (ValueError, KeyError, TypeError):
                continue
        if not samples:
            return speed_mps, heading
        # The newest sample by timestamp is the current fix; an out-of-order (late) ping is
        # smoothed into the history but does not become "now".
        return smooth_motion(samples, SMOOTHING_SAMPLES, thresholds.current().stationary_speed_mps)
    except Exception:
        return speed_mps, heading


def _parse_hash(vehicle_id: str, h: dict) -> Optional[dict]:
    if not h:
        return None
    return {
        "vehicle_id": vehicle_id,
        "vehicle_type": h["vehicle_type"],
        "latitude": float(h["latitude"]),
        "longitude": float(h["longitude"]),
        "speed_mps": float(h["speed_mps"]) if h.get("speed_mps") else None,
        "heading": float(h["heading"]) if h.get("heading") else None,
        "accuracy_m": float(h["accuracy_m"]) if h.get("accuracy_m") else None,
        "acceleration_mps2": float(h["acceleration_mps2"]) if h.get("acceleration_mps2") else None,
        "raw_speed_mps": float(h["raw_speed_mps"]) if h.get("raw_speed_mps") else None,
        "raw_heading": float(h["raw_heading"]) if h.get("raw_heading") else None,
        "ts": h["ts"],
        "ts_exact": bool(h.get("ts_exact")),
        # display.py: where to draw it (held still when stopped, snapped onto its road)
        "display_latitude": float(h["display_latitude"]) if h.get("display_latitude") else None,
        "display_longitude": float(h["display_longitude"]) if h.get("display_longitude") else None,
        "display_snapped": bool(h.get("display_snapped")),
        "display_accuracy": float(h["display_accuracy"]) if h.get("display_accuracy") else None,
        "display_held": bool(h.get("display_held")),
    }


async def get_live(vehicle_id: str) -> Optional[dict]:
    """Latest live telemetry for one vehicle, or None if it isn't currently live."""
    r = get_redis()
    h = await r.hgetall(_hash_key(vehicle_id))
    return _parse_hash(vehicle_id, h)


async def query_all_live() -> List[dict]:
    """All currently-live vehicles, regardless of position. Used by the demo
    simulator to discover a real device's position without a search anchor,
    and generally useful for ops/debugging a live deployment."""
    r = get_redis()
    vehicle_ids = await r.zrange(GEO_KEY, 0, -1)

    results: List[dict] = []
    for vehicle_id in vehicle_ids:
        h = await r.hgetall(_hash_key(vehicle_id))
        if not h:
            await r.zrem(GEO_KEY, vehicle_id)
            continue
        parsed = _parse_hash(vehicle_id, h)
        if parsed:
            results.append(parsed)
    return results


async def query_nearby(
    latitude: float,
    longitude: float,
    radius_m: float,
    exclude_vehicle_id: Optional[str] = None,
) -> List[dict]:
    r = get_redis()
    hits = await r.geosearch(
        name=GEO_KEY,
        longitude=longitude,
        latitude=latitude,
        radius=radius_m,
        unit="m",
        withdist=True,
        sort="ASC",
    )

    results: List[dict] = []
    for vehicle_id, dist_m in hits:
        if exclude_vehicle_id and vehicle_id == exclude_vehicle_id:
            continue
        h = await r.hgetall(_hash_key(vehicle_id))
        if not h:
            # Hash TTL expired but the geo member lingers (GEO has no per-member
            # expiry) — drop it lazily so future scans don't keep re-checking it.
            await r.zrem(GEO_KEY, vehicle_id)
            continue
        parsed = _parse_hash(vehicle_id, h)
        if parsed:
            parsed["distance_m"] = dist_m
            results.append(parsed)
    return results


LEGACY_IDENTITY_FIELDS = ("plate", "driver_external_id")


async def forget_identities() -> int:
    """Remove the plate / driver id that earlier versions copied into the live hashes (a vehicle
    pinging without pause keeps its hash alive) and their behaviour scores
    (`collision:ctx:drivers`). Idempotent; answers the number of hashes cleaned."""
    r = get_redis()
    cleaned = 0
    async for key in r.scan_iter(match="vehicle:live:*", count=500):
        cleaned += 1 if await r.hdel(key, *LEGACY_IDENTITY_FIELDS) else 0
    await r.delete("collision:ctx:drivers", "collision:ctx:drivers:tmp")
    return cleaned
