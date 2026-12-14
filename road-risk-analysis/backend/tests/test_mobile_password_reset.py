"""Password reset in the mobile app: a six-digit code by e-mail, typed in the app with the new password
(POST /auth/mobile/password/forgot, POST /auth/mobile/password/reset). The routes are driven directly,
with the database, Redis and the e-mail server replaced by stand-ins."""
import re
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app.core import rate_limit
from app.core.email_service import render_reset_code
from app.core.settings_service import SecuritySettings, SmtpSettings
from app.modules.m01_security.routes import auth as a
from app.modules.m01_security.schemas import MobileForgotPasswordIn, MobileResetPasswordIn
from tests.fake_redis import FakeRedis

GOOD = "Nouveau-passe-2026"
CLIENT = SimpleNamespace(kind="client", label="mobile-app", user=None)


class Db:
    def __init__(self):
        self.commits = 0

    def add(self, row):
        pass

    async def commit(self):
        self.commits += 1


@pytest.fixture
def world(monkeypatch):
    """One app account and one console account; what leaves by e-mail is kept in `sent`."""
    users = {
        "awa@example.com": SimpleNamespace(id="u-app", email="awa@example.com", full_name="Awa", account_type="mobile",
                                           status=a.UserStatus.active, language=SimpleNamespace(value="fr"),
                                           password_hash="old", password_changed_at=None, failed_login_count=3,
                                           locked_until="later"),
        "chef@example.com": SimpleNamespace(id="u-staff", email="chef@example.com", full_name="Chef", account_type="staff",
                                            status=a.UserStatus.active, language=SimpleNamespace(value="en"),
                                            password_hash="old", password_changed_at=None, failed_login_count=0,
                                            locked_until=None),
        "gone@example.com": SimpleNamespace(id="u-off", email="gone@example.com", full_name="Gone", account_type="mobile",
                                            status=a.UserStatus.inactive, language=SimpleNamespace(value="en"),
                                            password_hash="old", password_changed_at=None, failed_login_count=0,
                                            locked_until=None),
    }
    w = SimpleNamespace(users=users, sent=[], audits=[], revoked=[], redis=FakeRedis(), smtp=True, db=Db())

    async def find_user(db, ident):
        return users.get(ident.strip().lower())

    async def section(db, name):
        assert name == "smtp"
        return SmtpSettings(host="smtp.example.com", username="u", password="p") if w.smtp else SmtpSettings()

    async def security(db):
        return SecuritySettings()

    async def send(db, to, subject, text, html=None):
        w.sent.append(SimpleNamespace(to=to, subject=subject, text=text))

    async def record_now(request, action, **kw):
        w.audits.append((action, kw.get("outcome", "success"), (kw.get("details") or {})))

    def record(db, request, action, **kw):
        w.audits.append((action, "success", (kw.get("details") or {})))

    async def revoke(db, user_id):
        w.revoked.append(user_id)

    async def link(db, user, minutes):
        return "https://console.example/reset-password?token=LONG"

    monkeypatch.setattr(a, "find_user", find_user)
    monkeypatch.setattr(a, "get_section", section)
    monkeypatch.setattr(a, "security_settings", security)
    monkeypatch.setattr(a, "send_email", send)
    monkeypatch.setattr(a, "revoke_sessions", revoke)
    monkeypatch.setattr(a, "issue_reset_link", link)
    monkeypatch.setattr(a.audit, "record_now", record_now)
    monkeypatch.setattr(a.audit, "record", record)
    monkeypatch.setattr(a, "get_redis", lambda: w.redis.aio)
    monkeypatch.setattr(rate_limit, "get_redis", lambda: w.redis.aio)
    monkeypatch.setattr(a, "hash_password", lambda p: f"hashed:{p}")
    return w


async def forgot(w, email):
    return await a.mobile_forgot_password(MobileForgotPasswordIn(email=email), request=None, db=w.db, client=CLIENT)


async def reset(w, email, code, password=GOOD):
    return await a.mobile_reset_password(MobileResetPasswordIn(email=email, code=code, new_password=password),
                                         request=None, db=w.db, client=CLIENT)


def code_of(mail) -> str:
    return re.search(r"\b(\d{6})\b", mail.text).group(1)


def next_minute(w, user_id="u-app"):
    w.redis.delete(f"ratelimit:reset_code_minute:{user_id}")


async def test_the_code_of_the_e_mail_sets_the_new_password(world):
    out = await forgot(world, " Awa@Example.com ")
    assert out.message == a._GENERIC_CODE
    (mail,) = world.sent
    assert mail.to == "awa@example.com" and "Ym@ne IDA" in mail.subject and "15 minutes" in mail.text
    code = code_of(mail)
    assert code in mail.subject and code not in str(world.redis.kv)           # stored hashed
    out = await reset(world, "awa@example.com", code)
    awa = world.users["awa@example.com"]
    assert awa.password_hash == f"hashed:{GOOD}" and awa.failed_login_count == 0 and awa.locked_until is None
    assert world.revoked == ["u-app"] and world.db.commits == 1
    assert ("auth.password.reset", "success", {"method": "code", "client": "mobile-app"}) in world.audits
    with pytest.raises(HTTPException) as e:                                    # a code works once
        await reset(world, "awa@example.com", code)
    assert e.value.status_code == 400 and e.value.detail["code"] == "invalid_reset_code"


@pytest.mark.parametrize("email", ["nobody@example.com", "gone@example.com", "not-an-address"])
async def test_same_answer_and_no_e_mail_without_an_active_account(world, email):
    assert (await forgot(world, email)).message == a._GENERIC_CODE
    assert world.sent == [] and world.redis.kv == {}
    with pytest.raises(HTTPException) as e:
        await reset(world, email, "123456")
    assert e.value.detail["code"] == "invalid_reset_code"


async def test_a_wrong_code_five_times_kills_the_code(world):
    await forgot(world, "awa@example.com")
    code = code_of(world.sent[0])
    wrong = "000000" if code != "000000" else "111111"
    for _ in range(a.RESET_CODE_TRIES):
        with pytest.raises(HTTPException) as e:
            await reset(world, "awa@example.com", wrong)
        assert e.value.detail["code"] == "invalid_reset_code"
    with pytest.raises(HTTPException):
        await reset(world, "awa@example.com", code)                            # the right one, too late
    assert world.users["awa@example.com"].password_hash == "old"


async def test_four_wrong_codes_leave_the_right_one_usable(world):
    await forgot(world, "awa@example.com")
    code = code_of(world.sent[0])
    wrong = "000000" if code != "000000" else "111111"
    for _ in range(a.RESET_CODE_TRIES - 1):
        with pytest.raises(HTTPException):
            await reset(world, "awa@example.com", wrong)
    await reset(world, "awa@example.com", code)
    assert world.users["awa@example.com"].password_hash == f"hashed:{GOOD}"


async def test_ten_wrong_answers_an_hour_whatever_the_number_of_codes(world):
    for _ in range(3):                                                         # three codes, four wrong answers each
        await forgot(world, "awa@example.com")
        next_minute(world)
        code = code_of(world.sent[-1])
        wrong = "000000" if code != "000000" else "111111"
        for _ in range(a.RESET_CODE_TRIES - 1):
            with pytest.raises(HTTPException):
                await reset(world, "awa@example.com", wrong)
    assert 3 * (a.RESET_CODE_TRIES - 1) > a.RESET_WRONG_PER_HOUR
    with pytest.raises(HTTPException):                                         # the third code died at the eleventh
        await reset(world, "awa@example.com", code)
    assert world.users["awa@example.com"].password_hash == "old"


async def test_one_e_mail_a_minute_and_five_an_hour(world):
    await forgot(world, "awa@example.com")
    await forgot(world, "awa@example.com")                                     # the same minute
    assert len(world.sent) == 1
    for _ in range(10):
        next_minute(world)
        await forgot(world, "awa@example.com")
    assert len(world.sent) == a.RESET_CODES_PER_HOUR


async def test_a_new_code_replaces_the_one_before(world):
    await forgot(world, "awa@example.com")
    next_minute(world)
    await forgot(world, "awa@example.com")
    first, second = code_of(world.sent[0]), code_of(world.sent[1])
    if first != second:
        with pytest.raises(HTTPException):
            await reset(world, "awa@example.com", first)
    await reset(world, "awa@example.com", second)
    assert world.users["awa@example.com"].password_hash == f"hashed:{GOOD}"


async def test_a_weak_password_keeps_the_code(world):
    await forgot(world, "awa@example.com")
    code = code_of(world.sent[0])
    with pytest.raises(HTTPException) as e:
        await reset(world, "awa@example.com", code, password="short")
    assert e.value.status_code == 422 and e.value.detail["code"] == "weak_password"
    await reset(world, "awa@example.com", code)
    assert world.users["awa@example.com"].password_hash == f"hashed:{GOOD}"


async def test_a_console_account_gets_the_console_link_not_a_code(world):
    assert (await forgot(world, "chef@example.com")).message == a._GENERIC_CODE
    (mail,) = world.sent
    assert "reset-password?token=LONG" in mail.text and not re.search(r"\b\d{6}\b", mail.text)
    assert world.redis.get("auth:reset_code:u-staff") is None
    with pytest.raises(HTTPException):
        await reset(world, "chef@example.com", "123456")


async def test_without_an_e_mail_server_everybody_is_told(world):
    world.smtp = False
    for email in ("awa@example.com", "nobody@example.com"):
        with pytest.raises(HTTPException) as e:
            await forgot(world, email)
        assert e.value.status_code == 503 and e.value.detail["code"] == "email_unavailable"
    assert world.sent == []


def test_the_code_is_six_digits():
    for bad in ("12345", "1234567", "12a456", " 123456"):
        with pytest.raises(ValueError):
            MobileResetPasswordIn(email="a@b.co", code=bad, new_password="x")


@pytest.mark.parametrize("lang,word", [("en", "code"), ("fr", "mot de passe"), ("es", "contraseña"), ("de", "code")])
def test_the_e_mail_in_the_account_language(lang, word):
    subject, text = render_reset_code(lang, name="Awa", minutes=15, code="482913")
    assert "482913" in subject and "482913" in text and word in text and "Awa" in text and "{" not in subject + text


def test_the_routes_are_rate_limited_per_address():
    assert rate_limit.rule_for("POST", "/auth/mobile/password/forgot") == "RATE_LIMIT_AUTH_PER_MIN"
    assert rate_limit.rule_for("POST", "/auth/mobile/password/reset") == "RATE_LIMIT_AUTH_PER_MIN"


def test_the_app_key_may_call_the_two_routes():
    from app.api.router import _AUTH_CLIENT
    assert {("POST", "/auth/mobile/password/forgot"), ("POST", "/auth/mobile/password/reset")} <= _AUTH_CLIENT
