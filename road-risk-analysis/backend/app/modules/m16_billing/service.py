"""
Paid access to the mobile app once its free trial is over.

Settings → Mobile app → Subscriptions (`billing` section): sales open or not, the three plans (day, month,
year: price in francs and days) and the methods offered (MTN Mobile Money, Orange Money). Paying needs an
account: a guest whose trial is over creates one first.

A payment is made by the server from the plan in force (never from the amount the phone would send), sent
to the operator (providers/), then checked until the operator says it is paid or refused: when the app
asks for it, when the operator calls back, and by the worker every minute. Paid, it adds its days to the
account once, from the latest of now, the end of what is already paid and the end of the free trial, so
paying early wastes no free or paid day. Fifteen minutes without an answer: expired.
"""
import hashlib
import hmac
import logging
import re
from datetime import datetime, timedelta, timezone

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.settings_service import PLAN_KEYS, BillingSettings, PlanSettings, TrialSettings, get_cached
from app.modules.m01_security import trial as trial_svc
from app.modules.m01_security.models.app_trial import AppTrial
from app.modules.m01_security.models.user import User
from app.modules.m16_billing import providers
from app.modules.m16_billing.models.billing import Payment, Subscription

log = logging.getLogger(__name__)

PENDING_MINUTES = 15            # without an answer from the operator: expired
CHECK_EVERY_S = 4               # the operator is asked at most this often for one payment


class BillingError(Exception):
    def __init__(self, status: int, code: str, message: str, **extra) -> None:
        super().__init__(message)
        self.status, self.code, self.message, self.extra = status, code, message, extra


def utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None, microsecond=0)


def msisdn(raw: str) -> str | None:
    """A Cameroonian mobile number as 2376XXXXXXXX, from what was typed (spaces, +237, 00237 allowed)."""
    digits = re.sub(r"\D", "", raw or "")
    if digits.startswith("00237"):
        digits = digits[5:]
    elif digits.startswith("237") and len(digits) == 12:
        digits = digits[3:]
    return f"237{digits}" if re.fullmatch(r"6\d{8}", digits) else None


def masked(number: str) -> str:
    """6 •• •• 12 34: enough to recognise one's number, for lists."""
    local = number[-9:]
    return f"{local[0]} •• •• {local[5:7]} {local[7:9]}"


def plan_of(cfg: BillingSettings, key: str) -> PlanSettings | None:
    return getattr(cfg, key) if key in PLAN_KEYS else None


def method_on(cfg: BillingSettings, key: str) -> bool:
    return key in providers.METHODS and bool(getattr(cfg, f"{key}_enabled", False))


def methods(cfg: BillingSettings) -> list[dict]:
    """Every method with whether the console offers it and whether the server can use it."""
    out = []
    for key in providers.METHODS:
        p = providers.get(key)
        out.append({"key": key, "label": p.label, "enabled": method_on(cfg, key),
                    "configured": p.configured(), "simulated": providers.simulated()})
    return out


def offer(cfg: BillingSettings, trial_cfg: TrialSettings) -> dict:
    """What the app shows: the plans on sale and the methods it can use now."""
    plans = [{"key": k, "price": p.price, "days": p.days} for k in PLAN_KEYS if (p := plan_of(cfg, k)) and p.enabled]
    usable = [m for m in methods(cfg) if m["enabled"] and m["configured"]]
    # "listed": the prices are shown; "open": they can be paid too (an operator's access is configured)
    return {"open": bool(cfg.enabled and plans and usable), "listed": bool(cfg.enabled and plans),
            "currency": cfg.currency, "plans": plans,
            "methods": [{"key": m["key"], "label": m["label"]} for m in usable],
            "simulated": providers.simulated(), "trial_days": trial_cfg.days}


def callback_url(payment_id: str, method: str) -> str | None:
    base = settings.PAYMENT_CALLBACK_BASE_URL.rstrip("/")
    return f"{base}/billing/callbacks/{method}/{payment_id}?t={callback_token(payment_id)}" if base else None


def callback_token(payment_id: str) -> str:
    return hmac.new(settings.SECRET_KEY.encode(), f"billing:{payment_id}".encode(), hashlib.sha256).hexdigest()[:32]


RECEIPT_LINK_S = 600            # how long the address of a receipt stays good


def receipt_token(payment_id: str, expires: int) -> str:
    """Signs the address of one receipt until `expires` (Unix seconds): the phone's browser, which downloads the
    PDF, carries neither the app's key nor the account's session."""
    return hmac.new(settings.SECRET_KEY.encode(), f"receipt:{payment_id}:{expires}".encode(), hashlib.sha256).hexdigest()[:40]


def _request(p: Payment) -> providers.Request:
    return providers.Request(payment_id=p.id, amount=p.amount, currency=p.currency, msisdn=p.msisdn,
                             description=f"Waka Fine {p.days} j", callback_url=callback_url(p.id, p.method),
                             sent_at=p.created_at.replace(tzinfo=timezone.utc).timestamp())


async def paid_until(db: AsyncSession, user_id: str) -> datetime | None:
    sub = await db.get(Subscription, user_id)
    return sub.paid_until if sub else None


async def subscriptions_of(db: AsyncSession, user_ids: list[str]) -> dict[str, Subscription]:
    if not user_ids:
        return {}
    return {s.user_id: s for s in (await db.execute(select(Subscription).where(Subscription.user_id.in_(user_ids)))).scalars()}


async def create(db: AsyncSession, user: User, plan: str, method: str, phone: str, *,
                 device_id: str | None = None, app_version: str | None = None) -> Payment:
    cfg: BillingSettings = await get_cached(db, "billing")  # type: ignore[assignment]
    p = plan_of(cfg, plan)
    if not cfg.enabled or p is None or not p.enabled:
        raise BillingError(409, "sales_closed", "This plan is not on sale.")
    if not method_on(cfg, method) or not providers.get(method).configured():
        raise BillingError(409, "method_unavailable", "This payment method is not available.")
    number = msisdn(phone)
    if number is None:
        raise BillingError(422, "phone_invalid", "Enter a Cameroonian mobile number of 9 digits starting with 6.")
    now = utcnow()
    waiting = (await db.execute(select(Payment).where(
        Payment.user_id == user.id, Payment.status == "pending",
        Payment.created_at > now - timedelta(minutes=PENDING_MINUTES)).limit(1))).scalar_one_or_none()
    if waiting is not None:
        await refresh(db, waiting, force=True)
        if waiting.status == "pending":
            raise BillingError(409, "payment_pending", "A payment is waiting for confirmation on the phone.",
                               payment_id=waiting.id)
    pay = Payment(user_id=user.id, plan=plan, days=p.days, amount=p.price, currency=cfg.currency, method=method,
                  simulated=providers.simulated(), msisdn=number, status="pending", device_id=device_id,
                  app_version=app_version, created_at=now)
    db.add(pay)
    await db.commit()                     # kept even if the operator does not answer
    try:
        out = await providers.get(method).start(_request(pay))
    except providers.ProviderError as exc:
        log.warning("billing: %s start failed: %s", method, exc)
        out = providers.Outcome("failed", reason="unreachable", said=str(exc)[:200])
    await _apply(db, pay, out)
    await db.commit()
    return pay


async def refresh(db: AsyncSession, pay: Payment, *, force: bool = False) -> Payment:
    """Asks the operator where a pending payment stands (at most every CHECK_EVERY_S unless forced)."""
    if pay.status != "pending":
        return pay
    now = utcnow()
    if not force and pay.checked_at and (now - pay.checked_at).total_seconds() < CHECK_EVERY_S:
        return pay
    if pay.provider_ref:
        try:
            out = await providers.get(pay.method).check(pay.provider_ref, _request(pay))
        except providers.ProviderError as exc:
            log.warning("billing: %s check failed: %s", pay.method, exc)
            out = providers.Outcome("pending", said=str(exc)[:200])
        await _apply(db, pay, out)
    if pay.status == "pending" and now - pay.created_at > timedelta(minutes=PENDING_MINUTES):
        pay.status, pay.reason = "failed", "expired"
    pay.checked_at = now
    await db.commit()
    return pay


async def _apply(db: AsyncSession, pay: Payment, out: providers.Outcome) -> None:
    if out.reference and not pay.provider_ref:
        pay.provider_ref = out.reference
    if out.said:
        pay.provider_said = out.said[:200]
    if out.status == "successful":
        pay.status, pay.reason = "successful", None
        pay.provider_txn = out.transaction or pay.provider_txn
        pay.paid_at = pay.paid_at or utcnow()
        await _activate(db, pay)
    elif out.status == "failed":
        pay.status, pay.reason = "failed", out.reason or "refused"


async def _activate(db: AsyncSession, pay: Payment) -> None:
    """Adds the payment's days to the account, once."""
    if pay.period_start is not None:
        return
    now = utcnow()
    sub = (await db.execute(select(Subscription).where(Subscription.user_id == pay.user_id)
                            .with_for_update())).scalar_one_or_none()
    start = max(now, sub.paid_until if sub else now, await _trial_end(db, pay.user_id, now) or now)
    pay.period_start, pay.period_end = start, start + timedelta(days=pay.days)
    if sub is None:
        db.add(Subscription(user_id=pay.user_id, paid_until=pay.period_end, plan=pay.plan, updated_at=now))
    else:
        sub.paid_until, sub.plan, sub.updated_at = pay.period_end, pay.plan, now


async def _trial_end(db: AsyncSession, user_id: str, now: datetime) -> datetime | None:
    cfg: TrialSettings = await get_cached(db, "trial")  # type: ignore[assignment]
    row = (await db.execute(select(AppTrial).where(AppTrial.user_id == user_id))).scalar_one_or_none()
    v = trial_svc.verdict(cfg, row, now=now)
    return v["ends_at"] if v["state"] == "open" else None


async def refresh_pending_of(db: AsyncSession, user_id: str) -> None:
    """The account's payments still waiting (the app asks at each start)."""
    rows = (await db.execute(select(Payment).where(Payment.user_id == user_id, Payment.status == "pending"))).scalars().all()
    for p in rows:
        await refresh(db, p)


async def refresh_all_pending(db: AsyncSession) -> int:
    """Every payment still waiting (the worker, every minute)."""
    rows = (await db.execute(select(Payment).where(Payment.status == "pending").order_by(Payment.created_at)
                             .limit(200))).scalars().all()
    for p in rows:
        await refresh(db, p)
    return len(rows)


async def summary(db: AsyncSession) -> dict:
    now = utcnow()
    month = now.replace(day=1, hour=0, minute=0, second=0)
    trial_cfg: TrialSettings = await get_cached(db, "trial")  # type: ignore[assignment]
    floor = trial_svc.switched_on(trial_cfg)
    in_trial = 0
    if trial_cfg.enabled:
        start = func.greatest(AppTrial.first_seen_at, floor) if floor else AppTrial.first_seen_at
        ends = start + func.make_interval(0, 0, 0, trial_cfg.days + AppTrial.extra_days)
        in_trial = (await db.execute(select(func.count()).select_from(AppTrial).where(
            AppTrial.device_id.is_not(None), ends > now))).scalar_one()
    paying = (await db.execute(select(func.count()).select_from(Subscription)
                               .where(Subscription.paid_until > now))).scalar_one()
    revenue = (await db.execute(select(func.coalesce(func.sum(Payment.amount), 0)).where(
        Payment.status == "successful", Payment.simulated.is_(False), Payment.paid_at >= month))).scalar_one()
    pending = (await db.execute(select(func.count()).select_from(Payment)
                                .where(Payment.status == "pending"))).scalar_one()
    paid_month = (await db.execute(select(func.count()).select_from(Payment).where(
        Payment.status == "successful", Payment.paid_at >= month))).scalar_one()
    cfg: BillingSettings = await get_cached(db, "billing")  # type: ignore[assignment]
    return {"phones_in_trial": in_trial, "subscribers": paying, "revenue_month": int(revenue),
            "payments_month": paid_month, "pending": pending, "currency": cfg.currency,
            "methods": methods(cfg), "simulated": providers.simulated()}
