"""ARR tables: the routes (itinéraires) to analyse, their analysis per direction, the preliminary
analysis (§4). Created by Base.metadata.create_all at start-up (new tables, no migration)."""
import uuid
from datetime import datetime

from sqlalchemy import JSON, DateTime, Float, ForeignKey, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.core.db.session import Base


class ArrRoute(Base):
    """An itinéraire: named stops (≥ 2) the route goes through, in order."""
    __tablename__ = "arr_routes"

    id:         Mapped[str] = mapped_column(String, primary_key=True, default=lambda: str(uuid.uuid4()))
    name:       Mapped[str] = mapped_column(String)
    region:     Mapped[str | None] = mapped_column(String, nullable=True)       # "Littoral", "Est", …
    stops:      Mapped[list] = mapped_column(JSON, default=list)                # [{label, lat, lon}]
    notes:      Mapped[str | None] = mapped_column(Text, nullable=True)
    position:   Mapped[int] = mapped_column(Integer, default=0)                 # order in the list
    seed_key:   Mapped[str | None] = mapped_column(String, nullable=True, unique=True)   # specification routes
    # the road through the stops (overview map) while no analysis has its line: {"stops": key, "line": [[lat, lon]]}
    geometry:   Mapped[dict | None] = mapped_column(JSON, nullable=True)
    created_by: Mapped[str | None] = mapped_column(String, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)


class ArrAnalysis(Base):
    """The analysis of one route in one direction: the last computed result and the analyst's work
    (section cuts, criterion values, black-spot notes, own black spots, observation)."""
    __tablename__ = "arr_analyses"
    __table_args__ = (UniqueConstraint("route_id", "direction", name="uq_arr_analysis_route_dir"),)

    id:           Mapped[str] = mapped_column(String, primary_key=True, default=lambda: str(uuid.uuid4()))
    route_id:     Mapped[str] = mapped_column(String, ForeignKey("arr_routes.id", ondelete="CASCADE"), index=True)
    direction:    Mapped[str] = mapped_column(String, default="forward")          # forward | reverse
    result:       Mapped[dict | None] = mapped_column(JSON, nullable=True)
    cuts_km:      Mapped[list | None] = mapped_column(JSON, nullable=True)        # None = automatic sections
    values:       Mapped[dict] = mapped_column(JSON, default=dict)                # section key → criterion → {value, note}
    spot_notes:   Mapped[dict] = mapped_column(JSON, default=dict)                # spot id → {note, hidden}
    manual_spots: Mapped[list] = mapped_column(JSON, default=list)
    # the analyst's own segments (A → A′ …): [{id, name, note, from: {label, lat, lon, km}, to: {…}}]
    segments:     Mapped[list | None] = mapped_column(JSON, nullable=True)
    observation:  Mapped[str | None] = mapped_column(Text, nullable=True)         # analyst's text (else the draft)
    computed_at:  Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    updated_by:   Mapped[str | None] = mapped_column(String, nullable=True)
    updated_at:   Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)


class ArrGoogleLine(Base):
    """A route redrawn on the road as Google's map shows it (google_lines.py), for the accounts on that
    map. `key`: its stops in order. Dropped after 29 days (Google's terms: positions kept 30 days)."""
    __tablename__ = "arr_google_lines"

    key:      Mapped[str] = mapped_column(String, primary_key=True)
    line:     Mapped[list] = mapped_column(JSON)           # [[lat, lon, metres along the route as analysed]]
    overview: Mapped[list] = mapped_column(JSON)           # [[lat, lon]], fewer points
    share:    Mapped[float] = mapped_column(Float, default=0.0)      # part of the road found on Google's map
    made_at:  Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, index=True)


class ArrPreliminary(Base):
    """§4 preliminary analysis of the entity (one row): data → 1 / 2 / 4."""
    __tablename__ = "arr_preliminary"

    id:         Mapped[int] = mapped_column(Integer, primary_key=True, default=1)
    entity:     Mapped[str | None] = mapped_column(String, nullable=True)
    values:     Mapped[dict] = mapped_column(JSON, default=dict)
    notes:      Mapped[str | None] = mapped_column(Text, nullable=True)
    updated_by: Mapped[str | None] = mapped_column(String, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)
