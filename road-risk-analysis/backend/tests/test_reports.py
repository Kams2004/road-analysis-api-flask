"""
Module 14 — PDF reports: path filter (corridor + km along the path), the
document builders, the reportlab rendering (valid PDF, text, clickable links,
uncropped image previews) and the /reports endpoints on SQLite with an
in-memory file store.
"""
import io
import shutil
import subprocess
from datetime import datetime, timedelta
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI

from app.modules.m09_exception_patterns.analytics import resolve_window
from app.modules.m14_reports import basemap, collectors, pathfilter, pdf
from app.modules.m14_reports.i18n import translator

NOW = datetime(2026, 10, 20, 12, 0)
# A straight north-bound path of ~11 km
LINE = [(4.00, 9.70), (4.05, 9.70), (4.10, 9.70)]


def _text(data: bytes) -> str:
    if not shutil.which("pdftotext"):
        pytest.skip("pdftotext not installed")
    return subprocess.run(["pdftotext", "-layout", "-", "-"], input=data, capture_output=True, check=True).stdout.decode()


def _png(w: int, h: int) -> bytes:
    from PIL import Image
    buf = io.BytesIO()
    Image.new("RGB", (w, h), (200, 30, 30)).save(buf, "PNG")
    return buf.getvalue()


def _hazard(i, lat, lon, type_="pothole", status="active"):
    return SimpleNamespace(id=f"h{i}", code=f"HZ-{i:06d}", type=type_, subtype=None, status=status,
                           latitude=lat, longitude=lon, display_location=f"Rue {i}, Douala", road=None,
                           locality=None, town="Douala", city="Douala", location_name=None, detection_count=3,
                           avg_confidence=0.8, last_seen_at=NOW, last_detected_at=NOW, recurring_spot=False)


def _ctx(**kw):
    base = dict(report_type="hazards", t=translator("en"), window=resolve_window("all", None, None, NOW),
                web_base="https://console.example")
    base.update(kw)
    return collectors.Ctx(**base)


# ── path filter ──────────────────────────────────────────────────────────────

def test_path_corridor_and_km_order():
    p = pathfilter.Path("Test", LINE, corridor_m=60)
    assert p.length_m == pytest.approx(11_132, rel=0.01)
    near_far_end = SimpleNamespace(latitude=4.09, longitude=9.7003)      # ~33 m off, km ~10
    near_start = SimpleNamespace(latitude=4.01, longitude=9.6997)        # ~33 m off, km ~1.1
    off = SimpleNamespace(latitude=4.05, longitude=9.71)                 # ~1.1 km off
    kept = p.keep([near_far_end, off, near_start])
    assert [it for _, _, it in kept] == [near_start, near_far_end]
    assert kept[0][0] == pytest.approx(1.11, abs=0.05) and kept[1][0] == pytest.approx(10.02, abs=0.05)
    assert kept[0][1] < 60
    assert not p.contains(None, None)


class _FakeOSRM:
    def __init__(self):
        self.calls = []

    async def route_overview(self, points, alternatives=True):
        self.calls.append(points)
        return SimpleNamespace(data={"code": "Ok", "routes": [
            {"geometry": {"coordinates": [[lon, lat] for lat, lon in LINE]}}]})


async def test_resolve_section_and_from_to():
    sec = SimpleNamespace(id="s1", name="Douala - Bafoussam (N5)", from_=SimpleNamespace(lat=4.0, lon=9.7),
                          to=SimpleNamespace(lat=4.1, lon=9.7))
    osrm = _FakeOSRM()
    p = await pathfilter.resolve({"section_id": "s1"}, 80, [sec], osrm)
    assert p.name == "Douala - Bafoussam (N5)" and p.source == "section" and len(p.points) == 3
    p = await pathfilter.resolve({"from": {"lat": 4.0, "lon": 9.7, "label": "A"},
                                  "to": {"lat": 4.1, "lon": 9.7, "label": "B"}}, 60, [], osrm)
    assert p.name == "A - B" and p.source == "route"
    with pytest.raises(pathfilter.PathError):
        await pathfilter.resolve({"section_id": "nope"}, 60, [sec], osrm)
    p = await pathfilter.resolve({"waypoints": LINE, "name": "W"}, 60, [], None)
    assert p.source == "waypoints" and len(osrm.calls) == 2


# ── rendering ────────────────────────────────────────────────────────────────

def test_preview_keeps_whole_image():
    jpeg, w, h = pdf.preview_jpeg(_png(1920, 1080))
    assert (w, h) == (480, 270)                    # scaled, aspect preserved, nothing cropped
    jpeg, w, h = pdf.preview_jpeg(_png(600, 1200))
    assert (w, h) == (240, 480)


def test_hazards_report_on_a_path_renders_pdf_with_links():
    path = pathfilter.Path("Douala - Bafoussam (N5)", LINE, corridor_m=60)
    hazards = [_hazard(1, 4.09, 9.7002), _hazard(2, 4.02, 9.7001), _hazard(3, 4.05, 9.75),
               _hazard(4, 4.03, 9.7002, type_="parked_vehicle")]
    ctx = _ctx(types=["pothole"], path=path)
    kept = ctx.path.keep([h for h in hazards if h.type in ctx.types])
    covers = {"h1": ("d1", "minio:9000/detections/a.jpg", None), "h2": ("d2", None, None)}
    data = collectors.build_hazards(ctx, kept, covers, {"h1": _png(1920, 1080)})
    table = next(b for b in data["blocks"] if b["kind"] == "table")
    assert [r[2]["text"] for r in table["rows"]] == ["HZ-000002", "HZ-000001"]      # path order
    assert table["rows"][0][1] == "2.2"                                             # km along the path
    assert data["summary"]["items"] == 2 and data["map"]["path"] == LINE

    out = pdf.render(data, t=ctx.t, report_id="r-123456789", generated_at=NOW, generated_by="qa@example.com")
    assert out.startswith(b"%PDF") and pdf.page_count(out) >= 1
    assert b"https://console.example/detections?hazard=h1&detection=d1" in out
    assert b"/Subtype /Image" in out or b"/Subtype/Image" in out
    text = _text(out)
    assert "Detected hazards report" in text and "HZ-000001" in text and "Douala - Bafoussam (N5)" in text
    assert "Open full image" in text and "never cropped" in text and "sign-in required" in text
    assert translator("fr")("hazards_title") == "Rapport des dangers détectés"


def test_image_links_open_the_full_picture_on_the_media_host():
    """With a public media host the image link is the picture itself (no session); the code still opens the
    console. Only the public buckets, never a path climbing out of them."""
    ctx = _ctx(types=["pothole"], media_base="https://media.example/")
    hazards = [_hazard(1, 4.09, 9.7002), _hazard(2, 4.02, 9.7001), _hazard(3, 4.05, 9.7003)]
    covers = {"h1": ("d1", "minio:9000/detections/job 1/frames/a b.jpg", None),
              "h2": ("d2", None, "minio:9000/detections/j2/crop.jpg"), "h3": ("d3", None, None)}
    data = collectors.build_hazards(ctx, [(None, 0.0, h) for h in hazards], covers, {"h1": _png(640, 360)})
    table = next(b for b in data["blocks"] if b["kind"] == "table")
    cells = {r[1]["text"]: r[-1] for r in table["rows"]}
    assert cells["HZ-000001"]["link"] == "https://media.example/detections/job%201/frames/a%20b.jpg"
    assert cells["HZ-000002"]["link"] == "https://media.example/detections/j2/crop.jpg"       # crop when no frame
    assert cells["HZ-000003"]["link"] == "https://console.example/detections?hazard=h3&detection=d3"
    assert cells["HZ-000003"]["label"] == "Open in console" and cells["HZ-000001"]["label"] == "Open full image"
    assert table["rows"][0][1]["link"] == "https://console.example/detections?hazard=h1&detection=d1"
    out = pdf.render(data, t=ctx.t, report_id="r-1", generated_at=NOW, generated_by=None)
    assert b"https://media.example/detections/job%201/frames/a%20b.jpg" in out
    assert "without signing in" in _text(out)
    for bad in ("minio:9000/reports/2026/11/x.pdf", "minio:9000/datasets/a.jpg", "minio:9000/detections/../reports/x",
                "minio:9000/detections", "", None):
        assert collectors._media(ctx, bad) is None
    assert collectors._media(_ctx(), "minio:9000/detections/a.jpg") is None                    # no media host
    s = SimpleNamespace(id="s1", type="pothole", status="actif", latitude=4.05, longitude=9.7, location_name="Akwa",
                        description=None, image_url="minio:9000/signalements/s1.jpg", reported_at=NOW,
                        present_count=2, absent_count=0, uncertain=False)
    com = collectors.build_community(_ctx(report_type="community", media_base="https://media.example"),
                                     [(None, 0.0, s)], {})
    row = next(b for b in com["blocks"] if b["kind"] == "table")["rows"][0]
    assert row[-1]["link"] == "https://media.example/signalements/s1.jpg"


# ── background map ───────────────────────────────────────────────────────────

def test_view_fits_every_position_and_limits_the_tiles():
    pts = [(4.05, 9.70), (3.87, 11.52), (5.48, 10.42), (10.59, 14.32)]            # Douala … Maroua
    v = basemap.view_for(pts, 900, 540, pad=40, bottom=50)
    assert 0 < len(v.tiles()) <= basemap.MAX_TILES and 0.5 <= v.k <= 2.0
    for lat, lon in pts:
        x, y = v.xy(lat, lon)
        assert 40 - 1e-6 <= x <= 860 + 1e-6 and 40 - 1e-6 <= y <= 540 - 50 - 40 + 1e-6
    north, south = v.xy(10.59, 14.32), v.xy(3.87, 14.32)
    assert north[1] < south[1]                                                    # y grows southwards
    assert abs(v.xy(4.0, 9.0)[0] - v.xy(8.0, 9.0)[0]) < 1e-6                      # a meridian is vertical
    # the scale: 1 degree of longitude at this latitude, measured in the picture
    x0, x1 = v.xy(v.lat, 10.0)[0], v.xy(v.lat, 11.0)[0]
    assert abs((x1 - x0) * v.m_per_px - 111_320 * __import__("math").cos(__import__("math").radians(v.lat))) < 300
    # one point: street level, never past the deepest zoom; nothing to show: no view
    one = basemap.view_for([(4.05, 9.70)], 900, 540)
    assert one.zoom <= basemap.MAX_ZOOM and abs(one.xy(4.05, 9.70)[0] - 450) < 1e-6
    assert basemap.view_for([], 900, 540) is None and basemap.view_for([(None, None)], 900, 540) is None
    # the grid covers the picture
    cols, rows, left, top = v.grid()
    assert 0 <= left < 256 and 0 <= top < 256
    assert cols * 256 >= left + v.width / v.k - 1e-6 and rows * 256 >= top + v.height / v.k - 1e-6


async def test_basemap_is_built_from_tiles_and_fails_soft(monkeypatch):
    basemap.clear_cache()
    asked = []

    async def tiles(urls, provider, zoom, addresses, timeout_s=0):
        asked.append((provider, zoom, len(addresses)))
        return {a: _png(256, 256) for a in addresses}

    monkeypatch.setattr(basemap, "fetch_tiles", tiles)
    spec = {"path": LINE, "points": [(4.02, 9.7001, 1, "pothole")], "legend": [("Pothole", "pothole")]}
    bm = await basemap.build(spec, ["https://tiles.example/{z}/{x}/{y}.png"], provider="osm",
                             attribution="(c) Example", aspect=0.6, bottom_share=0.1)
    from PIL import Image
    im = Image.open(io.BytesIO(bm.jpeg))
    assert im.size == (basemap.WIDTH_PX, 540) and bm.view.width == 900 and asked[0][0] == "osm"
    r, g, b = im.getpixel((450, 200))
    assert r > 150 and g < 90 and b < 90                                         # the tiles, not the empty sheet

    async def none(urls, provider, zoom, addresses, timeout_s=0):
        return {}

    monkeypatch.setattr(basemap, "fetch_tiles", none)
    assert await basemap.build(spec, ["https://tiles.example/{z}/{x}/{y}.png"]) is None      # tile server down
    assert await basemap.build({"path": None, "points": []}, ["https://tiles.example/{z}/{x}/{y}.png"]) is None
    assert await basemap.build(spec, []) is None


def test_map_is_drawn_on_the_background_and_schematic_without():
    path = pathfilter.Path("Douala - Bafoussam (N5)", LINE, corridor_m=60)
    ctx = _ctx(types=["pothole"], path=path, t=translator("fr"))
    kept = ctx.path.keep([_hazard(1, 4.09, 9.7002), _hazard(2, 4.02, 9.7001)])
    data = collectors.build_hazards(ctx, kept, {}, {})
    plain = pdf.render(data, t=ctx.t, report_id="r-1", generated_at=NOW, generated_by=None)
    assert "Carte schématique" in _text(plain)
    view = basemap.view_for(basemap.coords_of(data["map"]), 900, int(round(900 * pdf.MAP_H_BG / pdf.CONTENT_W)),
                            bottom=900 * pdf.MAP_LEGEND_H / pdf.CONTENT_W)
    jpeg = basemap.stitch(view, {(x, y): _png(256, 256) for _, _, x, y in view.tiles()})
    data["map"]["basemap"] = basemap.Basemap(jpeg, view, "© OpenStreetMap contributors", "osm")
    out = pdf.render(data, t=ctx.t, report_id="r-1", generated_at=NOW, generated_by=None)
    text = _text(out)
    assert "Fond de carte : © OpenStreetMap contributors" in text and "schématique" not in text
    assert out.count(b"/Subtype /Image") + out.count(b"/Subtype/Image") >= 1 and len(out) > len(plain)
    # the items sit where the picture has them: the two ends of the path, inside the map
    d = pdf.map_drawing(data["map"], ctx.t)
    assert abs(d.height - pdf.MAP_H_BG) < 1e-6 and pdf.map_drawing({**data["map"], "basemap": None}, ctx.t).height == pdf.MAP_H


def test_every_report_type_builds_and_renders_even_empty():
    t = translator("fr")
    for kind, build in (("community", lambda c: collectors.build_community(c, [], {})),
                        ("historical", lambda c: collectors.build_historical(c, [])),
                        ("collision", lambda c: collectors.build_collision(c, [], []))):
        c = _ctx(report_type=kind, t=t)
        out = pdf.render(build(c), t=t, report_id="x" * 12, generated_at=NOW, generated_by=None)
        assert out.startswith(b"%PDF")
        assert "Aucune donnée" in _text(out) or kind == "collision"


def test_community_report_links_to_console_popup():
    s = SimpleNamespace(id="s1", type="nid_de_poule", status="actif", latitude=4.02, longitude=9.7,
                        location_name="Akwa", description="Gros trou", image_url="minio:9000/signalements/x.jpg",
                        reported_at=NOW, present_count=2, absent_count=0, uncertain=False)
    ctx = _ctx(report_type="community")
    data = collectors.build_community(ctx, [(None, None, s)], {"s1": _png(800, 600)})
    out = pdf.render(data, t=ctx.t, report_id="abc", generated_at=NOW, generated_by=None)
    assert b"https://console.example/signalements?report=s1" in out


# ── endpoints (SQLite + in-memory storage) ───────────────────────────────────

@pytest.fixture
async def client(monkeypatch):
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
    from app.api.deps import Principal, get_principal
    from app.core import settings_service
    from app.core.db.session import Base, get_db
    from app.core.storage import minio_service
    from app.modules.m06_hazards.models.cluster_zone import ClusterZone
    from app.modules.m06_hazards.models.hazard import Hazard
    from app.modules.m08_historical.models.historical_event import HistoricalEventRecord as E
    from app.modules.m10_collision.models.vehicle import Vehicle
    from app.modules.m11_community.models.signalement import Signalement
    from app.modules.m13_admin.models.system_setting import SystemSetting
    from app.modules.m14_reports.models.report import GeneratedReport
    from app.modules.m14_reports.routes.reports import router

    store = {}
    monkeypatch.setattr(minio_service, "upload_report", lambda data, name: store.__setitem__(name, data))
    monkeypatch.setattr(minio_service, "get_report", lambda name: store[name])
    monkeypatch.setattr(minio_service, "remove_report", lambda name: store.pop(name, None))

    async def tiles(urls, provider, zoom, addresses, timeout_s=0):               # no network in the tests
        return {a: _png(256, 256) for a in addresses}

    monkeypatch.setattr(basemap, "fetch_tiles", tiles)

    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(lambda c: Base.metadata.create_all(
            c, tables=[E.__table__, SystemSetting.__table__, GeneratedReport.__table__, Hazard.__table__,
                       Signalement.__table__, Vehicle.__table__, ClusterZone.__table__]))
    Session = async_sessionmaker(engine, expire_on_commit=False)
    now = datetime.utcnow()
    async with Session() as s:
        for i, (lat, t) in enumerate([(4.02, "HARD_BRAKING"), (4.06, "SPEEDING"), (4.30, "SPEEDING")]):
            s.add(E(source="pytest", source_event_id=f"r{i}", event_type=t, occurred_at=now - timedelta(days=1),
                    latitude=lat, longitude=9.7001, grid_cell_id="c", road_name="N5", raw={}))
        s.add(E(source="pytest", source_event_id="old", event_type="SPEEDING", occurred_at=now - timedelta(days=60),
                latitude=9.30, longitude=13.40, grid_cell_id="far", road_name="N1", raw={}))      # far from LINE
        for i, days in enumerate((2, 20, 200)):                 # potholes last seen 2, 20 and 200 days ago
            seen = now - timedelta(days=days)
            s.add(Hazard(id=f"hz{i}", number=i + 1, code=f"HZ-{i:06d}", type="pothole", status="active", latitude=4.05, radius_m=10.0,
                         longitude=9.70, first_detected_at=seen, last_detected_at=seen, last_seen_at=seen))
        await s.commit()
    settings_service.clear_cache()

    async def _db():
        async with Session() as s:
            yield s

    perms = {"reports": {"view", "add", "delete"}, "driver_behaviour": {"view"}}
    app = FastAPI()
    app.include_router(router, prefix="/reports")
    app.dependency_overrides[get_db] = _db
    app.dependency_overrides[get_principal] = lambda: Principal(kind="user", id="u1", label="qa@example.com",
                                                                permissions=perms)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
        c.perms = perms                    # a test changes the caller's rights by editing this dict
        yield c, store
    settings_service.clear_cache()
    await engine.dispose()


async def test_generate_list_download_delete(client):
    c, store = client
    body = {"report_type": "driver_behaviour", "period": "30d", "types": ["SPEEDING", "HARD_BRAKING"],
            "path": {"waypoints": LINE, "name": "Test path"}, "corridor_m": 60, "language": "en"}
    r = await c.post("/reports/", json=body)
    assert r.status_code == 201, r.text
    rep = r.json()
    assert rep["status"] == "ready" and rep["page_count"] >= 1 and rep["summary"]["items"] == 2   # 4.30 is off-path
    assert rep["filters"]["resolved_path"]["name"] == "Test path" and rep["title"].endswith("Test path")
    assert rep["methodology"]["driver_behaviour"] == "exp-1"
    assert len(store) == 1

    lst = (await c.get("/reports/")).json()
    assert lst["total"] == 1 and lst["items"][0]["id"] == rep["id"]
    d = await c.get(f"/reports/{rep['id']}/download")
    assert d.status_code == 200 and d.headers["content-type"] == "application/pdf"
    assert d.content.startswith(b"%PDF") and "attachment" in d.headers["content-disposition"]
    text = _text(d.content)
    assert "Exception patterns report" in text and "Exceptions by source / provider" in text
    assert "Driver" not in text and "Vehicle" not in text and "ranking" not in text.lower()

    assert (await c.delete(f"/reports/{rep['id']}")).status_code == 204
    assert store == {} and (await c.get(f"/reports/{rep['id']}")).status_code == 404


async def test_preview_shows_what_the_pdf_will_map_and_stores_nothing(client):
    """The preview reads through the report's own code: same items, same numbers, same path."""
    c, store = client
    body = {"report_type": "driver_behaviour", "period": "30d", "types": ["SPEEDING", "HARD_BRAKING"],
            "path": {"waypoints": LINE, "name": "Test path"}, "corridor_m": 60, "language": "en"}
    r = await c.post("/reports/preview", json=body)
    assert r.status_code == 200, r.text
    pv = r.json()
    assert pv["items"] == 2 and pv["has_map"]                                  # 4.30 is off the path
    assert pv["path"]["name"] == "Test path" and pv["path"]["corridor_m"] == 60
    assert pv["path"]["points"] == [list(x) for x in LINE] and pv["path"]["length_km"] == pytest.approx(11.1, abs=0.1)
    assert pv["shown"] == len(pv["points"]) == sum(x["count"] for x in pv["legend"])
    assert all(x["colour"].startswith("#") and x["label"] for x in pv["legend"])
    rep = (await c.post("/reports/", json=body)).json()
    assert rep["summary"] == pv["summary"]                                     # what was announced is what is built
    assert len(store) == 1 and (await c.get("/reports/")).json()["total"] == 1  # the preview stored nothing

    none = (await c.post("/reports/preview", json={"report_type": "driver_behaviour", "period": "7d",
                                                   "types": ["HARSH_CORNERING"]})).json()
    assert none["items"] == 0 and not none["has_map"] and none["points"] == [] and none["path"] is None
    assert (await c.post("/reports/preview", json={"report_type": "hazards"})).status_code == 403
    assert (await c.post("/reports/preview", json={"report_type": "driver_behaviour", "period": "5d"})).status_code == 422


async def test_history_is_paged_and_cleared(client):
    c, store = client
    for i in range(3):
        r = await c.post("/reports/", json={"report_type": "driver_behaviour", "title": f"R{i}", "language": "en"})
        assert r.status_code == 201, r.text
    page = (await c.get("/reports/?limit=2&offset=0")).json()
    last = (await c.get("/reports/?limit=2&offset=2")).json()
    assert page["total"] == last["total"] == 3 and len(page["items"]) == 2 and len(last["items"]) == 1
    assert {x["title"] for x in page["items"] + last["items"]} == {"R0", "R1", "R2"}
    assert len(store) == 3
    r = await c.delete("/reports/")
    assert r.status_code == 200 and r.json() == {"deleted": 3}
    assert store == {} and (await c.get("/reports/")).json() == {"total": 0, "items": []}
    assert (await c.delete("/reports/")).json() == {"deleted": 0}


async def test_stored_reports_follow_the_rights_on_their_module(client):
    """A report of a module the caller may not view is neither built, listed, read, downloaded nor deleted."""
    c, store = client
    c.perms["collisions"] = {"view"}
    co = (await c.post("/reports/", json={"report_type": "collision", "language": "en"})).json()
    xp = (await c.post("/reports/", json={"report_type": "driver_behaviour", "language": "en"})).json()
    assert co["status"] == xp["status"] == "ready"
    assert (await c.get("/reports/")).json()["total"] == 2 and len(store) == 2
    by = {x["key"]: x for x in (await c.get("/reports/types")).json()}
    assert by["collision"]["allowed"] and by["collision"]["total"] == 0
    assert not by["hazards"]["allowed"] and by["hazards"]["types"] == [] and by["hazards"]["total"] is None

    del c.perms["collisions"]                                         # the right on collisions is taken away
    by = {x["key"]: x for x in (await c.get("/reports/types")).json()}
    assert not by["collision"]["allowed"] and by["collision"]["total"] is None
    assert by["driver_behaviour"]["allowed"] and by["driver_behaviour"]["total"] == 4
    lst = (await c.get("/reports/")).json()
    assert lst["total"] == 1 and [x["id"] for x in lst["items"]] == [xp["id"]]
    assert (await c.get("/reports/?report_type=collision")).json() == {"total": 0, "items": []}
    for call in (c.get(f"/reports/{co['id']}"), c.get(f"/reports/{co['id']}/download"), c.delete(f"/reports/{co['id']}")):
        assert (await call).status_code == 404
    assert (await c.post("/reports/", json={"report_type": "collision"})).status_code == 403
    assert (await c.post("/reports/preview", json={"report_type": "collision"})).status_code == 403
    assert (await c.get("/reports/options")).json()["towns"] == []    # no right on hazards or community reports
    assert (await c.delete("/reports/")).json() == {"deleted": 1}      # clears what the caller sees, no more
    assert len(store) == 1

    c.perms["collisions"] = {"view"}                                   # the other report is still there
    assert (await c.get(f"/reports/{co['id']}/download")).status_code == 200
    assert (await c.get("/reports/")).json()["total"] == 1


async def test_type_counts_follow_the_period(client):
    """What the form announces next to each type is what the PDF will list for that period."""
    c, _ = client
    c.perms.update(detections={"view"}, historical={"view"})          # counts are shown only with the right

    async def counts(query=""):
        r = await c.get("/reports/types" + query)
        assert r.status_code == 200, r.text
        by = {x["key"]: x for x in r.json()}
        return (by["hazards"]["total"], {o["value"]: o["count"] for o in by["hazards"]["types"]}["pothole"],
                by["driver_behaviour"]["total"], {o["value"]: o["count"] for o in by["historical"]["types"]}["SPEEDING"])

    assert await counts() == (3, 3, 4, 3) and await counts("?period=all") == (3, 3, 4, 3)
    assert await counts("?period=30d") == (2, 2, 3, 2)
    assert await counts("?period=7d") == (1, 1, 3, 2)
    day = lambda n: (datetime.utcnow() - timedelta(days=n)).date().isoformat()          # noqa: E731
    assert await counts(f"?date_from={day(70)}&date_to={day(10)}") == (1, 1, 1, 1)       # custom dates win
    assert (await c.get("/reports/types?period=5d")).status_code == 422


async def test_generate_needs_the_data_module_right(client):
    c, _ = client
    r = await c.post("/reports/", json={"report_type": "hazards"})
    assert r.status_code == 403
    r = await c.post("/reports/", json={"report_type": "driver_behaviour", "period": "5d"})
    assert r.status_code == 422
    r = await c.post("/reports/", json={"report_type": "driver_behaviour", "path": {"section_id": "nope"}})
    assert r.status_code == 422
