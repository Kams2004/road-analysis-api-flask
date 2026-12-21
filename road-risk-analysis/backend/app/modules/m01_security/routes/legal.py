"""
/legal — the texts of the mobile app and their validation:

  GET    /legal/documents                  texts in force, to anyone
  GET    /legal/documents/{kind}           one text, in French and English
  POST   /legal/acceptances                the app sends what was validated on the phone
  POST   /legal/acceptances/withdraw       the consent to data processing is taken back
  GET    /legal/acceptances/me             what the signed-in account validated
  GET    /legal/acceptances                who validated what (administrators)
"""
from datetime import date, datetime, timezone
from typing import Literal, Optional

from fastapi import APIRouter, Depends, Query, Request, Response
from pydantic import BaseModel, Field
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import Principal, account_user, api_client, api_error, require
from app.api.openapi import err, errors
from app.core import rate_limit
from app.core.audit import client_ip
from app.core.db.session import get_db
from app.modules.m01_security import legal_service as svc
from app.modules.m01_security.models.legal_acceptance import LegalAcceptance as LA
from app.modules.m01_security.models.user import AccountType, User
from app.modules.m01_security.schemas import LegalKind, LegalSummaryOut, legal_out
from app.modules.m10_collision.device_auth import check_owner

router = APIRouter()

Kind = LegalKind
WRITES_PER_HOUR = 60            # per address: several phones may share one

_RATE = err(429, "rate_limited", "Too many requests. Please wait a minute and try again.")
_E_401 = err(401, "not_authenticated", "Please sign in.")
_E_SECRET = err(403, "device_secret_invalid", "This vehicle belongs to another device.")


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


# ── Schemas ──────────────────────────────────────────────────────────────────

class LegalTextOut(BaseModel):
    title: str
    blocks: list[tuple[Literal["h", "p", "li"], str]] = Field(
        ..., description="Content in order: `h` heading, `p` paragraph (may hold line breaks), `li` list item.")


class LegalDocumentOut(BaseModel):
    """A text in force. The French version is the original; the English one is its translation."""
    kind: Kind
    version: str = Field(..., examples=["2026-12-18"])
    texts: dict[Literal["fr", "en"], LegalTextOut]


class LegalIndexItem(BaseModel):
    kind: Kind
    version: str = Field(..., examples=["2026-12-18"])
    titles: dict[Literal["fr", "en"], str]


class LegalIndexOut(BaseModel):
    documents: list[LegalIndexItem]


class AcceptedText(BaseModel):
    document: Kind
    version: date = Field(..., description="Version that was shown.", examples=["2026-12-18"])
    language: Literal["fr", "en"] = Field(..., description="Language of the text that was shown.")
    accepted_at: datetime = Field(..., description="When the texts were accepted (ISO 8601).")


class AcceptancesIn(BaseModel):
    device_id: str = Field(..., min_length=8, max_length=64, pattern=r"^[A-Za-z0-9._-]+$",
                           description="The phone's random id (its vehicle id).")
    documents: list[AcceptedText] = Field(..., min_length=1, max_length=3)
    app_version: Optional[str] = Field(None, max_length=32, examples=["1.3.0"])
    platform: Optional[str] = Field(None, max_length=16, examples=["android"])
    os_version: Optional[str] = Field(None, max_length=32, examples=["14"])
    device_model: Optional[str] = Field(None, max_length=80)


class WithdrawIn(BaseModel):
    device_id: str = Field(..., min_length=8, max_length=64, pattern=r"^[A-Za-z0-9._-]+$")
    withdrawn_at: Optional[datetime] = Field(None, description="When it was taken back on the phone; now when absent.")


class AccountRef(BaseModel):
    id: str
    full_name: str
    email: str


class LegalSubjectOut(LegalSummaryOut):
    """A phone, with the account signed in on it when there is one."""
    device_id: str
    user: Optional[AccountRef] = Field(..., description="Empty for a guest, or once the account is deleted.")
    app_version: Optional[str]
    platform: Optional[str]
    os_version: Optional[str]
    device_model: Optional[str]


class LegalCounts(BaseModel):
    accepted: int
    outdated: int
    withdrawn: int
    accounts_without: int = Field(..., description="Mobile accounts that validated nothing yet.")


class LegalSubjectListOut(BaseModel):
    total: int
    counts: LegalCounts
    versions: dict[Kind, str] = Field(..., description="Versions in force.")
    items: list[LegalSubjectOut]


# ── The texts ────────────────────────────────────────────────────────────────

@router.get("/documents", response_model=LegalIndexOut, summary="List the legal texts in force",
            openapi_extra={"x-access": "public"})
async def list_documents(response: Response):
    """The mobile app compares the versions with the ones validated on the phone."""
    response.headers["Cache-Control"] = "public, max-age=300"
    return {"documents": [{"kind": k, "version": d["version"], "titles": {g: t["title"] for g, t in d["texts"].items()}}
                          for k, d in svc.documents().items()]}


@router.get("/documents/{kind}", response_model=LegalDocumentOut, summary="Get a legal text",
            openapi_extra={"x-access": "public"})
async def get_document(kind: Kind, response: Response):
    """Terms of use, privacy policy or consent to data processing, in French and in English."""
    response.headers["Cache-Control"] = "public, max-age=300"
    return svc.documents()[kind]


# ── The app ──────────────────────────────────────────────────────────────────

async def _writable(request: Request, db: AsyncSession, principal: Principal, device_id: str) -> None:
    if not await rate_limit.allow(f"legal:write:{client_ip(request) or 'unknown'}", WRITES_PER_HOUR, 3600):
        raise api_error(429, "rate_limited", "Too many requests. Please wait a minute and try again.")
    await check_owner(db, principal, device_id, request.headers)


def _past(d: datetime | None, now: datetime) -> datetime:
    """Naive UTC; a phone whose clock runs ahead gets the time of the server."""
    if d is None:
        return now
    d = d.astimezone(timezone.utc).replace(tzinfo=None) if d.tzinfo else d
    return min(d, now)


@router.post("/acceptances", response_model=LegalSummaryOut, status_code=201, summary="Record a validation",
             responses=errors(_E_SECRET, _RATE))
async def accept(body: AcceptancesIn, request: Request, db: AsyncSession = Depends(get_db),
                 principal: Principal = Depends(api_client)):
    """Called by the app after the texts were accepted, and again after sign-in so that the validation made before
    it is linked to the account. Sending the same validation twice changes nothing."""
    await _writable(request, db, principal, body.device_id)
    now, user_id = _utcnow(), principal.user.id if principal.user else None
    rows = list((await db.execute(select(LA).where(LA.device_id == body.device_id).with_for_update())).scalars())
    for d in body.documents:
        at, version = _past(d.accepted_at, now), d.version.isoformat()
        same = [r for r in rows if r.document == d.document and r.version == version and r.accepted_at == at]
        if any(r.user_id == user_id or user_id is None for r in same):
            continue
        guest = next((r for r in same if r.user_id is None), None)
        if guest is not None:
            guest.user_id = user_id
            continue
        row = LA(device_id=body.device_id, user_id=user_id, document=d.document, version=version, language=d.language,
                 accepted_at=at, received_at=now, withdrawn_at=None, app_version=body.app_version,
                 platform=body.platform, os_version=body.os_version, device_model=body.device_model)
        db.add(row)
        rows.append(row)
    await db.commit()
    return legal_out(svc.summary([r for r in rows if user_id is None or r.user_id == user_id]))


@router.post("/acceptances/withdraw", status_code=204, summary="Withdraw the consent to data processing",
             responses=errors(_E_SECRET, _RATE))
async def withdraw(body: WithdrawIn, request: Request, db: AsyncSession = Depends(get_db),
                   principal: Principal = Depends(api_client)):
    """Applies to this phone. The app stops at its validation page until a new consent is given."""
    await _writable(request, db, principal, body.device_id)
    at = _past(body.withdrawn_at, _utcnow())
    for r in (await db.execute(select(LA).where(LA.device_id == body.device_id, LA.document == "data_consent",
                                                LA.withdrawn_at.is_(None), LA.accepted_at <= at))).scalars():
        r.withdrawn_at = at
    await db.commit()


@router.get("/acceptances/me", response_model=LegalSummaryOut, summary="What my account validated",
            responses=errors(_E_401))
async def mine(db: AsyncSession = Depends(get_db), principal: Principal = Depends(account_user)):
    uid = principal.user.id
    return legal_out((await svc.summaries_of_users(db, [uid]))[uid])


# ── Administrators ───────────────────────────────────────────────────────────

@router.get("/acceptances", response_model=LegalSubjectListOut, summary="List who validated the legal texts")
async def list_acceptances(
    search: str | None = Query(None, max_length=200, description="Name, e-mail, phone model or phone id."),
    status: Literal["accepted", "outdated", "withdrawn"] | None = Query(None),
    who: Literal["account", "guest"] | None = Query(None, description="With an account, or guests only."),
    skip: int = Query(0, ge=0), limit: int = Query(50, ge=1, le=200),
    db: AsyncSession = Depends(get_db),
    _: Principal = Depends(require("users", "view")),
):
    """One line per phone and account, the latest first, guests included. Accounts that validated nothing are in
    `GET /users/?legal=none`."""
    sub = svc.subjects()
    q = select(sub.c.device_id, sub.c.user_id, sub.c.status, sub.c.at)
    if status:
        q = q.where(sub.c.status == status)
    if who:
        q = q.where(sub.c.user_id.is_not(None) if who == "account" else sub.c.user_id.is_(None))
    if search and search.strip():
        like = f"%{search.strip().lower()}%"
        q = q.where(or_(
            func.lower(sub.c.device_id).like(like),
            sub.c.user_id.in_(select(User.id).where(or_(func.lower(User.full_name).like(like),
                                                        func.lower(User.email).like(like)))),
            sub.c.device_id.in_(select(LA.device_id).where(func.lower(LA.device_model).like(like)))))
    total = await db.scalar(select(func.count()).select_from(q.subquery())) or 0
    page = (await db.execute(q.order_by(sub.c.at.desc(), sub.c.device_id).offset(skip).limit(limit))).all()

    rows: dict[tuple, list[LA]] = {}
    if page:
        devices = {p.device_id for p in page}
        for r in (await db.execute(select(LA).where(LA.device_id.in_(devices)))).scalars():
            rows.setdefault((r.device_id, r.user_id), []).append(r)
    ids = {p.user_id for p in page if p.user_id}
    users = {u.id: u for u in (await db.execute(select(User).where(User.id.in_(ids)))).scalars()} if ids else {}
    items = []
    for p in page:
        mine_ = rows[(p.device_id, p.user_id)]
        newest, u = max(mine_, key=lambda r: r.accepted_at), users.get(p.user_id)
        items.append({**legal_out(svc.summary(mine_)).model_dump(), "device_id": p.device_id,
                      "user": {"id": u.id, "full_name": u.full_name, "email": u.email} if u else None,
                      "app_version": newest.app_version, "platform": newest.platform,
                      "os_version": newest.os_version, "device_model": newest.device_model})

    by_status = dict((await db.execute(select(sub.c.status, func.count()).group_by(sub.c.status))).all())
    without = await db.scalar(select(func.count()).select_from(User).where(
        User.account_type == AccountType.mobile,
        User.id.not_in(select(LA.user_id).where(LA.user_id.is_not(None)))))
    return {"total": total, "versions": svc.current_versions(), "items": items,
            "counts": {k: by_status.get(k, 0) for k in ("accepted", "outdated", "withdrawn")}
            | {"accounts_without": without or 0}}
