"""Road analysis of the journey videos: one run per job (on / off, status, what it found), the events
found in each video (bend, series of bends, bridge right after a bend, view = illustration picture),
and the observed places — events of all videos merged per place and direction, reviewed by a person."""
import uuid
from datetime import datetime

from sqlalchemy import JSON, Boolean, DateTime, Float, ForeignKey, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.core.db.session import Base


class RoadRun(Base):
    """The road analysis of one job. No row = not run (video processed before the feature, or the
    default setting applies)."""
    __tablename__ = "road_runs"

    job_id:      Mapped[str] = mapped_column(String, ForeignKey("jobs.id", ondelete="CASCADE"), primary_key=True)
    enabled:     Mapped[bool] = mapped_column(Boolean, default=True)
    status:      Mapped[str] = mapped_column(String, default="pending")   # pending | queued | running | done | failed | off
    mode:        Mapped[str | None] = mapped_column(String, nullable=True)  # video (frames) | positions (no media)
    matched:     Mapped[str | None] = mapped_column(String, nullable=True)  # osrm | gps (raw positions)
    counts:      Mapped[dict | None] = mapped_column(JSON, nullable=True)   # {"bend": 12, "series": 2, …, "frames": 38}
    error:       Mapped[str | None] = mapped_column(Text, nullable=True)
    runs:        Mapped[int] = mapped_column(Integer, default=0)
    requested_by: Mapped[str | None] = mapped_column(String, nullable=True)
    started_at:  Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class RoadEvent(Base):
    """One event seen in one video."""
    __tablename__ = "road_events"

    id:          Mapped[str] = mapped_column(String, primary_key=True, default=lambda: str(uuid.uuid4()))
    job_id:      Mapped[str] = mapped_column(String, ForeignKey("jobs.id", ondelete="CASCADE"), index=True)
    kind:        Mapped[str] = mapped_column(String, index=True)         # bend | series | bridge_after_bend | view
    location_id: Mapped[str | None] = mapped_column(String, ForeignKey("road_locations.id", ondelete="SET NULL"),
                                                    nullable=True, index=True)
    heading:     Mapped[float] = mapped_column(Float)                     # direction of travel at the apex (°)
    lat:         Mapped[float] = mapped_column(Float, index=True)         # apex / middle
    lon:         Mapped[float] = mapped_column(Float, index=True)
    start_lat:   Mapped[float] = mapped_column(Float)
    start_lon:   Mapped[float] = mapped_column(Float)
    end_lat:     Mapped[float] = mapped_column(Float)
    end_lon:     Mapped[float] = mapped_column(Float)
    start_s:     Mapped[float | None] = mapped_column(Float, nullable=True)   # video time (s)
    apex_s:      Mapped[float | None] = mapped_column(Float, nullable=True)
    end_s:       Mapped[float | None] = mapped_column(Float, nullable=True)
    recorded_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    length_m:    Mapped[float | None] = mapped_column(Float, nullable=True)
    measures:    Mapped[dict] = mapped_column(JSON, default=dict)
    frames:      Mapped[list] = mapped_column(JSON, default=list)          # [{role, url, s}]
    matched:     Mapped[str | None] = mapped_column(String, nullable=True)
    created_at:  Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


class RoadLocation(Base):
    """A place where events of the same kind were seen, in one direction, over one or more videos."""
    __tablename__ = "road_locations"

    id:          Mapped[str] = mapped_column(String, primary_key=True, default=lambda: str(uuid.uuid4()))
    kind:        Mapped[str] = mapped_column(String, index=True)
    status:      Mapped[str] = mapped_column(String, default="candidate", index=True)   # candidate | confirmed | rejected
    heading:     Mapped[float] = mapped_column(Float)
    lat:         Mapped[float] = mapped_column(Float, index=True)
    lon:         Mapped[float] = mapped_column(Float, index=True)
    start_lat:   Mapped[float] = mapped_column(Float)
    start_lon:   Mapped[float] = mapped_column(Float)
    end_lat:     Mapped[float] = mapped_column(Float)
    end_lon:     Mapped[float] = mapped_column(Float)
    passes:      Mapped[int] = mapped_column(Integer, default=0)
    jobs:        Mapped[int] = mapped_column(Integer, default=0)
    stats:       Mapped[dict] = mapped_column(JSON, default=dict)
    frames:      Mapped[list] = mapped_column(JSON, default=list)
    place:       Mapped[str | None] = mapped_column(String, nullable=True)
    note:        Mapped[str | None] = mapped_column(Text, nullable=True)
    reviewed_by: Mapped[str | None] = mapped_column(String, nullable=True)
    reviewed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    first_seen:  Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    last_seen:   Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    updated_at:  Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)
