"""
/billing — paid access to the mobile app (app.modules.m16_billing.service):

  GET    /billing/offer                             the app: plans on sale and methods it can use
  POST   /billing/payments                          the app, signed in: pay a plan by Mobile Money
  GET    /billing/payments                          the app, signed in: the account's payments and its subscription
  GET    /billing/payments/{payment_id}             the app, signed in: one payment (asks the operator while pending)
  POST   /billing/payments/{payment_id}/receipt     the app, signed in: the address of the receipt (PDF), good 10 minutes
  GET    /billing/receipts/{payment_id}.pdf         the phone's browser: the receipt, by that address
  POST   /billing/callbacks/{method}/{payment_id}   the operators: a payment was decided (makes the server check it)
  GET    /billing/admin/summary                     console: figures and the state of each method
  GET    /billing/admin/payments                    console: every payment
  POST   /billing/admin/payments/{payment_id}/check console: ask the operator again
"""
import hmac
import time
from datetime import datetime, timezone
from typing import Literal, Optional

from fastapi import APIRouter, Depends, Path, Query, Request, Response
from pydantic import BaseModel, Field
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import Principal, account_user, api_client, api_error, require
from app.api.openapi import err, errors
from app.core import audit, rate_limit
from app.core.audit import client_ip
from app.core.db.session import get_db
from app.core.settings_service import get_cached
from app.modules.m01_security.models.user import User
from app.modules.m16_billing import receipt as receipt_pdf
from app.modules.m16_billing import service as svc
from app.modules.m16_billing.models.billing import Payment

router = APIRouter()

PAYMENTS_PER_HOUR = 12          # per account
POLLS_PER_MIN = 40              # per account
CALLBACKS_PER_MIN = 120         # per address
RECEIPTS_PER_MIN = 20           # per address

Plan = Literal["day", "month", "year"]
Method = Literal["mtn", "orange"]
State = Literal["pending", "successful", "failed"]
Lang = Literal["fr", "en", "es"]

_RATE = err(429, "rate_limited", "Too many requests. Please wait a minute and try again.")
_AUTH = err(401, "not_authenticated", "Please sign in.")
_404 = err(404, "payment_not_found", "Payment not found.")


def _utc(d: datetime | None) -> datetime | None:
    return d.replace(tzinfo=timezone.utc) if d else None


class PlanOut(BaseModel):
    key: Plan
    price: int = Field(..., description="Whole francs.")
    days: int


class MethodOut(BaseModel):
    key: Method
    label: str


class OfferOut(BaseModel):
    open: bool = Field(..., description="Sales open, with at least one plan and one method usable.")
    listed: bool = Field(False, description="Sales switched on with at least one plan: the app shows the prices, "
                                            "even while no method can take a payment yet (`open` false).")
    currency: str
    plans: list[PlanOut]
    methods: list[MethodOut]
    simulated: bool = Field(..., description="Test stack: no money moves.")
    trial_days: int = Field(..., description="Length of the free trial set in the console.")


class PaymentIn(BaseModel):
    plan: Plan
    method: Method
    phone: str = Field(..., min_length=9, max_length=20, description="The Mobile Money number that pays (9 digits, +237 allowed).")
    device_id: Optional[str] = Field(None, max_length=64, pattern=r"^[A-Za-z0-9._-]+$")
    app_version: Optional[str] = Field(None, max_length=32)


class PaymentOut(BaseModel):
    id: str
    plan: Plan
    days: int
    amount: int
    currency: str
    method: Method
    phone: str = Field(..., description="Masked: 6 •• •• 12 34.")
    status: State
    reason: Optional[str] = Field(None, description="Failed: refused | expired | unreachable | rejected.")
    receipt: Optional[str] = Field(None, description="Once paid.")
    simulated: bool
    created_at: datetime
    paid_at: Optional[datetime]
    period_start: Optional[datetime]
    period_end: Optional[datetime]


class ReceiptLinkOut(BaseModel):
    path: str = Field(..., description="To add to the API's address: /billing/receipts/{id}.pdf?e=…&t=…&lang=…")
    file_name: str
    expires_at: datetime


class SubscriptionOut(BaseModel):
    paid_until: Optional[datetime] = Field(None, description="UTC; empty when the account never paid.")
    plan: Optional[Plan] = None
    active: bool


class MyPaymentsOut(BaseModel):
    subscription: SubscriptionOut
    items: list[PaymentOut]


class AdminPaymentOut(PaymentOut):
    user_id: str
    user_email: Optional[str]
    user_name: Optional[str]
    provider_ref: Optional[str]
    provider_txn: Optional[str]
    provider_said: Optional[str]
    checked_at: Optional[datetime]
    app_version: Optional[str]


class AdminPaymentsOut(BaseModel):
    items: list[AdminPaymentOut]
    total: int


class MethodStateOut(BaseModel):
    key: Method
    label: str
    enabled: bool = Field(..., description="Offered in the console settings.")
    configured: bool = Field(..., description="The operator's credentials are set on the server.")
    simulated: bool


class SummaryOut(BaseModel):
    phones_in_trial: int
    subscribers: int = Field(..., description="Accounts whose paid access has not ended.")
    revenue_month: int = Field(..., description="Paid this calendar month (UTC), simulated payments left out.")
    payments_month: int
    pending: int
    currency: str
    methods: list[MethodStateOut]
    simulated: bool


def _out(p: Payment) -> dict:
    return {"id": p.id, "plan": p.plan, "days": p.days, "amount": p.amount, "currency": p.currency, "method": p.method,
            "phone": svc.masked(p.msisdn), "status": p.status, "reason": p.reason, "receipt": p.receipt,
            "simulated": p.simulated, "created_at": _utc(p.created_at), "paid_at": _utc(p.paid_at),
            "period_start": _utc(p.period_start), "period_end": _utc(p.period_end)}


def _raise(e: svc.BillingError):
    raise api_error(e.status, e.code, e.message, **e.extra)


async def _mine(db: AsyncSession, principal: Principal, payment_id: str) -> Payment:
    pay = await db.get(Payment, payment_id)
    if pay is None or pay.user_id != principal.user.id:
        raise api_error(404, "payment_not_found", "Payment not found.")
    return pay


@router.get("/offer", response_model=OfferOut, summary="Plans and payment methods")
async def offer(db: AsyncSession = Depends(get_db), principal: Principal = Depends(api_client)):
    """What the app shows on its plans page. `open` is false while sales are closed in the console or no
    method can be used; the app then says the offer is coming."""
    return svc.offer(await get_cached(db, "billing"), await get_cached(db, "trial"))  # type: ignore[arg-type]


@router.post("/payments", response_model=PaymentOut, status_code=201, summary="Pay a plan by Mobile Money",
             responses=errors(_AUTH, _RATE,
                              err(409, "sales_closed", "This plan is not on sale."),
                              err(409, "method_unavailable", "This payment method is not available."),
                              err(409, "payment_pending", "A payment is waiting for confirmation on the phone."),
                              err(422, "phone_invalid", "Enter a Cameroonian mobile number of 9 digits starting with 6.")))
async def pay(body: PaymentIn, db: AsyncSession = Depends(get_db), _client: Principal = Depends(api_client),
              principal: Principal = Depends(account_user)):
    """Sends a request to pay to the number given: the customer confirms it on that phone with their Mobile
    Money code. The answer is `pending` (or `failed` when the operator refused it at once); the app then
    asks GET /billing/payments/{id} until it is `successful` or `failed`. One payment waits at a time."""
    if not await rate_limit.allow(f"billing:pay:{principal.user.id}", PAYMENTS_PER_HOUR, 3600):
        raise api_error(429, "rate_limited", "Too many requests. Please wait a minute and try again.")
    try:
        p = await svc.create(db, principal.user, body.plan, body.method, body.phone,
                             device_id=body.device_id, app_version=body.app_version)
    except svc.BillingError as e:
        _raise(e)
    return _out(p)


@router.get("/payments", response_model=MyPaymentsOut, summary="The account's payments", responses=errors(_AUTH))
async def my_payments(db: AsyncSession = Depends(get_db), _client: Principal = Depends(api_client),
                      principal: Principal = Depends(account_user)):
    """The account's subscription and its 50 last payments, newest first."""
    await svc.refresh_pending_of(db, principal.user.id)
    rows = (await db.execute(select(Payment).where(Payment.user_id == principal.user.id)
                             .order_by(Payment.created_at.desc()).limit(50))).scalars().all()
    until = await svc.paid_until(db, principal.user.id)
    sub = (await svc.subscriptions_of(db, [principal.user.id])).get(principal.user.id)
    return {"subscription": {"paid_until": _utc(until), "plan": sub.plan if sub else None,
                             "active": bool(until and until > svc.utcnow())},
            "items": [_out(p) for p in rows]}


@router.get("/payments/{payment_id}", response_model=PaymentOut, summary="One payment",
            responses=errors(_AUTH, _404, _RATE))
async def my_payment(payment_id: str = Path(...), db: AsyncSession = Depends(get_db),
                     _client: Principal = Depends(api_client), principal: Principal = Depends(account_user)):
    """While `pending`, the server asks the operator (at most every few seconds)."""
    if not await rate_limit.allow(f"billing:poll:{principal.user.id}", POLLS_PER_MIN, 60):
        raise api_error(429, "rate_limited", "Too many requests. Please wait a minute and try again.")
    return _out(await svc.refresh(db, await _mine(db, principal, payment_id)))


@router.post("/payments/{payment_id}/receipt", response_model=ReceiptLinkOut, summary="Address of a receipt",
             responses=errors(_AUTH, _404, _RATE, err(409, "receipt_unavailable", "Only a paid payment has a receipt.")))
async def receipt_link(payment_id: str = Path(...), lang: Lang = Query("fr"), db: AsyncSession = Depends(get_db),
                       _client: Principal = Depends(api_client), principal: Principal = Depends(account_user)):
    """The address of the receipt of one of the account's paid payments, as a PDF in French, English or
    Spanish. It is good for 10 minutes and needs neither the app's key nor a session, so the app hands it to
    the phone's browser, which downloads the file."""
    if not await rate_limit.allow(f"billing:poll:{principal.user.id}", POLLS_PER_MIN, 60):
        raise api_error(429, "rate_limited", "Too many requests. Please wait a minute and try again.")
    pay = await _mine(db, principal, payment_id)
    if pay.status != "successful" or not pay.receipt:
        raise api_error(409, "receipt_unavailable", "Only a paid payment has a receipt.")
    expires = int(time.time()) + svc.RECEIPT_LINK_S
    return {"path": f"/billing/receipts/{pay.id}.pdf?e={expires}&t={svc.receipt_token(pay.id, expires)}&lang={lang}",
            "file_name": receipt_pdf.file_name(pay.receipt, lang),
            "expires_at": datetime.fromtimestamp(expires, timezone.utc)}


@router.get("/receipts/{payment_id}.pdf", summary="A receipt (PDF)", openapi_extra={"x-access": "public"},
            response_class=Response, responses={200: {"content": {"application/pdf": {}}}, **errors(_404, _RATE)})
async def receipt_file(request: Request, payment_id: str = Path(...),
                       e: int = Query(..., description="Until when the address is good (Unix seconds)."),
                       t: str = Query(..., description="The signature of the address."),
                       lang: Lang = Query("fr"), db: AsyncSession = Depends(get_db)):
    """The receipt, by the address POST /billing/payments/{id}/receipt gave. A wrong, altered or expired
    address answers as an unknown payment."""
    if not await rate_limit.allow(f"billing:receipt:{client_ip(request) or 'unknown'}", RECEIPTS_PER_MIN, 60):
        raise api_error(429, "rate_limited", "Too many requests. Please wait a minute and try again.")
    good = e >= time.time() and hmac.compare_digest(t, svc.receipt_token(payment_id, e))
    pay = await db.get(Payment, payment_id) if good else None
    if pay is None or pay.status != "successful" or not pay.receipt or not pay.paid_at:
        raise api_error(404, "payment_not_found", "Payment not found.")
    user = await db.get(User, pay.user_id)
    pdf = receipt_pdf.render(
        receipt=pay.receipt, amount=pay.amount, currency=pay.currency, plan=pay.plan, days=pay.days, method=pay.method,
        phone=svc.masked(pay.msisdn), paid_at=pay.paid_at, period_start=pay.period_start, period_end=pay.period_end,
        name=(user.full_name or "").strip() or None if user else None, email=user.email if user else None,
        operator_ref=pay.provider_txn, lang=lang)
    return Response(pdf, media_type="application/pdf", headers={
        "Content-Disposition": f'attachment; filename="{receipt_pdf.file_name(pay.receipt, lang)}"',
        "Cache-Control": "private, no-store"})


@router.put("/callbacks/{method}/{payment_id}", include_in_schema=False)       # some operators call back with PUT
@router.post("/callbacks/{method}/{payment_id}", summary="Operator call-back",
             openapi_extra={"x-access": "public"}, responses=errors(_404, _RATE))
async def callback(request: Request, method: Method = Path(...), payment_id: str = Path(...),
                   t: str = Query("", description="The token of this payment's call-back address."),
                   db: AsyncSession = Depends(get_db)):
    """Called by the operator once a payment is decided. What it says is not taken as such: the server
    asks the operator where the payment stands."""
    if not await rate_limit.allow(f"billing:cb:{client_ip(request) or 'unknown'}", CALLBACKS_PER_MIN, 60):
        raise api_error(429, "rate_limited", "Too many requests. Please wait a minute and try again.")
    pay = await db.get(Payment, payment_id)
    if pay is None or pay.method != method or not hmac.compare_digest(t, svc.callback_token(payment_id)):
        raise api_error(404, "payment_not_found", "Payment not found.")
    await svc.refresh(db, pay, force=True)
    return {"ok": True}


@router.get("/admin/summary", response_model=SummaryOut, summary="Subscription figures")
async def admin_summary(db: AsyncSession = Depends(get_db), _p: Principal = Depends(require("billing", "view"))):
    """Phones in their trial, accounts paying, money received this month, payments waiting, and whether each
    method is offered and set up on the server."""
    return await svc.summary(db)


@router.get("/admin/payments", response_model=AdminPaymentsOut, summary="Every payment")
async def admin_payments(status: Optional[State] = Query(None), method: Optional[Method] = Query(None),
                         q: Optional[str] = Query(None, max_length=100, description="E-mail, name, receipt or the last digits of the number."),
                         limit: int = Query(50, ge=1, le=200), offset: int = Query(0, ge=0),
                         db: AsyncSession = Depends(get_db), _p: Principal = Depends(require("billing", "view"))):
    """Newest first."""
    where = []
    if status:
        where.append(Payment.status == status)
    if method:
        where.append(Payment.method == method)
    if q and q.strip():
        term = q.strip()
        like = f"%{term.lower()}%"
        digits = "".join(c for c in term if c.isdigit())
        conds = [func.lower(User.email).like(like), func.lower(User.full_name).like(like),
                 func.upper(Payment.id).like(f"{term.upper().split('-')[-1][:6]}%")]
        if len(digits) >= 4:
            conds.append(Payment.msisdn.like(f"%{digits}"))
        where.append(or_(*conds))
    base = select(Payment, User).join(User, User.id == Payment.user_id).where(*where)
    total = (await db.execute(select(func.count()).select_from(base.subquery()))).scalar_one()
    rows = (await db.execute(base.order_by(Payment.created_at.desc()).limit(limit).offset(offset))).all()
    items = [{**_out(p), "user_id": u.id, "user_email": u.email, "user_name": u.full_name,
              "provider_ref": p.provider_ref, "provider_txn": p.provider_txn, "provider_said": p.provider_said,
              "checked_at": _utc(p.checked_at), "app_version": p.app_version} for p, u in rows]
    return {"items": items, "total": total}


@router.post("/admin/payments/{payment_id}/check", response_model=PaymentOut, summary="Ask the operator again",
             responses=errors(_404))
async def admin_check(request: Request, payment_id: str = Path(...), db: AsyncSession = Depends(get_db),
                      principal: Principal = Depends(require("billing", "edit"))):
    """For a payment still `pending`: the server asks the operator now. Audited as `billing.check`."""
    pay = await db.get(Payment, payment_id)
    if pay is None:
        raise api_error(404, "payment_not_found", "Payment not found.")
    before = pay.status
    await svc.refresh(db, pay, force=True)
    audit.record(db, request, "billing.check", principal=principal, object_type="payment", object_id=pay.id,
                 details={"before": before, "after": pay.status})
    await db.commit()
    return _out(pay)
