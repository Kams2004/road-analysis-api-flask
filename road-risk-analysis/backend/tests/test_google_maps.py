"""What comes with the Google map of an account: traffic and satellite tiles, and the Google services
(search, place names, routes with traffic) — each one replaced by the OpenStreetMap service when Google
does not answer. The route and the place name are read from answers recorded on the real services
(Douala, December 2026)."""
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app.core.settings_service import MapSettings
from app.modules.m01_security.models.user import MapProvider
from app.modules.m03_maps import google_maps as gm
from app.modules.m03_maps import map_tiles
from app.modules.m03_maps.routes import map_config, map_services, route_sections as rs

FIXTURES = Path(__file__).parent / "fixtures"
GOOGLE = MapSettings(google_api_key="k")                     # a key; OpenStreetMap by default


def account(map_provider="google"):
    return SimpleNamespace(kind="user", id="u1", user=SimpleNamespace(id="u1", map_provider=MapProvider(map_provider)))


@pytest.fixture(autouse=True)
def fresh():
    gm.reset()
    map_tiles._session_cache.clear()
    rs.clear_names()
    yield
    gm.reset()
    rs.clear_names()


@pytest.fixture
def settings_are(monkeypatch):
    def use(cfg):
        async def section(db, name):
            return cfg
        for module in (map_config, map_services, rs):
            for name in ("get_section", "get_cached"):
                if hasattr(module, name):
                    monkeypatch.setattr(module, name, section)
    return use


@pytest.fixture(autouse=True)
def no_budget(monkeypatch):
    async def allow(key, limit, window_s, redis_client=None):
        return True
    monkeypatch.setattr(map_services.rate_limit, "allow", allow)


# ── reading Google's answers ─────────────────────────────────────────────────

def test_a_recorded_route_is_read_as_the_app_expects():
    route = gm.parse_route(json.loads((FIXTURES / "google_route_douala.json").read_text()))
    assert route["distance_m"] == 7078
    assert route["duration_s"] >= route["free_flow_s"] == 878 and route["delay_s"] == route["duration_s"] - 878
    assert route["label"] == "N3"
    path = gm.decode_polyline(route["polyline"])
    assert len(path) > 100 and 4.04 < path[0][0] < 4.06 and 9.69 < path[0][1] < 9.71
    steps = route["steps"]
    assert [s["maneuver"] for s in steps] == [
        "depart", "turn-right", "roundabout-right", "roundabout-right", "turn-slight right", "roundabout-right",
        "merge-straight", "turn-slight right", "turn-right", "turn-left", "arrive-right"]
    assert steps[0]["name"] == "Ave du Docteur Jamot"                         # "… toward Rue Sylvani" is not the road
    assert steps[1]["name"] == "Bd de la République"
    assert (steps[2]["exit"], steps[2]["ref"], steps[2]["name"]) == (3, "P14", "")   # a road number is a ref, not a name
    assert (steps[3]["exit"], steps[3]["ref"]) == (2, "N3")
    assert steps[4]["ref"] == "N3"                                            # "Slight right to stay on N3"
    assert (steps[5]["exit"], steps[5]["name"], steps[5]["ref"]) == (1, "", None)
    assert steps[7]["name"] == "" and steps[7]["exit"] is None
    assert steps[-1]["distance"] == 0 and steps[-1]["location"] == [path[-1][1], path[-1][0]]
    assert all(0 <= s["bearing"] < 360 and len(s["location"]) == 2 for s in steps)
    assert all(a <= b < len(path) and how in ("slow", "jam") for a, b, how in route["traffic"])


@pytest.mark.parametrize("text,road", [
    ("Turn right onto Bd de la République", ("Bd de la République", None)),
    ("Head north on Ave du Docteur Jamot toward Rue Sylvani", ("Ave du Docteur Jamot", None)),
    ("At the roundabout, take the 2nd exit onto N3", (None, "N3")),
    ("Keep left to continue on N3, follow signs for Yaoundé", (None, "N3")),
    ("Turn left onto Rue LT0001DO5", (None, None)),                           # a survey code is not a name
    ("Continue onto Unnamed Road", (None, None)),
    ("Turn left\nDestination will be on the right", (None, None)),
    ("Slight right", (None, None)),
])
def test_the_road_taken_is_read_from_the_instruction(text, road):
    assert gm._road_of(text) == road


def test_a_route_without_a_path_is_dropped_and_the_polyline_decodes():
    assert gm.parse_route({"polyline": {"encodedPolyline": ""}}) is None
    assert gm.decode_polyline("_p~iF~ps|U_ulLnnqC_mqNvxq`@") == [(38.5, -120.2), (40.7, -120.95), (43.252, -126.453)]


def test_a_recorded_place_name_is_read():
    addr = gm.parse_address(json.loads((FIXTURES / "google_names_bonapriso.json").read_text()))
    assert addr == {"road": "Rue Njo-Njo", "neighbourhood": "Nkondo", "city_district": "Douala Ier",
                    "city": "Douala", "state": "Littoral", "country": "Cameroun"}


def test_roads_without_a_name_and_region_wording():
    def result(*components):
        return [{"address_components": [{"long_name": n, "types": [t]} for n, t in components]}]
    assert "road" not in gm.parse_address(result(("Route Sans Nom", "route"), ("Edéa", "locality")))
    assert "road" not in gm.parse_address(result(("Rue OU0007BF1", "route")))
    two = result(("Rue OU0007BF1", "route")) + result(("Rue du Marché", "route"))
    assert gm.parse_address(two)["road"] == "Rue du Marché"                   # the next result that has a real name
    for said, region in (("Région de l'Ouest", "Ouest"), ("Région du Centre", "Centre"), ("Littoral Region", "Littoral"),
                         ("Adamaoua", "Adamaoua")):
        assert gm.parse_address(result((said, "administrative_area_level_1")))["state"] == region
    assert gm.parse_address([]) == {}


# ── a service that does not answer ───────────────────────────────────────────

class Answer:
    def __init__(self, status, body):
        self.status_code, self._body = status, body

    def json(self):
        return self._body


def google_says(monkeypatch, status, body):
    calls = []

    class Client:
        def __init__(self, **kw):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def request(self, method, url, **kw):
            calls.append((method, url, kw))
            return Answer(status, body)

    monkeypatch.setattr(gm.httpx, "AsyncClient", Client)
    return calls


@pytest.mark.parametrize("status,body,reason", [
    (403, {"error": {"status": "PERMISSION_DENIED", "message": "Routes API has not been used in project"}}, "not_enabled"),
    (429, {"error": {"status": "RESOURCE_EXHAUSTED"}}, "quota"),
    (200, {"status": "REQUEST_DENIED", "error_message": "This API project is not authorized"}, "not_enabled"),
    (200, {"status": "OVER_QUERY_LIMIT"}, "quota"),
    (500, {}, "bad_answer"),
])
async def test_a_refusal_is_named_and_the_service_left_alone_for_a_while(monkeypatch, status, body, reason):
    calls = google_says(monkeypatch, status, body)
    with pytest.raises(gm.GoogleUnavailable) as e:
        await gm.reverse("k", 4.05, 9.7)
    assert e.value.reason == reason and len(calls) == 1
    assert gm.available("k", "names") is False and gm.down_reason("k", "names") == reason
    assert gm.available("k", "search") and gm.available("other-key", "names")     # one service of one key
    gm.reset()
    assert gm.available("k", "names")


async def test_a_request_google_calls_wrong_does_not_stop_the_service(monkeypatch):
    google_says(monkeypatch, 400, {"error": {"status": "INVALID_ARGUMENT", "message": "bad place"}})
    with pytest.raises(gm.GoogleUnavailable):
        await gm.place("k", "ChIJ78pwmJaaXxARCJjUx5mG9U8")
    assert gm.available("k", "search")


async def test_the_search_is_sent_with_the_country_the_position_and_the_session(monkeypatch):
    calls = google_says(monkeypatch, 200, {"suggestions": [
        {"placePrediction": {"placeId": "ChIJ78pwmJaaXxARCJjUx5mG9U8", "distanceMeters": 181234, "structuredFormat": {
            "mainText": {"text": "Bafoussam"}, "secondaryText": {"text": "Cameroun"}}}},
        {"queryPrediction": {"text": {"text": "bafoussam hotels"}}},                # not a place: left out
    ]})
    found = await gm.autocomplete("k", "Bafous", lang="fr-FR", near=(4.05, 9.7), session="abcd1234-xyz")
    assert found == [{"place_id": "ChIJ78pwmJaaXxARCJjUx5mG9U8", "label": "Bafoussam", "secondary": "Cameroun",
                      "distance_m": 181234}]
    assert calls[0][2]["json"]["origin"] == {"latitude": 4.05, "longitude": 9.7}
    body = calls[0][2]["json"]
    assert body["includedRegionCodes"] == ["cm"] and body["languageCode"] == "fr" and body["sessionToken"] == "abcd1234-xyz"
    assert body["locationBias"]["circle"]["center"] == {"latitude": 4.05, "longitude": 9.7}
    assert calls[0][2]["headers"]["X-Goog-Api-Key"] == "k" and "key" not in calls[0][1]
    await gm.autocomplete("k", "Bafous", session="not a token!")
    assert "sessionToken" not in calls[1][2]["json"] and "rectangle" in calls[1][2]["json"]["locationBias"]
    assert "origin" not in calls[1][2]["json"]


# ── who answers a search and a place name ────────────────────────────────────

@pytest.fixture
def osm(monkeypatch):
    asked = {"search": 0, "reverse": 0}

    async def search(q, lang, limit, viewbox, near=None):
        asked["search"] += 1
        return [rs.PlaceOut(label="Bafoussam", secondary="Ouest", lat=5.48, lon=10.42)]

    async def nominatim(path, params):
        asked["reverse"] += 1
        return {"address": {"road": "Rue Joss", "suburb": "Akwa", "city": "Douala", "state": "Littoral",
                            "country": "Cameroun"}, "display_name": "Rue Joss, Akwa, Douala"}
    monkeypatch.setattr(rs, "_osm_search", search)
    monkeypatch.setattr(rs, "_nominatim", nominatim)
    return asked


async def test_search_google_for_its_accounts_openstreetmap_for_the_others(monkeypatch, osm):
    async def autocomplete(key, q, **kw):
        return [{"place_id": "ChIJ78pwmJaaXxARCJjUx5mG9U8", "label": "Bafoussam", "secondary": "Cameroun"}]
    monkeypatch.setattr(gm, "autocomplete", autocomplete)
    who, found = await rs.search_places(GOOGLE, True, " Bafous ")
    assert who == "google" and found[0].place_id and found[0].lat is None and osm["search"] == 0
    who, found = await rs.search_places(GOOGLE, False, "Bafous")
    assert who == "osm" and found[0].lat == 5.48 and found[0].place_id is None


async def test_search_falls_back_when_google_refuses_or_finds_nothing(monkeypatch, osm):
    async def refused(key, q, **kw):
        raise gm.GoogleUnavailable("search", "not_enabled")
    monkeypatch.setattr(gm, "autocomplete", refused)
    assert (await rs.search_places(GOOGLE, True, "Bafous"))[0] == "osm"

    async def nothing(key, q, **kw):
        return []
    monkeypatch.setattr(gm, "autocomplete", nothing)
    assert (await rs.search_places(GOOGLE, True, "Ndokoti village"))[0] == "osm" and osm["search"] == 2


async def test_a_google_place_gives_its_position_only_to_a_google_account(monkeypatch):
    async def place(key, place_id, **kw):
        return {"place_id": place_id, "label": "Bafoussam", "secondary": "Cameroun", "lat": 5.48, "lon": 10.42}
    monkeypatch.setattr(gm, "place", place)
    found = await rs.place_position(GOOGLE, True, "ChIJ78pwmJaaXxARCJjUx5mG9U8")
    assert (found.lat, found.lon, found.label) == (5.48, 10.42, "Bafoussam")
    for google, place_id, status in ((False, "ChIJ78pwmJaaXxARCJjUx5mG9U8", 409), (True, "../etc", 422)):
        with pytest.raises(HTTPException) as e:
            await rs.place_position(GOOGLE, google, place_id)
        assert e.value.status_code == status


async def test_place_name_google_complete_needs_nothing_else(monkeypatch, osm):
    async def reverse(key, lat, lon, **kw):
        return {"road": "Rue Njo-Njo", "neighbourhood": "Nkondo", "city": "Douala", "state": "Littoral", "country": "Cameroun"}
    monkeypatch.setattr(gm, "reverse", reverse)
    name = await rs.name_of_position(GOOGLE, True, 4.0296, 9.6958)
    assert name["provider"] == "google" and name["label"] == "Nkondo, Douala" and name["secondary"] == "Littoral, Cameroun"
    assert name["address"]["display"] == "Rue Njo-Njo, Nkondo, Douala" and osm["reverse"] == 0


async def test_a_google_place_name_is_asked_once_for_the_same_spot(monkeypatch, osm):
    asked = []

    async def reverse(key, lat, lon, **kw):
        asked.append((lat, lon))
        return {"road": "Rue Njo-Njo", "neighbourhood": "Nkondo", "city": "Douala", "state": "Littoral", "country": "Cameroun"}
    monkeypatch.setattr(gm, "reverse", reverse)
    first = await rs.name_of_position(GOOGLE, True, 4.02960, 9.69580)
    again = await rs.name_of_position(GOOGLE, True, 4.02962, 9.69581)           # 2 m further: the same square
    assert again == first and len(asked) == 1
    first["address"]["road"] = "changed by the caller"                          # the kept answer is not the caller's
    assert (await rs.name_of_position(GOOGLE, True, 4.0296, 9.6958))["address"]["road"] == "Rue Njo-Njo"
    await rs.name_of_position(GOOGLE, True, 4.0306, 9.6958)                     # 110 m further: asked
    await rs.name_of_position(GOOGLE, True, 4.0296, 9.6958, lang="en")          # another language: asked
    assert len(asked) == 3


async def test_place_name_openstreetmap_completes_what_google_lacks(monkeypatch, osm):
    async def reverse(key, lat, lon, **kw):                    # Akwa: Google has neither the road nor the quarter
        return {"city_district": "Douala Ve", "city": "Douala", "state": "Littoral", "country": "Cameroun"}
    monkeypatch.setattr(gm, "reverse", reverse)
    name = await rs.name_of_position(GOOGLE, True, 4.0511, 9.7679)
    assert name["provider"] == "google" and name["label"] == "Akwa, Douala" and osm["reverse"] == 1
    assert name["address"]["road"] == "Rue Joss" and name["address"]["district"] == "Douala Ve"


async def test_place_name_without_google(monkeypatch, osm):
    async def refused(key, lat, lon, **kw):
        raise gm.GoogleUnavailable("names", "quota")
    monkeypatch.setattr(gm, "reverse", refused)
    name = await rs.name_of_position(GOOGLE, True, 4.0511, 9.7679)
    assert name["provider"] == "osm" and name["label"] == "Akwa, Douala"

    async def never(key, lat, lon, **kw):
        raise AssertionError("an account on OpenStreetMap does not spend the key")
    monkeypatch.setattr(gm, "reverse", never)
    assert (await rs.name_of_position(GOOGLE, False, 4.0511, 9.7679))["provider"] == "osm"


def test_only_a_signed_in_account_on_the_google_map_uses_the_key():
    assert rs.on_google(GOOGLE, account("google")) is True
    assert rs.on_google(GOOGLE, account("default")) is False
    assert rs.on_google(GOOGLE, SimpleNamespace(kind="client", user=None)) is False
    everyone = MapSettings(google_api_key="k", default_provider="google")
    assert rs.on_google(everyone, account("default")) is True and rs.on_google(everyone, account("osm")) is False
    assert rs.on_google(MapSettings(default_provider="google"), account("google")) is False      # no key


# ── the app's routes ─────────────────────────────────────────────────────────

async def test_routes_with_traffic_only_on_the_google_map(monkeypatch, settings_are):
    settings_are(GOOGLE)
    one = gm.parse_route(json.loads((FIXTURES / "google_route_douala.json").read_text()))
    asked = {}

    async def routes(key, origin, destination, **kw):
        asked.update(origin=origin, destination=destination, **kw)
        return [one]
    monkeypatch.setattr(gm, "routes", routes)
    out = await map_services.route(from_="4.0483,9.7043", to="4.0789,9.6766", heading=90.0, alternatives=True,
                                   db=None, principal=account("google"))
    assert out["provider"] == "google" and out["routes"][0]["distance_m"] == 7078
    assert asked == {"origin": (4.0483, 9.7043), "destination": (4.0789, 9.6766), "heading": 90.0, "alternatives": True,
                     "traffic": True}
    map_services.MapRouteOut(**out)                                            # fits the documented form

    async def call(who, to="4.0789,9.6766"):
        with pytest.raises(HTTPException) as e:
            await map_services.route(from_="4.0483,9.7043", to=to, heading=None, alternatives=True, db=None, principal=who)
        return e.value.status_code, e.value.detail["code"]
    assert await call(account("default")) == (409, "google_map_only")
    assert await call(account("google"), "somewhere") == (422, "invalid_point")

    async def none(key, origin, destination, **kw):
        return []
    monkeypatch.setattr(gm, "routes", none)
    assert await call(account("google")) == (404, "no_route")

    async def refused(key, origin, destination, **kw):
        raise gm.GoogleUnavailable("routes", "not_enabled")
    monkeypatch.setattr(gm, "routes", refused)
    assert await call(account("google")) == (503, "google_unavailable")


async def test_the_app_search_says_who_answered_and_needs_an_account(monkeypatch, settings_are, osm):
    settings_are(GOOGLE)
    out = await map_services.search(q="Bafous", lang="fr", lat=4.05, lon=9.7, limit=6, session=None, db=None,
                                    principal=account("default"))
    assert out["provider"] == "osm" and out["items"][0].label == "Bafoussam"
    monkeypatch.setattr(map_services.settings, "AUTH_ENFORCED", True)
    with pytest.raises(HTTPException) as e:
        await map_services.map_user(SimpleNamespace(kind="client", user=None))
    assert e.value.status_code == 401


async def test_the_budget_of_an_account(monkeypatch, settings_are, osm):
    settings_are(GOOGLE)
    seen = []

    async def allow(key, limit, window_s, redis_client=None):
        seen.append((key, limit, window_s))
        return False
    monkeypatch.setattr(map_services.rate_limit, "allow", allow)
    with pytest.raises(HTTPException) as e:
        await map_services.reverse(lat=4.05, lon=9.7, lang="fr", db=None, principal=account("google"))
    assert e.value.status_code == 429 and seen == [("maps:reverse:u1", 60, 60)] and osm["reverse"] == 0


# ── tiles ────────────────────────────────────────────────────────────────────

def test_what_is_asked_of_google_for_each_tile_set():
    sharp = {"scale": "scaleFactor2x", "highDpi": True}
    base = map_tiles._session_body(GOOGLE, "base", "fr-FR")
    assert base == {"mapType": "roadmap", "language": "fr-FR", "region": "CM", **sharp}
    traffic = map_tiles._session_body(GOOGLE, "traffic", "fr-FR")
    assert traffic["layerTypes"] == ["layerTraffic"] and traffic["overlay"] is True and traffic["mapType"] == "roadmap"
    satellite = map_tiles._session_body(GOOGLE, "satellite", "fr-FR")
    assert satellite["mapType"] == "satellite" and satellite["layerTypes"] == ["layerRoadmap"] and "highDpi" not in satellite
    relief = map_tiles._session_body(MapSettings(google_api_key="k", google_map_type="terrain"), "base", "en-US")
    assert relief["layerTypes"] == ["layerRoadmap"]                             # Google refuses the relief without it
    # traffic over a satellite base is still the traffic alone
    assert map_tiles._session_body(MapSettings(google_api_key="k", google_map_type="satellite"), "traffic", "en-US")["mapType"] == "roadmap"


def test_tile_labels_follow_the_language_of_the_caller():
    assert map_tiles.tile_language(GOOGLE, "fr") == "fr-FR"
    assert map_tiles.tile_language(GOOGLE, "es-ES") == "es-ES"
    assert map_tiles.tile_language(GOOGLE, "en") == "en-US"                     # the settings' own
    assert map_tiles.tile_language(MapSettings(google_language="en-GB"), "en") == "en-GB"
    assert map_tiles.tile_language(GOOGLE, None) == "en-US" and map_tiles.tile_language(GOOGLE, "zz") == "en-US"


@pytest.fixture
def sessions(monkeypatch):
    opened = []

    async def session(cfg, force=False, *, kind="base", language=None):
        opened.append((kind, language))
        if kind in session.refused:
            raise map_tiles.GoogleTilesError("Google rejected the key (403): not enabled")
        return f"s-{kind}"
    session.refused = set()
    monkeypatch.setattr(map_tiles, "google_session", session)
    return session, opened


async def test_a_google_account_gets_traffic_satellite_and_the_services(settings_are, sessions):
    settings_are(GOOGLE)
    out = await map_config.map_config(lang="fr", db=None, principal=account("google"))
    assert out["provider"] == "google" and "session=s-base" in out["tile_urls"][0]
    assert "session=s-traffic" in out["traffic_tile_urls"][0] and out["traffic_refresh_s"] == 60
    assert "session=s-satellite" in out["satellite_tile_urls"][0]
    assert out["services"] == {"search": "google", "names": "google", "routes": "google"}
    assert "session=s-terrain" in out["terrain_tile_urls"][0] and out["roadmap_tile_urls"] is None
    assert sessions[1] == [("base", "fr-FR"), ("traffic", "fr-FR"), ("satellite", "fr-FR"), ("terrain", "fr-FR")]
    map_config.MapConfigOut(**out)

    other = await map_config.map_config(lang="fr", db=None, principal=account("default"))
    assert other["provider"] == "osm" and other["traffic_tile_urls"] is None and other["satellite_tile_urls"] is None
    assert other["services"] == {"search": "osm", "names": "osm", "routes": "osm"}
    assert not any("key=" in u for u in other["tile_urls"])


async def test_the_map_stays_when_an_extra_does_not_open_and_a_stopped_service_is_announced(settings_are, sessions):
    settings_are(GOOGLE)
    sessions[0].refused = {"traffic"}
    gm._mark_down("k", gm.GoogleUnavailable("routes", "not_enabled"))
    out = await map_config.map_config(lang="en", db=None, principal=account("google"))
    assert out["provider"] == "google" and out["traffic_tile_urls"] is None and out["satellite_tile_urls"]
    assert out["services"] == {"search": "google", "names": "google", "routes": "osm"}

    sessions[0].refused = {"base"}
    out = await map_config.map_config(lang="en", db=None, principal=account("google"))
    assert out["provider"] == "osm" and out["fallback_reason"] == "google_unavailable"
    assert out["services"] == {"search": "osm", "names": "osm", "routes": "osm"}


async def test_the_other_views_are_those_the_base_map_is_not(settings_are, sessions):
    settings_are(MapSettings(google_api_key="k", google_map_type="satellite"))
    out = await map_config.map_config(lang="fr", db=None, principal=account("google"))
    assert out["satellite_tile_urls"] is None and out["traffic_tile_urls"]
    assert "session=s-roadmap" in out["roadmap_tile_urls"][0] and "session=s-terrain" in out["terrain_tile_urls"][0]

    settings_are(MapSettings(google_api_key="k", google_map_type="terrain"))
    sessions[0].refused = {"satellite"}
    out = await map_config.map_config(lang="fr", db=None, principal=account("google"))
    assert out["terrain_tile_urls"] is None and out["satellite_tile_urls"] is None and out["roadmap_tile_urls"]


def test_the_relief_view_is_asked_with_its_roads():
    terrain = map_tiles._session_body(GOOGLE, "terrain", "fr-FR")
    assert terrain["mapType"] == "terrain" and terrain["layerTypes"] == ["layerRoadmap"] and "highDpi" not in terrain
    plan = map_tiles._session_body(MapSettings(google_api_key="k", google_map_type="terrain"), "roadmap", "fr-FR")
    assert plan["mapType"] == "roadmap" and "layerTypes" not in plan and plan["highDpi"] is True


async def test_the_key_test_tells_each_service(monkeypatch, sessions):
    sessions[0].refused = {"satellite"}

    async def ok(*a, **kw):
        return []

    async def refused(*a, **kw):
        raise gm.GoogleUnavailable("routes", "not_enabled", "Routes API has not been used")
    monkeypatch.setattr(gm, "autocomplete", ok)
    monkeypatch.setattr(gm, "reverse", ok)
    monkeypatch.setattr(gm, "routes", refused)
    out = await map_tiles.check_services(GOOGLE)
    assert {k: v["ok"] for k, v in out.items()} == {"tiles": True, "traffic": True, "satellite": False, "terrain": True,
                                                    "search": True, "names": True, "routes": False}
    assert out["routes"]["reason"] == "not_enabled" and out["satellite"]["reason"] == "not_enabled"


async def test_before_sign_in_the_platform_map_comes_without_the_account_services(settings_are, sessions):
    settings_are(MapSettings(google_api_key="k", default_provider="google"))
    out = await map_config.map_config(lang="fr", db=None, principal=SimpleNamespace(kind="client", id="c1", user=None))
    assert out["provider"] == "google" and out["traffic_tile_urls"]
    # its routes are drawn on Google's tiles: they come from Google; the rest is for accounts
    assert out["services"] == {"search": "osm", "names": "osm", "routes": "google"}
    settings_are(MapSettings(google_api_key="k", default_provider="osm"))
    out = await map_config.map_config(lang="fr", db=None, principal=SimpleNamespace(kind="client", id="c1", user=None))
    assert out["provider"] == "osm" and out["services"]["routes"] == "osm"


async def test_the_app_before_sign_in_gets_google_routes_within_a_budget(monkeypatch, settings_are):
    guest = SimpleNamespace(kind="client", id="c1", user=None)
    asked, spent = {}, []

    async def routes(key, origin, destination, **kw):
        asked.update(kw)
        return [gm.parse_route(json.loads((FIXTURES / "google_route_douala.json").read_text()))]
    monkeypatch.setattr(gm, "routes", routes)

    async def call():
        return await map_services.route(from_="4.0483,9.7043", to="4.0789,9.6766", heading=None, alternatives=True,
                                        db=None, principal=guest)

    settings_are(GOOGLE)                                                     # the platform's map is OpenStreetMap
    with pytest.raises(HTTPException) as e:
        await call()
    assert e.value.status_code == 409

    settings_are(MapSettings(google_api_key="k", default_provider="google"))
    assert (await call())["provider"] == "google" and asked["traffic"] is False

    async def empty(key, limit, window_s, redis_client=None):
        spent.append((limit, window_s))
        return window_s < 86_400
    monkeypatch.setattr(map_services.rate_limit, "allow", empty)
    with pytest.raises(HTTPException) as e:
        await call()
    assert (e.value.status_code, e.value.detail["code"]) == (503, "google_unavailable")
    assert spent == [(map_services.GUEST_ROUTES_PER_MIN, 60), (map_services.GUEST_ROUTES_PER_DAY, 86_400)]

    monkeypatch.setattr(map_services.settings, "AUTH_ENFORCED", True)
    assert await map_services.route_caller(guest) is guest
    with pytest.raises(HTTPException) as e:
        await map_services.route_caller(SimpleNamespace(kind="anonymous", user=None))
    assert e.value.status_code == 401


async def test_a_route_without_the_traffic_asks_for_the_cheapest_answer(monkeypatch):
    sent = {}

    async def _call(service, key, method, url, **kw):
        sent.update(kw)
        return {"routes": []}
    monkeypatch.setattr(gm, "_call", _call)
    await gm.routes("k", (4.0, 9.7), (4.1, 9.8), traffic=False)
    assert sent["json"]["routingPreference"] == "TRAFFIC_UNAWARE" and "extraComputations" not in sent["json"]
    assert "travelAdvisory" not in sent["headers"]["X-Goog-FieldMask"] and "polyline" in sent["headers"]["X-Goog-FieldMask"]
    await gm.routes("k", (4.0, 9.7), (4.1, 9.8))
    assert sent["json"]["routingPreference"] == "TRAFFIC_AWARE" and "travelAdvisory" in sent["headers"]["X-Goog-FieldMask"]
