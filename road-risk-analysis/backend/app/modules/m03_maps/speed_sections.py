"""
Speed limits registered by hand, road section by road section, in the fleet's driver app.

They say the limit where no video has shown a sign. `sync()` keeps a copy of the source's list
(SPEED_SECTIONS_URL: JSON, each section with its limit and its path); the copy is what the mobile
app gets, so the source may be down. An answer that cannot be the list (not a list, or less than
half of the sections we hold) changes nothing.

`compare()` places the speed-limit signs our reviewers accepted on the sections:

  same       a sign with the section's limit stands on it (or up to NEAR_M before it)
  different  only signs with another limit stand on it → a person has to look
  none       no sign of ours there

On the road the app prefers a sign to a section: a picture shows it.
"""
from __future__ import annotations

import json
import logging
import math
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Iterable, Optional

import httpx
from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.modules.m03_maps.models.speed_section import SpeedSection, SpeedSectionReport
from app.modules.m03_maps.polyline import decode_polyline

logger = logging.getLogger(__name__)

TIMEOUT_S = 30.0
MAX_BYTES = 20_000_000
MAX_SECTIONS = 20_000
MIN_SHARE = 0.5                  # an answer with fewer sections than this share of ours is not believed
LIMITS = range(5, 131)
DIRECTIONS = {"both": "both", "forward": "forward", "backward": "backward"}

STEP_M = 20.0                    # a path is compared point by point, this far apart
ON_ROAD_M = 60.0                 # a sign belongs to a path up to this far from it
NEAR_M = 300.0                   # a sign may announce a section this far before it
EXIT_M = 150.0                   # a sign this close to the exit speaks of what follows
FACING_DEG = 60.0


class SourceError(Exception):
    """The source did not give a list we can use."""


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


# ── Geometry (flat, good over a section) ────────────────────────────────────

_KY = 111_320.0


def _metres(points: Iterable[tuple[float, float]], lat0: float) -> list[tuple[float, float]]:
    kx = _KY * math.cos(math.radians(lat0))
    return [(lon * kx, lat * _KY) for lat, lon in points]


def length_m(points: list[tuple[float, float]]) -> float:
    q = _metres(points, points[0][0])
    return sum(math.dist(a, b) for a, b in zip(q, q[1:]))


# ── The source ──────────────────────────────────────────────────────────────

def parse(raw: Any) -> list[dict]:
    """The sections of the source's answer, those that cannot be used left out."""
    if not isinstance(raw, list) or len(raw) > MAX_SECTIONS:
        raise SourceError("not a list of sections")
    out: dict[str, dict] = {}
    for c in raw:
        try:
            sid, limit = str(c["id"]), int(c["speedLimitKmh"])
            path = str(c["path"])
            points = decode_polyline(path)
            if not sid or len(sid) > 64 or limit not in LIMITS or len(points) < 2:
                raise ValueError("unusable")
            size = length_m(points)
            if size < 10:
                raise ValueError("no length")
            tolerance = min(20, max(0, int(c.get("allowedSpeedKmh") or limit) - limit))
            direction = str(c.get("direction") or "both").lower()
            if direction not in DIRECTIONS:
                logger.warning("Speed section %s: direction %r is not known, taken for both", sid, direction[:20])
            when = c.get("updatedAt")
            when = datetime.fromisoformat(str(when).replace("Z", "+00:00")) if when else None
            if when is not None and when.tzinfo is not None:
                when = when.astimezone(timezone.utc).replace(tzinfo=None)
        except (KeyError, TypeError, ValueError) as exc:
            logger.warning("Speed section left out (%s)", type(exc).__name__)
            continue
        out[sid] = {"id": sid, "name": " ".join(str(c.get("name") or "").split())[:200], "limit_kmh": limit,
                    "tolerance_kmh": tolerance, "direction": DIRECTIONS.get(direction, "both"), "polyline": path,
                    "length_m": round(size, 1), "source_updated_at": when}
    if raw and not out:
        raise SourceError("no usable section")
    return list(out.values())


async def fetch(url: str) -> list[dict]:
    try:
        async with httpx.AsyncClient(timeout=TIMEOUT_S, follow_redirects=False) as client:
            r = await client.get(url, headers={"Accept": "application/json"})
        if r.status_code != 200:
            raise SourceError(f"answered {r.status_code}")
        if len(r.content) > MAX_BYTES:
            raise SourceError("answer too large")
        return parse(r.json())
    except httpx.HTTPError as exc:
        raise SourceError(f"no answer ({type(exc).__name__})") from exc
    except ValueError as exc:
        raise SourceError("not JSON") from exc


_GIVEN = ("limit_kmh", "tolerance_kmh", "direction", "polyline")        # what the app acts on


async def store(db: AsyncSession, sections: list[dict]) -> dict:
    """Bring our copy in line with `sections`. What the console switched off stays off."""
    now = _utcnow()
    have = {s.id: s for s in (await db.scalars(select(SpeedSection))).all()}
    live = sum(s.removed_at is None for s in have.values())
    if live and len(sections) < live * MIN_SHARE:
        raise SourceError(f"only {len(sections)} sections, {live} are known")
    added = changed = removed = 0
    for new in sections:
        row = have.pop(new["id"], None)
        if row is None:
            db.add(SpeedSection(**new, first_seen_at=now, changed_at=now, enabled=True))
            added += 1
            continue
        differs = any(getattr(row, k) != new[k] for k in _GIVEN)
        if differs or row.removed_at is not None:
            row.changed_at, row.removed_at = now, None
            changed += 1
        if differs:      # what drivers said was about the section as it was
            await db.execute(delete(SpeedSectionReport).where(SpeedSectionReport.section_id == row.id))
        for k, v in new.items():
            setattr(row, k, v)
    for row in have.values():
        if row.removed_at is None:
            row.removed_at = row.changed_at = now
            removed += 1
    await db.commit()
    return {"sections": len(sections), "added": added, "changed": changed, "removed": removed}


# Last sync, in Redis: {at, ok, error, sections, added, changed, removed}. Lost with Redis: synced again.
STATE_KEY = "speed_sections:sync"
LOCK_KEY = "speed_sections:sync:lock"


async def sync_state(redis) -> Optional[dict]:
    try:
        raw = await redis.get(STATE_KEY)
        return json.loads(raw) if raw else None
    except Exception:  # noqa: BLE001 — a status line, never a reason to fail
        return None


async def sync(db: AsyncSession, redis) -> dict:
    """Read the source now. The outcome is also kept for the console."""
    if not settings.SPEED_SECTIONS_URL:
        return {"skipped": "no source"}
    if not await redis.set(LOCK_KEY, "1", nx=True, ex=120):
        return {"skipped": "already running"}
    state: dict = {"at": _utcnow().isoformat() + "Z"}
    try:
        state |= {"ok": True, "error": None, **await store(db, await fetch(settings.SPEED_SECTIONS_URL))}
        logger.info("Speed sections: %s", state)
    except SourceError as exc:
        await db.rollback()
        state |= {"ok": False, "error": str(exc)}
        logger.warning("Speed sections not read: %s", exc)
    finally:
        await redis.delete(LOCK_KEY)
    await redis.set(STATE_KEY, json.dumps(state))
    return state


async def sync_if_due(db: AsyncSession, force: bool = False) -> dict:
    """The hourly task: reads the source when the copy is old (a failed reading is tried again at the next hour)."""
    import redis.asyncio as aioredis      # the task runs on its own event loop: not the API's client
    if not settings.SPEED_SECTIONS_URL:
        return {"skipped": "no source"}
    r = aioredis.from_url(settings.REDIS_URL, decode_responses=True)
    try:
        last = await sync_state(r)
        if not force and last and last.get("ok"):
            at = datetime.fromisoformat(last["at"].rstrip("Z"))
            if _utcnow() - at < timedelta(hours=settings.SPEED_SECTIONS_SYNC_HOURS) - timedelta(minutes=5):
                return {"skipped": "fresh"}
        return await sync(db, r)
    finally:
        await r.aclose()


# ── Our signs on the sections ───────────────────────────────────────────────

@dataclass
class Sign:
    id: str
    limit: int
    lat: float
    lon: float
    heading: float | None        # direction of the traffic it faces


@dataclass
class Compared:
    status: str = "none"                                     # same | different | none
    signs: list[dict] = field(default_factory=list)          # nearest the entrance first


class _Path:
    def __init__(self, s: SpeedSection):
        pts = decode_polyline(s.polyline)
        self.lat0 = pts[0][0]
        q = _metres(pts, self.lat0)
        self.points, self.along, self.heading = [], [], []
        total = 0.0
        for (ax, ay), (bx, by) in zip(q, q[1:]):
            d = math.hypot(bx - ax, by - ay)
            if d <= 0:
                continue
            h = math.degrees(math.atan2(bx - ax, by - ay)) % 360
            n = max(1, math.ceil(d / STEP_M))
            for i in range(n):
                self.points.append((ax + (bx - ax) * i / n, ay + (by - ay) * i / n))
                self.along.append(total + d * i / n)
                self.heading.append(h)
            total += d
            self.points.append((bx, by))
            self.along.append(total)
            self.heading.append(h)
        self.total = total
        xs, ys = [p[0] for p in self.points], [p[1] for p in self.points]
        self.box = (min(xs) - NEAR_M, min(ys) - NEAR_M, max(xs) + NEAR_M, max(ys) + NEAR_M)


def _apart(a: float, b: float) -> float:
    return abs((a - b + 180) % 360 - 180)


def _place(path: _Path, sign: Sign, direction: str) -> list[float]:
    """Metres after the entrance, for each direction of travel the sign can speak to on this path."""
    [(x, y)] = _metres([(sign.lat, sign.lon)], path.lat0)
    if not (path.box[0] <= x <= path.box[2] and path.box[1] <= y <= path.box[3]):
        return []
    i = min(range(len(path.points)), key=lambda k: (path.points[k][0] - x) ** 2 + (path.points[k][1] - y) ** 2)
    off = math.dist(path.points[i], (x, y))
    if off > NEAR_M:
        return []
    out = []
    for d in ("forward", "backward"):
        if direction not in ("both", d):
            continue
        h = path.heading[i] if d == "forward" else (path.heading[i] + 180) % 360
        if sign.heading is not None and _apart(h, sign.heading) > FACING_DEG:
            continue
        at = path.along[i] if d == "forward" else path.total - path.along[i]
        if at < 1:
            at = -off                       # before the entrance, on the road that leads to it
        elif off > ON_ROAD_M:
            continue
        if at > path.total - 1:
            continue
        out.append(at)
    return out


def compare(sections: list[SpeedSection], signs: list[Sign]) -> dict[str, Compared]:
    out: dict[str, Compared] = {}
    for s in sections:
        path, res = _Path(s), Compared()
        for sign in signs:
            for at in _place(path, sign, s.direction):
                at_exit = at > path.total - EXIT_M and at > path.total / 2
                if sign.limit == s.limit_kmh:
                    if at_exit and at >= ON_ROAD_M:
                        continue
                    res.status = "same"
                elif at_exit or at < -ON_ROAD_M:
                    continue
                elif res.status == "none":
                    res.status = "different"
                res.signs.append({"id": sign.id, "limit_kmh": sign.limit, "latitude": sign.lat, "longitude": sign.lon,
                                  "after_m": round(at)})
        res.signs.sort(key=lambda g: g["after_m"])
        out[s.id] = res
    return out


_LIMIT_CODE = re.compile(r"^speed_limit_(\d{1,3})$")


async def accepted_signs(db: AsyncSession) -> list[Sign]:
    """One entry per sign a reviewer accepted (its sightings grouped by hazard)."""
    from app.modules.m06_hazards.models.detection import ACCEPTED_STATUSES, Detection
    rows = (await db.execute(
        select(Detection.id, Detection.hazard_id, Detection.subtype, Detection.latitude, Detection.longitude,
               Detection.object_latitude, Detection.object_longitude, Detection.travel_heading)
        .where(Detection.type == "traffic_sign", Detection.subtype.like("speed\\_limit\\_%"),
               Detection.review_status.in_(ACCEPTED_STATUSES), Detection.resolved_at.is_(None),
               Detection.latitude.is_not(None), Detection.longitude.is_not(None))
        .order_by(Detection.confidence.desc()))).all()
    out, seen = [], set()
    for r in rows:
        m = _LIMIT_CODE.match(r.subtype or "")
        key = (r.hazard_id or r.id, r.subtype)
        if not m or key in seen:
            continue
        seen.add(key)
        own = r.object_latitude is not None and r.object_longitude is not None
        out.append(Sign(id=r.id, limit=int(m[1]), lat=r.object_latitude if own else r.latitude,
                        lon=r.object_longitude if own else r.longitude, heading=r.travel_heading))
    return out


async def report_counts(db: AsyncSession) -> dict[str, int]:
    rows = await db.execute(select(SpeedSectionReport.section_id, func.count()).group_by(SpeedSectionReport.section_id))
    return {sid: n for sid, n in rows.all()}


def is_near(section: SpeedSection, lat: float, lon: float, within_m: float) -> bool:
    path = _Path(section)
    [(x, y)] = _metres([(lat, lon)], path.lat0)
    return any(math.dist(p, (x, y)) <= within_m for p in path.points)
