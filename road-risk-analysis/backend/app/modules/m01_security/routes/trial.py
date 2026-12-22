"""
/trial — the free trial of the mobile app (app.modules.m01_security.trial):

  POST   /trial/check                   the app, at each start: where this phone or account stands (trial or paid)
  PUT    /trial/accounts/{user_id}      administrators: extra days or no limit for an account
"""
import math
from datetime import datetime, timezone
from typing import Literal, Optional

from fastapi import APIRouter, Depends, Path, Request
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import Principal, api_client, api_error, require
from app.api.openapi import err, errors
from app.core import audit, rate_limit
from app.core.audit import client_ip
from app.core.db.session import get_db
from app.core.settings_service import BillingSettings, TrialSettings, get_cached
from app.modules.m01_security import trial as svc
from app.modules.m01_security.models.user import User
from app.modules.m01_security.schemas import AccountTrialOut, trial_out
from app.modules.m10_collision.device_auth import check_owner
from app.modules.m16_billing import service as billing

router = APIRouter()

CHECKS_PER_HOUR = 240           # per address: several phones may share one

_RATE = err(429, "rate_limited", "Too many requests. Please wait a minute and try again.")
_E_SECRET = err(403, "device_secret_invalid", "This vehicle belongs to another device.")
_E_404 = err(404, "not_found", "User not found.")


class TrialCheckIn(BaseModel):
    device_id: str = Field(..., min_length=8, max_length=64, pattern=r"^[A-Za-z0-9._-]+$",
                           description="The phone's random id (its vehicle id).")
    app_version: Optional[str] = Field(None, max_length=32, examples=["1.3.3"])


class TrialCheckOut(BaseModel):
    state: Literal["off", "open", "paid", "ended", "unlimited"] = Field(
        ..., description="`off`: no trial, the app is free. `open`: in its trial. `paid`: the account paid, "
                         "until `ends_at`. `ended`: the app shows its plans page. `unlimited`: staff account, or "
                         "no limit given by an administrator.")
    counted_for: Literal["phone", "account"] = Field(..., description="The phone (no account signed in) or the account.")
    days: int = Field(..., description="Length of the trial set in the console.")
    ends_at: Optional[datetime] = Field(..., description="UTC; empty when `off` or `unlimited`.")
    days_left: Optional[int] = Field(..., description="Whole days left; 0 on the last day.")
    contact_email: Optional[str] = Field(..., description="Shown on the end-of-trial page; empty when none is set.")
    plan: Optional[Literal["day", "month", "year"]] = Field(None, description="`paid`: the plan of the last payment.")
    sales_open: bool = Field(False, description="Plans can be bought (GET /billing/offer).")
    account_required: bool = Field(False, description="`ended` without an account: the app asks to create one to pay.")


class AccountTrialIn(BaseModel):
    extra_days: int = Field(..., ge=0, le=3650, description="Days added to the account's trial.")
    unlimited: bool = Field(..., description="No limit for this account.")


@router.post("/check", response_model=TrialCheckOut, summary="Check the trial of this phone",
             responses=errors(_E_SECRET, _RATE))
async def check(body: TrialCheckIn, request: Request, db: AsyncSession = Depends(get_db),
                principal: Principal = Depends(api_client)):
    """Called by the app at each start and when an account signs in or out. With the signed-in user's Bearer
    token the account's trial counts, otherwise the phone's. The first call of a phone or an account is its
    first day."""
    if not await rate_limit.allow(f"trial:check:{client_ip(request) or 'unknown'}", CHECKS_PER_HOUR, 3600):
        raise api_error(429, "rate_limited", "Too many requests. Please wait a minute and try again.")
    await check_owner(db, principal, body.device_id, request.headers)
    cfg: TrialSettings = await get_cached(db, "trial")  # type: ignore[assignment]
    user = principal.user if principal.session is not None else None
    row = await svc.phone_used(db, body.device_id, user, body.app_version)
    v = svc.verdict(cfg, row, staff=svc.is_staff(user))
    await db.commit()
    state, ends, left, plan = v["state"], v["ends_at"], v["days_left"], None
    if user is not None and state in ("open", "ended"):
        await billing.refresh_pending_of(db, user.id)
        sub = (await billing.subscriptions_of(db, [user.id])).get(user.id)
        now = svc.utcnow()
        if sub is not None and sub.paid_until > now:
            state, ends, plan = "paid", sub.paid_until, sub.plan
            left = max(0, math.floor((sub.paid_until - now).total_seconds() / 86400))
    sales: BillingSettings = await get_cached(db, "billing")  # type: ignore[assignment]
    utc = lambda d: d.replace(tzinfo=timezone.utc) if d else None  # noqa: E731
    return TrialCheckOut(state=state, counted_for="account" if user else "phone", days=cfg.days,
                         ends_at=utc(ends), days_left=left, contact_email=cfg.contact_email or None, plan=plan,
                         sales_open=billing.offer(sales, cfg)["open"], account_required=state == "ended" and user is None)


@router.put("/accounts/{user_id}", response_model=AccountTrialOut, summary="Give an account extra days",
            responses=errors(_E_404))
async def set_account(body: AccountTrialIn, request: Request,
                      user_id: str = Path(..., description="The account."),
                      db: AsyncSession = Depends(get_db), principal: Principal = Depends(require("users", "edit"))):
    """Adds days to an account's trial, or lifts its limit. The phone sees it at its next start. Audited as
    `user.trial`."""
    user = await db.get(User, user_id)
    if user is None:
        raise api_error(404, "not_found", "User not found.")
    row = await svc.account_row(db, user)
    before = {"extra_days": row.extra_days, "unlimited": row.unlimited}
    row.extra_days, row.unlimited, row.updated_by = body.extra_days, body.unlimited, principal.id
    audit.record(db, request, "user.trial", principal=principal, object_type="user", object_id=user.id,
                 details=audit.diff(before, {"extra_days": row.extra_days, "unlimited": row.unlimited}))
    await db.commit()
    cfg: TrialSettings = await get_cached(db, "trial")  # type: ignore[assignment]
    return trial_out(svc.verdict(cfg, row, staff=svc.is_staff(user)))
