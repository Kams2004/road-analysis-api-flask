"""ARR module (app/modules/m15_road_risk): scoring as in the specification's examples, bends, sections,
black spots — synthetic routes, no database."""
import math

import pytest

from app.modules.m15_road_risk import analysis as A
from app.modules.m15_road_risk import criteria as K
from app.modules.m15_road_risk import geometry as G

R = 6_371_000.0


def _walk(start, legs):
    """A polyline from `start` (lat, lon) following legs of ("S", metres) straight or
    ("L"/"R", radius, degrees) arcs, points every 5 m; heading starts north-east."""
    lat, lon = start
    h = math.radians(60)
    pts = [(lat, lon)]

    def step(d):
        nonlocal lat, lon
        lat += math.degrees(d * math.cos(h) / R)
        lon += math.degrees(d * math.sin(h) / (R * math.cos(math.radians(lat))))
        pts.append((lat, lon))

    for leg in legs:
        if leg[0] == "S":
            for _ in range(int(leg[1] / 5)):
                step(5)
        else:
            r, deg = leg[1], leg[2]
            n = max(1, int(r * math.radians(deg) / 5))
            dh = math.radians(deg) / n * (1 if leg[0] == "R" else -1)
            for _ in range(n):
                h += dh / 2
                step(r * abs(dh))
                h += dh / 2
    return pts


def test_route_score_annex4_example():
    # annex 4: 9 sections, 262 km → 546 / 1048 = 52 % → level 3
    km = [12, 42, 57, 17, 22, 7, 18, 78, 9]
    lv = [3, 2, 2, 4, 3, 4, 2, 1, 4]
    r = K.route_score([{"level": l, "length_km": k} for l, k in zip(lv, km)])
    assert r["weighted"] == 546 and r["max"] == 1048
    assert round(r["pct"], 2) == 0.52 and r["level"] == 3


def test_section_score_annex3_style():
    vals = {"road_type": "motorway", "bends": "winding", "slope": "gt10", "signs": "absent", "bridge": None}
    s = K.section_score(vals)
    assert (s["total"], s["max"]) == (1 + 2 + 4 + 2, 3 + 2 + 4 + 2)       # bridge empty: out of both sums
    assert s["level"] == K.level_of(9 / 11) == 4
    assert K.level_of(0.64) == 3 and K.level_of(0.2499) == 1 and K.level_of(0.25) == 2


def test_every_criterion_scores_worst_highest():
    for c in K.CRITERIA:
        assert c.score(c.options[0].code) == c.max and c.score(c.options[-1].code) == 1
        assert c.status in K.STATUSES and c.category in K.CATEGORIES


def test_bends_radius_direction_and_sharpness():
    pts = _walk((4.0, 9.7), [("S", 500), ("R", 50, 90), ("S", 500), ("L", 300, 30), ("S", 500)])
    bends = G.find_bends(pts)
    assert len(bends) == 2
    a, b = bends
    assert a.direction == "right" and 75 <= abs(a.deflection_deg) <= 100 and a.radius_m < 80 and a.sharp
    assert b.direction == "left" and b.radius_m > 200 and not b.sharp


def test_junction_turn_is_not_a_bend():
    pts = _walk((4.0, 9.7), [("S", 500), ("R", 20, 90), ("S", 500)])
    assert len(G.find_bends(pts)) == 1
    assert G.find_bends(pts, junction_turns_m=[515]) == []


def test_series_of_alternating_bends():
    legs = [("S", 400)] + [("L" if i % 2 else "R", 120, 50) for i in range(4)] + [("S", 400)]
    s = G.find_series(G.find_bends(_walk((4.0, 9.7), legs)))
    assert len(s) == 1 and len(s[0].bends) == 4


def test_analyse_without_osm_sections_spots_and_values():
    legs = [("S", 4000), ("R", 45, 100), ("S", 3000)] + [("L" if i % 2 else "R", 120, 50) for i in range(4)] + [("S", 3000)]
    pts = _walk((4.0, 9.7), legs)
    pothole_m = 9000.0
    items = [A.Point(pothole_m + d, 4.0, 9.7, "pothole") for d in (0, 40, 90)]
    r = A.analyse(A.Inputs(points=pts, items=items, filmed_m=[(0, 20_000)]))
    labels = [s["label"] for s in r["black_spots"]]
    assert "Virage dangereux et très aigu" in labels
    assert any(l.startswith("Succession de virages") for l in labels)
    # potholes alone are not "a strongly degraded road": that needs a degraded surface detected there
    pot = next(s for s in r["black_spots"] if "potholes" in s["kinds"])
    assert pot["label"] == "Nids de poule rapprochés" and pot["source"] == "detections"
    assert r["counts"]["sharp_bends"] >= 1 and r["counts"]["bend_series"] == 1
    assert sum(s["length_km"] for s in r["sections"]) == pytest.approx(r["length_km"], abs=0.05)
    sec = r["sections"][0]
    assert sec["values"]["bends"]["auto"] in ("winding", "straight")
    assert sec["values"]["surface_condition"]["auto"] is not None        # filmed
    assert sec["values"]["road_type"]["auto"] is None                    # no OSM extract: left empty
    assert r["route_score"]["level"] in (1, 2, 3, 4)
    assert "Itinéraire de" in r["observation"]


def test_analyst_values_cuts_and_hidden_spots_override():
    pts = _walk((4.0, 9.7), [("S", 3000), ("R", 45, 100), ("S", 3000)])
    base = A.analyse(A.Inputs(points=pts))
    spot = base["black_spots"][0]["id"]
    r = A.analyse(A.Inputs(points=pts, cuts_km=[2.0], values={"0.00": {"road_type": {"value": "motorway", "note": "n"}}},
                           spot_notes={spot: {"hidden": True}}))
    assert [s["from_km"] for s in r["sections"]] == [0.0, 2.0]
    v = r["sections"][0]["values"]["road_type"]
    assert v["value"] == "motorway" and v["overridden"] and v["note"] == "n"
    assert r["counts"]["black_spots"] == base["counts"]["black_spots"] - 1


def test_bridge_after_bend_rule():
    from app.modules.m15_road_risk.osm_index import Feature
    bend = G.Bend(900, 1000, 950, 70, 90, 80, (4.0, 9.7))
    feats = {"bridge": [Feature("bridge", 1080, 4.0, 9.71, end_m=1120, info={"lanes": 1})]}
    units = [A.Unit(0, 2000)]
    spots = A.black_spots([bend], [], feats, [], units, lambda m: (4.0, 9.7))
    labels = " ".join(s["label"] for s in spots)
    assert "pont immédiatement à la sortie d'un virage" in labels.lower() and "pont à voie unique" in labels.lower()


def _osm(tmp_path, ways):
    """A small extract: {id: (highway, bridge, [(lat, lon), …])}."""
    import sqlite3

    from app.modules.m15_road_risk import osm_extract as X
    from app.modules.m15_road_risk.osm_index import OsmIndex
    path = str(tmp_path / "osm.sqlite")
    db = sqlite3.connect(path)
    db.executescript(X.SCHEMA)
    for wid, (hw, bridge, pts) in ways.items():
        db.execute("INSERT INTO ways (id, highway, rank, bridge, tunnel, roundabout, width) VALUES (?,?,?,?,0,0,2293.9)",
                   (wid, hw, X.ROAD_RANK[hw], bridge))
        for (a, b), (c, d) in zip(pts, pts[1:]):
            db.execute("INSERT INTO segs VALUES (?,?,?,?,?,?)", (X.cell_of((a + c) / 2, (b + d) / 2), wid, a, b, c, d))
    db.commit()
    db.close()
    return OsmIndex(path)


def test_an_interchange_is_not_a_bridge_after_a_bend(tmp_path):
    from app.modules.m15_road_risk.osm_index import RouteLine, is_flyover
    # an east–west road along latitude 4.0: five bridges of ≈ 55 m, one of ≈ 330 m
    road = lambda a, b: [(4.0, a), (4.0, b)]
    under = lambda lon: [(3.9990, lon), (4.0010, lon)]
    osm = _osm(tmp_path, {
        1: ("primary", 1, road(9.7000, 9.7005)),              # over a river: nothing drawn under it
        2: ("primary", 1, road(9.7100, 9.7105)), 12: ("secondary", 0, under(9.71025)),      # over a road
        3: ("primary_link", 1, road(9.7200, 9.7205)),         # a ramp
        4: ("primary", 1, road(9.7300, 9.7305)), 14: ("track", 0, under(9.73025)),          # over a field track
        5: ("primary", 1, road(9.7400, 9.7430)), 15: ("secondary", 0, under(9.7402)),       # a long river bridge, a road on the bank
        6: ("primary", 1, road(9.7500, 9.7505)), 16: ("secondary", 0, [(4.0, 9.7505), (4.0010, 9.7505)]),   # a junction at its end
    })
    line = RouteLine([(4.0, 9.699), (4.0, 9.752)], 10.0)
    found = osm.structures(line, {1, 2, 3, 4, 5, 6})
    assert [(f.info["way"], is_flyover(f)) for f in found] == [(1, False), (2, True), (3, True), (4, False), (5, False), (6, False)]
    assert all(f.info["width"] is None for f in found)                       # 2,293.9 m wide: a typing error
    assert osm.flyover_at(4.0, 9.7102) and osm.flyover_at(4.0, 9.7202)
    assert not osm.flyover_at(4.0, 9.7002) and not osm.flyover_at(4.0, 9.7415) and not osm.flyover_at(4.0, 9.7050)

    def kinds(way, observed=()):
        f = next(x for x in found if x.info["way"] == way)
        bend = G.Bend(f.along_m - 180, f.along_m - 60, f.along_m - 120, 70, 90, 80, (4.0, 9.7))
        spots = A.black_spots([bend], [], {"bridge": [f]}, [], [A.Unit(0, 9000)], lambda m: (4.0, 9.7), observed)
        return [k for s in spots for k in s["kinds"]]

    def place(way, status):
        m = next(x for x in found if x.info["way"] == way).along_m
        return {"id": "p", "kind": "bridge_after_bend", "status": status, "along_m": m, "from_m": m - 100, "to_m": m,
                "lat": 4.0, "lon": 9.7, "start": (4.0, 9.7), "end": (4.0, 9.7), "stats": {}, "frames": [], "passes": 1}
    assert "bridge_after_bend" in kinds(1) and "bridge_after_bend" not in kinds(2) and "bridge_after_bend" not in kinds(3)
    # places already seen on the videos follow the rule too, unless a person confirmed them
    assert "bridge_after_bend" not in kinds(2, [place(2, "candidate")])
    assert "bridge_after_bend" in kinds(2, [place(2, "confirmed")])
    osm.close()


# ── endpoints (SQLite, OSRM and the OSM extract replaced) ───────────────────────────────────

@pytest.fixture
async def api(monkeypatch):
    import httpx
    from fastapi import FastAPI
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from app.api.deps import Principal, get_principal
    from app.core import settings_service
    from app.core.db.session import Base, get_db
    from app.modules.m06_hazards.models.detection import Detection
    from app.modules.m06_hazards.models.hazard import Hazard
    from app.modules.m07_ingestion.models.job import Job
    from app.modules.m07_ingestion.models.job_track_point import JobTrackPoint
    from app.modules.m08_historical.models.historical_event import HistoricalEventRecord
    from app.modules.m11_community.models.signalement import Signalement, SignalementType
    from app.modules.m13_admin.models.system_setting import SystemSetting
    from app.modules.m15_road_risk import service as S
    from app.modules.m15_road_risk.models.arr import ArrAnalysis, ArrGoogleLine, ArrPreliminary, ArrRoute
    from app.modules.m15_road_risk.models.road import RoadEvent, RoadLocation, RoadRun
    from app.modules.m15_road_risk.routes.road_risk import router

    line = _walk((4.0, 9.7), [("S", 4000), ("R", 45, 100), ("S", 3000)] +
                 [("L" if i % 2 else "R", 120, 50) for i in range(4)] + [("S", 3000)])

    async def fake_route(stops):
        return line, []
    monkeypatch.setattr(S, "osrm_route", fake_route)
    monkeypatch.setattr(S, "osm_index", lambda: None)

    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    tables = [t.__table__ for t in (ArrRoute, ArrAnalysis, ArrGoogleLine, ArrPreliminary, Hazard, Signalement, Job, Detection,
                                    JobTrackPoint, HistoricalEventRecord, SystemSetting, RoadRun, RoadLocation, RoadEvent)]
    async with engine.begin() as conn:
        await conn.run_sync(lambda c: Base.metadata.create_all(c, tables=tables))
    Session = async_sessionmaker(engine, expire_on_commit=False)
    async with Session() as s:
        la, lo = line[len(line) // 3]
        s.add(Signalement(type=SignalementType.accident, latitude=la, longitude=lo, description="Camion renversé"))
        await s.commit()
    settings_service.clear_cache()

    async def _db():
        async with Session() as s:
            yield s

    app = FastAPI()
    app.include_router(router, prefix="/road-risk")
    app.dependency_overrides[get_db] = _db
    app.dependency_overrides[get_principal] = lambda: Principal(kind="user", id="u1", label="qa@example.com",
                                                                permissions={"road_risk": {"view", "add", "edit"}})
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
        yield c, line
    settings_service.clear_cache()
    await engine.dispose()


async def test_routes_seeded_compute_edit_and_roadbook(api):
    c, line = api
    routes = (await c.get("/road-risk/routes")).json()["routes"]
    assert len(routes) == 19 and routes[0]["stops"][0]["label"].startswith("Douala")
    assert len((await c.get("/road-risk/routes")).json()["routes"]) == 19          # seeded once

    r = await c.post("/road-risk/routes", json={"name": "Test", "stops": [
        {"label": "A", "lat": line[0][0], "lon": line[0][1]}, {"label": "B", "lat": line[-1][0], "lon": line[-1][1]}]})
    assert r.status_code == 201, r.text
    rid = r.json()["id"]
    assert (await c.get(f"/road-risk/routes/{rid}/analysis")).json()["result"] is None
    assert (await c.get(f"/road-risk/routes/{rid}/roadbook.pdf")).status_code == 409

    res = (await c.post(f"/road-risk/routes/{rid}/analysis/compute")).json()["result"]
    labels = [s["label"] for s in res["black_spots"]]
    assert "Point d'accident" in " ".join(labels) and any("Virage dangereux" in l for l in labels)
    sec = res["sections"][0]
    assert res["route_score"]["provisional"] is True

    # analyst value → rescored at once, kept on recompute
    p = await c.patch(f"/road-risk/routes/{rid}/analysis", json={"values": {sec["key"]: {
        "road_type": {"value": "motorway", "note": "relevé"}}}})
    v = p.json()["result"]["sections"][0]["values"]["road_type"]
    assert v["value"] == "motorway" and v["overridden"] and v["note"] == "relevé"
    bad = await c.patch(f"/road-risk/routes/{rid}/analysis", json={"values": {sec["key"]: {"road_type": {"value": "x"}}}})
    assert bad.status_code == 422
    spot = res["black_spots"][0]["id"]
    p = await c.patch(f"/road-risk/routes/{rid}/analysis", json={"spot_notes": {spot: {"hidden": True, "note": "faux"}}})
    assert p.json()["result"]["counts"]["black_spots"] == res["counts"]["black_spots"] - 1
    res2 = (await c.post(f"/road-risk/routes/{rid}/analysis/compute")).json()["result"]
    assert res2["sections"][0]["values"]["road_type"]["value"] == "motorway"

    # analyst's section cuts → recomputed
    p = await c.patch(f"/road-risk/routes/{rid}/analysis", json={"cuts_km": [5]})
    assert [s["from_km"] for s in p.json()["result"]["sections"]] == [0.0, 5.0]

    # the analyst's own segment (A′ → B′), placed on the map — against the direction of travel on purpose
    secs = p.json()["result"]["sections"]
    g0, g1 = secs[0]["geometry"], secs[1]["geometry"]
    a_pt, b_pt = g0[len(g0) // 2], g1[len(g1) // 2]
    seg = {"name": "Traversée", "from": {"label": "B′", "lat": b_pt[0], "lon": b_pt[1]},
           "to": {"label": "A′", "lat": a_pt[0], "lon": a_pt[1]}}
    p = await c.patch(f"/road-risk/routes/{rid}/analysis", json={"segments": [seg]})
    assert p.status_code == 200, p.text
    out = p.json()["segments"]
    assert len(out) == 1 and out[0]["from"]["label"] == "A′" and out[0]["from"]["km"] < out[0]["to"]["km"]
    s0 = out[0]
    assert [x["index"] for x in s0["sections"]] == [1, 2]                     # covers the end of 1, the start of 2
    assert abs(sum(x["overlap_km"] for x in s0["sections"]) - s0["length_km"]) < 0.05
    # its risk level: its own annex 3 grid, from what lies inside it (as a section)
    assert s0["score"]["method"] == "grid" and s0["grid"] and s0["score"]["grid_total"] > 0
    assert s0["score"]["level"] in (1, 2, 3, 4) and 0 <= s0["score"]["pct"] <= 1
    assert s0["score"]["survey_section"] in (1, 2)
    # … and, beside it, the annex 4 formula on the km of the sections it covers
    lv = [x for x in s0["sections"] if x["level"]]
    assert lv
    exp = sum(x["level"] * x["overlap_km"] for x in lv) / (4 * sum(x["overlap_km"] for x in lv))
    assert abs(s0["by_sections"]["pct"] - exp) < 0.01
    # a field-survey value of its main section applies to it at once (no recomputation needed)
    key = next(x["key"] for x in s0["sections"] if x["index"] == s0["score"]["survey_section"])
    p = await c.patch(f"/road-risk/routes/{rid}/analysis", json={"values": {key: {"lighting": {"value": "full"}}}})
    g = p.json()["segments"][0]["grid"]["lighting"]
    assert g["value"] == "full" and g["overridden"] is True
    assert set(s0["counts"]) >= {"potholes", "accidents", "black_spots", "fleet_events", "observed_bends"}
    assert len(s0["geometry"]) >= 3
    # kept, and placed again, when the route is recomputed
    again = (await c.post(f"/road-risk/routes/{rid}/analysis/compute")).json()["segments"]
    assert again[0]["id"] == s0["id"] and abs(again[0]["length_km"] - s0["length_km"]) < 0.05
    far = await c.patch(f"/road-risk/routes/{rid}/analysis", json={"segments": [
        {"from": {"lat": a_pt[0], "lon": a_pt[1]}, "to": {"lat": a_pt[0] + 1.0, "lon": a_pt[1]}}]})
    assert far.status_code == 422 and "route" in far.text
    # overview map: every route's road
    # the route builder: the road through the stops being drawn, leg by leg (nothing saved)
    async def fake_osrm(url):
        coords = [[lo, la] for la, lo in line]
        return {"code": "Ok", "routes": [{"distance": 12400.0, "duration": 900.0, "geometry": {"coordinates": coords},
                                          "legs": [{"distance": 5000.0, "duration": 360.0}, {"distance": 7400.0, "duration": 540.0}]}]}
    import app.modules.m15_road_risk.service as SV
    orig = SV._osrm_json
    SV._osrm_json = fake_osrm
    try:
        pv = (await c.post("/road-risk/routes/preview", json={"stops": [
            {"lat": line[0][0], "lon": line[0][1]}, {"lat": line[100][0], "lon": line[100][1]},
            {"lat": line[-1][0], "lon": line[-1][1]}]})).json()
    finally:
        SV._osrm_json = orig
    assert pv["length_km"] == 12.4 and pv["duration_min"] == 15 and [l["km"] for l in pv["legs"]] == [5.0, 7.4]
    assert len(pv["line"]) >= 2
    assert (await c.post("/road-risk/routes/preview", json={"stops": [{"lat": 4, "lon": 9.7}]})).status_code == 422
    gj = (await c.get("/road-risk/routes/geometry")).json()
    assert "triangle" in gj                                                  # the national triangle (main axes)
    geo = gj["routes"]
    mine = next(x for x in geo if x["id"] == rid)
    assert len(geo) == 20 and mine["computed"] and len(mine["line"]) >= 2

    pdf = await c.get(f"/road-risk/routes/{rid}/roadbook.pdf")
    assert pdf.status_code == 200 and pdf.content.startswith(b"%PDF")
    # a section with dozens of black spots: taller than a page, the road-book must still build
    many = [{"km": 0.2 + i * 0.05, "label": f"Point {i} : virage dangereux et très aigu, accotement fortement dégradé",
             "categories": ["infrastructure", "users"]} for i in range(80)]
    assert (await c.patch(f"/road-risk/routes/{rid}/analysis", json={"manual_spots": many})).status_code == 200
    pdf = await c.get(f"/road-risk/routes/{rid}/roadbook.pdf")
    assert pdf.status_code == 200 and pdf.content.startswith(b"%PDF"), pdf.text[:300]
    assert (await c.patch(f"/road-risk/routes/{rid}/analysis", json={"manual_spots": []})).status_code == 200
    xl = await c.get(f"/road-risk/routes/{rid}/roadbook.xlsx")
    assert xl.status_code == 200 and xl.content[:2] == b"PK"
    import io
    from openpyxl import load_workbook
    wb = load_workbook(io.BytesIO(xl.content))
    assert "Segments" in wb.sheetnames and wb["Segments"].max_row == 2       # header + the segment
    # live map: every segment of every route, with its route
    allseg = (await c.get("/road-risk/segments")).json()["segments"]
    assert len(allseg) == 1 and allseg[0]["route_id"] == rid and allseg[0]["score"]["level"] and "grid" not in allseg[0]
    rev = await c.post(f"/road-risk/routes/{rid}/analysis/compute", params={"direction": "reverse"})
    assert rev.json()["direction"] == "reverse"


async def test_preliminary_analysis(api):
    c, _ = api
    from app.modules.m15_road_risk import preliminary as PR
    vals = {k: 4 for k, *_ in PR.DATA[:6]} | {k: 1 for k, *_ in PR.DATA[6:]}
    r = (await c.put("/road-risk/preliminary", json={"entity": "TOTAL Cameroun", "values": vals})).json()
    assert r["score"]["total"] == 30 and r["score"]["level"] == "C"                  # 30 / 48 = 62.5 % ≥ 60 %
    vals = {k: 2 for k, *_ in PR.DATA[:6]} | {k: 4 for k, *_ in PR.DATA[6:9]} | {k: 1 for k, *_ in PR.DATA[9:]}
    r = (await c.put("/road-risk/preliminary", json={"values": vals})).json()
    assert r["score"]["total"] == 27 and r["score"]["level"] == "B"                  # 56 %
    r = (await c.put("/road-risk/preliminary", json={"values": {"bus": 2}})).json()
    assert r["score"]["level"] is None and r["score"]["rated"] == 1                  # not all rated: no level
    assert (await c.put("/road-risk/preliminary", json={"values": {"bus": 3}})).status_code == 422


def test_video_places_become_black_spots_and_rejections_hide_map_spots():
    pts = _walk((4.0, 9.7), [("S", 3000), ("R", 45, 100), ("S", 3000)])
    base = A.analyse(A.Inputs(points=pts))
    sharp = next(s for s in base["black_spots"] if "sharp_bend" in s["kinds"])
    place = {"id": "p1", "kind": "bend", "status": "candidate", "along_m": sharp["along_m"] + 20,
             "from_m": sharp["along_m"] - 40, "to_m": sharp["along_m"] + 60, "lat": sharp["latitude"],
             "lon": sharp["longitude"], "start": (4.0, 9.7), "end": (4.001, 9.701), "passes": 3, "jobs": 2,
             "stats": {"sharp": True, "direction": "right", "deflection_deg": 98, "radius_m": 44, "entry_kmh": 52,
                       "min_kmh": 31, "lateral_g": 0.17},
             "frames": [{"role": "approach", "url": "minio:9000/detections/j/road/a.jpg", "s": 10}], "note": None}
    r = A.analyse(A.Inputs(points=pts, observed=[place],
                           views=[{"along_m": 3000.0, "url": "minio:9000/detections/j/road/v.jpg", "at": None}]))
    spot = next(s for s in r["black_spots"] if "sharp_bend" in s["kinds"])
    assert spot["source"] == "video+map" and spot["passes"] == 3 and spot["photo"]["source"] == "video"
    assert "Observé sur 3 passage(s) vidéo" in " ".join(spot["evidence"]) and spot["interval"]["from_km"] < spot["interval"]["to_km"]
    assert r["sections"][0]["photo"]["image_url"].endswith("v.jpg")
    r = A.analyse(A.Inputs(points=pts, observed=[{**place, "status": "rejected"}]))
    assert not any("sharp_bend" in s["kinds"] for s in r["black_spots"])


def test_overview_line_keeps_the_bends():
    from app.modules.m15_road_risk import service as S
    # a straight 2 km run, then a right-angle bend: the straight keeps its ends, the bend its corner
    straight = [(4.0 + i * 0.0009, 9.7) for i in range(20)]
    bend = [(straight[-1][0], 9.7 + i * 0.0009) for i in range(1, 20)]
    out = S._thin(straight + bend)
    assert out[0] == [4.0, 9.7] and len(out) == 3                   # start, corner, end
    assert out[1] == [round(straight[-1][0], 5), 9.7]
    # a gentle curve keeps points so the line never leaves the road by more than the tolerance
    import math
    arc = [(4.0 + 0.01 * math.sin(a / 100), 9.7 + 0.01 * (1 - math.cos(a / 100))) for a in range(0, 157)]
    kept = S._thin(arc)
    assert 3 < len(kept) < len(arc)


def test_degraded_road_detected_makes_the_spec_label():
    pts = _walk((4.0, 9.7), [("S", 12000)])
    items = [A.Point(5000 + d, 4.0, 9.7, "pothole") for d in (0, 40, 90)] + [A.Point(5060, 4.0, 9.7, "degraded_road")]
    r = A.analyse(A.Inputs(points=pts, items=items, filmed_m=[(0, 12_000)]))
    pot = next(s for s in r["black_spots"] if "potholes" in s["kinds"])
    assert pot["label"] == "Nids de poule et chaussée fortement dégradée"


def test_section_line_follows_a_hairpin_and_carries_its_km():
    from app.modules.m15_road_risk import segments as SEG
    # 3 km north, a 60 m hairpin (east then back south), 3 km south: a point every 100 m cut it off
    d = 1 / 111_000                                                    # ≈ 1 m in degrees here
    pts = ([(4.0 + i * 5 * d, 9.7) for i in range(601)] + [(4.0 + 3000 * d, 9.7 + j * 5 * d) for j in range(1, 13)]
           + [(4.0 + (3000 - i * 5) * d, 9.7 + 60 * d) for i in range(1, 601)])
    r = A.analyse(A.Inputs(points=pts))
    g = [p for s in r["sections"] for p in s["geometry"]]
    east = max(lo for _, lo in g)
    assert east > 9.7 + 50 * d                                     # the line reaches the hairpin's far side
    for s in r["sections"]:
        assert len(s["geometry_km"]) == len(s["geometry"])
        assert s["geometry_km"][0] == s["from_km"] and s["geometry_km"][-1] == s["to_km"]
        assert s["geometry_km"] == sorted(s["geometry_km"])
    line = SEG.line_of(r)
    km, off, _ = SEG.locate(4.0 + 3000 * d, 9.7 + 30 * d, line)   # the middle of the hairpin
    assert off < 15 and abs(km - 3.03) < 0.05


async def test_lines_follow_google_for_an_account_on_its_map(api, monkeypatch):
    from app.modules.m03_maps import google_line as GL
    from app.modules.m15_road_risk import google_lines as GLS
    from app.modules.m15_road_risk.routes import road_risk as RR
    c, line = api
    made = []

    async def road(key, pts, headings):                      # the same road, drawn 6 m further east
        made.append(key)
        i, j = (min(range(len(line)), key=lambda k: abs(line[k][0] - p[0]) + abs(line[k][1] - p[1])) for p in (pts[0], pts[-1]))
        part = line[i:j + 1] if i < j else line[j:i + 1][::-1]
        return [(a, b + 6 / 111_000) for a, b in part]
    monkeypatch.setattr(GL, "_road", road)
    db_of = next(v for k, v in c._transport.app.dependency_overrides.items() if k.__name__ == "get_db")

    class _Sessions:
        """Background work opens its own session: here, on the test's database."""
        async def __aenter__(self):
            self.g = db_of()
            return await self.g.__anext__()

        async def __aexit__(self, *a):
            await self.g.aclose()
    monkeypatch.setattr(GLS, "AsyncSessionLocal", _Sessions)
    on = {"key": None}

    async def google(db, p):
        return on["key"]
    monkeypatch.setattr(RR, "_google", google)

    rid = (await c.post("/road-risk/routes", json={"name": "T", "stops": [
        {"label": "A", "lat": line[0][0], "lon": line[0][1]}, {"label": "B", "lat": line[-1][0], "lon": line[-1][1]}]})).json()["id"]
    osm = (await c.post(f"/road-risk/routes/{rid}/analysis/compute")).json()["result"]
    assert not made and not set(osm) & {"bends", "events", "fleet", "segment_grids"}     # server-side parts stay here
    on["key"] = "k"
    goo = (await c.get(f"/road-risk/routes/{rid}/analysis")).json()["result"]
    assert made
    shift = [(b[1] - a[1]) * 111_000 for a, b in zip([s["geometry"][0] for s in osm["sections"]], [s["geometry"][0] for s in goo["sections"]])]
    assert all(3 < x < 9 for x in shift)
    assert [(s["from_km"], s["to_km"], s["level"]) for s in goo["sections"]] == [(s["from_km"], s["to_km"], s["level"]) for s in osm["sections"]]
    n = len(made)
    assert (await c.get(f"/road-risk/routes/{rid}/analysis")).json()["result"] == goo and len(made) == n        # kept
    ov = next(r for r in (await c.get("/road-risk/routes/geometry")).json()["routes"] if r["id"] == rid)
    assert 3 < (ov["line"][0][1] - line[0][1]) * 111_000 < 9
    on["key"] = None                                          # another account: the platform's own line
    assert (await c.get(f"/road-risk/routes/{rid}/analysis")).json()["result"] == osm
