"""Legal texts of the mobile app (app/modules/m01_security/routes/legal.py): complete in both languages, the same
in the app, validated once per phone, linked to the account at sign-in, and visible to administrators. The second
part needs a throwaway database (RUN_DB_TESTS=1), as test_mobile_auth.py."""
import json
import re
import uuid
from datetime import datetime
from pathlib import Path

import pytest

from app.modules.m01_security import legal_service as svc
from app.modules.m01_security.models.legal_acceptance import LegalAcceptance as LA
from tests.test_mobile_auth import _email, _register, api, db_only  # noqa: F401  (`api` is a fixture)

NOW = {k: v for k, v in svc.current_versions().items()}


@pytest.mark.parametrize("kind", svc.KINDS)
def test_both_languages_are_complete(kind):
    doc = svc.documents()[kind]
    fr, en = doc["texts"]["fr"], doc["texts"]["en"]
    assert re.fullmatch(r"\d{4}-\d{2}-\d{2}", doc["version"])
    assert [b[0] for b in fr["blocks"]] == [b[0] for b in en["blocks"]]
    assert fr["title"] != en["title"]
    for _, text in fr["blocks"] + en["blocks"]:
        assert text.strip() and "…" not in text and "{" not in text          # no blank left to fill in
    # the same numbers on both sides: articles, law, durations
    for a, b in zip(fr["blocks"], en["blocks"]):
        assert sorted(re.findall(r"\d+", a[1].replace("premier", "1"))) == sorted(re.findall(r"\d+", b[1])), a[1][:60]


def test_the_app_carries_the_same_texts():
    app = Path(__file__).resolve().parents[2] / "mobile" / "lib" / "legal" / "documents.json"
    if not app.exists():
        pytest.skip("the mobile app is not beside the backend")
    assert {d["kind"]: d for d in json.loads(app.read_text("utf-8"))["documents"]} == svc.documents()


def _row(document, version=None, day=1, withdrawn=False):
    at = datetime(2026, 12, day)
    return LA(document=document, version=version or NOW[document], language="fr", accepted_at=at,
              withdrawn_at=at if withdrawn else None)


def test_status():
    all_three = [_row(k) for k in svc.KINDS]
    assert svc.status_of([]) == "none"
    assert svc.status_of(all_three) == "accepted"
    assert svc.status_of(all_three[:2]) == "outdated"
    assert svc.status_of([_row("terms", "2020-01-01"), *all_three[1:]]) == "outdated"
    assert svc.status_of([*all_three[:2], _row("data_consent", withdrawn=True)]) == "withdrawn"
    assert svc.status_of([*all_three[:2], _row("data_consent", withdrawn=True), _row("data_consent", day=2)]) == "accepted"


def _body(device, at="2026-12-18T10:00:00Z", **versions):
    return {"device_id": device, "app_version": "1.3.0", "platform": "android", "os_version": "14",
            "device_model": "Test phone", "documents": [
                {"document": k, "version": versions.get(k, v), "language": "fr", "accepted_at": at}
                for k, v in NOW.items()]}


async def _admin(principal_user):
    """Headers of a signed-in administrator."""
    from sqlalchemy import select
    from app.core.db.session import AsyncSessionLocal
    from app.modules.m01_security.auth_service import seed_roles
    from app.modules.m01_security.models.user import Role, User
    async with AsyncSessionLocal() as db:
        await seed_roles(db)
        await db.commit()
        user = (await db.execute(select(User).where(User.email == principal_user))).scalar_one()
        user.roles = [(await db.execute(select(Role).where(Role.is_system.is_(True)))).scalars().first()]
        await db.commit()


@db_only
async def test_texts_are_public(api):  # noqa: F811
    r = await api.get("/legal/documents")
    assert r.status_code == 200 and [d["kind"] for d in r.json()["documents"]] == list(svc.KINDS)
    for headers in ({}, api.key):
        r = await api.get("/legal/documents/privacy", headers=headers)
        assert r.status_code == 200 and r.json() == svc.documents()["privacy"]
    assert (await api.get("/legal/documents/other")).status_code == 422


@db_only
async def test_guest_then_account_then_admin(api):  # noqa: F811
    device = str(uuid.uuid4())
    assert (await api.post("/legal/acceptances", json=_body(device))).status_code == 401         # not the app
    assert (await api.get("/legal/acceptances", headers=api.key)).status_code in (401, 403)      # not an administrator
    for _ in range(2):                                                                           # sent twice: once
        r = await api.post("/legal/acceptances", json=_body(device), headers=api.key)
        assert r.status_code == 201 and r.json()["status"] == "accepted", r.text

    email = _email()
    token = (await _register(api, email)).json()["token"]
    mine = {**api.key, "Authorization": f"Bearer {token}"}
    assert (await api.get("/legal/acceptances/me", headers=mine)).json()["status"] == "none"
    admin_mail = _email()
    admin_token = (await _register(api, admin_mail)).json()["token"]
    await _admin(admin_mail)
    admin = {"Authorization": f"Bearer {admin_token}"}

    async def line():
        r = await api.get("/legal/acceptances", params={"search": device}, headers=admin)
        assert r.status_code == 200, r.text
        assert r.json()["total"] == 1
        return r.json()["items"][0]

    async def found(status):
        r = await api.get("/users/", params={"search": email, "legal": status}, headers=admin)
        assert r.status_code == 200, r.text
        return [u["legal"]["status"] for u in r.json()["items"]]

    got = await line()
    assert got["user"] is None and got["status"] == "accepted" and got["device_model"] == "Test phone"
    assert got["documents"][0]["accepted_at"].startswith("2026-12-18T10:00:00")
    assert await found("none") == ["none"] and await found("accepted") == []

    r = await api.post("/legal/acceptances", json=_body(device), headers=mine)                   # after sign-in
    assert r.status_code == 201 and r.json()["status"] == "accepted"
    got = await line()                                                                           # the same line, named
    assert got["user"]["email"] == email
    assert await found("accepted") == ["accepted"] and await found("none") == []
    r = await api.get("/legal/acceptances", params={"search": email, "who": "account"}, headers=admin)
    assert r.json()["total"] == 1

    r = await api.post("/legal/acceptances/withdraw", json={"device_id": device}, headers=mine)
    assert r.status_code == 204
    assert (await line())["status"] == "withdrawn" and await found("withdrawn") == ["withdrawn"]
    assert (await api.get("/legal/acceptances/me", headers=mine)).json()["status"] == "withdrawn"
    r = await api.post("/legal/acceptances", json=_body(device, at="2026-12-18T10:05:00Z"), headers=mine)
    assert r.json()["status"] == "accepted" and (await line())["status"] == "accepted"


@db_only
async def test_an_older_text_is_outdated_and_the_clock_cannot_run_ahead(api):  # noqa: F811
    device = str(uuid.uuid4())
    r = await api.post("/legal/acceptances", json=_body(device, terms="2020-01-01"), headers=api.key)
    assert r.json()["status"] == "outdated"
    r = await api.post("/legal/acceptances", json=_body(device, at="2099-01-01T00:00:00Z"), headers=api.key)
    assert r.json()["status"] == "accepted" and not r.json()["at"].startswith("2099")


@db_only
async def test_another_phone_cannot_answer_for_mine(api):  # noqa: F811
    r = await api.post("/vehicles/register", json={"vehicle_id": (device := str(uuid.uuid4())), "type": "private"}, headers=api.key)
    assert r.status_code in (200, 201), r.text
    secret = r.json()["device_secret"]
    r = await api.post("/legal/acceptances", json=_body(device), headers=api.key)
    assert r.status_code == 403 and r.json()["detail"]["code"] == "device_secret_invalid"
    r = await api.post("/legal/acceptances", json=_body(device), headers={**api.key, "X-Device-Secret": secret})
    assert r.status_code == 201
