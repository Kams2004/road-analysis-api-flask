"""Speed limits registered by hand (app/modules/m03_maps/speed_sections.py): what is read from the source, the
comparison with our signs, and — with a throwaway database (RUN_DB_TESTS=1) — what the app and the console get."""
import json
import math

import pytest
from sqlalchemy import delete

from app.modules.m03_maps import speed_sections as ss
from app.modules.m03_maps.models.speed_section import SpeedSection, SpeedSectionReport
from tests.test_mobile_auth import _email, _register, api, db_only  # noqa: F401  (`api` is a fixture)

LAT, LON = 4.0, 9.7
M_LAT = 1 / 111_320
M_LON = M_LAT / math.cos(math.radians(LAT))


def encode(points):
    out, la, lo = "", 0, 0
    for lat, lon in points:
        a, o = round(lat * 1e5), round(lon * 1e5)
        for v in (a - la, o - lo):
            v = ~(v << 1) if v < 0 else v << 1
            while v >= 0x20:
                out += chr((0x20 | (v & 0x1F)) + 63)
                v >>= 5
            out += chr(v + 63)
        la, lo = a, o
    return out


# A straight road going east, 2 km long.
PATH = encode([(LAT, LON), (LAT, LON + 1000 * M_LON), (LAT, LON + 2000 * M_LON)])


def source(id_=15, limit=50, allowed=None, **more):
    return {"id": id_, "name": " Ndogpassi  III → Douala III", "speedLimitKmh": limit, "allowedSpeedKmh": allowed or limit,
            "direction": "both", "path": PATH, "updatedAt": "2026-12-02T07:42:11.280Z", **more}


def section(limit=50, direction="both"):
    return SpeedSection(id="1", name="x", limit_kmh=limit, tolerance_kmh=0, direction=direction, polyline=PATH, length_m=2000)


def sign(limit, east_m, north_m=-4.0, heading=90.0, id_="s"):
    return ss.Sign(id=id_, limit=limit, lat=LAT + north_m * M_LAT, lon=LON + east_m * M_LON, heading=heading)


def test_the_list_is_read():
    [s] = ss.parse([source(allowed=55)])
    assert s["id"] == "15" and s["name"] == "Ndogpassi III → Douala III"
    assert (s["limit_kmh"], s["tolerance_kmh"], s["direction"]) == (50, 5, "both")
    assert 1990 < s["length_m"] < 2010 and s["source_updated_at"].isoformat().startswith("2026-12-02T07:42:11")


def test_what_cannot_be_used_is_left_out():
    good = source(1)
    bad = [source(2, limit=0), source(3, limit=300), source(4, path="abc"), source(5, path=encode([(LAT, LON)])),
           {"id": 6}, None, source(7, updatedAt="yesterday"), source(8, limit="fifty")]
    assert [s["id"] for s in ss.parse([good, *bad])] == ["1"]
    for answer in ({"error": "x"}, "x", bad):
        with pytest.raises(ss.SourceError):
            ss.parse(answer)


@pytest.mark.parametrize("signs, status", [
    ([], "none"),
    ([sign(50, 10)], "same"),
    ([sign(50, -200)], "same"),                                # announces it
    ([sign(50, 1990, heading=270)], "same"),                   # the other entrance
    ([sign(50, 900)], "same"),                                 # repeated along the road
    ([sign(30, 10)], "different"),
    ([sign(30, 10), sign(50, 700, id_="t")], "same"),
    ([sign(30, 1950)], "none"),                                # at the exit: speaks of what follows
    ([sign(30, -200)], "none"),                                # before it: speaks of the road before
    ([sign(30, 900, heading=0)], "none"),                      # faces a side road
    ([sign(30, 900, north_m=120)], "none"),                    # on another road
    ([sign(30, 60_000)], "none"),
])
def test_signs_are_compared(signs, status):
    assert ss.compare([section()], signs)["1"].status == status


def test_one_direction_only():
    back = sign(50, 1990, heading=270)
    assert ss.compare([section(direction="forward")], [back])["1"].status == "none"
    assert ss.compare([section(direction="backward")], [back])["1"].status == "same"


@pytest.fixture
async def stored(api):  # noqa: F811
    from app.core.db.session import AsyncSessionLocal
    async with AsyncSessionLocal() as db:
        await db.execute(delete(SpeedSectionReport))
        await db.execute(delete(SpeedSection))
        await db.commit()
        yield db


@db_only
async def test_the_copy_follows_the_source(stored):
    db = stored
    first = ss.parse([source(i) for i in range(1, 5)])
    assert await ss.store(db, first) == {"sections": 4, "added": 4, "changed": 0, "removed": 0}
    assert (await ss.store(db, first))["changed"] == 0

    (await db.get(SpeedSection, "2")).enabled = False
    db.add(SpeedSectionReport(section_id="1", device_id="a", created_at=ss._utcnow()))
    db.add(SpeedSectionReport(section_id="3", device_id="a", created_at=ss._utcnow()))
    await db.commit()
    got = await ss.store(db, ss.parse([source(1, limit=60), source(2, limit=60), source(3)]))
    assert got == {"sections": 3, "added": 0, "changed": 2, "removed": 1}
    db.expire_all()
    assert (await db.get(SpeedSection, "2")).enabled is False               # stays off
    assert (await db.get(SpeedSection, "4")).removed_at is not None
    assert await ss.report_counts(db) == {"3": 1}                           # 1 changed: what was said is void

    with pytest.raises(ss.SourceError):                                     # a source that lost its data
        await ss.store(db, ss.parse([source(1)]))
    assert (await ss.store(db, ss.parse([source(i) for i in range(1, 5)])))["changed"] == 3      # 4 is back, 1 and 2 at 50


@db_only
async def test_a_source_that_fails_changes_nothing(stored, monkeypatch):
    class Redis(dict):
        async def set(self, k, v, nx=False, ex=None):
            if nx and k in self:
                return None
            self[k] = v
            return True

        async def get(self, k, d=None):
            return dict.get(self, k, d)

        async def delete(self, k):
            self.pop(k, None)
    db, redis = stored, Redis()
    assert await ss.sync(db, redis) == {"skipped": "no source"}
    monkeypatch.setattr(ss.settings, "SPEED_SECTIONS_URL", "https://source.test/list")

    async def ok(url):
        return ss.parse([source(1)])

    async def down(url):
        raise ss.SourceError("answered 500")
    monkeypatch.setattr(ss, "fetch", ok)
    assert (await ss.sync(db, redis))["added"] == 1
    monkeypatch.setattr(ss, "fetch", down)
    state = await ss.sync(db, redis)
    assert state["ok"] is False and json.loads(redis[ss.STATE_KEY])["error"] == "answered 500"
    assert await db.get(SpeedSection, "1") is not None and ss.LOCK_KEY not in redis


@db_only
async def test_what_the_app_gets_and_says(api, stored):  # noqa: F811
    await ss.store(stored, ss.parse([source(1, allowed=55), source(2)]))
    r = await api.get("/speed-sections/", headers=api.key)
    assert r.status_code == 200
    assert [(s["id"], s["limit_kmh"], s["alert_above_kmh"]) for s in r.json()["sections"]] == [("1", 50, 55), ("2", 50, 50)]
    tag = r.headers["etag"]
    assert (await api.get("/speed-sections/", headers={**api.key, "If-None-Match": tag})).status_code == 304

    here = {"device_id": "phone-0001", "latitude": LAT, "longitude": LON + 500 * M_LON}
    for _ in range(2):
        assert (await api.post("/speed-sections/1/reports", json=here, headers=api.key)).status_code == 204
    assert await ss.report_counts(stored) == {"1": 1}
    far = await api.post("/speed-sections/1/reports", json={**here, "latitude": LAT + 1}, headers=api.key)
    assert far.status_code == 422 and far.json()["detail"]["code"] == "too_far"
    assert (await api.post("/speed-sections/nope/reports", json=here, headers=api.key)).status_code == 404

    # The console's side is not for the app's key, nor for a driver's account.
    driver = {**api.key, "Authorization": f"Bearer {(await _register(api, _email())).json()['token']}"}
    for headers in (api.key, driver):
        assert (await api.get("/speed-sections/review", headers=headers)).status_code in (401, 403)
        assert (await api.patch("/speed-sections/1", json={"enabled": False}, headers=headers)).status_code in (401, 403)
        assert (await api.post("/speed-sections/sync", headers=headers)).status_code in (401, 403)

    (await stored.get(SpeedSection, "1")).enabled = False
    await stored.commit()
    r = await api.get("/speed-sections/", headers={**api.key, "If-None-Match": tag})
    assert r.status_code == 200 and [s["id"] for s in r.json()["sections"]] == ["2"]
