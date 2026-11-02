"""Creating a user: the e-mail must be free (exact address, case-insensitive) — and the 409 names the account holding it."""
import pytest
from fastapi import HTTPException


async def test_check_unique_compares_whole_addresses():
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
    from app.core.db.session import Base
    from app.modules.m01_security.models.user import User
    from app.modules.m01_security.routes.users import _check_unique

    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(lambda c: Base.metadata.create_all(c, tables=[User.__table__]))
    Session = async_sessionmaker(engine, expire_on_commit=False)
    async with Session() as s:
        s.add(User(email="amstrong.kufur@camtrack.net", full_name="A. Kufur", account_type="mobile", status="active"))
        await s.commit()

        await _check_unique(s, "amstrong.kufor@gmail.com", None)           # one letter apart, other domain: free
        await _check_unique(s, "amstrong.kufur@gmail.com", None)           # same name, other domain: free
        with pytest.raises(HTTPException) as e:
            await _check_unique(s, "Amstrong.Kufur@CAMTRACK.net", None)    # same address, other case: taken
        d = e.value.detail
        assert e.value.status_code == 409 and d["code"] == "email_taken"
        assert d["email"] == "amstrong.kufur@camtrack.net" and d["account_type"] == "mobile" and d["user_id"]
    await engine.dispose()
