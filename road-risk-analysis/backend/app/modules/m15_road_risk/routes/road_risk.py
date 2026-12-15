"""
/road-risk — road risk assessment (ARR, TOTAL "Cahier des charges ARR" 2022), permission module
`road_risk`: view = read routes / analyses / road-books, add = new route, edit = compute, change
values / sections / black spots / preliminary analysis, delete = delete a route.

  GET    /road-risk/catalogue                       criteria (annex 1 / 3), levels, preliminary data,
                                                    data coverage ("what we measure")
  GET    /road-risk/routes                          the routes with their last results
  POST   /road-risk/routes                          new route {name, region, stops: [{label, lat, lon}]}
  PATCH  /road-risk/routes/{id}                     rename / change stops / notes
  DELETE /road-risk/routes/{id}
  GET    /road-risk/routes/{id}/analysis            ?direction=forward|reverse
  POST   /road-risk/routes/{id}/analysis/compute    (re)compute from the data
  PATCH  /road-risk/routes/{id}/analysis            analyst's values, cuts, black spots, observation
  GET    /road-risk/routes/{id}/roadbook.pdf        road-book (annex 2 layout + grids, §6)
  GET    /road-risk/routes/{id}/roadbook.xlsx       the same, editable
  GET    /road-risk/preliminary  PUT …              §4 preliminary analysis
  GET    /road-risk/osm  POST /road-risk/osm/refresh   the OpenStreetMap extract
"""
from __future__ import annotations

from typing import Any, Dict, List, Literal, Optional

from fastapi import APIRouter, Depends, Query, Response
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import Principal, api_error, get_principal
from app.core.db.session import get_db
from app.core.settings_service import get_cached
from app.modules.m03_maps.routes.route_sections import on_google
from app.modules.m15_road_risk import criteria as K
from app.modules.m15_road_risk import preliminary as PR
from app.modules.m15_road_risk import service as S
from app.modules.m15_road_risk.models.arr import ArrRoute

router = APIRouter()
Direction = Literal["forward", "reverse"]


def _who(p: Principal) -> Optional[str]:
    return p.label or p.id


async def _google(db: AsyncSession, p: Principal) -> Optional[str]:
    """The Google key when the caller's account is on the Google map: its lines follow Google's road."""
    cfg = await get_cached(db, "maps")
    return cfg.google_api_key if on_google(cfg, p) else None


def _err(e: S.ArrError):
    return api_error(e.status, e.code, e.message)


class StopIn(BaseModel):
    label: str = Field("", max_length=160)
    lat: float = Field(..., ge=-90, le=90)
    lon: float = Field(..., ge=-180, le=180)


class RouteIn(BaseModel):
    name: str = Field(..., min_length=1, max_length=200)
    region: Optional[str] = Field(None, max_length=80)
    stops: List[StopIn] = Field(..., min_length=2, max_length=25)
    notes: Optional[str] = Field(None, max_length=4000)


class RoutePatch(BaseModel):
    name: Optional[str] = Field(None, min_length=1, max_length=200)
    region: Optional[str] = Field(None, max_length=80)
    stops: Optional[List[StopIn]] = Field(None, min_length=2, max_length=25)
    notes: Optional[str] = Field(None, max_length=4000)


class AnalysisPatch(BaseModel):
    """Only the fields sent are changed. `values`: section key → criterion → {value, note} (null = back
    to the automatic value). `spot_notes`: black-spot id → {note, hidden} (null = clear). `cuts_km`:
    the analyst's section limits (null / [] = automatic sections). `manual_spots`: the whole list."""
    values: Optional[Dict[str, Dict[str, Optional[Dict[str, Any]]]]] = None
    spot_notes: Optional[Dict[str, Optional[Dict[str, Any]]]] = None
    cuts_km: Optional[List[float]] = None
    manual_spots: Optional[List[Dict[str, Any]]] = None
    observation: Optional[str] = Field(None, max_length=8000)
    segments: Optional[List["SegmentIn"]] = Field(None, max_length=200, description=(
        "The analyst's segments, the whole list ([] = none): each a named stretch from one point of the "
        "route to another, placed on its line; what lies inside and its risk index come back with the analysis."))


class SegmentEnd(BaseModel):
    label: Optional[str] = Field(None, max_length=20, description="A′, B′ … (shown on the map)")
    place: Optional[str] = Field(None, max_length=120, description="The place there (Édéa, PK 41.8 …), shown in the lists")
    lat: float = Field(..., ge=-90, le=90)
    lon: float = Field(..., ge=-180, le=180)


class SegmentIn(BaseModel):
    id: Optional[str] = Field(None, max_length=40)
    name: Optional[str] = Field(None, max_length=120)
    note: Optional[str] = Field(None, max_length=2000)
    from_: SegmentEnd = Field(..., alias="from")
    to: SegmentEnd

    model_config = {"populate_by_name": True}


AnalysisPatch.model_rebuild()


class PreliminaryIn(BaseModel):
    entity: Optional[str] = Field(None, max_length=200)
    values: Dict[str, Optional[int]] = Field(default_factory=dict)
    notes: Optional[str] = Field(None, max_length=8000)


# ── catalogue / coverage ────────────────────────────────────────────────────────────────────

@router.get("/catalogue", summary="ARR criteria, levels, preliminary data and data coverage")
async def catalogue(lang: str = Query("fr"), db: AsyncSession = Depends(get_db)):
    from app.modules.m06_hazards.models.hazard import Hazard
    lg = "fr" if lang == "fr" else "en"
    hz = dict((await db.execute(select(Hazard.type, func.count()).where(Hazard.status == "active")
                                .group_by(Hazard.type))).all())
    return {
        "categories": [{"key": c, "label": K.CATEGORY_LABELS[c][lg]} for c in K.CATEGORIES],
        "criteria": K.catalogue(lg),
        "levels": {str(k): v[lg] for k, v in K.LEVEL_LABELS.items()},
        "preliminary": PR.catalogue(lg),
        "preliminary_levels": {k: v[lg] for k, v in PR.LEVEL_LABELS.items()},
        "osm": S.osm_status(),
        "hazards": {"potholes": hz.get("pothole", 0), "traffic_signs": hz.get("traffic_sign", 0),
                    "parked_vehicles": hz.get("parked_vehicle", 0), "speed_bumps": hz.get("speed_bump", 0)},
    }


# ── routes ──────────────────────────────────────────────────────────────────────────────────

@router.get("/routes", summary="Routes (itinéraires) with their last analysis")
async def routes(db: AsyncSession = Depends(get_db)):
    return {"routes": await S.list_routes(db)}


@router.get("/segments", summary="Every analyst's segment of every route (live map)")
async def all_segments(db: AsyncSession = Depends(get_db), p: Principal = Depends(get_principal)):
    """Each segment with its route, direction, road on the map, level (its own annex 3 grid) and counts."""
    return {"segments": await S.all_segments(db, await _google(db, p))}


@router.get("/routes/geometry", summary="Every route's road (overview map)")
async def routes_geometry(db: AsyncSession = Depends(get_db), p: Principal = Depends(get_principal)):
    """The road of each route through its stops, with its level when computed — for an account on the
    Google map, as that map draws the road."""
    key = await _google(db, p)
    return {"routes": await S.routes_geometry(db, key), "triangle": await S.triangle_line(db, key)}


class PreviewIn(BaseModel):
    stops: List[StopIn] = Field(..., min_length=2, max_length=25)


@router.post("/routes/preview", summary="The road through a route's stops while it is drawn")
async def arr_route_preview(body: PreviewIn, db: AsyncSession = Depends(get_db), p: Principal = Depends(get_principal)):
    """Line (a point every ≈ 40 m), length and time of the road through the stops, leg by leg — for the
    route builder (nothing is saved)."""
    return await S.route_preview([(s.lat, s.lon) for s in body.stops], await _google(db, p))


@router.post("/routes", status_code=201, summary="Add a route")
async def add_route(body: RouteIn, db: AsyncSession = Depends(get_db), p: Principal = Depends(get_principal)):
    pos = (await db.execute(select(func.coalesce(func.max(ArrRoute.position), 0)))).scalar() or 0
    r = ArrRoute(name=body.name.strip(), region=(body.region or None), notes=body.notes,
                 stops=[s.model_dump() for s in body.stops], position=pos + 1, created_by=_who(p))
    db.add(r)
    await db.commit()
    return S.route_out(r)


@router.patch("/routes/{route_id}", summary="Change a route")
async def patch_route(route_id: str, body: RoutePatch, db: AsyncSession = Depends(get_db)):
    try:
        r = await S.get_route(db, route_id)
    except S.ArrError as e:
        raise _err(e)
    data = body.model_dump(exclude_unset=True)
    if "name" in data and data["name"]:
        r.name = data["name"].strip()
    if "region" in data:
        r.region = data["region"] or None
    if "notes" in data:
        r.notes = data["notes"]
    if data.get("stops"):
        r.stops = data["stops"]
    await db.commit()
    return S.route_out(r)


@router.delete("/routes/{route_id}", status_code=204, summary="Delete a route and its analyses")
async def delete_route(route_id: str, db: AsyncSession = Depends(get_db)):
    try:
        r = await S.get_route(db, route_id)
    except S.ArrError as e:
        raise _err(e)
    await db.delete(r)
    await db.commit()
    return Response(status_code=204)


# ── analysis ────────────────────────────────────────────────────────────────────────────────

@router.get("/routes/{route_id}/analysis", summary="The analysis of a route in one direction")
async def analysis(route_id: str, direction: Direction = "forward", db: AsyncSession = Depends(get_db),
                   p: Principal = Depends(get_principal)):
    try:
        r = await S.get_route(db, route_id)
        a = await S.get_analysis(db, route_id, direction)
    except S.ArrError as e:
        raise _err(e)
    return await S.drawn(db, S.analysis_out(r, a, direction), r, await _google(db, p))


@router.post("/routes/{route_id}/analysis/compute", summary="(Re)compute the analysis from the data")
async def compute(route_id: str, direction: Direction = "forward", db: AsyncSession = Depends(get_db),
                  p: Principal = Depends(get_principal)):
    try:
        out = await S.compute(db, route_id, direction, _who(p))
        return await S.drawn(db, out, await S.get_route(db, route_id), await _google(db, p))
    except S.ArrError as e:
        raise _err(e)


@router.patch("/routes/{route_id}/analysis", summary="Analyst's values, sections, black spots, observation")
async def patch_analysis(route_id: str, body: AnalysisPatch, direction: Direction = "forward",
                         db: AsyncSession = Depends(get_db), p: Principal = Depends(get_principal)):
    try:
        out = await S.update(db, route_id, direction, body.model_dump(exclude_unset=True, by_alias=True), _who(p))
        return await S.drawn(db, out, await S.get_route(db, route_id), await _google(db, p))
    except S.ArrError as e:
        raise _err(e)


async def _book(db, route_id, direction):
    try:
        r = await S.get_route(db, route_id)
        a = await S.get_analysis(db, route_id, direction)
    except S.ArrError as e:
        raise _err(e)
    if not a or not a.result:
        raise api_error(409, "not_computed", "Compute the analysis of this route first.")
    return r, a


def _filename(name: str, direction: str, ext: str) -> str:
    import re
    import unicodedata
    base = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode()
    base = re.sub(r"[^A-Za-z0-9]+", "-", base).strip("-")[:80] or "itineraire"
    return f"ARR-{base}{'-retour' if direction == 'reverse' else ''}.{ext}"


@router.get("/routes/{route_id}/roadbook.pdf", summary="Road-book PDF (annex 2 layout, annex 3 grids, annex 4)")
async def roadbook_pdf(route_id: str, direction: Direction = "forward", db: AsyncSession = Depends(get_db)):
    import asyncio
    from app.modules.m15_road_risk import roadbook
    from app.modules.m14_reports.collectors import fetch_images
    r, a = await _book(db, route_id, direction)
    pre = await S.get_preliminary(db)
    spots = [s for s in a.result.get("black_spots", []) if not s.get("hidden")]
    try:
        urls = {s["id"]: (s.get("photo") or {}).get("image_url") for s in spots}
        urls.update({f"section-{x['index']}": (x.get("photo") or {}).get("image_url") for x in a.result.get("sections", [])})
        images = await fetch_images(urls, limit=150)
    except Exception:                                   # pictures are a bonus: the road-book still renders
        images = {}
    data = await asyncio.to_thread(roadbook.pdf, r, a, pre, images)
    return Response(data, media_type="application/pdf", headers={
        "Content-Disposition": f'attachment; filename="{_filename(r.name, direction, "pdf")}"'})


@router.get("/routes/{route_id}/roadbook.xlsx", summary="Road-book as an editable Excel workbook")
async def roadbook_xlsx(route_id: str, direction: Direction = "forward", db: AsyncSession = Depends(get_db)):
    import asyncio
    from app.modules.m15_road_risk import roadbook
    r, a = await _book(db, route_id, direction)
    data = await asyncio.to_thread(roadbook.xlsx, r, a)
    return Response(data, media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", headers={
        "Content-Disposition": f'attachment; filename="{_filename(r.name, direction, "xlsx")}"'})


# ── preliminary analysis (§4) ───────────────────────────────────────────────────────────────

def _pre_out(p) -> dict:
    return {"entity": p.entity, "values": p.values or {}, "notes": p.notes, "score": PR.score(p.values or {}),
            "updated_by": p.updated_by, "updated_at": p.updated_at.isoformat() if p.updated_at else None}


@router.get("/preliminary", summary="§4 preliminary analysis")
async def preliminary(db: AsyncSession = Depends(get_db)):
    return _pre_out(await S.get_preliminary(db))


@router.put("/preliminary", summary="Save the §4 preliminary analysis")
async def put_preliminary(body: PreliminaryIn, db: AsyncSession = Depends(get_db),
                          p: Principal = Depends(get_principal)):
    keys = {k for k, *_ in PR.DATA}
    bad = [k for k, v in body.values.items() if k not in keys or (v is not None and v not in PR.SCORES)]
    if bad:
        raise api_error(422, "bad_values", f"Unknown data or rating: {', '.join(bad)} (ratings 1, 2 or 4).")
    pre = await S.get_preliminary(db)
    pre.entity = body.entity
    pre.values = {k: v for k, v in body.values.items() if v is not None}
    pre.notes = body.notes
    pre.updated_by = _who(p)
    await db.commit()
    return _pre_out(pre)


# ── OpenStreetMap extract ───────────────────────────────────────────────────────────────────

@router.get("/osm", summary="State of the OpenStreetMap extract")
async def osm():
    return S.osm_status()


@router.post("/osm/refresh", summary="Rebuild the OpenStreetMap extract from the mounted .pbf")
async def osm_refresh():
    try:
        return S.start_extract()
    except S.ArrError as e:
        raise _err(e)


# ── road analysis of the journey videos ─────────────────────────────────────────────────────

async def _media(db, job) -> bool:
    from app.modules.m07_ingestion import job_service
    from app.modules.m07_ingestion.models.cloud_connection import CloudConnection
    conn = await db.get(CloudConnection, job.connection_id) if getattr(job, "connection_id", None) else None
    return job_service.media_available(job, job_service.connection_usable(conn))


async def _enqueue(db, job_id: str, who: Optional[str], download: bool = True) -> None:
    from app.modules.m15_road_risk.models.road import RoadRun
    from app.workers.road_tasks import road_analysis
    run = await db.get(RoadRun, job_id)
    if run is None:
        run = RoadRun(job_id=job_id, enabled=True)
        db.add(run)
    run.enabled, run.status, run.error, run.requested_by = True, "queued", None, who
    road_analysis.apply_async(args=[job_id, who, download], queue="processing")


@router.get("/jobs/{job_id}/road-analysis", summary="Road analysis of one video: status and results")
async def job_road(job_id: str, db: AsyncSession = Depends(get_db)):
    from app.modules.m07_ingestion.models.job import Job
    from app.modules.m15_road_risk import road_service as RS
    job = await db.get(Job, job_id)
    if job is None:
        raise api_error(404, "job_not_found", "Job not found.")
    cfg = await RS.settings_of(db)
    return {**RS.run_out(await RS.get_run(db, job_id), cfg.enabled_by_default),
            "video_available": await _media(db, job), "job_status": getattr(job.status, "value", job.status)}


@router.get("/road-analysis/runs", summary="Road analysis status of several videos")
async def road_runs(job_ids: str = Query(..., description="Comma-separated job ids (≤ 200)."),
                    db: AsyncSession = Depends(get_db)):
    from app.modules.m15_road_risk import road_service as RS
    from app.modules.m15_road_risk.models.road import RoadRun
    ids = [x for x in job_ids.split(",") if x][:200]
    cfg = await RS.settings_of(db)
    rows = {r.job_id: r for r in (await db.execute(select(RoadRun).where(RoadRun.job_id.in_(ids)))).scalars()}
    return {i: RS.run_out(rows.get(i), cfg.enabled_by_default) for i in ids}


@router.post("/jobs/{job_id}/road-analysis", summary="Run the road analysis of a processed video again")
async def job_road_run(job_id: str, db: AsyncSession = Depends(get_db), p: Principal = Depends(get_principal)):
    """Queued: the video is downloaded again from its cloud source when possible (pictures), otherwise
    the stored positions and speeds are used. Its previous results are replaced."""
    from app.modules.m07_ingestion.models.job import Job, JobStatus
    from app.modules.m15_road_risk import road_service as RS
    job = await db.get(Job, job_id)
    if job is None:
        raise api_error(404, "job_not_found", "Job not found.")
    if job.status != JobStatus.done:
        raise api_error(409, "job_not_done", "Only a processed video (status done) can be analysed.")
    try:
        await _enqueue(db, job_id, _who(p))
    except Exception as e:
        raise api_error(503, "queue_unavailable", f"The processing queue is unavailable: {e}")
    await db.commit()
    return {**RS.run_out(await RS.get_run(db, job_id), True), "video_available": await _media(db, job)}


@router.post("/road-analysis/run-all", summary="Road analysis of all processed videos")
async def road_run_all(only_missing: bool = Query(True, description="Only the videos never analysed (or failed)."),
                       download: bool = Query(True, description="Download each video again for its pictures. "
                                              "`false`: re-measure from the stored positions, keeping the earlier "
                                              "pictures of the events found again (much faster)."),
                       db: AsyncSession = Depends(get_db), p: Principal = Depends(get_principal)):
    from app.modules.m07_ingestion.models.job import Job, JobStatus
    from app.modules.m15_road_risk.models.road import RoadRun
    ids = (await db.execute(select(Job.id).where(Job.status == JobStatus.done))).scalars().all()
    runs = {r.job_id: r for r in (await db.execute(select(RoadRun))).scalars()}
    todo = [i for i in ids if not only_missing or i not in runs or runs[i].status in ("failed", "off", "pending")]
    try:
        for i in todo:
            await _enqueue(db, i, _who(p), download)
    except Exception as e:
        raise api_error(503, "queue_unavailable", f"The processing queue is unavailable: {e}")
    await db.commit()
    return {"queued": len(todo), "videos": len(ids)}


class PlacePatch(BaseModel):
    status: Optional[Literal["candidate", "confirmed", "rejected"]] = None
    note: Optional[str] = Field(None, max_length=2000)


@router.get("/observed", summary="Places observed on the journey videos (bends, series, bridge after a bend)")
async def observed(kind: Optional[str] = Query(None), status: Optional[str] = Query(None),
                   sharp: Optional[bool] = Query(None, description="Bends: only the very sharp ones."),
                   limit: int = Query(50, ge=1, le=500), offset: int = Query(0, ge=0),
                   db: AsyncSession = Depends(get_db)):
    from app.modules.m15_road_risk import road_service as RS
    from app.modules.m15_road_risk.models.road import RoadLocation as L
    q = select(L)
    if kind:
        q = q.where(L.kind == kind)
    if status:
        q = q.where(L.status == status)
    rows = (await db.execute(q.order_by(L.passes.desc(), L.last_seen.desc()))).scalars().all()
    if sharp is not None:
        rows = [r for r in rows if bool((r.stats or {}).get("sharp")) == sharp]
    counts = dict((await db.execute(select(L.status, func.count()).group_by(L.status))).all())
    kinds = dict((await db.execute(select(L.kind, func.count()).group_by(L.kind))).all())
    return {"total": len(rows), "items": [RS.place_out(r) for r in rows[offset:offset + limit]],
            "by_status": counts, "by_kind": kinds}


@router.patch("/observed/{place_id}", summary="Confirm / reject an observed place, or add a note")
async def observed_patch(place_id: str, body: PlacePatch, db: AsyncSession = Depends(get_db),
                         p: Principal = Depends(get_principal)):
    from datetime import datetime
    from app.modules.m15_road_risk import road_service as RS
    from app.modules.m15_road_risk.models.road import RoadLocation
    loc = await db.get(RoadLocation, place_id)
    if loc is None:
        raise api_error(404, "place_not_found", "Observed place not found.")
    data = body.model_dump(exclude_unset=True)
    if "status" in data and data["status"]:
        loc.status = data["status"]
        loc.reviewed_by, loc.reviewed_at = _who(p), datetime.utcnow()
    if "note" in data:
        loc.note = (data["note"] or "").strip() or None
    await db.commit()
    return RS.place_out(loc)


@router.get("/observed/{place_id}/passes", summary="Every pass of the videos through an observed place")
async def observed_passes(place_id: str, db: AsyncSession = Depends(get_db)):
    from datetime import datetime
    from app.modules.m15_road_risk.models.road import RoadEvent
    from app.modules.m15_road_risk.road_service import one_per_pass
    evs = (await db.execute(select(RoadEvent).where(RoadEvent.location_id == place_id))).scalars().all()
    evs = sorted(await one_per_pass(db, evs), key=lambda e: e.recorded_at or datetime.min, reverse=True)
    return {"items": [{"id": e.id, "job_id": e.job_id, "video": e._video,
                       "at": e.recorded_at.isoformat() if e.recorded_at else None,
                       "start_s": e.start_s, "apex_s": e.apex_s, "end_s": e.end_s, "measures": e.measures,
                       "frames": e.frames, "matched": e.matched, "start": [e.start_lat, e.start_lon],
                       "end": [e.end_lat, e.end_lon]} for e in evs]}
