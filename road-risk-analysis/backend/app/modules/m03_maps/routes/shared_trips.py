"""
/trips — a route recorded with the mobile app, shared by a link:

  POST   /trips/shared            the account that recorded it makes the link
  GET    /trips/shared/{token}    what the link shows, to anyone who has it
  DELETE /trips/shared/{token}    its owner stops sharing it

A link is a secret of 128 bits and stops by itself after LINK_DAYS. Nothing in
it says who recorded the route. The page is the console's /parcours/{token}.
"""
import secrets
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends, Request, Response
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import Principal, account_user, api_error
from app.api.openapi import err, errors
from app.core import rate_limit
from app.core.audit import client_ip
from app.core.config import settings
from app.core.db.session import get_db
from app.modules.m03_maps.models.shared_trip import SharedTrip
from app.modules.m03_maps.polyline import decode_polyline

router = APIRouter()

LINK_DAYS = 30
MAX_LINKS = 100                 # links of one account open at the same time
SHARES_PER_HOUR = 30
READS_PER_MIN = 60              # per address
MAX_POLYLINE = 200_000          # characters: about 40 000 points

_RATE = err(429, "rate_limited", "Too many requests. Please wait a minute and try again.")
_GONE = err(404, "trip_not_found", "This link does not exist or is no longer shared.")


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


class SharedTripIn(BaseModel):
    """A recorded route to share."""
    name: str = Field(..., min_length=1, max_length=80, examples=["Douala – Bafoussam"])
    polyline: str = Field(..., min_length=4, max_length=MAX_POLYLINE,
                          description="Path as an encoded polyline (precision 5: latitude, longitude).")
    distance_m: int = Field(..., ge=1, le=20_000_000, examples=[12400])
    duration_s: int = Field(..., ge=1, le=2_592_000, examples=[1500])
    started_at: datetime = Field(..., description="When the recording started (ISO 8601).")

    @field_validator("name")
    @classmethod
    def _name(cls, v: str) -> str:
        v = " ".join(v.split())
        if not v:
            raise ValueError("empty name")
        return v

    @field_validator("polyline")
    @classmethod
    def _path(cls, v: str) -> str:
        if len(decode_polyline(v)) < 2:
            raise ValueError("a path has two points or more")
        return v


class SharedLinkOut(BaseModel):
    token: str = Field(..., description="Secret of the link.")
    url: str = Field(..., description="Page to send.", examples=["https://roadrisk.camtrack.net/parcours/Zk3…"])
    expires_at: datetime = Field(..., description="The link stops then (UTC).")


class SharedTripOut(BaseModel):
    """What the link shows."""
    name: str
    polyline: str = Field(..., description="Encoded polyline, precision 5.")
    distance_m: int
    duration_s: int
    started_at: datetime = Field(..., description="UTC.")
    expires_at: datetime = Field(..., description="UTC.")


def _utc(d: datetime) -> datetime:
    return d.replace(tzinfo=timezone.utc)


@router.post("/shared", response_model=SharedLinkOut, status_code=201, summary="Share a recorded route by a link",
             responses=errors(err(401, "not_authenticated", "Please sign in."), _RATE,
                              err(409, "too_many_links", "Too many routes are shared at the same time.")))
async def share(body: SharedTripIn, db: AsyncSession = Depends(get_db),
                principal: Principal = Depends(account_user)):
    """Makes a link anyone can open for 30 days. It shows the route on a map, its length, its
    duration and when it was driven — not who drove it."""
    user_id = principal.user.id
    if not await rate_limit.allow(f"trips:share:{user_id}", SHARES_PER_HOUR, 3600):
        raise api_error(429, "rate_limited", "Too many requests. Please wait a minute and try again.")
    now = _utcnow()
    await db.execute(delete(SharedTrip).where(SharedTrip.expires_at <= now))        # the ones that ended, anyone's
    count = await db.scalar(select(func.count()).select_from(SharedTrip).where(SharedTrip.user_id == user_id))
    if (count or 0) >= MAX_LINKS:
        raise api_error(409, "too_many_links", "Too many routes are shared at the same time.", max=MAX_LINKS)
    started = body.started_at
    if started.tzinfo is not None:
        started = started.astimezone(timezone.utc).replace(tzinfo=None)
    trip = SharedTrip(token=secrets.token_urlsafe(16), user_id=user_id, name=body.name, polyline=body.polyline,
                      distance_m=body.distance_m, duration_s=body.duration_s, started_at=started,
                      created_at=now, expires_at=now + timedelta(days=LINK_DAYS))
    db.add(trip)
    await db.commit()
    return {"token": trip.token, "url": f"{settings.WEB_BASE_URL.rstrip('/')}/parcours/{trip.token}",
            "expires_at": _utc(trip.expires_at)}


@router.get("/shared/{token}", response_model=SharedTripOut, summary="Get a shared route",
            openapi_extra={"x-access": "public"}, responses=errors(_GONE, _RATE))
async def shared(token: str, request: Request, response: Response, db: AsyncSession = Depends(get_db)):
    """The route behind a link, without signing in. `404` once it has ended or its owner stopped it."""
    if not await rate_limit.allow(f"trips:read:{client_ip(request) or 'unknown'}", READS_PER_MIN, 60):
        raise api_error(429, "rate_limited", "Too many requests. Please wait a minute and try again.")
    trip = await db.scalar(select(SharedTrip).where(SharedTrip.token == token, SharedTrip.expires_at > _utcnow()))
    if trip is None:
        raise api_error(404, "trip_not_found", "This link does not exist or is no longer shared.")
    response.headers["Cache-Control"] = "no-store"
    response.headers["X-Robots-Tag"] = "noindex"
    return {"name": trip.name, "polyline": trip.polyline, "distance_m": trip.distance_m,
            "duration_s": trip.duration_s, "started_at": _utc(trip.started_at), "expires_at": _utc(trip.expires_at)}


@router.delete("/shared/{token}", status_code=204, summary="Stop sharing a route",
               responses=errors(err(401, "not_authenticated", "Please sign in."), _GONE))
async def stop(token: str, db: AsyncSession = Depends(get_db), principal: Principal = Depends(account_user)):
    """The link stops at once. Only for the account that made it."""
    done = await db.execute(delete(SharedTrip).where(SharedTrip.token == token, SharedTrip.user_id == principal.user.id))
    await db.commit()
    if not done.rowcount:
        raise api_error(404, "trip_not_found", "This link does not exist or is no longer shared.")
