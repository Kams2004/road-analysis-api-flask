"""
OpenStreetMap extract (.osm.pbf, the file the OSRM container routes on) → a compact SQLite file the
ARR analysis reads (osm_index.py). Run once after each map update (a few minutes for Cameroon):

    python -m app.modules.m15_road_risk.osm_extract /osm/cameroon-latest.osm.pbf /data/arr_osm.sqlite

Tables
  ways      drivable roads (motorway … residential, track) and their tags: class, name, ref, surface,
            lanes, width, lit, maxspeed, oneway, bridge, tunnel, roundabout, sidewalk
  segs      every road segment (two consecutive nodes) indexed by a 0.01° cell (≈ 1.1 km)
  pois      points: places (city … hamlet), schools, markets, bus stops, pedestrian crossings, traffic
            lights, level crossings, guard rails (one row per node), junctions (nodes where ≥ 3
            branches meet: info "branches|way:rank;way:rank…")
  counts    buildings and shops per 0.001° cell (≈ 110 m) — the "zone d'habitation" density
  meta      source file, its timestamp, extraction date

Two passes: the first one counts how many roads use each node (junctions), the second one reads the
node positions (pyosmium location index) and writes everything.
"""
from __future__ import annotations

import os
import sqlite3
import sys
import time
from array import array
from datetime import datetime, timezone
from typing import Dict, Iterable, Optional

ROAD_RANK: Dict[str, int] = {
    "motorway": 1, "motorway_link": 1, "trunk": 2, "trunk_link": 2, "primary": 3, "primary_link": 3,
    "secondary": 4, "secondary_link": 4, "tertiary": 5, "tertiary_link": 5, "unclassified": 6,
    "residential": 7, "living_street": 7, "track": 8,
}
JUNCTION_MAX_RANK = 7           # tracks do not make junctions (field tracks everywhere in rural areas)
PLACES = {"city", "town", "village", "hamlet", "suburb"}
CELL = 0.01
SMALL = 0.001

SCHEMA = """
CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE ways (id INTEGER PRIMARY KEY, highway TEXT, rank INTEGER, name TEXT, ref TEXT, surface TEXT,
                   lanes INTEGER, width REAL, lit TEXT, maxspeed TEXT, oneway INTEGER, bridge INTEGER,
                   tunnel INTEGER, roundabout INTEGER, sidewalk TEXT);
CREATE TABLE segs (cell INTEGER, way INTEGER, lat1 REAL, lon1 REAL, lat2 REAL, lon2 REAL);
CREATE TABLE pois (kind TEXT, cell INTEGER, lat REAL, lon REAL, name TEXT, info TEXT);
CREATE TABLE counts (cell INTEGER, kind TEXT, n INTEGER, PRIMARY KEY (cell, kind));
"""
INDEXES = """
CREATE INDEX segs_cell ON segs (cell);
CREATE INDEX segs_way ON segs (way);
CREATE INDEX pois_cell ON pois (cell, kind);
"""


def cell_of(lat: float, lon: float, size: float = CELL) -> int:
    """Grid cell id: row × 100 000 + column (row / column of `size` degrees from −90 / −180)."""
    return int((lat + 90.0) / size) * 100_000 + int((lon + 180.0) / size)


def _int(v: Optional[str]) -> Optional[int]:
    try:
        return int(str(v).split(";")[0].strip())
    except (TypeError, ValueError):
        return None


def _float(v: Optional[str]) -> Optional[float]:
    try:
        return float(str(v).replace(",", ".").replace("m", "").strip())
    except (TypeError, ValueError):
        return None


def _junction_nodes(path: str) -> set:
    """Nodes shared by ≥ 2 roads of rank ≤ JUNCTION_MAX_RANK (first pass, no positions needed)."""
    import numpy as np
    import osmium

    ids = array("q")
    for w in osmium.FileProcessor(path, osmium.osm.WAY):
        if ROAD_RANK.get(w.tags.get("highway", ""), 99) <= JUNCTION_MAX_RANK:
            ids.extend({n.ref for n in w.nodes})          # once per road
    a = np.frombuffer(ids, dtype=np.int64)
    u, c = np.unique(a, return_counts=True)
    return set(u[c >= 2].tolist())


def extract(pbf: str, out: str, log=print) -> dict:
    import osmium

    t0 = time.time()
    log(f"pass 1/2: junctions in {pbf}")
    junctions = _junction_nodes(pbf)
    log(f"  {len(junctions)} junction nodes ({time.time() - t0:.0f} s)")

    tmp = out + ".tmp"
    if os.path.exists(tmp):
        os.remove(tmp)
    db = sqlite3.connect(tmp)
    db.executescript(SCHEMA)
    ways, segs, pois = [], [], []
    counts: Dict[tuple, int] = {}
    jinfo: Dict[int, list] = {}                     # node → [lat, lon, branches, {way: rank}]
    n_ways = n_segs = 0

    def flush(final: bool = False):
        nonlocal ways, segs, pois
        if final or len(segs) > 200_000:
            db.executemany("INSERT INTO ways VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", ways)
            db.executemany("INSERT INTO segs VALUES (?,?,?,?,?,?)", segs)
            db.executemany("INSERT INTO pois VALUES (?,?,?,?,?,?)", pois)
            ways, segs, pois = [], [], []

    def poi(kind: str, lat: float, lon: float, name: Optional[str] = None, info: Optional[str] = None):
        pois.append((kind, cell_of(lat, lon), lat, lon, name, info))

    def count(kind: str, lat: float, lon: float):
        k = (cell_of(lat, lon, SMALL), kind)
        counts[k] = counts.get(k, 0) + 1

    log("pass 2/2: roads, places, buildings")
    fp = osmium.FileProcessor(pbf, osmium.osm.NODE | osmium.osm.WAY).with_locations()
    for o in fp:
        tags = o.tags
        if o.is_node():
            if not len(tags):
                continue
            loc = o.location
            if not loc.valid():
                continue
            lat, lon = loc.lat, loc.lon
            place = tags.get("place")
            if place in PLACES:
                poi("place", lat, lon, tags.get("name"), place)
            hw = tags.get("highway")
            if hw == "bus_stop" or tags.get("public_transport") == "platform":
                poi("bus_stop", lat, lon, tags.get("name"))
            elif hw == "crossing":
                poi("crossing", lat, lon, None, tags.get("crossing") or tags.get("crossing_ref"))
            elif hw == "traffic_signals":
                poi("traffic_signals", lat, lon)
            if tags.get("railway") == "level_crossing":
                poi("level_crossing", lat, lon, None, "|".join(
                    v for v in (tags.get("crossing:barrier"), tags.get("crossing:light")) if v))
            am = tags.get("amenity")
            if am == "school":
                poi("school", lat, lon, tags.get("name"))
            elif am == "marketplace":
                poi("market", lat, lon, tags.get("name"))
            if "shop" in tags:
                count("shop", lat, lon)
            continue

        # ── ways ──
        hw = tags.get("highway", "")
        rank = ROAD_RANK.get(hw)
        nodes = o.nodes
        if rank is not None:
            pts = [(n.ref, n.lat, n.lon) for n in nodes if n.location.valid()]
            if len(pts) < 2:
                continue
            ways.append((o.id, hw, rank, tags.get("name"), tags.get("ref"), tags.get("surface"),
                         _int(tags.get("lanes")), _float(tags.get("width")), tags.get("lit"),
                         tags.get("maxspeed"), 1 if tags.get("oneway") in ("yes", "1", "true") else 0,
                         1 if tags.get("bridge") not in (None, "no") else 0,
                         1 if tags.get("tunnel") not in (None, "no", "building_passage") else 0,
                         1 if tags.get("junction") in ("roundabout", "circular") else 0,
                         tags.get("sidewalk") or tags.get("sidewalk:both")))
            n_ways += 1
            for (r1, la1, lo1), (r2, la2, lo2) in zip(pts, pts[1:]):
                segs.append((cell_of((la1 + la2) / 2, (lo1 + lo2) / 2), o.id, la1, lo1, la2, lo2))
            n_segs += len(pts) - 1
            if rank <= JUNCTION_MAX_RANK:
                last = len(pts) - 1
                for i, (ref, la, lo) in enumerate(pts):
                    if ref in junctions:
                        j = jinfo.setdefault(ref, [la, lo, 0, {}])
                        j[2] += 1 if i in (0, last) else 2
                        j[3][o.id] = rank
            flush()
            continue
        if not len(nodes):
            continue
        first = nodes[0]
        if not first.location.valid():
            continue
        lat, lon = first.lat, first.lon
        if "building" in tags:
            count("building", lat, lon)
        am = tags.get("amenity")
        if am == "school":
            poi("school", lat, lon, tags.get("name"))
        elif am == "marketplace":
            poi("market", lat, lon, tags.get("name"))
        if "shop" in tags:
            count("shop", lat, lon)
        if tags.get("barrier") == "guard_rail":
            for n in nodes:
                if n.location.valid():
                    poi("guard_rail", n.lat, n.lon)
        flush()

    for ref, (la, lo, br, wr) in jinfo.items():
        if br >= 3:                                  # a road simply continuing into the next one is not a junction
            poi("junction", la, lo, None, f"{br}|" + ";".join(f"{w}:{r}" for w, r in wr.items()))
    flush(final=True)
    db.executemany("INSERT INTO counts VALUES (?,?,?)", [(c, k, n) for (c, k), n in counts.items()])
    db.executescript(INDEXES)
    st = os.stat(pbf)
    meta = {"source": os.path.basename(pbf),
            "source_date": datetime.fromtimestamp(st.st_mtime, timezone.utc).isoformat(timespec="seconds"),
            "extracted_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "ways": str(n_ways), "segments": str(n_segs),
            "junctions": str(sum(1 for v in jinfo.values() if v[2] >= 3))}
    db.executemany("INSERT INTO meta VALUES (?,?)", list(meta.items()))
    db.commit()
    db.execute("VACUUM")
    db.close()
    os.replace(tmp, out)
    log(f"done: {n_ways} roads, {n_segs} segments → {out} ({os.path.getsize(out) / 1e6:.0f} MB, "
        f"{time.time() - t0:.0f} s)")
    return meta


def main(argv: Iterable[str]) -> int:
    args = list(argv)
    if len(args) != 2:
        print(__doc__)
        return 2
    extract(args[0], args[1])
    return 0


if __name__ == "__main__":         # pragma: no cover
    sys.exit(main(sys.argv[1:]))
