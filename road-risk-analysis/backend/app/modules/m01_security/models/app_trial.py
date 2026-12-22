"""First use of the mobile app, by phone and by account: the start of the free trial (app.modules.m01_security.trial)."""
import uuid
from datetime import datetime

from sqlalchemy import Boolean, DateTime, ForeignKey, Integer, String
from sqlalchemy.orm import Mapped, mapped_column

from app.core.db.session import Base


class AppTrial(Base):
    """One row per phone (`device_id`, no account) and one per account (`user_id`, no phone). An account's
    row is made the first time it uses the app, dated from the earliest of that day, the first day of the
    phone it uses and the day the account was created: a new phone or a reinstall gives it no new month."""
    __tablename__ = "app_trials"

    id:            Mapped[str] = mapped_column(String, primary_key=True, default=lambda: str(uuid.uuid4()))
    device_id:     Mapped[str | None] = mapped_column(String, unique=True)     # the app's vehicle id
    user_id:       Mapped[str | None] = mapped_column(String, ForeignKey("users.id", ondelete="CASCADE"), unique=True)
    first_seen_at: Mapped[datetime] = mapped_column(DateTime)                  # naive UTC, clock of the server
    last_seen_at:  Mapped[datetime] = mapped_column(DateTime)
    app_version:   Mapped[str | None] = mapped_column(String)
    # accounts only, set by an administrator
    extra_days:    Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    unlimited:     Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    updated_by:    Mapped[str | None] = mapped_column(String)
