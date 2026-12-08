"""
/reports — generate, list, download and delete PDF reports (Module 14).

A report shows the data of another module, so every route also asks for the
view right of that module (hazards → detections, community → signalements,
historical, driver_behaviour — the anonymous Exception patterns —, collision →
collisions): generating and previewing, but also listing, reading, downloading
and deleting a stored report. Someone without the right on a module neither
builds its reports nor sees those built by others.
Files are stored in the private MinIO bucket `reports` and only served through
GET /reports/{id}/download.
"""
import asyncio
import logging
from datetime import date, datetime
from types import SimpleNamespace
from typing import Any, Dict, List, Literal, Optional, Tuple

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from pydantic import BaseModel, Field, model_validator
from sqlalchemy import distinct, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import Principal, get_principal
from app.api.openapi import errors, legacy
from app.core import settings_service
from app.core.config import settings
from app.core.db.session import get_db
from app.modules.m09_exception_patterns.analytics import resolve_window
from app.modules.m09_exception_patterns.settings import EXCEPTION_TYPES
from app.modules.m14_reports import basemap, collectors, pathfilter, pdf
from app.modules.m14_reports.i18n import translator
from app.modules.m14_reports.models.report import GeneratedReport

logger = logging.getLogger(__name__)
router = APIRouter()

ReportType = Literal["hazards", "community", "historical", "driver_behaviour", "collision"]


# ── Schemas ──────────────────────────────────────────────────────────────────

class PlaceIn(BaseModel):
    """A place of a from → to path."""
    lat: float = Field(..., ge=-90, le=90, description="Latitude (degrees).", examples=[4.0511])
    lon: float = Field(..., ge=-180, le=180, description="Longitude (degrees).", examples=[9.7679])
    label: str = Field("", max_length=160, description="Name shown in the report.", examples=["Douala"])


class PathIn(BaseModel):
    """Path filter: one of a predefined road section, a from → to pair (driving route) or a polyline."""
    section_id: Optional[str] = Field(None, description="Road section id (settings `routes`).",
                                      examples=["douala-bafoussam-n5"])
    from_: Optional[PlaceIn] = Field(None, alias="from", description="Start place (with `to`).")
    to: Optional[PlaceIn] = Field(None, description="Destination place (with `from`).")
    waypoints: Optional[List[Tuple[float, float]]] = Field(None, description=(
        "Explicit polyline `[[lat, lon], …]` (at least 2 points) — no routing."))
    name: Optional[str] = Field(None, max_length=160, description="Name shown in the report.")

    model_config = {"populate_by_name": True}

    @model_validator(mode="after")
    def _one(self):
        if not (self.section_id or (self.from_ and self.to) or self.waypoints):
            raise ValueError("path: give section_id, from + to, or waypoints")
        return self

    def spec(self) -> dict:
        d: Dict[str, Any] = {"name": self.name}
        if self.waypoints:
            d["waypoints"] = [list(p) for p in self.waypoints]
        elif self.section_id:
            d["section_id"] = self.section_id
        else:
            d["from"], d["to"] = self.from_.model_dump(), self.to.model_dump()
        return d


class ReportIn(BaseModel):
    """What to put in the report."""
    report_type: ReportType = Field(..., description=(
        "`hazards` (AI hazards), `community` (community reports), `historical` (historical risk), "
        "`driver_behaviour` (exception patterns — anonymous statistics, no driver or vehicle) or `collision` "
        "(collision prevention)."), examples=["hazards"])
    title: Optional[str] = Field(None, max_length=160, description="Custom title (default: the report type).")
    period: Optional[str] = Field("all", description="`7d`, `30d`, `90d`, `12m` or `all`. Ignored with dates.")
    date_from: Optional[date] = Field(None, description="First day (inclusive, UTC).")
    date_to: Optional[date] = Field(None, description="Last day (inclusive, UTC).")
    types: List[str] = Field([], description=(
        "Only these types (empty = all): hazard types (`pothole`, `parked_vehicle`, `traffic_sign`, "
        "`speed_bump` …), community report types or historical / exception event types — see "
        "`GET /reports/types`."), examples=[["pothole"]])
    statuses: List[str] = Field([], description=(
        "Hazards: `active` / `resolved`; community reports: `actif` / `annule` / `rejete` (empty = all)."))
    zone_id: Optional[int] = Field(None, description="Only inside this cluster zone (`GET /reports/options`).")
    town: Optional[str] = Field(None, max_length=120, description=(
        "Only hazards / community reports whose location mentions this town or locality."))
    path: Optional[PathIn] = Field(None, description="Only items within `corridor_m` of this path, in path order.")
    corridor_m: Optional[float] = Field(None, ge=5, le=5000, description=(
        "Corridor half-width around the path, metres (default: settings `mobile.route_corridor_m`)."))
    include_images: bool = Field(True, description="Embed image previews (whole picture, never cropped).")
    max_images: int = Field(60, ge=0, le=300, description="At most this many previews.")
    language: Optional[Literal["en", "fr", "es"]] = Field(None, description="Report language (default: yours).")


class ReportOut(BaseModel):
    """A generated report."""
    id: str = Field(..., description="Report id.")
    report_type: str = Field(..., description="Report type.")
    title: str = Field(..., description="Title.")
    filters: Dict[str, Any] = Field(..., description="Filters as requested (plus the resolved path).")
    summary: Dict[str, Any] = Field(..., description="Item counts.")
    status: str = Field(..., description="`ready` or `failed`.")
    error: Optional[str] = Field(None, description="Why it failed.")
    size_bytes: Optional[int] = Field(None, description="PDF size.")
    page_count: Optional[int] = Field(None, description="PDF pages.")
    methodology: Dict[str, Any] = Field(..., description="Methodology / versions at generation time (RRAP-13-013).")
    created_by: Optional[str] = Field(None, description="Who generated it.")
    created_at: datetime = Field(..., description="When (UTC).")
    download_url: str = Field(..., description="Relative URL of the PDF.")

    @classmethod
    def of(cls, r: GeneratedReport) -> "ReportOut":
        return cls(id=r.id, report_type=r.report_type, title=r.title, filters=r.filters or {},
                   summary=r.summary or {}, status=r.status, error=r.error, size_bytes=r.size_bytes,
                   page_count=r.page_count, methodology=r.methodology or {}, created_by=r.created_by,
                   created_at=r.created_at, download_url=f"/reports/{r.id}/download")


class ReportListOut(BaseModel):
    """Generated reports, newest first."""
    total: int = Field(..., description="Reports matching.")
    items: List[ReportOut] = Field(..., description="This page.")


class PreviewPath(BaseModel):
    """The path of the report, as drawn on its map."""
    name: str = Field(..., description="Name shown in the report.")
    source: str = Field(..., description="`section`, `route` or `waypoints`.")
    length_km: float = Field(..., description="Length, km.")
    corridor_m: float = Field(..., description="Corridor half-width, metres.")
    points: List[Tuple[float, float]] = Field(..., description="Polyline `[[lat, lon], …]` (thinned for display).")


class PreviewZone(BaseModel):
    """The cluster zone the report is limited to."""
    name: str = Field(..., description="Zone name.")
    geometry: Dict[str, Any] = Field(..., description="GeoJSON geometry of the zone.")
    corridor_m: Optional[float] = Field(None, description="Corridor width of a road-section zone, metres.")


class PreviewPoint(BaseModel):
    """One item on the report's map."""
    lat: float = Field(..., description="Latitude.")
    lon: float = Field(..., description="Longitude.")
    n: int = Field(..., description="Its number in the report's table.")
    key: str = Field(..., description="Legend key (hazard type, report type, dominant event type or risk level).")
    name: str = Field("", description="Code and place of the item.")


class PreviewLegend(BaseModel):
    """One legend entry."""
    key: str = Field(..., description="Legend key.")
    label: str = Field(..., description="Label, in the report's language.")
    colour: str = Field(..., description="Colour of the points in the PDF (`#rrggbb`).")
    count: int = Field(..., description="Points of this key on the map.")


class PreviewOut(BaseModel):
    """What the PDF generated with these filters would show on its map."""
    report_type: str = Field(..., description="Report type.")
    has_map: bool = Field(..., description="The report has a map (false: collision prevention, or nothing to draw).")
    items: int = Field(..., description="Items the report lists.")
    located: int = Field(..., description="Items with a position.")
    shown: int = Field(..., description="Points drawn on the map (at most 400, as in the PDF).")
    path: Optional[PreviewPath] = Field(None, description="The path, when a path filter is set.")
    zone: Optional[PreviewZone] = Field(None, description="The cluster zone, when one is set.")
    points: List[PreviewPoint] = Field(..., description="The points, numbered like the table.")
    legend: List[PreviewLegend] = Field(..., description="Legend of the map.")
    summary: Dict[str, Any] = Field(..., description="Item counts (same as the generated report's `summary`).")


class ClearedOut(BaseModel):
    """Result of clearing the history."""
    deleted: int = Field(..., description="Reports removed.")


class TypeOption(BaseModel):
    """One selectable type."""
    value: str = Field(..., description="Value to send in `types`.")
    count: Optional[int] = Field(None, description="Items of this type stored in the requested period.")


class ReportTypeOut(BaseModel):
    """A report type and its filter options."""
    key: str = Field(..., description="Report type.")
    module: str = Field(..., description="Permission module whose view right generating needs.")
    allowed: bool = Field(..., description="The caller may generate it.")
    types: List[TypeOption] = Field(..., description="Values for the `types` filter.")
    statuses: List[str] = Field(..., description="Values for the `statuses` filter.")
    supports_path: bool = Field(..., description="The path filter applies.")
    supports_town: bool = Field(..., description="The town filter applies.")
    total: Optional[int] = Field(None, description="Items stored in the requested period.")


class SectionOut(BaseModel):
    """A predefined road section."""
    id: str = Field(..., description="Section id.")
    name: str = Field(..., description="Name.")


class ZoneOptOut(BaseModel):
    """A cluster zone usable as area filter."""
    id: int = Field(..., description="Zone id.")
    name: str = Field(..., description="Name.")
    kind: str = Field(..., description="`agglomeration`, `road_section` or `custom`.")


class OptionsOut(BaseModel):
    """Values for the report filters."""
    sections: List[SectionOut] = Field(..., description="Road sections (settings `routes`).")
    zones: List[ZoneOptOut] = Field(..., description="Active cluster zones.")
    towns: List[str] = Field(..., description="Towns found on hazards.")
    default_corridor_m: float = Field(..., description="Default corridor (settings `mobile.route_corridor_m`).")


# ── helpers ──────────────────────────────────────────────────────────────────

def _can(principal: Principal, module: str, action: str = "view") -> bool:
    if principal.kind != "user":
        return not settings.AUTH_ENFORCED
    return principal.can(module, action)


def _lang(principal: Principal, wanted: Optional[str]) -> str:
    if wanted:
        return wanted
    lang = getattr(getattr(principal, "user", None), "language", None)
    return getattr(lang, "value", lang) or "en"


async def _type_options(db: AsyncSession, window=None) -> Dict[str, Tuple[List[TypeOption], Optional[int]]]:
    from app.modules.m06_hazards.models.hazard import PUBLIC_STATUSES, Hazard
    from app.modules.m08_historical.domain import HistoricalEventType
    from app.modules.m08_historical.models.historical_event import HistoricalEventRecord as E
    from app.modules.m10_collision.models.vehicle import Vehicle
    from app.modules.m11_community.models.signalement import Signalement, SignalementType

    async def counts(stmt) -> Dict[str, int]:
        return {getattr(k, "value", k): n for k, n in (await db.execute(stmt)).all()}

    # Same period rule as each report (collectors.gather_*): what the counts announce is what the PDF lists.
    start, end = (window.start, window.end) if window is not None else (None, None)

    def within(stmt, column, first=None):
        if start is not None:
            stmt = stmt.where(column >= start)
        if end is not None:
            stmt = stmt.where((first if first is not None else column) < end)
        return stmt

    hz = await counts(within(select(Hazard.type, func.count()).where(Hazard.status.in_(PUBLIC_STATUSES)),
                             func.coalesce(Hazard.last_seen_at, Hazard.last_detected_at, Hazard.created_at),
                             func.coalesce(Hazard.first_detected_at, Hazard.created_at)).group_by(Hazard.type))
    known_hz = ["pothole", "speed_bump", "traffic_sign", "parked_vehicle"]
    sg = await counts(within(select(Signalement.type, func.count()).where(Signalement.merged_into_id.is_(None)),
                             Signalement.reported_at).group_by(Signalement.type))
    ev = await counts(within(select(E.event_type, func.count()), E.occurred_at).group_by(E.event_type))
    vehicles = (await db.execute(select(func.count()).select_from(Vehicle))).scalar_one()
    opt = lambda values, c: [TypeOption(value=v, count=c.get(v, 0)) for v in values]
    return {
        "hazards": (opt(list(dict.fromkeys(known_hz + sorted(hz))), hz), sum(hz.values())),
        "community": (opt([t.value for t in SignalementType], sg), sum(sg.values())),
        "historical": (opt([t.value for t in HistoricalEventType], ev), sum(ev.values())),
        "driver_behaviour": (opt(list(EXCEPTION_TYPES), ev), sum(ev.get(t, 0) for t in EXCEPTION_TYPES)),
        "collision": ([], vehicles),
    }


_STATUSES = {"hazards": ["active", "resolved"], "community": ["actif", "annule", "rejete"]}


async def _basemap(db: AsyncSession, principal: Principal, spec: dict):
    """Background of the report's map: the base map this user sees in the console (their own provider
    preference, else the platform default - Settings → Platform → Maps). None (schematic map) when the
    tiles cannot be fetched from the server."""
    try:
        from app.modules.m03_maps.map_tiles import resolve_tiles
        cfg = await settings_service.get_section(db, "maps")
        user = getattr(principal, "user", None)
        tiles = await resolve_tiles(cfg, user.map_provider.value if user is not None else None)
        return await basemap.build(spec, tiles.tile_urls, provider=tiles.provider, attribution=tiles.attribution,
                                   max_zoom=tiles.max_zoom, aspect=pdf.MAP_H_BG / pdf.CONTENT_W,
                                   bottom_share=pdf.MAP_LEGEND_H / pdf.MAP_H_BG)
    except Exception:
        logger.exception("report basemap unavailable - schematic map kept")
        return None


def _visible_types(principal: Principal) -> List[str]:
    """Report types whose data module the caller may view."""
    return [k for k in collectors.REPORT_TYPES if _can(principal, collectors.DATA_MODULE[k])]


async def _get(db: AsyncSession, report_id: str, principal: Principal) -> GeneratedReport:
    """A stored report the caller may see. One of a module they cannot view answers as if it did not
    exist - its title and filters already say what it holds."""
    row = await db.get(GeneratedReport, report_id)
    if row is None or row.report_type not in _visible_types(principal):
        raise HTTPException(404, "Report not found.")
    return row


async def _context(body: ReportIn, db: AsyncSession, principal: Principal, *, images: bool) -> SimpleNamespace:
    """The filters of a request resolved once - the same for the PDF and for its preview: the caller's
    right on the data module, the period, the cluster zone and the path (road section / driving route)."""
    module = collectors.DATA_MODULE[body.report_type]
    if not _can(principal, module):
        raise HTTPException(403, f"You need the {module} view right to generate this report.")
    lang = _lang(principal, body.language)
    t = translator(lang)
    now = datetime.utcnow()
    try:
        window = resolve_window(body.period, body.date_from, body.date_to, now, "all")
    except ValueError as e:
        raise HTTPException(422, str(e))

    zone = None
    if body.zone_id is not None:
        from app.modules.m06_hazards.clustering.zones import compile_shape
        from app.modules.m06_hazards.models.cluster_zone import ClusterZone
        z = await db.get(ClusterZone, body.zone_id)
        if z is None:
            raise HTTPException(404, f"Cluster zone {body.zone_id} not found.")
        zone = SimpleNamespace(id=z.id, name=z.name, shape=compile_shape(z.geometry, z.corridor_width_m),
                               geometry=z.geometry, corridor_m=z.corridor_width_m)

    path = None
    corridor = body.corridor_m
    if body.path is not None and body.report_type != "collision":
        if corridor is None:
            corridor = float((await settings_service.get_cached(db, "mobile")).route_corridor_m)
        routes = await settings_service.get_cached(db, "routes")
        try:
            path = await pathfilter.resolve(body.path.spec(), corridor, routes.sections)
        except pathfilter.PathError as e:
            msg = str(e)
            raise HTTPException(502 if msg.startswith("Routing service") else 422, msg)

    actor = principal.label if principal.kind == "user" else None
    ctx = collectors.Ctx(report_type=body.report_type, t=t, window=window, types=list(body.types),
                         statuses=list(body.statuses), zone=zone, town=(body.town or "").strip() or None,
                         path=path, include_images=images and body.include_images, max_images=body.max_images,
                         web_base=settings.WEB_BASE_URL, media_base=settings.MEDIA_PUBLIC_URL,
                         public_buckets=(settings.MINIO_BUCKET_DETECTIONS, settings.MINIO_BUCKET_SIGNALEMENTS),
                         lang=lang, generated_by=actor, now=now)
    return SimpleNamespace(ctx=ctx, t=t, now=now, window=window, zone=zone, path=path, actor=actor)


def _thin(points: List[Tuple[float, float]], keep: int = 1500) -> List[Tuple[float, float]]:
    """A polyline for display: at most about `keep` points, the last one kept (as the PDF map does)."""
    if len(points) <= keep:
        return list(points)
    step = max(1, len(points) // keep)
    return list(points[::step]) + ([points[-1]] if (len(points) - 1) % step else [])


# ── Endpoints ────────────────────────────────────────────────────────────────

@router.get("/types", response_model=List[ReportTypeOut], summary="List report types and their filter options",
            responses=errors(legacy(422, "Unknown period '5d' — expected 7d, 30d, 90d, 12m or all",
                                    summary="unknown period")))
async def report_types(period: Optional[str] = Query(None, description=(
                           "Count only the items of this period: `7d`, `30d`, `90d`, `12m` or `all` (default). "
                           "Ignored with dates.")),
                       date_from: Optional[date] = Query(None, description="First day (inclusive, UTC)."),
                       date_to: Optional[date] = Query(None, description="Last day (inclusive, UTC)."),
                       db: AsyncSession = Depends(get_db), principal: Principal = Depends(get_principal)):
    """The five report types, the values of their `types` / `statuses` filters with their counts and whether
    the caller may generate each (`allowed`: the view right of the module it reads - a type that is not
    allowed comes without its types and counts). The counts follow the period (`period` or `date_from` / `date_to`, same
    rule as the report itself: hazards seen in the period, community reports / events dated in it), so the
    form announces what the PDF will list; the registered units of `collision` have no period."""
    try:
        window = resolve_window(period, date_from, date_to, datetime.utcnow(), "all")
    except ValueError as e:
        raise HTTPException(422, str(e))
    opts = await _type_options(db, window)
    allowed = set(_visible_types(principal))
    return [ReportTypeOut(key=k, module=collectors.DATA_MODULE[k], allowed=k in allowed,
                          types=opts[k][0] if k in allowed else [], statuses=_STATUSES.get(k, []),
                          total=opts[k][1] if k in allowed else None,
                          supports_path=k != "collision", supports_town=k in ("hazards", "community"))
            for k in collectors.REPORT_TYPES]


@router.get("/options", response_model=OptionsOut, summary="Get the values of the report filters")
async def report_options(db: AsyncSession = Depends(get_db), principal: Principal = Depends(get_principal)):
    """Road sections, cluster zones and towns for the area / path filters, and the default corridor width.
    The towns come from the hazards: they are listed only for someone who may build a report they filter
    (AI hazards or community reports)."""
    from app.modules.m06_hazards.models.cluster_zone import ClusterZone
    from app.modules.m06_hazards.models.hazard import Hazard
    routes = await settings_service.get_cached(db, "routes")
    mobile = await settings_service.get_cached(db, "mobile")
    zones = (await db.execute(select(ClusterZone.id, ClusterZone.name, ClusterZone.kind)
                              .where(ClusterZone.is_active.is_(True)).order_by(ClusterZone.name))).all()
    towns = []
    if {"hazards", "community"} & set(_visible_types(principal)):
        towns = (await db.execute(select(distinct(Hazard.town)).where(Hazard.town.isnot(None))
                                  .order_by(Hazard.town).limit(300))).scalars().all()
    return OptionsOut(sections=[SectionOut(id=s.id, name=s.name) for s in routes.sections],
                      zones=[ZoneOptOut(id=i, name=n, kind=k) for i, n, k in zones],
                      towns=[t for t in towns if t], default_corridor_m=float(mobile.route_corridor_m))


@router.post("/", response_model=ReportOut, status_code=201, summary="Generate a PDF report",
             responses=errors(
                 legacy(403, "You need the detections view right to generate this report.",
                        summary="data module not allowed"),
                 legacy(404, "Cluster zone 12 not found.", summary="unknown zone"),
                 legacy(422, "Unknown road section 'x'.", summary="unknown section"),
                 legacy(422, "Unknown period '5d' — expected 7d, 30d, 90d, 12m or all", summary="unknown period"),
                 legacy(502, "Routing service unavailable: connection refused", summary="no route"),
                 legacy(502, "Report storage unavailable: …", summary="storage down")))
async def generate_report(body: ReportIn, db: AsyncSession = Depends(get_db),
                          principal: Principal = Depends(get_principal)):
    """
    Builds the PDF server-side and stores it (MinIO bucket `reports`) for later download. Filters:
    `types` (multi), `statuses`, period, cluster zone / town, and a **path** — a road section, a
    from → to pair (driving route through OSRM) or a polyline — keeping only items within
    `corridor_m` of it, listed in path order with their distance along the path (km) and drawn on the
    map (on the base map of the console when its tiles can be fetched, else schematic). Images are previews of the whole picture (never cropped) linking to the full image:
    the picture itself on the public media host (`MEDIA_PUBLIC_URL`, no session needed), else the item
    in the web console.
    """
    rc = await _context(body, db, principal, images=True)
    ctx, t, now, window, zone, path, actor = rc.ctx, rc.t, rc.now, rc.window, rc.zone, rc.path, rc.actor
    data = await collectors.GATHER[body.report_type](db, ctx)
    title = body.title or (data["title"] + (f" - {path.name}" if path else ""))
    data["title"] = title
    if data.get("map"):
        data["map"]["basemap"] = await _basemap(db, principal, data["map"])

    row = GeneratedReport(report_type=body.report_type, title=title, created_by=actor, created_at=now)
    db.add(row)
    await db.flush()
    pdf_bytes = await asyncio.to_thread(pdf.render, data, t=t, report_id=row.id, generated_at=now,
                                        generated_by=actor)
    filters = body.model_dump(mode="json", by_alias=True, exclude={"include_images", "max_images"})
    filters["window"] = {"start": window.start.isoformat() if window.start else None, "end": window.end.isoformat()}
    if path is not None:
        filters["resolved_path"] = path.describe()
    if zone is not None:
        filters["zone_name"] = zone.name
    from app.modules.m09_exception_patterns.settings import METHODOLOGY_VERSION
    row.filters = filters
    row.summary = data.get("summary", {})
    row.methodology = {"report_version": "rep-1", "driver_behaviour": METHODOLOGY_VERSION,
                       "historical_saturation_weight": settings.HISTORICAL_RISK_SATURATION_WEIGHT,
                       "historical_cell_size_m": settings.HISTORICAL_GRID_CELL_SIZE_M,
                       "notes": data.get("methodology", [])}
    row.size_bytes = len(pdf_bytes)
    row.page_count = pdf.page_count(pdf_bytes)
    row.object_name = f"{now:%Y/%m}/{row.id}.pdf"
    from app.core.storage.minio_service import upload_report
    try:
        await asyncio.to_thread(upload_report, pdf_bytes, row.object_name)
    except Exception as e:
        await db.rollback()
        logger.exception("report upload failed")
        raise HTTPException(502, f"Report storage unavailable: {e}")
    row.status = "ready"
    await db.commit()
    await db.refresh(row)
    return ReportOut.of(row)


@router.post("/preview", response_model=PreviewOut, summary="Preview the map of a report",
             responses=errors(
                 legacy(403, "You need the detections view right to generate this report.",
                        summary="data module not allowed"),
                 legacy(404, "Cluster zone 12 not found.", summary="unknown zone"),
                 legacy(422, "Unknown road section 'x'.", summary="unknown section"),
                 legacy(502, "Routing service unavailable: connection refused", summary="no route")))
async def preview_report(body: ReportIn, db: AsyncSession = Depends(get_db),
                         principal: Principal = Depends(get_principal)):
    """
    What `POST /reports` would put on the map of the PDF with the same body, without building or storing
    anything: the path (road section or driving route) and its corridor, the cluster zone, and the items
    kept by the filters - numbered like the report's table, with the legend and its PDF colours. Read by
    the same code as the report, so the preview and the PDF cannot disagree. Images are not read.
    """
    rc = await _context(body, db, principal, images=False)
    data = await collectors.GATHER[body.report_type](db, rc.ctx)
    m = data.get("map") or {}
    pts = m.get("points") or []
    names = m.get("names") or []
    counts: Dict[str, int] = {}
    for p in pts:
        counts[p[3]] = counts.get(p[3], 0) + 1
    legend = [PreviewLegend(key=key, label=label, count=counts.get(key, 0),
                            colour=pdf.KEY_COLOURS.get(key, pdf.PALETTE[i % len(pdf.PALETTE)]))
              for i, (label, key) in enumerate(m.get("legend") or [])]
    path = rc.path
    summary = data.get("summary", {})
    return PreviewOut(
        report_type=body.report_type, has_map=bool(pts or path), items=int(summary.get("items") or 0),
        located=int(m.get("located") or len(pts)), shown=len(pts),
        path=PreviewPath(name=path.name, source=path.source, length_km=round(path.length_m / 1000, 1),
                         corridor_m=path.corridor_m, points=_thin(path.points)) if path is not None else None,
        zone=PreviewZone(name=rc.zone.name, geometry=rc.zone.geometry, corridor_m=rc.zone.corridor_m)
        if rc.zone is not None and isinstance(rc.zone.geometry, dict) else None,
        points=[PreviewPoint(lat=p[0], lon=p[1], n=p[2], key=p[3], name=names[i] if i < len(names) else "")
                for i, p in enumerate(pts)],
        legend=legend, summary=summary)


@router.get("/", response_model=ReportListOut, summary="List generated reports")
async def list_reports(report_type: Optional[str] = Query(None, description="Only this report type."),
                       offset: int = Query(0, ge=0, description="Rows to skip."),
                       limit: int = Query(25, ge=1, le=200, description="Page size."),
                       db: AsyncSession = Depends(get_db), principal: Principal = Depends(get_principal)):
    """History of generated reports, newest first - only those of the modules the caller may view."""
    visible = _visible_types(principal)
    q = select(GeneratedReport).where(GeneratedReport.report_type.in_(visible))
    cq = select(func.count()).select_from(GeneratedReport).where(GeneratedReport.report_type.in_(visible))
    if report_type:
        q = q.where(GeneratedReport.report_type == report_type)
        cq = cq.where(GeneratedReport.report_type == report_type)
    total = (await db.execute(cq)).scalar_one()
    rows = (await db.execute(q.order_by(GeneratedReport.created_at.desc()).offset(offset).limit(limit))).scalars().all()
    return ReportListOut(total=total, items=[ReportOut.of(r) for r in rows])


@router.delete("/", response_model=ClearedOut, summary="Delete every generated report")
async def clear_reports(report_type: Optional[str] = Query(None, description="Only this report type."),
                        db: AsyncSession = Depends(get_db), principal: Principal = Depends(get_principal)):
    """Empties the history the caller sees: removes every generated report (or those of one type) of the
    modules they may view, with its stored PDF. Reports of the other modules stay. The data the reports
    were built from is not touched."""
    q = select(GeneratedReport).where(GeneratedReport.report_type.in_(_visible_types(principal)))
    if report_type:
        q = q.where(GeneratedReport.report_type == report_type)
    rows = (await db.execute(q)).scalars().all()
    from app.core.storage.minio_service import remove_report
    for row in rows:
        if row.object_name:
            try:
                await asyncio.to_thread(remove_report, row.object_name)
            except Exception:                       # a file that cannot be removed does not keep its row
                logger.exception("report %s: stored PDF not removed", row.id)
        await db.delete(row)
    await db.commit()
    return ClearedOut(deleted=len(rows))


@router.get("/{report_id}", response_model=ReportOut, summary="Get a generated report",
            responses=errors(legacy(404, "Report not found.")))
async def get_report(report_id: str, db: AsyncSession = Depends(get_db),
                     principal: Principal = Depends(get_principal)):
    """Metadata of one report (filters, counts, methodology). 404 for a report of a module the caller may
    not view."""
    return ReportOut.of(await _get(db, report_id, principal))


@router.get("/{report_id}/download", summary="Download a report PDF", response_class=Response,
            responses={200: {"content": {"application/pdf": {}}, "description": "The PDF file."},
                       **errors(legacy(404, "Report not found."),
                                legacy(502, "Report storage unavailable: …", summary="storage down"))})
async def download_report(report_id: str, db: AsyncSession = Depends(get_db),
                          principal: Principal = Depends(get_principal)):
    """The PDF file (`Content-Disposition: attachment`). 404 for a report of a module the caller may not view."""
    row = await _get(db, report_id, principal)
    if row.status != "ready" or not row.object_name:
        raise HTTPException(404, "Report not found.")
    from app.core.storage.minio_service import get_report as read_pdf
    try:
        data = await asyncio.to_thread(read_pdf, row.object_name)
    except Exception as e:
        raise HTTPException(502, f"Report storage unavailable: {e}")
    safe = "".join(c if c.isalnum() or c in "-_" else "-" for c in row.title.lower())[:60].strip("-") or "report"
    return Response(content=data, media_type="application/pdf", headers={
        "Content-Disposition": f'attachment; filename="{safe}-{row.created_at:%Y%m%d-%H%M}.pdf"',
        "Cache-Control": "private, no-store"})


@router.delete("/{report_id}", status_code=204, summary="Delete a generated report",
               responses=errors(legacy(404, "Report not found.")))
async def delete_report(report_id: str, db: AsyncSession = Depends(get_db),
                        principal: Principal = Depends(get_principal)):
    """Removes the report and its stored PDF. 404 for a report of a module the caller may not view."""
    row = await _get(db, report_id, principal)
    if row.object_name:
        from app.core.storage.minio_service import remove_report
        await asyncio.to_thread(remove_report, row.object_name)
    await db.delete(row)
    await db.commit()
    return Response(status_code=204)
