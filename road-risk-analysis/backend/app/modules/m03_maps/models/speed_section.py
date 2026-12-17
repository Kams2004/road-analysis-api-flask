"""Road sections whose speed limit was registered by hand, and what drivers say about them."""
from datetime import datetime

from sqlalchemy import Boolean, DateTime, Float, ForeignKey, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.core.db.session import Base


class SpeedSection(Base):
    """Our copy of one section of the source. Times are naive UTC."""
    __tablename__ = "speed_sections"

    id:              Mapped[str] = mapped_column(String, primary_key=True)        # the source's own id
    name:            Mapped[str] = mapped_column(String)
    limit_kmh:       Mapped[int] = mapped_column(Integer)
    tolerance_kmh:   Mapped[int] = mapped_column(Integer, default=0)              # no alarm up to limit + tolerance
    direction:       Mapped[str] = mapped_column(String, default="both")          # both | forward | backward (along the path)
    polyline:        Mapped[str] = mapped_column(Text)                            # precision 5: latitude, longitude
    length_m:        Mapped[float] = mapped_column(Float)
    source_updated_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    first_seen_at:   Mapped[datetime] = mapped_column(DateTime)
    changed_at:      Mapped[datetime] = mapped_column(DateTime)                   # last change of what the app gets
    removed_at:      Mapped[datetime | None] = mapped_column(DateTime, nullable=True)   # no longer in the source
    # Switched off in the console: kept through the syncs.
    enabled:         Mapped[bool] = mapped_column(Boolean, default=True)
    enabled_by:      Mapped[str | None] = mapped_column(String, nullable=True)
    enabled_at:      Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class SpeedSectionReport(Base):
    """"This limit is wrong", once per phone and section; forgotten when the section changes."""
    __tablename__ = "speed_section_reports"

    section_id: Mapped[str] = mapped_column(String, ForeignKey("speed_sections.id", ondelete="CASCADE"), primary_key=True)
    device_id:  Mapped[str] = mapped_column(String, primary_key=True)
    created_at: Mapped[datetime] = mapped_column(DateTime)
