"""
Background map of a report's map: the platform's own raster tiles (Settings →
Platform → Maps — OpenStreetMap by default, Google when a key is configured;
the same `tile_urls` the web console and the mobile app display) stitched
server-side into one picture the PDF draws under the path and the items.

  view  = view_for(coords, width_px, height_px, …)   pure Web-Mercator geometry (zoom, origin, lat/lon → pixel)
  bm    = await build(spec, tiles, …)                tiles fetched (few, cached, polite) → JPEG + view, or None

Fails soft: no network, a tile server that refuses or answers too slowly →
None, and the PDF keeps its schematic map (pdf.map_drawing without a basemap).
"""
from __future__ import annotations

import asyncio
import io
import logging
import math
import time
from collections import OrderedDict
from dataclasses import dataclass
from typing import Iterable, List, Optional, Sequence, Tuple

import httpx

logger = logging.getLogger(__name__)

TILE = 256
WIDTH_PX = 900                 # picture width; the height follows the map's shape in the PDF
MAX_ZOOM = 16                  # one point / a short street: no closer than this
MAX_TILES = 40
ZOOM_BIAS = 0.35               # prefer enlarging a tile (labels stay readable on paper) to shrinking it
MIN_SPAN = 1e-9
TIMEOUT_S = 12.0               # whole background; past it the report goes out with the schematic map
MAX_MISSING = 0.2              # share of the tiles that may be missing (drawn as plain squares)
USER_AGENT = "VIASafe/1.0 (road-analysis-api; report maps)"

_CACHE_MAX = 600
_CACHE_TTL_S = 7 * 86400
_cache: "OrderedDict[tuple, tuple[float, bytes]]" = OrderedDict()


def _norm(lat: float, lon: float) -> Tuple[float, float]:
    """Web-Mercator position in 0..1 of the world square (x east, y SOUTH)."""
    lat = max(-85.0511, min(85.0511, lat))
    return (lon + 180.0) / 360.0, (1.0 - math.asinh(math.tan(math.radians(lat))) / math.pi) / 2.0


@dataclass(frozen=True)
class View:
    """A width × height picture of the world at a (fractional) zoom: `zoom` is the tile zoom fetched,
    `k` the enlargement of its tiles in the picture, (x0, y0) the picture's top-left in 0..1 of the world."""
    width: int
    height: int
    zoom: int
    k: float
    x0: float
    y0: float
    lat: float                  # latitude of the fitted area's centre (scale bar)

    @property
    def world_px(self) -> float:
        return TILE * (2 ** self.zoom) * self.k

    def xy(self, lat: float, lon: float) -> Tuple[float, float]:
        """Pixel of a position, from the picture's top-left (y down)."""
        nx, ny = _norm(lat, lon)
        return (nx - self.x0) * self.world_px, (ny - self.y0) * self.world_px

    @property
    def m_per_px(self) -> float:
        return 40075016.686 * math.cos(math.radians(self.lat)) / self.world_px

    def tiles(self) -> List[Tuple[int, int, int, int]]:
        """(column, row, x, y) of every tile under the picture: column / row in the stitched grid, x / y the
        tile's address at `zoom` (x wraps around the date line; rows outside the world are left out)."""
        n = 2 ** self.zoom
        src = TILE * n
        tx0, ty0 = math.floor(self.x0 * src / TILE), math.floor(self.y0 * src / TILE)
        tx1 = math.floor((self.x0 * src + self.width / self.k - 1e-6) / TILE)
        ty1 = math.floor((self.y0 * src + self.height / self.k - 1e-6) / TILE)
        return [(tx - tx0, ty - ty0, tx % n, ty) for ty in range(ty0, ty1 + 1) if 0 <= ty < n
                for tx in range(tx0, tx1 + 1)]

    def grid(self) -> Tuple[int, int, float, float]:
        """(columns, rows, left, top): size of the stitched grid and the picture's offset inside it (tile pixels)."""
        src = TILE * (2 ** self.zoom)
        tx0, ty0 = math.floor(self.x0 * src / TILE), math.floor(self.y0 * src / TILE)
        tx1 = math.floor((self.x0 * src + self.width / self.k - 1e-6) / TILE)
        ty1 = math.floor((self.y0 * src + self.height / self.k - 1e-6) / TILE)
        return tx1 - tx0 + 1, ty1 - ty0 + 1, self.x0 * src - tx0 * TILE, self.y0 * src - ty0 * TILE


def view_for(coords: Iterable[Sequence[float]], width: int, height: int, *, pad: float = 40.0,
             bottom: float = 0.0, max_zoom: int = MAX_ZOOM, max_tiles: int = MAX_TILES) -> Optional[View]:
    """The closest view showing every (lat, lon) inside the picture minus `pad` pixels on each side and a
    `bottom` strip (legend). None without a position."""
    known = [(c[0], c[1]) for c in coords if c[0] is not None and c[1] is not None]
    pts = [_norm(lat, lon) for lat, lon in known]
    if not pts or width <= 2 * pad or height <= 2 * pad + bottom:
        return None
    xs, ys = [p[0] for p in pts], [p[1] for p in pts]
    span_x, span_y = max(max(xs) - min(xs), MIN_SPAN), max(max(ys) - min(ys), MIN_SPAN)
    world = min((width - 2 * pad) / span_x, (height - 2 * pad - bottom) / span_y)      # picture px per world
    zf = min(float(max_zoom), max(0.0, math.log2(world / TILE)))
    zoom = max(0, min(max_zoom, math.floor(zf + ZOOM_BIAS)))
    lat = (min(c[0] for c in known) + max(c[0] for c in known)) / 2
    cx, cy = (min(xs) + max(xs)) / 2, (min(ys) + max(ys)) / 2
    while True:
        k = 2 ** (zf - zoom)
        size = TILE * (2 ** zoom) * k
        v = View(width, height, zoom, k, cx - width / 2 / size, cy - (height - bottom) / 2 / size, lat)
        if zoom == 0 or len(v.tiles()) <= max_tiles:
            return v
        zoom -= 1


# ── tiles ────────────────────────────────────────────────────────────────────

def _cache_get(key: tuple) -> Optional[bytes]:
    hit = _cache.get(key)
    if hit is None:
        return None
    if time.time() - hit[0] > _CACHE_TTL_S:
        _cache.pop(key, None)
        return None
    _cache.move_to_end(key)
    return hit[1]


def _cache_put(key: tuple, data: bytes) -> None:
    _cache[key] = (time.time(), data)
    _cache.move_to_end(key)
    while len(_cache) > _CACHE_MAX:
        _cache.popitem(last=False)


def clear_cache() -> None:
    _cache.clear()


async def fetch_tiles(urls: Sequence[str], provider: str, zoom: int, addresses: Sequence[Tuple[int, int]],
                      timeout_s: float = TIMEOUT_S) -> dict:
    """{(x, y): image bytes} of the tiles that could be had (cache first). OpenStreetMap's tile servers ask
    for an identifying User-Agent and at most two connections; other providers get a few more."""
    out: dict = {}
    todo = []
    for x, y in dict.fromkeys(addresses):
        data = _cache_get((provider, zoom, x, y))
        if data is None:
            todo.append((x, y))
        else:
            out[(x, y)] = data
    if not todo or not urls:
        return out
    polite = any("openstreetmap.org" in u for u in urls)
    gate = asyncio.Semaphore(2 if polite else 6)
    async with httpx.AsyncClient(timeout=httpx.Timeout(6.0, connect=4.0), follow_redirects=True,
                                 headers={"User-Agent": USER_AGENT}) as client:
        async def one(i: int, x: int, y: int) -> None:
            url = urls[i % len(urls)].replace("{z}", str(zoom)).replace("{x}", str(x)).replace("{y}", str(y))
            async with gate:
                try:
                    res = await client.get(url)
                except httpx.HTTPError:
                    return
            if res.status_code == 200 and res.content[:4] in (b"\x89PNG", b"\xff\xd8\xff\xe0", b"\xff\xd8\xff\xe1",
                                                              b"\xff\xd8\xff\xdb", b"\xff\xd8\xff\xee", b"RIFF"):
                out[(x, y)] = res.content
                _cache_put((provider, zoom, x, y), res.content)

        try:
            await asyncio.wait_for(asyncio.gather(*(one(i, x, y) for i, (x, y) in enumerate(todo))), timeout_s)
        except asyncio.TimeoutError:
            logger.warning("report basemap: tiles not all fetched within %.0f s", timeout_s)
    return out


def stitch(view: View, tiles: dict) -> Optional[bytes]:
    """JPEG of the view from its tiles ({(x, y): bytes}); a missing tile stays a plain square."""
    from PIL import Image
    cols, rows, left, top = view.grid()
    sheet = Image.new("RGB", (cols * TILE, rows * TILE), (232, 236, 241))
    drawn = 0
    for col, row, x, y in view.tiles():
        data = tiles.get((x, y))
        if not data:
            continue
        try:
            with Image.open(io.BytesIO(data)) as im:
                sheet.paste(im.convert("RGB").resize((TILE, TILE)) if im.size != (TILE, TILE) else im.convert("RGB"),
                            (col * TILE, row * TILE))
            drawn += 1
        except Exception:
            continue
    if not drawn:
        return None
    w, h = view.width / view.k, view.height / view.k
    pic = sheet.resize((view.width, view.height), Image.LANCZOS, box=(left, top, left + w, top + h))
    buf = io.BytesIO()
    pic.save(buf, "JPEG", quality=86, optimize=True)
    return buf.getvalue()


# ── the report's background ──────────────────────────────────────────────────

@dataclass
class Basemap:
    jpeg: bytes
    view: View
    attribution: str
    provider: str


def coords_of(spec: dict) -> list:
    return list(spec.get("path") or []) + [(p[0], p[1]) for p in (spec.get("points") or [])]


async def build(spec: dict, tile_urls: Sequence[str], *, provider: str = "osm", attribution: str = "",
                max_zoom: int = MAX_ZOOM, aspect: float = 0.6, bottom_share: float = 0.0,
                width_px: int = WIDTH_PX) -> Optional[Basemap]:
    """Background of a report map (`spec` = the document's "map": path + points). `aspect` = height / width
    of the map in the PDF, `bottom_share` = share of its height taken by the legend strip. None when there
    is nothing to show or the tiles cannot be had."""
    try:
        height_px = int(round(width_px * aspect))
        view = view_for(coords_of(spec), width_px, height_px, bottom=height_px * bottom_share,
                        max_zoom=min(MAX_ZOOM, max_zoom))
        if view is None or not tile_urls:
            return None
        wanted = [(x, y) for _, _, x, y in view.tiles()]
        tiles = await fetch_tiles(tile_urls, provider, view.zoom, wanted)
        if len(tiles) < len(set(wanted)) * (1.0 - MAX_MISSING):
            logger.warning("report basemap: %d of %d tiles only (%s) - schematic map kept",
                           len(tiles), len(set(wanted)), provider)
            return None
        jpeg = await asyncio.to_thread(stitch, view, tiles)
        return Basemap(jpeg, view, attribution, provider) if jpeg else None
    except Exception:
        logger.exception("report basemap failed - schematic map kept")
        return None
