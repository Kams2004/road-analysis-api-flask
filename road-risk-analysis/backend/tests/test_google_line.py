"""A route redrawn on the road as Google's map shows it, and the ARR answers drawn on that line."""
import math

import numpy as np
import pytest

from app.modules.m03_maps import google_line as GL
from app.modules.m03_maps.google_maps import GoogleUnavailable
from app.modules.m15_road_risk import google_lines as GLS

LAT0, LON0 = 4.0, 9.7
KX = 111_320 * math.cos(math.radians(LAT0))


def ll(points):
    """Metres (east, north) → (lat, lon)."""
    return [(LAT0 + y / 110_574, LON0 + x / KX) for x, y in points]


def off(p, line):
    """Metres from a point to a line."""
    a = np.array([((lo - p[1]) * KX, (la - p[0]) * 110_574) for la, lo, *_ in line])
    d, e = np.diff(a, axis=0), a[:-1]
    t = np.clip(-(e * d).sum(1) / np.maximum((d * d).sum(1), 1e-9), 0, 1)
    return float(np.hypot(*(e + t[:, None] * d).T).min())


def road(shift=0.0, roundabout=False):
    """2 km north; `roundabout`: at 1 km, half a turn (radius 18 m) on the right instead of straight on."""
    pts = [(shift, y) for y in range(0, 981, 20)]
    if roundabout:
        pts += [(shift + 18 * math.sin(math.radians(a)), 1000 - 18 * math.cos(math.radians(a))) for a in range(0, 181, 15)]
    return ll(pts + [(shift, y) for y in range(1020, 2001, 20)])


def test_the_line_goes_around_the_roundabout_as_google_draws_it():
    osm, google = road(), road(shift=6.0, roundabout=True)
    out, share = GL.merge(osm, google)
    assert share > 0.97
    assert max(off(p, google) for p in out) < 1.0                        # on Google's road everywhere
    apex = ll([(24.0, 1000)])[0]
    assert off(apex, out) < 1.0 < 20 < off(apex, osm)                    # not through the middle any more
    m = [p[2] for p in out]
    assert m == sorted(m) and m[0] == 0 and abs(m[-1] - 2000) < 5        # distances stay those of the platform's line


def test_where_google_takes_another_road_the_line_stays():
    osm = road()
    google = ll([(5, y) for y in range(0, 601, 20)] + [(400, 700), (400, 1300)] + [(5, y) for y in range(1400, 2001, 20)])
    out, share = GL.merge(osm, google)
    assert 0.4 < share < 0.8
    middle = [p for p in out if 700 < p[2] < 1300]
    assert middle and max(off(p, osm) for p in middle) < 1.0
    assert GL.merge(osm, [])[1] == 0.0 and GL.merge(osm, ll([(3000, 0), (3000, 2000)]))[1] == 0.0


def test_the_way_back_on_the_same_road_is_not_taken_for_the_way_there():
    there = [(0, y) for y in range(0, 1001, 20)]
    osm = ll(there + [(8, y) for y in range(1000, -1, -20)])
    google = ll([(2, y) for _, y in there] + [(10, y) for y in range(1000, -1, -20)])
    out, share = GL.merge(osm, google)
    assert share > 0.95 and max(off(p, google) for p in out) < 1.0
    at = np.interp(1500, [p[2] for p in out], [p[0] for p in out])
    assert abs((at - LAT0) * 110_574 - 508) < 30                          # 1,500 m on: on the way back


async def test_a_long_route_is_asked_in_parts_and_survives_a_part_that_fails(monkeypatch):
    line = ll([(0, y) for y in range(0, 200_001, 500)])
    asked = []

    async def fake(key, pts, headings):
        asked.append((len(pts), headings[0]))
        if len(asked) == 2:
            raise GoogleUnavailable("routes", "quota")
        return [(a, b + 5 / KX) for a, b in pts]
    monkeypatch.setattr(GL, "_road", fake)
    out, share = await GL.follow("k", line)
    assert len(asked) == 3 and max(n for n, _ in asked) <= 10 and asked[0][1] in (0.0, 360.0)
    assert 0.6 < share < 0.7
    m = [p[2] for p in out]
    assert m == sorted(m) and abs(m[-1] - 200_000) < 50

    async def down(key, pts, headings):
        raise GoogleUnavailable("routes", "not_enabled")
    monkeypatch.setattr(GL, "_road", down)
    with pytest.raises(GoogleUnavailable):
        await GL.follow("k", line)
    assert await GL.redraw("k", line) == line                             # a preview: the line as it was


def test_an_analysis_is_drawn_by_its_km():
    osm = road()
    line = [list(p) for p in GL.merge(osm, road(shift=6.0, roundabout=True))[0]]
    res = {"length_km": 2.0, "sections": [
        {"from_km": 0.0, "to_km": 1.0, "geometry": [list(osm[0])], "geometry_km": [0]},
        {"from_km": 1.0, "to_km": 2.0, "geometry": [list(osm[-1])], "geometry_km": [2]}],
        "black_spots": [{"id": "a", "km": 0.5, "along_m": 500.0, "latitude": LAT0 + 500 / 110_574, "longitude": LON0},
                        {"id": "b", "km": 0.5, "along_m": 500.0, "latitude": LAT0, "longitude": LON0 + 0.002}]}
    segs = [{"id": "s", "from": {"label": "A", "lat": 0, "lon": 0, "km": 0.4}, "to": {"label": "B", "lat": 0, "lon": 0, "km": 1.6},
             "geometry": [[0, 0], [1, 1]]}]
    out = GLS.draw_analysis({"result": res, "segments": segs}, line)
    a, b = out["result"]["sections"]
    assert a["geometry"][-1] == b["geometry"][0] and len(a["geometry"]) == len(a["geometry_km"])
    assert a["geometry_km"][0] == 0.0 and a["geometry_km"][-1] == 1.0 == b["geometry_km"][0]
    moved, left = out["result"]["black_spots"]
    assert abs((moved["longitude"] - LON0) * KX - 6) < 0.5                # put on the road as drawn
    assert left is res["black_spots"][1]                                   # far from the road: left where it is
    assert abs((out["segments"][0]["from"]["lat"] - LAT0) * 110_574 - 400) < 5 and len(out["segments"][0]["geometry"]) > 3
    assert res["sections"][0]["geometry"] == [list(osm[0])]                # what is stored is not touched
    # a line of another length is another route: nothing is moved
    other = {"result": {**res, "length_km": 2.2}, "segments": []}
    assert GLS.draw_analysis(other, line) is other
