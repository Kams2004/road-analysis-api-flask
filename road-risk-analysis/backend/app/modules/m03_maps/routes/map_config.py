"""
GET /map-config — the base map the caller should display. Signed-in users
get their own preference (RRAP-01-012); the mobile app (API key) and
anonymous callers get the platform default.
"""
from typing import Literal, Optional

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import Principal, api_error, get_principal
from app.core.config import settings
from app.core.db.session import get_db
from app.modules.m03_maps.map_tiles import resolve_tiles, services_for
from app.core.settings_service import MapSettings, get_section

router = APIRouter()


class MapConfigOut(BaseModel):
    """Base map to display (Leaflet-style tile URL templates)."""
    provider: Literal["osm", "google"] = Field(..., description="Provider actually served.", examples=["osm"])
    tile_urls: list[str] = Field(..., description="Tile URL templates (`{z}/{x}/{y}`; OSM may use `{s}` subdomains "
                                                  "expanded into several URLs). Google URLs embed a session and key.",
                                 examples=[["https://a.tile.openstreetmap.org/{z}/{x}/{y}.png"]])
    attribution: str = Field(..., examples=["© OpenStreetMap contributors"])
    max_zoom: int = Field(..., examples=[19])
    requested: str = Field(..., description="Provider the caller asked for (user preference or platform default).",
                           examples=["google"])
    fallback_reason: Optional[str] = Field(..., description="Why OSM is served instead of the requested Google map: "
                                                            "`google_not_configured` or `google_unavailable`; null "
                                                            "otherwise.", examples=[None])
    google_configured: bool = Field(..., description="A Google Maps Platform key is configured.")
    traffic_tile_urls: Optional[list[str]] = Field(None, description=(
        "Google map only: transparent tiles of the live traffic, to lay over the base map (same `{z}/{x}/{y}` "
        "form). Google redraws them every `traffic_refresh_s` seconds. Null on OpenStreetMap."))
    traffic_refresh_s: Optional[int] = Field(None, description="Life of a traffic tile, seconds.", examples=[60])
    satellite_tile_urls: Optional[list[str]] = Field(None, description=(
        "Google map only: satellite imagery with the road names, an alternative base map. Null on "
        "OpenStreetMap or when the base map already is the satellite one."))
    terrain_tile_urls: Optional[list[str]] = Field(None, description=(
        "Google map only: the relief view (shaded terrain with the roads), an alternative base map. Null on "
        "OpenStreetMap or when the base map already is the relief one."))
    roadmap_tile_urls: Optional[list[str]] = Field(None, description=(
        "Google map only: the plan view, when the base map of the platform is the satellite or the relief "
        "one. Null otherwise."))
    services: dict[str, Literal["google", "osm"]] = Field(default_factory=dict, description=(
        "Who answers for this caller: `search` (GET /maps/search), `names` (GET /maps/reverse), `routes` "
        "(GET /maps/route). `google` when the account is on the Google map and the API is enabled on the "
        "key's project; otherwise `osm`."), examples=[{"search": "google", "names": "google", "routes": "google"}])


@router.get("/", response_model=MapConfigOut, summary="Get the base map to display",
            openapi_extra={"x-access": "any_caller"})
async def map_config(
    lang: Optional[str] = Query(None, max_length=10, description=(
        "Language of the caller (`fr`, `en`, `es`): the labels of the Google tiles are drawn in it. "
        "Default: the language of the settings.")),
    db: AsyncSession = Depends(get_db), principal: Principal = Depends(get_principal),
):
    """Tiles for the caller: a signed-in user gets the map set on their account (RRAP-01-012 — the
    Google map is given to an account by an administrator, Users → the account → Map), the mobile app
    before sign-in (API key) and anonymous callers get the platform default (Settings → Platform →
    Maps). When Google is requested but not configured or unreachable, OpenStreetMap is served with a
    `fallback_reason`.

    An account on the Google map also gets the live traffic layer, the satellite view and the Google
    services (`services`): search, place names and routes with traffic. Each is an API of the key's
    Cloud project; one that is not enabled is answered by the OpenStreetMap service instead."""
    if settings.AUTH_ENFORCED and principal.kind == "anonymous":
        raise api_error(401, "not_authenticated", "Please sign in.")
    cfg: MapSettings = await get_section(db, "maps")  # type: ignore[assignment]
    pref = principal.user.map_provider.value if principal.user is not None else None
    tiles = await resolve_tiles(cfg, pref, lang if isinstance(lang, str) else None)
    if principal.user is None:
        # The app before sign-in may be shown the platform's Google map: its routes are Google's too, to lie
        # on the roads drawn there. Search and place names are for accounts only.
        tiles.services = {**services_for(cfg, False),
                          "routes": services_for(cfg, tiles.provider == "google" and principal.kind == "client")["routes"]}
    return {**tiles.as_dict(), "google_configured": bool(cfg.google_api_key)}


@router.get("/style.json", summary="Get the base map as a MapLibre style",
            openapi_extra={"x-access": "any_caller"},
            responses={200: {"description": "MapLibre style v8 (one raster source `osm`, one layer `osm-tiles`).",
                             "content": {"application/json": {}}}})
async def map_style(db: AsyncSession = Depends(get_db), principal: Principal = Depends(get_principal)):
    """The same base map as `GET /map-config/` as a MapLibre style document — what the mobile app's
    offline map packs need (MapLibre downloads packs from a style URL). Its tiles are exactly the
    `tile_urls` of `/map-config/`, so a downloaded pack fills the same tile cache the live map
    reads (source `osm`, layer `osm-tiles`, as built by the app)."""
    if settings.AUTH_ENFORCED and principal.kind == "anonymous":
        raise api_error(401, "not_authenticated", "Please sign in.")
    cfg: MapSettings = await get_section(db, "maps")  # type: ignore[assignment]
    pref = principal.user.map_provider.value if principal.user is not None else None
    tiles = (await resolve_tiles(cfg, pref)).as_dict()
    return {
        "version": 8,
        "name": f"VIASafe {tiles['provider']}",
        "sources": {"osm": {"type": "raster", "tiles": tiles["tile_urls"], "tileSize": 256,
                            "attribution": tiles["attribution"], "maxzoom": tiles["max_zoom"]}},
        "layers": [{"id": "osm-tiles", "type": "raster", "source": "osm"}],
    }
