"""
Resolves which base map a given user sees (RRAP-01-012, RRAP-03-001/002).

OpenStreetMap is the free default. Google is used only when the caller's
account is set to it (or the platform default is) AND a Google Maps Platform
key has been entered in Settings → Platform → Maps. Which account: an
administrator sets it in Users → the account → Map; an account cannot give
itself the Google map (PATCH /auth/me answers 403 google_map_by_admin). Google raster tiles come from the
Map Tiles API (enable "Map Tiles API" on the key's Cloud project), which
needs a session token; tokens are cached until shortly before they expire.

Both web (Leaflet) and mobile (MapLibre raster source) consume the same
`tile_urls` templates, so switching provider needs no client release.

With the Google map come more tile sets the apps may lay out — live traffic
(a transparent layer over the base map, redrawn by Google every minute) and
the other views of the map (plan, relief, satellite imagery with the road
names) — and the Google services
of google_maps.py (search, place names, routes with traffic). The tiles are
asked at twice the definition (512 px for a 256 px square): sharp labels on
a phone screen; their labels are in the caller's language.
"""
import logging
import time
from dataclasses import dataclass

import httpx

from app.core.settings_service import MapSettings
from app.modules.m03_maps import google_maps

logger = logging.getLogger(__name__)

_CREATE_SESSION = "https://tile.googleapis.com/v1/createSession"
_GOOGLE_TILE = "https://tile.googleapis.com/v1/2dtiles/{z}/{x}/{y}?session={session}&key={key}"

# (api_key, kind, map_type, language, region) → (session, expires_epoch)
_session_cache: dict[tuple, tuple[str, float]] = {}

# Label language of the tiles for each language of the apps (the settings' own when it is the same one).
_LANGUAGES = {"fr": "fr-FR", "en": "en-US", "es": "es-ES"}
TRAFFIC_REFRESH_S = 60          # Google lets a traffic tile live one minute (Cache-Control)
# the views of the Google map: one is the base map (settings), the others are offered beside it
VIEWS = ("roadmap", "satellite", "terrain")


class GoogleTilesError(Exception):
    pass


@dataclass
class TileConfig:
    provider: str
    tile_urls: list[str]
    attribution: str
    max_zoom: int
    requested: str
    fallback_reason: str | None = None
    # Google map only (None otherwise)
    traffic_tile_urls: list[str] | None = None
    satellite_tile_urls: list[str] | None = None
    terrain_tile_urls: list[str] | None = None
    roadmap_tile_urls: list[str] | None = None
    traffic_refresh_s: int | None = None
    # which service answers each need for this caller: "google" or "osm"
    services: dict | None = None

    def as_dict(self) -> dict:
        return self.__dict__.copy()


def clear_cache() -> None:
    _session_cache.clear()
    google_maps.reset()


def tile_language(cfg: MapSettings, lang: str | None) -> str:
    """Language tag of the tile labels: the caller's language, else the settings' one."""
    short = (lang or "").strip().lower()[:2]
    if not short or cfg.google_language.lower().startswith(short):
        return cfg.google_language
    return _LANGUAGES.get(short, cfg.google_language)


def _session_body(cfg: MapSettings, kind: str, language: str) -> dict:
    """`base`: the map type of the settings; `traffic`: the traffic alone, to lay over any base;
    `roadmap`, `terrain` (relief) and `satellite` (imagery with the road names): the other views of
    the map. The plan comes at twice the definition (a 512 px image for a 256 px square, ~15 kB); the
    relief and the imagery do not — at that definition a tile weighs 50 to 180 kB."""
    body: dict = {"language": language, "region": cfg.google_region}
    sharp = {"scale": "scaleFactor2x", "highDpi": True}
    if kind == "traffic":
        return {**body, "mapType": "roadmap", "layerTypes": ["layerTraffic"], "overlay": True, **sharp}
    view = cfg.google_map_type if kind == "base" else kind
    body["mapType"] = view
    if view in ("satellite", "terrain"):
        body["layerTypes"] = ["layerRoadmap"]          # the roads and their names over the imagery / the relief
    else:
        body.update(sharp)
    return body


async def google_session(cfg: MapSettings, force: bool = False, *, kind: str = "base",
                         language: str | None = None) -> str:
    language = language or cfg.google_language
    key = (cfg.google_api_key, kind, cfg.google_map_type, language, cfg.google_region)
    cached = _session_cache.get(key)
    if cached and not force and cached[1] - time.time() > 3600:
        return cached[0]
    body = _session_body(cfg, kind, language)
    try:
        async with httpx.AsyncClient(timeout=8.0) as client:
            res = await client.post(_CREATE_SESSION, params={"key": cfg.google_api_key}, json=body)
    except httpx.HTTPError as exc:
        raise GoogleTilesError(f"Google Map Tiles API unreachable: {exc}") from exc
    if res.status_code != 200:
        try:
            message = res.json().get("error", {}).get("message", res.text)
        except ValueError:
            message = res.text
        raise GoogleTilesError(f"Google rejected the key ({res.status_code}): {message[:300]}")
    data = res.json()
    expiry = float(data.get("expiry", time.time() + 86400))
    _session_cache[key] = (data["session"], expiry)
    return data["session"]


def _osm(cfg: MapSettings, requested: str, reason: str | None = None) -> TileConfig:
    subs = list(cfg.osm_subdomains) or [""]
    if "{s}" in cfg.osm_tile_url:
        urls = [cfg.osm_tile_url.replace("{s}", s) for s in subs]
    else:
        urls = [cfg.osm_tile_url]
    return TileConfig("osm", urls, cfg.osm_attribution, 19, requested, reason, services=services_for(cfg, False))


def wants_google(cfg: MapSettings, user_pref: str | None) -> bool:
    """The caller's account is on the Google map (its own setting, else the platform default) and a key is entered."""
    requested = cfg.default_provider if user_pref in (None, "default") else user_pref
    return requested == "google" and bool(cfg.google_api_key)


def _tile_url(cfg: MapSettings, session: str) -> str:
    return _GOOGLE_TILE.replace("{session}", session).replace("{key}", cfg.google_api_key)


def services_for(cfg: MapSettings, google: bool) -> dict:
    """Who answers a search, a place name and a route for this caller. Google when the account is on
    the Google map and the service answers for the key; otherwise the OpenStreetMap services."""
    key = cfg.google_api_key
    return {name: "google" if google and google_maps.available(key, name) else "osm" for name in google_maps.SERVICES}


async def resolve_tiles(cfg: MapSettings, user_pref: str | None, lang: str | None = None) -> TileConfig:
    """The base map for a caller: the map set on its account (`map_provider` — the Google map is given
    to an account by an administrator, Users → the account → Map), else the platform default. Google
    needs a key and has to answer; otherwise OpenStreetMap with the reason. `lang`: the caller's
    language, for the labels of the Google tiles."""
    requested = cfg.default_provider if user_pref in (None, "default") else user_pref
    if requested != "google":
        return _osm(cfg, requested)
    if not cfg.google_api_key:
        return _osm(cfg, requested, "google_not_configured")
    language = tile_language(cfg, lang)
    try:
        session = await google_session(cfg, language=language)
    except GoogleTilesError as exc:
        logger.warning("Falling back to OSM: %s", exc)
        return _osm(cfg, requested, "google_unavailable")
    out = TileConfig("google", [_tile_url(cfg, session)], "Map data ©Google", 22, requested,
                     services=services_for(cfg, True))
    # The extra tile sets are a bonus: the base map is shown without them when they do not open.
    try:
        out.traffic_tile_urls = [_tile_url(cfg, await google_session(cfg, kind="traffic", language=language))]
        out.traffic_refresh_s = TRAFFIC_REFRESH_S
    except GoogleTilesError as exc:
        logger.warning("No traffic layer: %s", exc)
    for view in VIEWS:
        if view == cfg.google_map_type:
            continue                                   # that one is the base map
        try:
            url = _tile_url(cfg, await google_session(cfg, kind=view, language=language))
            setattr(out, f"{view}_tile_urls", [url])
        except GoogleTilesError as exc:
            logger.warning("No %s view: %s", view, exc)
    return out


# A point and a short trip in Douala, to try the services on.
_CHECK_AT = (4.0511, 9.7679)
_CHECK_TRIP = ((4.0483, 9.7043), (4.0789, 9.6766))


async def check_services(cfg: MapSettings) -> dict[str, dict]:
    """Tries each Google service once with the saved key: `{service: {"ok": bool, "reason": str | None}}`
    for tiles, traffic, satellite, terrain, search, names and routes. `reason`: not_enabled (the API is not
    enabled on the key's Cloud project, or the key is restricted), quota, unreachable, bad_answer."""
    google_maps.reset()
    key = cfg.google_api_key
    out: dict[str, dict] = {}

    async def tiles(kind: str):
        await google_session(cfg, force=True, kind=kind)

    trials = {
        "tiles": lambda: tiles("base"),
        "traffic": lambda: tiles("traffic"),
        "satellite": lambda: tiles("satellite"),
        "terrain": lambda: tiles("terrain"),
        "search": lambda: google_maps.autocomplete(key, "Douala", region=cfg.google_region),
        "names": lambda: google_maps.reverse(key, *_CHECK_AT),
        "routes": lambda: google_maps.routes(key, *_CHECK_TRIP, alternatives=False),
    }
    for name, trial in trials.items():
        try:
            await trial()
            out[name] = {"ok": True, "reason": None}
        except google_maps.GoogleUnavailable as exc:
            out[name] = {"ok": False, "reason": exc.reason}
        except GoogleTilesError as exc:
            denied = "(403)" in str(exc) or "(401)" in str(exc)
            out[name] = {"ok": False, "reason": "not_enabled" if denied else "unreachable"}
    return out
