"""Free trial of the mobile app (app/modules/m01_security/trial.py, routes/trial.py): a month per phone, then per
account once signed in, never before the day it was switched on; staff never blocked; extra days from an
administrator. The second part needs a throwaway database (RUN_DB_TESTS=1), as test_mobile_auth.py."""
import uuid
from datetime import datetime, timedelta

import pytest

from app.core.settings_service import TrialSettings
from app.modules.m01_security import trial as svc
from app.modules.m01_security.models.app_trial import AppTrial
from tests.test_legal import _admin
from tests.test_mobile_auth import _email, _register, api, db_only  # noqa: F401  (`api` is a fixture)

NOW = datetime(2026, 12, 22, 12, 0)


def _cfg(**kw):
    return TrialSettings(**{"enabled": True, "days": 30, "started_at": "2026-01-01T00:00:00", **kw})


def _row(first, **kw):
    return AppTrial(first_seen_at=first, last_seen_at=first, extra_days=kw.get("extra_days", 0),
                    unlimited=kw.get("unlimited", False))


def test_verdict():
    assert svc.verdict(_cfg(enabled=False), _row(NOW), now=NOW)["state"] == "off"
    v = svc.verdict(_cfg(), _row(NOW - timedelta(days=10)), now=NOW)
    assert (v["state"], v["days_left"], v["ends_at"]) == ("open", 20, NOW + timedelta(days=20))
    assert svc.verdict(_cfg(), _row(NOW - timedelta(days=30)), now=NOW)["state"] == "ended"
    assert svc.verdict(_cfg(), _row(NOW - timedelta(days=30), extra_days=5), now=NOW)["days_left"] == 5
    assert svc.verdict(_cfg(), _row(NOW - timedelta(days=90), unlimited=True), now=NOW)["state"] == "unlimited"
    assert svc.verdict(_cfg(), _row(NOW - timedelta(days=90)), staff=True, now=NOW)["state"] == "unlimited"
    assert svc.verdict(_cfg(), None, now=NOW)["state"] == "unused"


def test_nobody_starts_before_the_trial_was_switched_on():
    # in use since a year: a whole month from the day it was switched on
    v = svc.verdict(_cfg(started_at="2026-12-20T12:00:00"), _row(NOW - timedelta(days=365)), now=NOW)
    assert (v["state"], v["days_left"]) == ("open", 28)


def test_contact_must_be_an_address():
    assert TrialSettings(contact_email=" ").contact_email == ""
    with pytest.raises(ValueError):
        TrialSettings(contact_email="not an address")


async def test_the_start_is_set_once_by_the_server(monkeypatch):
    from app.core import settings_service as ss
    stored = {}

    class Row:
        value: dict = {}

    async def get_section(db, section):
        return ss.TrialSettings(**stored)

    class DB:
        async def get(self, model, key):
            return None

        def add(self, row):
            pass

        async def commit(self):
            stored.update(self.row.value)

        row = Row()

    db = DB()
    monkeypatch.setattr(ss, "get_section", get_section)
    monkeypatch.setattr(ss, "SystemSetting", lambda section: db.row)
    import app.core.cache_bus as bus
    monkeypatch.setattr(bus, "publish", lambda *_: None)
    await ss.update_section(db, "trial", {"enabled": True, "started_at": "2000-01-01T00:00:00"}, None)
    first = stored["started_at"]
    assert first and not first.startswith("2000")
    await ss.update_section(db, "trial", {"enabled": False}, None)
    await ss.update_section(db, "trial", {"enabled": True}, None)
    assert stored["started_at"] == first


# ── API against a real database ──────────────────────────────────────────────

async def _settings(**value):
    from app.core.db.session import AsyncSessionLocal
    from app.core import settings_service as ss
    async with AsyncSessionLocal() as db:
        await ss.update_section(db, "trial", value, None)
    ss.clear_cache()


async def _age(**where):
    """Moves the first day of a phone or an account 40 days back."""
    from sqlalchemy import update
    from app.core.db.session import AsyncSessionLocal
    async with AsyncSessionLocal() as db:
        (key, value), = where.items()
        await db.execute(update(AppTrial).where(getattr(AppTrial, key) == value)
                         .values(first_seen_at=datetime.utcnow() - timedelta(days=40)))
        await db.commit()


async def _set_start(days_ago):
    from app.core.db.session import AsyncSessionLocal
    from app.core.settings_service import clear_cache
    from app.modules.m13_admin.models.system_setting import SystemSetting
    async with AsyncSessionLocal() as db:
        row = await db.get(SystemSetting, "trial")
        row.value = {**row.value, "started_at": (datetime.utcnow() - timedelta(days=days_ago)).isoformat()}
        await db.commit()
    clear_cache()


@db_only
async def test_phone_then_account_then_extra_days(api):  # noqa: F811
    check = lambda device, headers: api.post("/trial/check", json={"device_id": device, "app_version": "1.3.3"},  # noqa: E731
                                             headers=headers)
    device = str(uuid.uuid4())
    assert (await check(device, {})).status_code == 401                          # the app only
    r = await api.put(f"/trial/accounts/{uuid.uuid4()}", json={"extra_days": 1, "unlimited": False}, headers=api.key)
    assert r.status_code in (401, 403)                                           # not the app
    await _settings(enabled=False)
    assert (await check(device, api.key)).json()["state"] == "off"
    await _settings(enabled=True, days=30)
    await _set_start(60)
    r = (await check(device, api.key)).json()
    assert (r["state"], r["counted_for"]) == ("open", "phone") and r["days_left"] in (29, 30)   # the second may turn
    await _age(device_id=device)
    assert (await check(device, api.key)).json()["state"] == "ended"

    # an account signing up on that phone starts from the phone's first day: no new month
    r = await _register(api, email := _email())
    token = r.json()["token"]
    mine = {**api.key, "Authorization": f"Bearer {token}"}
    r = (await check(device, mine)).json()
    assert (r["state"], r["counted_for"]) == ("ended", "account")
    # a new phone gives no new month to the account either
    assert (await check(str(uuid.uuid4()), mine)).json()["state"] == "ended"
    # a guest on a new phone has a month
    assert (await check(str(uuid.uuid4()), api.key)).json()["state"] == "open"

    admin_mail = _email()
    admin = {"Authorization": f"Bearer {(await _register(api, admin_mail)).json()['token']}"}
    await _admin(admin_mail)
    user_id = (await api.get("/auth/me", headers=mine)).json()["id"]
    r = await api.put(f"/trial/accounts/{user_id}", json={"extra_days": 15, "unlimited": False}, headers=admin)
    assert r.status_code == 200 and r.json()["state"] == "open"
    r = (await check(device, mine)).json()
    assert r["days_left"] in (4, 5), r
    r = await api.get("/users/", params={"search": email}, headers=admin)
    assert r.json()["items"][0]["trial"]["extra_days"] == 15
    r = await api.put(f"/trial/accounts/{user_id}", json={"extra_days": 0, "unlimited": True}, headers=admin)
    assert (await check(device, mine)).json()["state"] == "unlimited"
    await _settings(enabled=False)


@db_only
async def test_staff_accounts_are_never_blocked(api):  # noqa: F811
    await _settings(enabled=True)
    await _set_start(60)
    r = await _register(api, email := _email())
    mine = {**api.key, "Authorization": f"Bearer {r.json()['token']}"}
    from sqlalchemy import update
    from app.core.db.session import AsyncSessionLocal
    from app.modules.m01_security.models.user import User
    async with AsyncSessionLocal() as db:
        await db.execute(update(User).where(User.email == email).values(account_type="staff"))
        await db.commit()
    device = str(uuid.uuid4())
    await api.post("/trial/check", json={"device_id": device}, headers=mine)
    await _age(device_id=device)
    assert (await api.post("/trial/check", json={"device_id": device}, headers=mine)).json()["state"] == "unlimited"
    await _settings(enabled=False)
