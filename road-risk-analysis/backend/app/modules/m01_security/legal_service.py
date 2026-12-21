"""
Legal texts of the mobile app and who validated them.

The texts are in legal/documents.json (French original, English translation); the app carries the same file
(mobile/lib/legal/documents.json). To publish a new text, change it in both and raise its `version` (a date):
every phone then asks for a new validation at its next start.
"""
import json
from functools import lru_cache
from pathlib import Path

from sqlalchemy import and_, case, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.m01_security.models.legal_acceptance import LegalAcceptance as LA

KINDS = ("terms", "privacy", "data_consent")


@lru_cache(maxsize=1)
def documents() -> dict[str, dict]:
    path = Path(__file__).with_name("legal") / "documents.json"
    return {d["kind"]: d for d in json.loads(path.read_text("utf-8"))["documents"]}


def current_versions() -> dict[str, str]:
    return {k: documents()[k]["version"] for k in KINDS}


def status_of(rows: list[LA]) -> str:
    """`accepted` (all three, in force), `withdrawn` (data consent taken back), `outdated` (an older version,
    or not all three) or `none`, from the last answer given to each text."""
    last: dict[str, LA] = {}
    for r in sorted(rows, key=lambda r: r.accepted_at):
        last[r.document] = r
    if not last:
        return "none"
    if any(r.withdrawn_at for r in last.values()):
        return "withdrawn"
    ok = all(k in last and last[k].version >= v for k, v in current_versions().items())
    return "accepted" if ok else "outdated"


def subjects(per_account: bool = False):
    """Subquery: the status of each phone + account (or of each account, whatever the phone)."""
    keys = [LA.user_id] if per_account else [LA.device_id, LA.user_id]
    last = select(LA).where(LA.user_id.is_not(None)) if per_account else select(LA)
    last = last.distinct(*keys, LA.document).order_by(*keys, LA.document, LA.accepted_at.desc()).subquery()
    in_force = and_(last.c.withdrawn_at.is_(None),
                    last.c.version >= case(current_versions(), value=last.c.document, else_="9999"))
    status = case((func.bool_or(last.c.withdrawn_at.is_not(None)), "withdrawn"),
                  (func.count().filter(in_force) == len(KINDS), "accepted"), else_="outdated")
    cols = [last.c.user_id] if per_account else [last.c.device_id, last.c.user_id]
    return select(*cols, status.label("status"),
                  func.max(func.coalesce(last.c.withdrawn_at, last.c.accepted_at)).label("at")).group_by(*cols).subquery()


def summary(rows: list[LA]) -> dict:
    last: dict[str, LA] = {}
    for r in sorted(rows, key=lambda r: r.accepted_at):
        last[r.document] = r
    at = max((r.withdrawn_at or r.accepted_at for r in last.values()), default=None)
    return {"status": status_of(rows), "at": at,
            "documents": [{"document": k, "version": last[k].version, "language": last[k].language,
                           "accepted_at": last[k].accepted_at, "withdrawn_at": last[k].withdrawn_at}
                          for k in KINDS if k in last]}


async def summaries_of_users(db: AsyncSession, user_ids: list[str]) -> dict[str, dict]:
    rows: dict[str, list[LA]] = {i: [] for i in user_ids}
    if user_ids:
        for r in (await db.execute(select(LA).where(LA.user_id.in_(user_ids)))).scalars():
            rows[r.user_id].append(r)
    return {i: summary(r) for i, r in rows.items()}
