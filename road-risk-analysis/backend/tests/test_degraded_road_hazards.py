"""A degraded road (pothole detection accepted with subtype degraded_road) is never grouped with a pothole."""
from types import SimpleNamespace as NS

from app.modules.m06_hazards import hazard_service as H

DISTINCT = ["traffic_sign", "parked_vehicle"]


def test_subtype_key():
    assert H.subtype_key("pothole", "degraded_road", DISTINCT) == "degraded_road"
    assert H.subtype_key("pothole", None, DISTINCT) is None
    assert H.subtype_key("pothole", "2", DISTINCT) is None                 # other pothole subtypes: one hazard
    assert H.subtype_key("traffic_sign", "stop", DISTINCT) == "stop"
    assert H.subtype_key("speed_bump", "x", DISTINCT) is None


def test_degraded_road_and_pothole_stay_apart():
    hole = NS(type="pothole", subtype=None, latitude=4.0, longitude=9.7)
    worn = NS(type="pothole", subtype="degraded_road", latitude=4.0, longitude=9.70005)
    assert H.pick_hazard([hole], 4.0, 9.70002, "pothole", "degraded_road", 30, DISTINCT) is None
    assert H.pick_hazard([hole, worn], 4.0, 9.70004, "pothole", "degraded_road", 30, DISTINCT) is worn
    assert H.pick_hazard([hole, worn], 4.0, 9.70001, "pothole", None, 30, DISTINCT) is hole


def test_merge_pair_keeps_them_apart():
    from datetime import datetime
    t = datetime(2026, 11, 1)
    hole = NS(id="a", type="pothole", subtype=None, latitude=4.0, longitude=9.7, status="active", number=1, created_at=t)
    worn = NS(id="b", type="pothole", subtype="degraded_road", latitude=4.0, longitude=9.70001, status="active",
              number=2, created_at=t)
    hole2 = NS(id="c", type="pothole", subtype=None, latitude=4.0, longitude=9.70002, status="active", number=3, created_at=t)
    assert H.merge_pair([hole, worn], lambda h: 30, DISTINCT) is None
    assert H.merge_pair([hole, worn, hole2], lambda h: 30, DISTINCT) == (hole, hole2)


def test_subtype_filter_sql():
    from sqlalchemy import Column, String, select
    from sqlalchemy.dialects import postgresql
    from sqlalchemy.orm import declarative_base

    T = declarative_base()

    class X(T):
        __tablename__ = "x"
        id = Column(String, primary_key=True)
        subtype = Column(String)

    sql = str(select(X.id).where(H.subtype_filter(X.subtype, "-")).compile(dialect=postgresql.dialect(),
                                                                           compile_kwargs={"literal_binds": True}))
    assert "x.subtype IS NULL OR (x.subtype NOT IN ('degraded_road'))" in sql
    sql = str(select(X.id).where(H.subtype_filter(X.subtype, "degraded_road")).compile(
        dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}))
    assert "x.subtype = 'degraded_road'" in sql
