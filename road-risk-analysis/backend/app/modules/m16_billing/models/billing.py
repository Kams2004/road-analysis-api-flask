"""Subscriptions of the mobile app and the payments that open them (app.modules.m16_billing)."""
import uuid
from datetime import datetime

from sqlalchemy import DateTime, ForeignKey, Index, Integer, String
from sqlalchemy.orm import Mapped, mapped_column

from app.core.db.session import Base


class Subscription(Base):
    """One row per account that has paid once: until when the app is open to it. Times are naive UTC."""
    __tablename__ = "subscriptions"

    user_id:    Mapped[str] = mapped_column(String, ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    paid_until: Mapped[datetime] = mapped_column(DateTime)
    plan:       Mapped[str] = mapped_column(String)                 # plan of the last payment: day | month | year
    updated_at: Mapped[datetime] = mapped_column(DateTime)


class Payment(Base):
    """One request to pay by Mobile Money. The amount and the days come from the plan in force when it was
    made, never from the phone. `pending` until the operator says it is paid or refused (or 15 minutes
    pass); a paid one adds its days to the account's subscription once (`period_start` set)."""
    __tablename__ = "payments"
    __table_args__ = (
        Index("ix_payments_user_created", "user_id", "created_at"),
        Index("ix_payments_status_created", "status", "created_at"),
    )

    id:             Mapped[str] = mapped_column(String, primary_key=True, default=lambda: str(uuid.uuid4()))
    user_id:        Mapped[str] = mapped_column(String, ForeignKey("users.id", ondelete="CASCADE"))
    plan:           Mapped[str] = mapped_column(String)             # day | month | year
    days:           Mapped[int] = mapped_column(Integer)
    amount:         Mapped[int] = mapped_column(Integer)            # whole francs
    currency:       Mapped[str] = mapped_column(String, default="XAF")
    method:         Mapped[str] = mapped_column(String)             # mtn | orange
    simulated:      Mapped[bool] = mapped_column(default=False, server_default="false")
    msisdn:         Mapped[str] = mapped_column(String)             # 2376XXXXXXXX, the number that pays
    status:         Mapped[str] = mapped_column(String, default="pending")   # pending | successful | failed
    reason:         Mapped[str | None] = mapped_column(String)      # why it failed: refused | expired | unreachable | …
    provider_ref:   Mapped[str | None] = mapped_column(String)      # the operator's id of the request
    provider_txn:   Mapped[str | None] = mapped_column(String)      # the operator's transaction id, once paid
    provider_said:  Mapped[str | None] = mapped_column(String)      # the operator's last words (status, message), for support
    device_id:      Mapped[str | None] = mapped_column(String)
    app_version:    Mapped[str | None] = mapped_column(String)
    created_at:     Mapped[datetime] = mapped_column(DateTime)
    checked_at:     Mapped[datetime | None] = mapped_column(DateTime)
    paid_at:        Mapped[datetime | None] = mapped_column(DateTime)
    period_start:   Mapped[datetime | None] = mapped_column(DateTime)
    period_end:     Mapped[datetime | None] = mapped_column(DateTime)

    @property
    def receipt(self) -> str | None:
        """Receipt number, once paid: WF + date + the first characters of the id."""
        return f"WF{self.paid_at:%y%m%d}-{self.id[:6].upper()}" if self.paid_at else None
