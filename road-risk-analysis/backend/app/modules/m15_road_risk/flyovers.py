"""
Interchanges kept as "bridge right after a bend" before the rule told them apart (osm_index.is_flyover).

  python -m app.modules.m15_road_risk.flyovers             report only
  python -m app.modules.m15_road_risk.flyovers --apply     video places → rejected (with a note), and the
                                                           analyses that show such a spot computed again

A place a person confirmed or already rejected is never touched; the analyst's values, notes and
segments are kept by the recomputation (service.compute).
"""
from __future__ import annotations

import argparse
import asyncio
from datetime import datetime

from sqlalchemy import select

from app.core.db.session import AsyncSessionLocal
from app.modules.m15_road_risk import service as S
from app.modules.m15_road_risk.models.arr import ArrAnalysis, ArrRoute
from app.modules.m15_road_risk.models.road import RoadLocation

SPOT_M = 200.0        # a black spot merged with the bend before it stands at the bend
KIND = "bridge_after_bend"
NOTE = "Échangeur : pont au-dessus d'une autre route, pas un pont après un virage."


async def run(apply: bool) -> None:
    osm = S.osm_index()
    if osm is None:
        print("No OpenStreetMap extract on this server: nothing can be checked.")
        return
    async with AsyncSessionLocal() as db:
        places = (await db.execute(select(RoadLocation).where(
            RoadLocation.kind == KIND, RoadLocation.status == "candidate"))).scalars().all()
        bad = [p for p in places if osm.flyover_at(p.lat, p.lon)]
        print(f"video places: {len(places)} bridge(s) after a bend to review, {len(bad)} on an interchange")
        for p in bad:
            print(f"  - {p.place or p.id} ({p.passes} pass(es))")
            if apply:
                p.status, p.note, p.reviewed_by, p.reviewed_at = "rejected", p.note or NOTE, "system", datetime.utcnow()
        if apply and bad:
            await db.commit()
        rows = (await db.execute(select(ArrAnalysis.route_id, ArrAnalysis.direction, ArrAnalysis.result, ArrRoute.name)
                                 .join(ArrRoute, ArrRoute.id == ArrAnalysis.route_id))).all()
        todo = []
        for route_id, direction, result, name in rows:
            hit = [s for s in (result or {}).get("black_spots") or []
                   if KIND in (s.get("kinds") or []) and s.get("status") != "confirmed"
                   and osm.flyover_at(s["latitude"], s["longitude"], SPOT_M)]
            if hit:
                todo.append((route_id, direction, name))
                print(f"analysis: {name} ({direction}) — km " + ", ".join(f"{s['km']:.1f}" for s in hit))
        print(f"analyses: {len(rows)} checked, {len(todo)} with an interchange")
        if apply:
            for route_id, direction, name in todo:
                await S.compute(db, route_id, direction, "system")
                print(f"  computed again: {name} ({direction})")
        elif bad or todo:
            print("Nothing was changed: run again with --apply.")


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--apply", action="store_true")
    asyncio.run(run(ap.parse_args().apply))
