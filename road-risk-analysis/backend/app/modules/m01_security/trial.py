"""
Free trial of the mobile app, while the paid offer is prepared.

Settings → Mobile app → Trial (`trial` section): on or off, and its length in days (30). Each phone has a
month from its first use; once an account is signed in, the account's month counts instead, dated from
the earliest of its first use, the first day of the phone it signs in on and the day it was created. No
month starts before the day the trial was switched on, so nobody is blocked by surprise. Staff accounts
are never blocked; an administrator can give an account extra days or no limit.

The app asks at each start (POST /trial/check) and shows the end-of-trial page once the answer is `ended`.
"""
import math
import uuid
from datetime import datetime, timedelta, timezone

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.settings_service import TrialSettings
from app.modules.m01_security.models.app_trial import AppTrial
from app.modules.m01_security.models.user import AccountType, User


def utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None, microsecond=0)


def switched_on(cfg: TrialSettings) -> datetime | None:
    try:
        return datetime.fromisoformat(cfg.started_at) if cfg.started_at else None
    except ValueError:
        return None


def is_staff(user: User | None) -> bool:
    return user is not None and (user.account_type or AccountType.staff) == AccountType.staff


def verdict(cfg: TrialSettings, row: AppTrial | None, *, staff: bool = False, now: datetime | None = None) -> dict:
    """`off` (no trial), `unlimited` (staff account, or given by an administrator), `unused` (never used the
    app), `open` or `ended`, with the dates in naive UTC."""
    out = {"state": "off", "started_at": None, "ends_at": None, "days_left": None,
           "extra_days": row.extra_days if row else 0, "unlimited": bool(row and row.unlimited), "staff": staff}
    if not cfg.enabled:
        return out
    if staff or (row is not None and row.unlimited):
        return {**out, "state": "unlimited"}
    if row is None:
        return {**out, "state": "unused"}
    now = now or utcnow()
    floor = switched_on(cfg)
    start = max(row.first_seen_at, floor) if floor else row.first_seen_at
    ends = start + timedelta(days=cfg.days + (row.extra_days or 0))
    left = (ends - now).total_seconds()
    return {**out, "state": "open" if left > 0 else "ended", "started_at": start, "ends_at": ends,
            "days_left": max(0, math.floor(left / 86400))}       # whole days; 0 = its last day


async def _get_or_add(db: AsyncSession, key: str, value: str, first_seen: datetime, now: datetime,
                      app_version: str | None) -> AppTrial:
    """The row of a phone or an account, made at its first use (two calls at once make one row)."""
    col = getattr(AppTrial, key)
    await db.execute(insert(AppTrial).values(id=str(uuid.uuid4()), **{key: value}, first_seen_at=first_seen,
                                             last_seen_at=now, app_version=app_version, extra_days=0, unlimited=False)
                     .on_conflict_do_nothing(index_elements=[key]))
    row = (await db.execute(select(AppTrial).where(col == value).execution_options(populate_existing=True))).scalar_one()
    row.last_seen_at = now
    if app_version:
        row.app_version = app_version
    return row


async def phone_used(db: AsyncSession, device_id: str, user: User | None, app_version: str | None) -> AppTrial:
    """Notes that the app is used on this phone (and by this account), and returns the row that counts."""
    now = utcnow()
    phone = await _get_or_add(db, "device_id", device_id, now, now, app_version)
    if user is None:
        return phone
    first = min(now, phone.first_seen_at, user.created_at or now)
    return await _get_or_add(db, "user_id", user.id, first, now, app_version)


async def account_row(db: AsyncSession, user: User) -> AppTrial:
    """The row of an account an administrator gives days to, made if it never used the app."""
    now = utcnow()
    return await _get_or_add(db, "user_id", user.id, min(now, user.created_at or now), now, None)


async def of_users(db: AsyncSession, cfg: TrialSettings, users: list[User]) -> dict[str, dict]:
    rows = {r.user_id: r for r in (await db.execute(
        select(AppTrial).where(AppTrial.user_id.in_([u.id for u in users])))).scalars()} if users else {}
    now = utcnow()
    return {u.id: verdict(cfg, rows.get(u.id), staff=is_staff(u), now=now) for u in users}
