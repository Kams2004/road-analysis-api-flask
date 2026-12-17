"""A recorded route shared by a link (app/modules/m03_maps/routes/shared_trips.py): the account that recorded it
makes the link, anyone reads it without signing in, it stops after 30 days or when its owner says so, and nothing
in it says who drove. The second part needs a throwaway database (RUN_DB_TESTS=1), as test_mobile_auth.py."""
from datetime import timedelta

import pytest
from pydantic import ValidationError

from app.modules.m03_maps.routes import shared_trips as st
from tests.test_mobile_auth import _email, _register, api, db_only  # noqa: F401  (`api` is a fixture)

PATH = "_p~iF~ps|U_ulLnnqC_mqNvxq`@"                    # the example of the encoded polyline's documentation
TRIP = {"name": "  Douala –  Edéa ", "polyline": PATH, "distance_m": 12400, "duration_s": 1500,
        "started_at": "2026-12-17T09:30:00+01:00"}


def test_a_polyline_is_read_back():
    assert st.decode_polyline(PATH) == [(38.5, -120.2), (40.7, -120.95), (43.252, -126.453)]


@pytest.mark.parametrize("change", [
    {"polyline": "not a polyline"}, {"polyline": "_p~iF~ps|U"}, {"polyline": PATH[:-1]}, {"polyline": "~" * 40},
    {"name": "   "}, {"name": "x" * 81}, {"distance_m": 0}, {"duration_s": -1}, {"started_at": "yesterday"},
])
def test_what_is_not_a_route_is_refused(change):
    with pytest.raises(ValidationError):
        st.SharedTripIn(**{**TRIP, **change})


@db_only
async def test_share_read_and_stop(api):  # noqa: F811
    async def account():
        r = await _register(api, _email())
        return {**api.key, "Authorization": f"Bearer {r.json()['token']}"}
    mine, other = await account(), await account()

    r = await api.post("/trips/shared", json=TRIP, headers=api.key)                     # the app before sign-in
    assert r.status_code == 401
    r = await api.post("/trips/shared", json=TRIP, headers=mine)
    assert r.status_code == 201, r.text
    token = r.json()["token"]
    assert len(token) >= 22 and r.json()["url"].endswith(f"/parcours/{token}")

    r = await api.get(f"/trips/shared/{token}")                                         # anyone, without a key
    assert r.status_code == 200 and r.headers["cache-control"] == "no-store"
    out = r.json()
    assert out["name"] == "Douala – Edéa" and out["polyline"] == PATH and out["started_at"].startswith("2026-12-17T08:30")
    assert set(out) == {"name", "polyline", "distance_m", "duration_s", "started_at", "expires_at"}      # no one's name

    assert (await api.delete(f"/trips/shared/{token}", headers=other)).status_code == 404
    assert (await api.get(f"/trips/shared/{token}")).status_code == 200
    assert (await api.delete(f"/trips/shared/{token}", headers=mine)).status_code == 204
    r = await api.get(f"/trips/shared/{token}")
    assert r.status_code == 404 and r.json()["detail"]["code"] == "trip_not_found"


@db_only
async def test_a_link_ends_by_itself(api, monkeypatch):  # noqa: F811
    r = await _register(api, _email())
    mine = {**api.key, "Authorization": f"Bearer {r.json()['token']}"}
    token = (await api.post("/trips/shared", json=TRIP, headers=mine)).json()["token"]
    now = st._utcnow()
    monkeypatch.setattr(st, "_utcnow", lambda: now + timedelta(days=st.LINK_DAYS, minutes=1))
    assert (await api.get(f"/trips/shared/{token}")).status_code == 404
    monkeypatch.setattr(st, "MAX_LINKS", 1)
    assert (await api.post("/trips/shared", json=TRIP, headers=mine)).status_code == 201       # the ended one does not count
    r = await api.post("/trips/shared", json=TRIP, headers=mine)
    assert r.status_code == 409 and r.json()["detail"]["code"] == "too_many_links"
