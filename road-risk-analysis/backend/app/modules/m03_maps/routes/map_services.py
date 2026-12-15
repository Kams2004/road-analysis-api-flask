"""
/maps — what the mobile app asks of a map besides its tiles (GET /map-config):

  GET /maps/search    places whose name starts like the text typed
  GET /maps/place     position of a place found by Google, once chosen
  GET /maps/reverse   place name and address of a position
  GET /maps/route     driving routes with the traffic of the moment (Google map only)

Who answers follows the caller's account, like the tiles: an account on the
Google map (Users → the account → Map, or the platform default) is answered
by Google Places, Geocoding and Routes; every other account, and any request
Google cannot answer (API not enabled on the key's project, quota, outage),
by the OpenStreetMap services — the answer says which (`provider`).

The app before sign-in (API key, no account) gets the routes too when the
platform's map is Google: it draws them on Google's tiles, where a route of
another provider does not follow the roads. Without the traffic (the lowest
price), and within a budget per address and per day for all guests.

The Google key stays on the server. Each account has a per-minute budget on
these routes (they are billed by Google per request).
"""
from typing import Literal, Optional

from fastapi import APIRouter, Depends, Query, Request
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import Principal, api_error, get_principal
from app.api.openapi import err, errors
from app.core import rate_limit
from app.core.audit import client_ip
from app.core.config import settings
from app.core.db.session import get_db
from app.core.settings_service import MapSettings, get_cached
from app.modules.m03_maps import google_maps
from app.modules.m03_maps.map_tiles import wants_google
from app.modules.m03_maps.routes.route_sections import (
    PlaceOut, name_of_position, on_google, place_position, search_places,
)

router = APIRouter()

# requests per minute and per account
_BUDGET = {"search": 90, "place": 30, "reverse": 60, "route": 20}
# routes of the app before sign-in: per minute and per address, then per day for all of them together
GUEST_ROUTES_PER_MIN = 20
GUEST_ROUTES_PER_DAY = 500

_SIGN_IN = err(401, "not_authenticated", "Please sign in.")
_RATE = err(429, "rate_limited", "Too many requests. Please wait a minute and try again.")
_GEOCODE_FAILED = err(502, "geocoding_failed", "The place search service is unavailable.")


async def map_user(principal: Principal = Depends(get_principal)) -> Principal:
    """A signed-in account (the answer depends on its map)."""
    if principal.user is None and settings.AUTH_ENFORCED:
        raise api_error(401, "not_authenticated", "Please sign in.")
    return principal


map_user.openapi_access = {"kind": "user"}  # type: ignore[attr-defined]


async def route_caller(principal: Principal = Depends(get_principal)) -> Principal:
    """A signed-in account, or the mobile app before sign-in."""
    if principal.user is None and principal.kind != "client" and settings.AUTH_ENFORCED:
        raise api_error(401, "not_authenticated", "Please sign in.")
    return principal


async def _spend_guest(request: Optional[Request]) -> None:
    if not await rate_limit.allow(f"maps:route:guest:{client_ip(request) or 'unknown'}", GUEST_ROUTES_PER_MIN, 60):
        raise api_error(429, "rate_limited", "Too many requests. Please wait a minute and try again.")
    if not await rate_limit.allow("maps:route:guests:day", GUEST_ROUTES_PER_DAY, 86_400):
        raise api_error(503, "google_unavailable", "Google Routes does not answer.", reason="guest_budget")


async def _spend(principal: Principal, what: str) -> None:
    who = getattr(principal.user, "id", None) or principal.id or "anonymous"
    if not await rate_limit.allow(f"maps:{what}:{who}", _BUDGET[what], 60):
        raise api_error(429, "rate_limited", "Too many requests. Please wait a minute and try again.")


def _near(lat: Optional[float], lon: Optional[float]) -> Optional[tuple[float, float]]:
    return (lat, lon) if lat is not None and lon is not None else None


class MapSearchOut(BaseModel):
    """Places found, and who found them."""
    provider: Literal["google", "osm"] = Field(..., description="Who answered.", examples=["google"])
    items: list[PlaceOut] = Field(..., description=(
        "Places, best first. Those of Google carry a `place_id` and no position: ask `GET /maps/place` "
        "for the one the user chooses."))


@router.get("/search", response_model=MapSearchOut, summary="Search places (autocomplete)",
            responses=errors(_SIGN_IN, _RATE, _GEOCODE_FAILED))
async def search(
    q: str = Query(..., min_length=2, max_length=200, description="Text typed by the user (2–200 characters).",
                   examples=["Bafous"]),
    lang: str = Query("fr", max_length=10, description="Language of the names."),
    lat: Optional[float] = Query(None, ge=-90, le=90, description="Where the user is: nearer places first."),
    lon: Optional[float] = Query(None, ge=-180, le=180, description="Where the user is (with `lat`)."),
    limit: int = Query(6, ge=1, le=10, description="Maximum number of places (1–10)."),
    session: Optional[str] = Query(None, max_length=36, description=(
        "An identifier of the typing session, made up by the app (8–36 letters, digits, `-`, `_`), the "
        "same for every keystroke and for `GET /maps/place`: Google bills one search instead of one "
        "request per keystroke.")),
    db: AsyncSession = Depends(get_db),
    principal: Principal = Depends(map_user),
):
    """
    Places of Cameroon whose name starts like `q`, nearer ones first when the position is given.
    Google Places for an account on the Google map; OpenStreetMap (Photon, then Nominatim) for the
    others, and when Google does not answer or finds nothing.
    """
    await _spend(principal, "search")
    cfg: MapSettings = await get_cached(db, "maps")  # type: ignore[assignment]
    provider, items = await search_places(cfg, on_google(cfg, principal), q, lang=lang, limit=limit,
                                          near=_near(lat, lon), session=session)
    return {"provider": provider, "items": items}


@router.get("/place", response_model=PlaceOut, summary="Get the position of a place found by Google",
            responses=errors(_SIGN_IN, _RATE, err(404, "place_not_found", "This place was not found."),
                             err(409, "google_map_only", "This place comes from the Google map, which this account does not use."),
                             err(422, "invalid_place", "Unknown place."), _GEOCODE_FAILED))
async def place(
    id: str = Query(..., max_length=300, description="`place_id` of a place returned by `GET /maps/search`."),
    lang: str = Query("fr", max_length=10, description="Language of the names."),
    session: Optional[str] = Query(None, max_length=36, description="The `session` given to the search."),
    db: AsyncSession = Depends(get_db),
    principal: Principal = Depends(map_user),
):
    """Position and name of the place the user chose among those Google found."""
    await _spend(principal, "place")
    cfg: MapSettings = await get_cached(db, "maps")  # type: ignore[assignment]
    return await place_position(cfg, on_google(cfg, principal), id, lang=lang, session=session)


class MapNameOut(BaseModel):
    """Place name of a position."""
    provider: Literal["google", "osm"] = Field(..., description="Who answered.", examples=["google"])
    label: str = Field(..., description="Short name: quarter (or road) and town; the coordinates when nothing is known.",
                       examples=["Bell, Douala"])
    secondary: str = Field("", description="Region and country.", examples=["Littoral, Cameroun"])
    road: Optional[str] = Field(None, examples=["Rue Njo-Njo"])
    locality: Optional[str] = Field(None, description="Quarter.", examples=["Bell"])
    district: Optional[str] = Field(None, description="Arrondissement.", examples=["Douala Ier"])
    town: Optional[str] = Field(None, examples=["Douala"])
    region: Optional[str] = Field(None, examples=["Littoral"])
    country: Optional[str] = Field(None, examples=["Cameroun"])
    display: Optional[str] = Field(None, description="Road, quarter, town.", examples=["Rue Njo-Njo, Bell, Douala"])
    location_name: Optional[str] = Field(None, description="Road, quarter, region, country — the form stored with a report.",
                                         examples=["Rue Njo-Njo, Bell, Littoral, Cameroun"])


@router.get("/reverse", response_model=MapNameOut, summary="Get the place name of a position",
            responses=errors(_SIGN_IN, _RATE, _GEOCODE_FAILED))
async def reverse(
    lat: float = Query(..., ge=-90, le=90, description="WGS84 latitude (degrees).", examples=[4.0296]),
    lon: float = Query(..., ge=-180, le=180, description="WGS84 longitude (degrees).", examples=[9.6958]),
    lang: str = Query("fr", max_length=10, description="Language of the names."),
    db: AsyncSession = Depends(get_db),
    principal: Principal = Depends(map_user),
):
    """
    Road, quarter, town, region and country of a position. Google Geocoding for an account on the
    Google map — where it has no road name or no quarter, OpenStreetMap completes those two;
    Nominatim for the other accounts.
    """
    await _spend(principal, "reverse")
    cfg: MapSettings = await get_cached(db, "maps")  # type: ignore[assignment]
    name = await name_of_position(cfg, on_google(cfg, principal), lat, lon, lang=lang)
    a = name["address"]
    return {"provider": name["provider"], "label": name["label"], "secondary": name["secondary"],
            **{k: a.get(k) for k in ("road", "locality", "district", "town", "region", "country", "display", "location_name")}}


class MapStep(BaseModel):
    """A manoeuvre, then the stretch that follows it."""
    maneuver: str = Field(..., description=(
        "`type-modifier` in OSRM wording: `depart`, `turn-left`, `turn-slight right`, `turn-sharp left`, "
        "`turn-uturn`, `fork-left`, `on ramp-right`, `merge-straight`, `roundabout-right`, "
        "`continue-straight`, `new name-straight`, `arrive`, `arrive-left`, `arrive-right`."), examples=["turn-right"])
    name: str = Field("", description="Road taken after the manoeuvre (empty when unnamed).", examples=["Bd de la République"])
    ref: Optional[str] = Field(None, description="Road number when the road is known by it.", examples=["N3"])
    distance: int = Field(..., description="Length of the stretch after the manoeuvre, metres.", examples=[958])
    bearing: float = Field(..., description="Heading right after the manoeuvre, degrees (0 = north).", examples=[92.5])
    location: list[float] = Field(..., description="Where the manoeuvre happens: `[lon, lat]`.", examples=[[9.7041, 4.0533]])
    exit: Optional[int] = Field(None, description="Roundabouts: number of the exit to take (1 = first).", examples=[2])


class MapRoute(BaseModel):
    """A driving route with the traffic of the moment."""
    polyline: str = Field(..., description="Path as an encoded polyline (precision 5: latitude, longitude).")
    distance_m: int = Field(..., examples=[7078])
    duration_s: int = Field(..., description="Travel time with the traffic of the moment, seconds.", examples=[974])
    free_flow_s: int = Field(..., description="Travel time on a free road, seconds.", examples=[878])
    delay_s: int = Field(..., description="Time lost in traffic: `duration_s − free_flow_s`.", examples=[96])
    label: str = Field("", description="Main road of the route.", examples=["N3"])
    steps: list[MapStep]
    traffic: list[tuple[int, int, Literal["slow", "jam"]]] = Field(..., description=(
        "Slow stretches: `[first point, last point, how slow]`, the points being indexes in the decoded path."),
        examples=[[[120, 188, "jam"]]])


class MapRouteOut(BaseModel):
    provider: Literal["google"] = "google"
    routes: list[MapRoute] = Field(..., description="Fastest first; up to 3.")


def _point(raw: str, name: str) -> tuple[float, float]:
    try:
        lat, lon = (float(x) for x in raw.split(","))
    except ValueError:
        raise api_error(422, "invalid_point", f"`{name}` must be 'lat,lon'.")
    if not (-90 <= lat <= 90 and -180 <= lon <= 180):
        raise api_error(422, "invalid_point", f"`{name}` must be 'lat,lon'.")
    return lat, lon


@router.get("/route", response_model=MapRouteOut, summary="Get driving routes with live traffic",
            openapi_extra={"x-access": "any_caller"},
            responses=errors(_SIGN_IN, _RATE, err(404, "no_route", "No route between these two points."),
                             err(409, "google_map_only", "Routes with traffic come with the Google map."),
                             err(422, "invalid_point", "`from` must be 'lat,lon'."),
                             err(503, "google_unavailable", "Google Routes does not answer.")))
async def route(
    from_: str = Query(..., alias="from", description="Start as `lat,lon` (WGS84 degrees).", examples=["4.0483,9.7043"]),
    to: str = Query(..., description="Destination as `lat,lon`.", examples=["4.0789,9.6766"]),
    heading: Optional[float] = Query(None, ge=0, le=360, description=(
        "Direction the vehicle is moving, degrees (0 = north): the route starts that way (re-routing "
        "while driving — no U-turn on the spot).")),
    alternatives: bool = Query(True, description="Also return alternative routes (up to 3 in total)."),
    request: Request = None,  # type: ignore[assignment]
    db: AsyncSession = Depends(get_db),
    principal: Principal = Depends(route_caller),
):
    """
    Driving routes computed by Google Routes with the traffic of the moment: travel time, time lost
    in traffic, slow stretches and the manoeuvres, in the form the app already reads from OSRM.

    Only for an account on the Google map, and for the app before sign-in when the platform's map is
    Google (then without the traffic: `delay_s` 0, `traffic` empty). On any refusal (`409`, `503`) the app computes the route
    as it does for the other accounts (OSRM); travel times then come without traffic.
    """
    guest = principal.user is None
    if not guest:
        await _spend(principal, "route")
    origin, destination = _point(from_, "from"), _point(to, "to")
    cfg: MapSettings = await get_cached(db, "maps")  # type: ignore[assignment]
    if not (wants_google(cfg, None) if guest else on_google(cfg, principal)):
        raise api_error(409, "google_map_only", "Routes with traffic come with the Google map.")
    key = cfg.google_api_key
    if not google_maps.available(key, "routes"):
        raise api_error(503, "google_unavailable", "Google Routes does not answer.",
                        reason=google_maps.down_reason(key, "routes"))
    if guest:
        await _spend_guest(request)
    try:
        found = await google_maps.routes(key, origin, destination, heading=heading, alternatives=alternatives,
                                         traffic=not guest)
    except google_maps.GoogleUnavailable as exc:
        raise api_error(503, "google_unavailable", "Google Routes does not answer.", reason=exc.reason)
    if not found:
        raise api_error(404, "no_route", "No route between these two points.")
    return {"provider": "google", "routes": found[:3]}
