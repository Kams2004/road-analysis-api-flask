"""
The ARR routes as drawn on the Google map (m03_maps/google_line.py), kept and served.

A route is analysed on its OpenStreetMap line; that never changes here. For an account on the Google
map only what is *drawn* follows Google's road: the routes of the overview, the sections of an
analysis, its black spots, the analyst's segments. Each is cut from the redrawn line by its km, so
lengths, levels and km stay those of the analysis.

One row per list of stops in an order (the way back is another row), made the first time it is
needed — a few seconds — then kept: made again in the background after REFRESH_DAYS, dropped after
google_line.KEEP_DAYS (Google lets its positions be kept 30 days).
"""
from __future__ import annotations

import asyncio
import hashlib
import logging
from datetime import datetime, timedelta
from typing import Awaitable, Callable, Dict, Iterable, List, Optional, Sequence, Set, Tuple

import numpy as np
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.db.session import AsyncSessionLocal
from app.modules.m03_maps import google_line as GL
from app.modules.m03_maps import google_maps
from app.modules.m15_road_risk.models.arr import ArrGoogleLine

log = logging.getLogger(__name__)
LatLon = Tuple[float, float]

VERSION = 1                    # raise it to have every line made again
REFRESH_DAYS = 22
LINE_TOLERANCE_M = 1.5         # the line sections are cut from
OVERVIEW_TOLERANCE_M = 6.0     # the overview (service.OVERVIEW_TOLERANCE_M)
SPOT_MOVE_M = 45.0             # a black spot further than this from the road is not on it: left where it is
LENGTH_OFF = 0.01              # the analysis' line and this one differ by more: not the same route any more
MIN_SHARE = 0.2                # less than this found on Google's map: the line is not worth keeping apart


def key_of(stops: Sequence[LatLon]) -> str:
    text = f"v{VERSION};" + ";".join(f"{float(a):.5f},{float(b):.5f}" for a, b in stops)
    return hashlib.sha256(text.encode()).hexdigest()[:40]


def stops_of(route, direction: str = "forward") -> List[LatLon]:
    pts = [(float(s["lat"]), float(s["lon"])) for s in route.stops or []]
    return pts[::-1] if direction == "reverse" else pts


# ── making and keeping the lines ────────────────────────────────────────────────────────────

_making: Dict[str, asyncio.Task] = {}
_gate = asyncio.Semaphore(2)                  # routes at the same time (each asks for its parts 4 at a time)


async def _make(google_key: str, key: str, stops: List[LatLon],
                road: Callable[[Sequence[LatLon]], Awaitable[tuple]]) -> None:
    async with _gate:
        pts, _ = await road(stops)
        line, share = await GL.follow(google_key, pts)
    if share < MIN_SHARE:
        log.info("ARR Google line %s: only %.0f%% of the road recognised, kept as OpenStreetMap draws it", key[:8], share * 100)
    fine, wide = await asyncio.to_thread(lambda: (GL.thin(line, LINE_TOLERANCE_M), GL.thin(line, OVERVIEW_TOLERANCE_M)))
    row = {"line": [[round(a, 6), round(b, 6), round(m, 1)] for a, b, m in fine],
           "overview": [[round(a, 5), round(b, 5)] for a, b, _ in wide]}
    async with AsyncSessionLocal() as db:
        await db.execute(delete(ArrGoogleLine).where(ArrGoogleLine.made_at < datetime.utcnow() - timedelta(days=GL.KEEP_DAYS)))
        old = await db.get(ArrGoogleLine, key)
        if old is None:
            db.add(ArrGoogleLine(key=key, share=share, made_at=datetime.utcnow(), **row))
        else:
            old.line, old.overview, old.share, old.made_at = row["line"], row["overview"], share, datetime.utcnow()
        await db.commit()


def _start(google_key: str, key: str, stops: List[LatLon], road) -> asyncio.Task:
    task = _making.get(key)
    if task is None or task.done():
        async def run():
            try:
                await _make(google_key, key, stops, road)
            except google_maps.GoogleUnavailable as exc:
                log.info("ARR Google line %s not made: %s", key[:8], exc.reason)
            except Exception as exc:                              # routing down, two workers at once…
                log.warning("ARR Google line %s not made: %s", key[:8], type(exc).__name__)
        task = asyncio.create_task(run())
        _making[key] = task
        task.add_done_callback(lambda t: _making.pop(key, None) if _making.get(key) is t else None)
    return task


async def get_many(db: AsyncSession, google_key: Optional[str], wanted: Iterable[Sequence[LatLon]], road,
                   *, wait_s: float = 6.0, overview: bool = False) -> Dict[str, list]:
    """The redrawn line of each list of stops, by `key_of`; those not made yet are made now, and waited
    for up to `wait_s` (a later call finds the others). {} for an account that is not on the Google map."""
    if not google_key or not google_maps.available(google_key, "routes"):
        return {}
    by_key = {key_of(s): list(s) for s in wanted if len(s) >= 2}
    column = ArrGoogleLine.overview if overview else ArrGoogleLine.line

    async def read(keys: Set[str]) -> Dict[str, tuple]:
        rows = (await db.execute(select(ArrGoogleLine.key, ArrGoogleLine.share, ArrGoogleLine.made_at, column)
                                 .where(ArrGoogleLine.key.in_(keys)))).all()
        oldest = datetime.utcnow() - timedelta(days=GL.KEEP_DAYS)
        return {k: (share, at, line) for k, share, at, line in rows if at >= oldest}

    if not by_key:
        return {}
    have = await read(set(by_key))
    stale = datetime.utcnow() - timedelta(days=REFRESH_DAYS)
    for k, (_, at, _line) in have.items():
        if at < stale:
            _start(google_key, k, by_key[k], road)
    missing = set(by_key) - set(have)
    if missing:
        tasks = [_start(google_key, k, by_key[k], road) for k in missing]
        if wait_s > 0:
            await asyncio.wait(tasks, timeout=wait_s)
            have.update(await read(missing))
    return {k: line for k, (share, _, line) in have.items() if share >= MIN_SHARE and line}


# ── an analysis drawn on the line ───────────────────────────────────────────────────────────

class Line:
    """A redrawn line, cut by the km of an analysis of `length_km`."""

    def __init__(self, line: Sequence[Sequence[float]], length_km: float):
        a = np.asarray(line, dtype=float)
        self.lat, self.lon, self.m = a[:, 0], a[:, 1], np.maximum.accumulate(a[:, 2])
        total = float(self.m[-1])
        self.scale = total / (length_km * 1000) if length_km else 0.0
        self.fits = total > 0 and abs(self.scale - 1) <= LENGTH_OFF

    def at(self, km: float) -> LatLon:
        m = km * 1000 * self.scale
        return round(float(np.interp(m, self.m, self.lat)), 6), round(float(np.interp(m, self.m, self.lon)), 6)

    def between(self, a_km: float, b_km: float) -> Tuple[List[List[float]], List[float]]:
        """The road from a to b, and each point's km."""
        a, b = sorted((a_km, b_km))
        i = int(np.searchsorted(self.m, a * 1000 * self.scale, side="right"))
        j = int(np.searchsorted(self.m, b * 1000 * self.scale, side="left"))
        pts = [list(self.at(a))] + [[float(self.lat[k]), float(self.lon[k])] for k in range(i, j)] + [list(self.at(b))]
        kms = [round(a, 3)] + [round(float(self.m[k]) / 1000 / self.scale, 3) for k in range(i, j)] + [round(b, 3)]
        return (pts[::-1], kms[::-1]) if b_km < a_km else (pts, kms)


def draw_segments(segments: Sequence[dict], line: Line) -> List[dict]:
    out = []
    for s in segments:
        a, b = s.get("from") or {}, s.get("to") or {}
        if s.get("off_route") or a.get("km") is None or b.get("km") is None or not s.get("geometry"):
            out.append(s)
            continue
        ends = {}
        for side, e in (("from", a), ("to", b)):
            la, lo = line.at(e["km"])
            ends[side] = {**e, "lat": la, "lon": lo}
        out.append({**s, **ends, "geometry": line.between(a["km"], b["km"])[0]})
    return out


def draw_analysis(out: dict, line_pts: Optional[Sequence[Sequence[float]]]) -> dict:
    """The answer of an analysis with what is drawn placed on the redrawn line (nothing stored is changed)."""
    res = out.get("result")
    if not res or not line_pts:
        return out
    line = Line(line_pts, float(res.get("length_km") or 0))
    if not line.fits:
        return out
    sections = []
    for s in res.get("sections") or []:
        pts, kms = line.between(s["from_km"], s["to_km"])
        sections.append({**s, "geometry": pts, "geometry_km": kms})
    spots = []
    for sp in res.get("black_spots") or []:
        la, lo = line.at(sp["along_m"] / 1000 if sp.get("along_m") is not None else sp["km"])
        dy = (la - sp["latitude"]) * 110_574
        dx = (lo - sp["longitude"]) * 111_320 * float(np.cos(np.radians(la)))
        spots.append({**sp, "latitude": la, "longitude": lo} if float(np.hypot(dx, dy)) <= SPOT_MOVE_M else sp)
    return {**out, "result": {**res, "sections": sections, "black_spots": spots},
            "segments": draw_segments(out.get("segments") or [], line)}


# ── command line: make every line now (after a deployment, so that nobody waits for the first one) ──

async def make_all() -> None:
    from app.core.db.registry import import_all_models
    from app.core.settings_service import get_section
    from app.modules.m15_road_risk import service as S
    from app.modules.m15_road_risk.models.arr import ArrAnalysis, ArrRoute
    import_all_models()
    async with AsyncSessionLocal() as db:
        key = (await get_section(db, "maps")).google_api_key
        if not key:
            print("No Google key: nothing to make.")
            return
        routes = {r.id: r for r in (await db.execute(select(ArrRoute))).scalars()}
        ways = [stops_of(r) for r in routes.values()] + [S.TRIANGLE_STOPS]
        ways += [stops_of(routes[i], d) for i, d in (await db.execute(select(ArrAnalysis.route_id, ArrAnalysis.direction))).all()
                 if i in routes and d == "reverse"]
        lines = await get_many(db, key, ways, S.osrm_route, wait_s=600)
        print(f"{len(lines)} of {len({key_of(w) for w in ways if len(w) >= 2})} lines ready")


if __name__ == "__main__":
    asyncio.run(make_all())
