"""Which account sees the Google map: the one an administrator set to it (Users → the account → Map).
The map follows the account, not the phone; an account cannot give it to itself; the others get the
platform default (OpenStreetMap unless the settings say otherwise). The app before sign-in is on
OpenStreetMap, always."""
from types import SimpleNamespace

import pytest

from app.core.settings_service import MapSettings
from app.modules.m01_security.models.user import MapProvider
from app.modules.m01_security.routes.auth import may_take_google_map
from app.modules.m03_maps import map_tiles
from app.modules.m03_maps.routes import map_config as m


@pytest.fixture(autouse=True)
def google_answers(monkeypatch):
    async def session(cfg, force=False, **kw):
        return "sess"
    monkeypatch.setattr(map_tiles, "google_session", session)

    async def section(db, name):
        return MapSettings(google_api_key="k")               # a key, OpenStreetMap by default
    monkeypatch.setattr(m, "get_section", section)


def account(map_provider, account_type="mobile"):
    return SimpleNamespace(kind="user", user=SimpleNamespace(account_type=account_type,
                                                             map_provider=MapProvider(map_provider)))


APP_BEFORE_SIGN_IN = SimpleNamespace(kind="client", user=None)


@pytest.mark.parametrize("who,provider", [
    (account("google"), "google"),                            # the account an administrator set to Google
    (account("google", "staff"), "google"),                   # a console account just the same
    (account("default"), "osm"),                              # another account on the same phone
    (account("osm"), "osm"),
    (APP_BEFORE_SIGN_IN, "osm"),                              # nobody signed in: the key is not spent
])
async def test_the_map_follows_the_account(who, provider):
    out = await m.map_config(db=None, principal=who)
    assert out["provider"] == provider and out["google_configured"] is True
    style = await m.map_style(db=None, principal=who)
    assert ("googleapis" in str(style["sources"]["osm"]["tiles"])) == (provider == "google")
    if provider == "osm":
        assert not any("key=" in u for u in out["tile_urls"])


async def test_the_platform_default_is_for_accounts_only(monkeypatch):
    async def section(db, name):
        return MapSettings(google_api_key="k", default_provider="google")
    monkeypatch.setattr(m, "get_section", section)
    assert (await m.map_config(db=None, principal=account("default")))["provider"] == "google"
    assert (await m.map_config(db=None, principal=account("osm")))["provider"] == "osm"
    assert (await m.map_config(db=None, principal=APP_BEFORE_SIGN_IN))["provider"] == "osm"


async def test_without_a_key_the_account_set_to_google_sees_openstreetmap(monkeypatch):
    async def section(db, name):
        return MapSettings()
    monkeypatch.setattr(m, "get_section", section)
    out = await m.map_config(db=None, principal=account("google"))
    assert (out["provider"], out["fallback_reason"]) == ("osm", "google_not_configured")


def _principal(current, manages_users=False):
    return SimpleNamespace(user=SimpleNamespace(map_provider=MapProvider(current)),
                           can=lambda module, action: manages_users and (module, action) == ("users", "edit"))


@pytest.mark.parametrize("current,wanted,manages_users,allowed", [
    ("default", "google", False, False),      # an account does not give itself the Google map
    ("osm", "google", False, False),
    ("default", "google", True, True),        # an administrator may
    ("google", "google", False, True),        # given by an administrator: saving the profile again is fine
    ("google", "osm", False, True),           # going back is always possible
    ("google", "default", False, True),
    ("default", "osm", False, True),
    ("default", None, False, True),           # the map is not part of the change
])
def test_an_account_does_not_give_itself_the_google_map(current, wanted, manages_users, allowed):
    assert may_take_google_map(_principal(current, manages_users), MapProvider(wanted) if wanted else None) is allowed
