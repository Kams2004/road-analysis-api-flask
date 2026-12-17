"""A route recorded with the mobile app that its owner shares by a link."""
import uuid
from datetime import datetime

from sqlalchemy import DateTime, ForeignKey, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.core.db.session import Base


class SharedTrip(Base):
    """Only what the link shows. The recording itself (times along the way, speeds) stays on the phone."""
    __tablename__ = "shared_trips"

    id:         Mapped[str] = mapped_column(String, primary_key=True, default=lambda: str(uuid.uuid4()))
    token:      Mapped[str] = mapped_column(String, unique=True, index=True)      # the secret of the link
    user_id:    Mapped[str] = mapped_column(String, ForeignKey("users.id", ondelete="CASCADE"), index=True)
    name:       Mapped[str] = mapped_column(String)
    polyline:   Mapped[str] = mapped_column(Text)                                 # precision 5: latitude, longitude
    distance_m: Mapped[int] = mapped_column(Integer)
    duration_s: Mapped[int] = mapped_column(Integer)
    started_at: Mapped[datetime] = mapped_column(DateTime)                        # naive UTC
    created_at: Mapped[datetime] = mapped_column(DateTime)
    expires_at: Mapped[datetime] = mapped_column(DateTime, index=True)
