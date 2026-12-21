"""Proof that someone validated one of the legal texts of the mobile app (terms, privacy policy, data consent)."""
import uuid
from datetime import datetime

from sqlalchemy import DateTime, ForeignKey, String
from sqlalchemy.orm import Mapped, mapped_column

from app.core.db.session import Base


class LegalAcceptance(Base):
    """One row per text, version, phone and account. Before sign-in the phone is known only by its random id;
    the account is added when it signs in. Deleting the account keeps the proof without the person."""
    __tablename__ = "legal_acceptances"

    id:           Mapped[str] = mapped_column(String, primary_key=True, default=lambda: str(uuid.uuid4()))
    device_id:    Mapped[str] = mapped_column(String, index=True)                 # the app's vehicle id
    user_id:      Mapped[str | None] = mapped_column(String, ForeignKey("users.id", ondelete="SET NULL"), index=True)
    document:     Mapped[str] = mapped_column(String)                             # terms | privacy | data_consent
    version:      Mapped[str] = mapped_column(String)                             # YYYY-MM-DD
    language:     Mapped[str] = mapped_column(String)                             # text that was shown: fr | en
    accepted_at:  Mapped[datetime] = mapped_column(DateTime, index=True)          # clock of the phone, naive UTC
    received_at:  Mapped[datetime] = mapped_column(DateTime)                      # clock of the server
    withdrawn_at: Mapped[datetime | None] = mapped_column(DateTime)
    app_version:  Mapped[str | None] = mapped_column(String)
    platform:     Mapped[str | None] = mapped_column(String)                      # android | ios
    os_version:   Mapped[str | None] = mapped_column(String)
    device_model: Mapped[str | None] = mapped_column(String)
