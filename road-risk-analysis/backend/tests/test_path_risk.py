"""Risk along a path, section by section (app/modules/m08_historical/path_risk.py)."""
from datetime import datetime
from types import SimpleNamespace

from app.modules.m08_historical import path_risk as P
from app.modules.m08_historical.grid import grid_cell_id
from app.modules.m09_exception_patterns.settings import ExceptionPatternSettings

NOW = datetime(2026, 10, 30, 12, 0)
CFG = ExceptionPatternSettings()
CELL = 150.0
# A straight ~5.56 km path going north (0.05° of latitude).
PATH = [(4.00, 9.70), (4.05, 9.70)]


def _index(corridor=60.0):
    return P.PathIndex(PATH, corridor, CELL)


def _event(lat, lon=9.70, typ="HARD_BRAKING", severity="high"):
    return SimpleNamespace(event_type=typ, severity=severity, occurred_at=NOW, latitude=lat, longitude=lon,
                           speed_mps=None, speed_limit_mps=None, grid_cell_id=grid_cell_id(lat, lon, CELL))


def _located(index, rows):
    out = []
    for r in rows:
        m = index.locate(r.latitude, r.longitude)
        if m is not None:
            out.append(P.Located(m, r))
    return out


def test_level_grid_matches_arr():
    assert [P.level_of(s) for s in (0, 0.249, 0.25, 0.499, 0.5, 0.749, 0.75, 1)] == [1, 1, 2, 2, 3, 3, 4, 4]


def test_locate_places_points_along_and_rejects_far_ones():
    idx = _index()
    assert abs(idx.locate(4.01, 9.70) - 1113.2) < 5          # 0.01° north of the start
    assert idx.locate(4.01, 9.7004) is not None              # ~44 m aside: inside the 60 m corridor
    assert idx.locate(4.01, 9.7010) is None                  # ~111 m aside: outside


def test_empty_path_is_level_1_without_data():
    idx = _index()
    out = P.score_path(idx, [], [], CFG, NOW)
    assert out["level"] == 1 and out["score"] == 0 and out["events"] == 0
    assert out["arr_score"] == 0.25 and out["arr_level"] == 2          # the ARR formula's floor
    assert len(out["sections"]) == 1 and out["sections"][0]["has_data"] is False
    assert out["km_without_data"] == out["length_km"]


def test_black_spot_raises_its_section_and_path_score_is_km_weighted():
    idx = _index()
    # 4 high-severity hard brakings in one 150 m cell, ~2.2 km along: 4 × 1.5 × 2 = 12 points → 60 %.
    rows = [_event(4.02)] * 4
    out = P.score_path(idx, _located(idx, rows), [], CFG, NOW)
    hot = [s for s in out["sections"] if s["level"] == 3]
    assert len(hot) == 1 and hot[0]["black_spots"] == 1 and hot[0]["events"] == 4
    assert hot[0]["from_km"] <= 2.23 <= hot[0]["to_km"]
    assert out["black_spots"] == 1 and out["hotspots"][0]["events"] == 4
    expected = sum(s["level"] * s["length_km"] for s in out["sections"]) / (4 * out["length_km"])
    assert abs(out["arr_score"] - expected) < 1e-3
    assert 0 < out["score"] < 0.6
    # The stretches before and after have no data and stay separate sections.
    assert [s["has_data"] for s in out["sections"]] == [False, True, False]


def test_hazards_count_and_are_listed_with_their_km():
    idx = _index()
    hz = [P.Located(idx.locate(4.03, 9.70), ("pothole", "HZ-000001", 4.03, 9.70))]
    out = P.score_path(idx, [], hz, CFG, NOW)
    assert out["hazards"] == 1 and out["hazard_list"][0]["km"] > 3
    sec = [s for s in out["sections"] if s["hazards"]][0]
    assert sec["hazards"] == {"pothole": 1} and sec["has_data"] is True


def test_dense_section_without_a_black_spot_is_still_risky():
    idx = _index()
    # 30 speeding events spread over the first km (one per ~37 m), unknown severity: 30 points per km.
    rows = [_event(4.0 + i * 0.009 / 30, typ="SPEEDING", severity=None) for i in range(30)]
    out = P.score_path(idx, _located(idx, rows), [], CFG, NOW)
    first = out["sections"][0]
    assert first["density_score"] == 1.0 and first["level"] == 4


def test_sections_carry_their_geometry():
    idx = _index()
    out = P.score_path(idx, _located(idx, [_event(4.02)] * 4), [], CFG, NOW)
    for s in out["sections"]:
        assert len(s["geometry"]) >= 2
    assert out["sections"][0]["geometry"][0] == PATH[0]
    assert out["sections"][-1]["geometry"][-1] == PATH[-1]


# ── endpoint (SQLite) ────────────────────────────────────────────────────────

async def test_path_endpoint_combines_exceptions_and_hazards():
    import httpx
    from fastapi import FastAPI
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
    from app.core import settings_service
    from app.core.db.session import Base, get_db
    from app.modules.m06_hazards.models.hazard import Hazard
    from app.modules.m08_historical.models.historical_event import HistoricalEventRecord as E
    from app.modules.m08_historical.routes.historical import router
    from app.modules.m13_admin.models.system_setting import SystemSetting
    from app.modules.m03_maps import place_names

    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    tables = [E.__table__, SystemSetting.__table__, Hazard.__table__, place_names.PlaceName.__table__]
    async with engine.begin() as conn:
        await conn.run_sync(lambda c: Base.metadata.create_all(c, tables=tables))
    Session = async_sessionmaker(engine, expire_on_commit=False)
    now = datetime.utcnow()
    async with Session() as s:
        for i in range(4):          # a black spot ~2.2 km along
            s.add(E(source="t", source_event_id=f"b{i}", event_type="HARD_BRAKING", occurred_at=now,
                    latitude=4.02, longitude=9.70, severity="high", grid_cell_id=grid_cell_id(4.02, 9.70, CELL),
                    raw={}))
        s.add(E(source="t", source_event_id="far", event_type="ACCIDENT", occurred_at=now,       # 1 km aside
                latitude=4.02, longitude=9.709, grid_cell_id=grid_cell_id(4.02, 9.709, CELL), raw={}))
        s.add(Hazard(number=1, code="HZ-000001", type="pothole", status="active", latitude=4.03, longitude=9.70,
                     radius_m=10))
        s.add(Hazard(number=2, code="CL-000002", type="pothole", status="candidate", latitude=4.04, longitude=9.70,
                     radius_m=10))   # not validated: ignored
        await s.commit()
    settings_service.clear_cache()

    async def _db():
        async with Session() as s:
            yield s

    app = FastAPI()
    app.include_router(router, prefix="/historical")
    app.dependency_overrides[get_db] = _db
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
        r = await c.post("/historical/risk/path", json={"waypoints": PATH})
        assert r.status_code == 200, r.text
        d = r.json()
        assert d["events"] == 4 and d["hazards"] == 1 and d["black_spots"] == 1
        assert d["hazard_list"][0]["code"] == "HZ-000001"
        assert max(s["level"] for s in d["sections"]) == 3 and d["arr_level"] >= 2
        assert abs(d["hotspots"][0]["km"] - 2.23) < 0.2
        assert (await c.post("/historical/risk/path", json={"waypoints": [PATH[0]]})).status_code == 422
    settings_service.clear_cache()
    await engine.dispose()


def test_path_risk_is_a_read_for_permissions():
    """POST /historical/risk/path only reads: a read-only account (historical:view) may call it, and the mobile app's key too."""
    from app.main import app
    app.openapi_schema = None
    op = app.openapi()["paths"]["/historical/risk/path"]["post"]
    assert op["x-permission"] == "historical:view" and op["x-api-key"] is True


def test_exception_zones_count_and_worst_severity_per_cell():
    idx = _index()
    rows = [_event(4.0101, severity="low"), _event(4.0102, severity="high"), _event(4.0103, severity="medium"),
            _event(4.03, typ="SPEEDING", severity="medium")]
    out = P.score_path(idx, _located(idx, rows), [], CFG, NOW)
    zones = out["zones"]
    assert [z["events"] for z in zones] == [3, 1]                     # same cell → one zone, by km
    first = zones[0]
    assert first["severity"] == "high" and first["by_severity"] == {"low": 1, "high": 1, "medium": 1}
    assert first["by_type"] == {"HARD_BRAKING": 3}
    assert first["to_km"] - first["from_km"] >= 0.149                # drawn at least one cell long
    assert len(first["geometry"]) >= 2
    assert zones[1]["severity"] == "medium"
    sec = out["sections"]
    assert sum(sum(s["events_by_severity"].values()) for s in sec) == 4
