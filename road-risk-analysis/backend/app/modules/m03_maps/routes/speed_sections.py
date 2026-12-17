"""
/speed-sections — road sections whose speed limit was registered by hand
(app/modules/m03_maps/speed_sections.py), used where no sign was detected:

  GET   /speed-sections/               the mobile app: every section in use (ETag, kept on the phone)
  POST  /speed-sections/{id}/reports   the mobile app: a driver says the limit is wrong
  GET   /speed-sections/review         the console: every section, our signs on it, what drivers said
  PATCH /speed-sections/{id}           the console: switch a section off or on again
  POST  /speed-sections/sync           the console: read the source now
"""
import asyncio
import hashlib
from datetime import datetime, timezone
from typing import Literal, Optional

from fastapi import APIRouter, Depends, Request, Response
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import Principal, api_error, get_principal
from app.api.openapi import err, errors
from app.core import audit, rate_limit
from app.core.audit import client_ip
from app.core.config import settings
from app.core.db.session import get_db
from app.core.storage.redis_client import get_redis
from app.modules.m03_maps import speed_sections as ss
from app.modules.m03_maps.models.speed_section import SpeedSection, SpeedSectionReport

router = APIRouter()

REPORTS_PER_HOUR = 30            # per address
REPORT_WITHIN_M = 500            # a driver speaks of the road they are on

_NOT_FOUND = err(404, "section_not_found", "This road section does not exist.")


def _utc(d: Optional[datetime]) -> Optional[datetime]:
    return d.replace(tzinfo=timezone.utc) if d else None


class SectionOut(BaseModel):
    """A road section with a registered speed limit."""
    id: str = Field(..., examples=["15"])
    name: str = Field(..., examples=["Ndogpassi III → Douala III"])
    limit_kmh: int = Field(..., description="The limit to show.", examples=[50])
    alert_above_kmh: int = Field(..., description="No alarm up to this speed: the limit, plus the tolerance "
                                                  "registered with it.", examples=[55])
    direction: Literal["both", "forward", "backward"] = Field(..., description=(
        "Direction of travel it applies to: along the path, against it, or both."))
    polyline: str = Field(..., description="Path, encoded polyline (precision 5: latitude, longitude).")


class SectionsOut(BaseModel):
    version: str = Field(..., description="Changes with the content; also the `ETag`.", examples=["5f0c2b7e91d3a466"])
    sections: list[SectionOut]


@router.get("/", response_model=SectionsOut, summary="List the speed limits registered by road section",
            responses={304: {"description": "Not changed since the `ETag` sent in `If-None-Match`."}})
async def list_speed_sections(request: Request, response: Response, db: AsyncSession = Depends(get_db)):
    """Every section in use, for the mobile app to keep: it then knows the limit of these roads without a
    network. Ask again with `If-None-Match`: `304` while nothing changed."""
    rows = (await db.scalars(select(SpeedSection).where(SpeedSection.enabled, SpeedSection.removed_at.is_(None))
                             .order_by(SpeedSection.id))).all()
    out = [{"id": s.id, "name": s.name, "limit_kmh": s.limit_kmh, "alert_above_kmh": s.limit_kmh + s.tolerance_kmh,
            "direction": s.direction, "polyline": s.polyline} for s in rows]
    version = hashlib.sha256(repr(out).encode()).hexdigest()[:16]
    headers = {"ETag": f'"{version}"', "Cache-Control": "private, no-cache"}
    if f'"{version}"' in request.headers.get("if-none-match", ""):
        return Response(status_code=304, headers=headers)
    response.headers.update(headers)
    return {"version": version, "sections": out}


class ReportIn(BaseModel):
    """Where the driver is when they say the limit is wrong."""
    device_id: str = Field(..., min_length=8, max_length=100, description="The app's own id: one report per phone.")
    latitude: float = Field(..., ge=-90, le=90)
    longitude: float = Field(..., ge=-180, le=180)


@router.post("/{section_id}/reports", status_code=204, summary="Report a wrong speed limit",
             responses=errors(_NOT_FOUND, err(422, "too_far", "You are too far from this road section."),
                              err(429, "rate_limited", "Too many requests. Please wait a minute and try again.")))
async def report_speed_section(section_id: str, body: ReportIn, request: Request, db: AsyncSession = Depends(get_db)):
    """A driver on the section says its limit is not the one of the road. Counted once per phone and shown in
    the console; the limit stays in use until a person switches it off. The position is checked, not kept."""
    if not await rate_limit.allow(f"speed-sections:report:{client_ip(request) or 'unknown'}", REPORTS_PER_HOUR, 3600):
        raise api_error(429, "rate_limited", "Too many requests. Please wait a minute and try again.")
    section = await db.get(SpeedSection, section_id)
    if section is None or section.removed_at is not None:
        raise api_error(404, "section_not_found", "This road section does not exist.")
    if not ss.is_near(section, body.latitude, body.longitude, REPORT_WITHIN_M):
        raise api_error(422, "too_far", "You are too far from this road section.")
    await db.execute(insert(SpeedSectionReport).values(
        section_id=section_id, device_id=hashlib.sha256(body.device_id.encode()).hexdigest()[:32],
        created_at=ss._utcnow()).on_conflict_do_nothing())
    await db.commit()


class SignOut(BaseModel):
    id: str = Field(..., description="Detection id.")
    limit_kmh: int
    latitude: float
    longitude: float
    after_m: int = Field(..., description="Metres after the entrance of the section (negative: before it).")


class ReviewSectionOut(SectionOut):
    length_m: float
    enabled: bool = Field(..., description="False: switched off in the console, the app does not use it.")
    enabled_by: Optional[str] = Field(None, description="Who switched it last.")
    enabled_at: Optional[datetime] = None
    status: Literal["same", "different", "none"] = Field(..., description=(
        "Our accepted signs on it: one with the same limit, only other limits, or none."))
    signs: list[SignOut] = Field(..., description="Those signs, nearest the entrance first.")
    reports: int = Field(..., description="Phones whose driver said the limit is wrong.")


class SyncOut(BaseModel):
    """The last reading of the source."""
    at: Optional[datetime] = None
    ok: Optional[bool] = None
    error: Optional[str] = None
    added: Optional[int] = None
    changed: Optional[int] = None
    removed: Optional[int] = None


class ReviewOut(BaseModel):
    configured: bool = Field(..., description="A source is set (`SPEED_SECTIONS_URL`).")
    last_sync: Optional[SyncOut] = None
    sections: list[ReviewSectionOut]


@router.get("/review", response_model=ReviewOut, summary="Compare the registered limits with our signs")
async def review_speed_sections(db: AsyncSession = Depends(get_db)):
    """Every section of the source with the speed-limit signs our reviewers accepted on it. `different` needs a
    person: until then the app follows the sign, then the section."""
    rows = (await db.scalars(select(SpeedSection).where(SpeedSection.removed_at.is_(None)))).all()
    signs, counts = await ss.accepted_signs(db), await ss.report_counts(db)
    compared = await asyncio.to_thread(ss.compare, rows, signs)
    return {"configured": bool(settings.SPEED_SECTIONS_URL), "last_sync": await ss.sync_state(get_redis()), "sections": [
        {"id": s.id, "name": s.name, "limit_kmh": s.limit_kmh, "alert_above_kmh": s.limit_kmh + s.tolerance_kmh,
         "direction": s.direction, "polyline": s.polyline, "length_m": s.length_m, "enabled": s.enabled,
         "enabled_by": s.enabled_by, "enabled_at": _utc(s.enabled_at), "status": compared[s.id].status,
         "signs": compared[s.id].signs, "reports": counts.get(s.id, 0)}
        for s in sorted(rows, key=lambda s: (len(s.id), s.id))]}


class SwitchIn(BaseModel):
    enabled: bool = Field(..., description="False: the app stops using this section.")


@router.patch("/{section_id}", status_code=204, summary="Switch a registered limit on or off",
              responses=errors(_NOT_FOUND))
async def switch_speed_section(section_id: str, body: SwitchIn, request: Request, db: AsyncSession = Depends(get_db),
                 principal: Principal = Depends(get_principal)):
    """Off: the phones drop it at their next check of the list. It stays off when the source is read again."""
    section = await db.get(SpeedSection, section_id)
    if section is None or section.removed_at is not None:
        raise api_error(404, "section_not_found", "This road section does not exist.")
    if section.enabled != body.enabled:
        section.enabled, section.enabled_by, section.enabled_at = body.enabled, principal.label, ss._utcnow()
        audit.record(db, request, "speed_section.enable" if body.enabled else "speed_section.disable",
                     principal=principal, object_type="speed_section", object_id=section.id,
                     details={"name": section.name, "limit_kmh": section.limit_kmh})
        await db.commit()


@router.post("/sync", response_model=SyncOut, summary="Read the registered limits again",
             responses=errors(err(409, "no_source", "No source of speed limits is set."),
                              err(409, "sync_running", "The list is being read already."),
                              err(502, "source_unavailable", "The source did not answer as expected.")))
async def sync_speed_sections(db: AsyncSession = Depends(get_db)):
    """Reads the source at once instead of waiting for the daily reading. When it does not answer, the copy in
    use does not change."""
    state = await ss.sync(db, get_redis())
    if state.get("skipped") == "no source":
        raise api_error(409, "no_source", "No source of speed limits is set.")
    if state.get("skipped"):
        raise api_error(409, "sync_running", "The list is being read already.")
    if not state["ok"]:
        raise api_error(502, "source_unavailable", "The source did not answer as expected.", reason=state["error"])
    return state
