"""Paid access to the mobile app (app/modules/m16_billing): numbers, plans, the stand-in operator, then the whole
path on a throwaway database (RUN_DB_TESTS=1): trial over → account → Mobile Money → paid → the app opens."""
import time
import uuid
from datetime import datetime, timedelta

import pytest

from app.core.config import settings
from app.core.settings_service import BillingSettings, TrialSettings
from app.modules.m16_billing import providers, service as svc
from app.modules.m16_billing.providers import simulator
from tests.test_legal import _admin
from tests.test_mobile_auth import _email, _register, api, db_only  # noqa: F401  (`api` is a fixture)
from tests.test_trial import _age, _set_start, _settings


def test_numbers():
    for typed in ("677 12 34 56", "+237 677123456", "00237677123456", "237677123456", "6-77-12-34-56"):
        assert svc.msisdn(typed) == "237677123456", typed
    for bad in ("", "77123456", "577123456", "2376771234567", "abc"):
        assert svc.msisdn(bad) is None, bad
    assert svc.masked("237677123456") == "6 •• •• 34 56"


def test_plans_and_offer():
    cfg = BillingSettings()
    assert (cfg.day.price, cfg.month.price, cfg.year.price) == (200, 4000, 40000)
    assert (cfg.day.days, cfg.month.days, cfg.year.days) == (1, 30, 365)
    assert TrialSettings().days == 15
    merged = BillingSettings.merge_patch(cfg.model_dump(), {"month": {"price": 4500}})
    assert BillingSettings(**merged).month.days == 30 and BillingSettings(**merged).month.price == 4500
    trial = TrialSettings()
    assert svc.offer(cfg, trial)["open"] is False                               # sales closed
    assert svc.offer(cfg, trial)["listed"] is False
    on = BillingSettings(enabled=True)
    assert svc.offer(on, trial)["open"] is providers.simulated()                # no credentials on the laptop
    assert svc.offer(on, trial)["listed"] is True                               # the prices show all the same
    nobody = on.model_copy(update={"mtn_enabled": False, "orange_enabled": False})
    assert svc.offer(nobody, trial)["open"] is False and svc.offer(nobody, trial)["listed"] is True


def test_simulator(monkeypatch):
    sim = simulator.Simulator("mtn", "MTN Mobile Money")
    req = lambda number, ago: providers.Request("p", 200, "XAF", number, "x", None, time.time() - ago)  # noqa: E731
    run = lambda r: __import__("asyncio").run(sim.check("sim-p", r))  # noqa: E731
    assert run(req("237677123456", 0)).status == "pending"
    assert run(req("237677123456", 60)).status == "successful"
    assert run(req("237677123499", 60)).status == "failed"
    assert run(req("237677123498", 600)).status == "pending"


# ── API against a real database ──────────────────────────────────────────────

def test_receipt_pdf():
    from app.modules.m16_billing import receipt
    paid = datetime(2026, 12, 31, 23, 30)                      # 00:30 on 1 January in Cameroon
    common = dict(receipt="WF261231-ABC123", amount=4000, currency="XAF", plan="month", days=30, method="mtn",
                  phone="6 •• •• 34 56", paid_at=paid, period_start=paid, period_end=paid + timedelta(days=30),
                  email="someone@example.com", operator_ref=None)
    for lang in ("fr", "en", "es", "de"):                      # an unknown language falls back on French
        pdf = receipt.render(**common, name="A" * 90, lang=lang)
        assert pdf.startswith(b"%PDF") and len(pdf) > 20_000
    assert receipt.money(42000) == "42\u00a0000\u00a0FCFA" and receipt.money(200) == "200\u00a0FCFA"
    assert receipt.file_name("WF261231-ABC123", "en") == "Receipt-WakaFine-WF261231-ABC123.pdf"
    assert receipt.TEXTS["fr"]["day"](1, "janvier", 2027) == "1er janvier 2027"
    # an address is signed for one payment and one end
    t = svc.receipt_token("p1", 1000)
    assert len(t) == 40 and t != svc.receipt_token("p1", 1001) and t != svc.receipt_token("p2", 1000)
    assert t != svc.callback_token("p1")


async def _billing(**value):
    from app.core.db.session import AsyncSessionLocal
    from app.core import settings_service as ss
    async with AsyncSessionLocal() as db:
        await ss.update_section(db, "billing", value, None)
    ss.clear_cache()


@db_only
async def test_trial_over_then_paid(api, monkeypatch):  # noqa: F811
    monkeypatch.setattr(settings, "PAYMENT_SIMULATION", True)
    monkeypatch.setattr(simulator, "SIMULATED_AFTER_S", 0.0)
    monkeypatch.setattr(svc, "CHECK_EVERY_S", 0)
    await _settings(enabled=True, days=15)
    await _set_start(60)
    await _billing(enabled=True)
    check = lambda device, headers: api.post("/trial/check", json={"device_id": device}, headers=headers)  # noqa: E731

    r = (await api.get("/billing/offer", headers=api.key)).json()
    assert r["open"] and [p["key"] for p in r["plans"]] == ["day", "month", "year"] and r["trial_days"] == 15
    assert {m["key"] for m in r["methods"]} == {"mtn", "orange"}

    device = str(uuid.uuid4())
    await check(device, api.key)
    await _age(device_id=device)
    r = (await check(device, api.key)).json()
    assert (r["state"], r["account_required"], r["sales_open"]) == ("ended", True, True)

    body = {"plan": "month", "method": "mtn", "phone": "677 12 34 56", "device_id": device}
    assert (await api.post("/billing/payments", json=body, headers=api.key)).status_code == 401   # an account first

    r = await _register(api, email := _email())
    mine = {**api.key, "Authorization": f"Bearer {r.json()['token']}"}
    assert (await check(device, mine)).json()["state"] == "ended"
    assert (await api.post("/billing/payments", json={**body, "phone": "12345"}, headers=mine)).status_code == 422
    r = await api.post("/billing/payments", json={**body, "plan": "week"}, headers=mine)
    assert r.status_code == 422

    monkeypatch.setattr(simulator, "SIMULATED_AFTER_S", 3600.0)
    r = await api.post("/billing/payments", json=body, headers=mine)
    assert r.status_code == 201, r.text
    pay = r.json()
    assert (pay["status"], pay["amount"], pay["days"], pay["phone"]) == ("pending", 4000, 30, "6 •• •• 34 56")
    r = await api.post("/billing/payments", json=body, headers=mine)
    assert r.status_code == 409 and r.json()["detail"]["code"] == "payment_pending"

    monkeypatch.setattr(simulator, "SIMULATED_AFTER_S", 0.0)
    r = (await api.get(f"/billing/payments/{pay['id']}", headers=mine)).json()
    assert r["status"] == "successful" and r["receipt"].startswith("WF") and r["period_end"]
    r = (await check(device, mine)).json()
    assert (r["state"], r["plan"]) == ("paid", "month") and r["days_left"] in (29, 30), r

    # its receipt: an address good for a while, then the PDF without key or session
    r = await api.post(f"/billing/payments/{pay['id']}/receipt", params={"lang": "en"}, headers=mine)
    assert r.status_code == 200, r.text
    link = r.json()
    assert link["file_name"].startswith("Receipt-WakaFine-WF") and link["path"].startswith(f"/billing/receipts/{pay['id']}.pdf?")
    r = await api.get(link["path"])
    assert r.status_code == 200 and r.headers["content-type"] == "application/pdf" and r.content.startswith(b"%PDF")
    assert link["file_name"] in r.headers["content-disposition"]
    assert (await api.get(link["path"][:-10] + "0000000000")).status_code in (404, 422)        # altered
    past = int(time.time()) - 5
    r = await api.get(f"/billing/receipts/{pay['id']}.pdf", params={"e": past, "t": svc.receipt_token(pay["id"], past)})
    assert r.status_code == 404                                                                 # expired
    assert (await api.post(f"/billing/payments/{pay['id']}/receipt", headers=api.key)).status_code == 401

    # a second payment adds to the first
    r = await api.post("/billing/payments", json={**body, "plan": "day", "method": "orange"}, headers=mine)
    assert r.json()["status"] in ("pending", "successful")
    r = (await api.get(f"/billing/payments/{r.json()['id']}", headers=mine)).json()
    assert r["status"] == "successful"
    mine_list = (await api.get("/billing/payments", headers=mine)).json()
    assert len(mine_list["items"]) == 2 and mine_list["subscription"]["active"]
    assert (await check(device, mine)).json()["days_left"] in (30, 31)

    # refused by the customer
    r = await api.post("/billing/payments", json={**body, "phone": "677123499"}, headers=mine)
    r = (await api.get(f"/billing/payments/{r.json()['id']}", headers=mine)).json()
    assert (r["status"], r["reason"]) == ("failed", "refused")
    r2 = await api.post(f"/billing/payments/{r['id']}/receipt", headers=mine)
    assert r2.status_code == 409 and r2.json()["detail"]["code"] == "receipt_unavailable"

    # someone else's payment, a forged call-back
    other = {**api.key, "Authorization": f"Bearer {(await _register(api, _email())).json()['token']}"}
    assert (await api.get(f"/billing/payments/{pay['id']}", headers=other)).status_code == 404
    assert (await api.post(f"/billing/payments/{pay['id']}/receipt", headers=other)).status_code == 404
    assert (await api.post(f"/billing/callbacks/mtn/{pay['id']}?t=nope")).status_code == 404
    assert (await api.post(f"/billing/callbacks/mtn/{pay['id']}?t={svc.callback_token(pay['id'])}")).status_code == 200

    # the console
    admin_mail = _email()
    admin = {"Authorization": f"Bearer {(await _register(api, admin_mail)).json()['token']}"}
    await _admin(admin_mail)
    s = (await api.get("/billing/admin/summary", headers=admin)).json()
    assert s["subscribers"] >= 1 and s["simulated"] and s["revenue_month"] == 0     # simulated money is not counted
    r = (await api.get("/billing/admin/payments", params={"q": email}, headers=admin)).json()
    assert r["total"] == 3 and r["items"][0]["user_email"] == email
    assert (await api.get("/billing/admin/summary", headers=mine)).status_code in (401, 403)
    r = await api.get("/users/", params={"search": email}, headers=admin)
    assert r.json()["items"][0]["subscription"]["plan"] == "day"

    await _billing(enabled=False)
    await _settings(enabled=False)


@db_only
async def test_paying_during_the_trial_wastes_no_free_day(api, monkeypatch):  # noqa: F811
    monkeypatch.setattr(settings, "PAYMENT_SIMULATION", True)
    monkeypatch.setattr(simulator, "SIMULATED_AFTER_S", 0.0)
    monkeypatch.setattr(svc, "CHECK_EVERY_S", 0)
    await _settings(enabled=True, days=15)
    await _set_start(60)
    await _billing(enabled=True)
    r = await _register(api, _email())
    mine = {**api.key, "Authorization": f"Bearer {r.json()['token']}"}
    device = str(uuid.uuid4())
    assert (await api.post("/trial/check", json={"device_id": device}, headers=mine)).json()["state"] == "open"
    r = await api.post("/billing/payments", json={"plan": "day", "method": "mtn", "phone": "699000000"}, headers=mine)
    r = (await api.get(f"/billing/payments/{r.json()['id']}", headers=mine)).json()
    start = datetime.fromisoformat(r["period_start"]).replace(tzinfo=None)
    assert start > datetime.utcnow() + timedelta(days=14)                          # after the 15 free days
    await _billing(enabled=False)
    await _settings(enabled=False)


def test_amount_never_comes_from_the_phone():
    from app.modules.m16_billing.routes import PaymentIn
    assert "amount" not in PaymentIn.model_fields and "days" not in PaymentIn.model_fields
    with pytest.raises(ValueError):
        PaymentIn(plan="month", method="wave", phone="677123456")
