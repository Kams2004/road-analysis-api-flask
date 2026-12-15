"""
The detailed road-risk analysis of one route in one direction (§5.1.3 – 5.1.6), from data already
gathered (service.py reads them):

1. Units of UNIT_M along the route get their attributes: road class / surface / lanes / width /
   lighting (OpenStreetMap), bends (geometry), buildings (OSM), filmed or not, validated hazards,
   fleet-exception density.
2. Sections (tronçonnage, §5.1.4): consecutive units with the same signature, by the document's
   priority — infrastructure (road type, surface, winding), then surroundings (built-up area) —,
   sections shorter than MIN_SECTION_KM merged into the neighbour that shares the most of the
   signature. The analyst can replace them with their own cut points.
3. Criteria filled automatically per section (each with its source and what it was based on, and
   `check` when the value is an assumption to confirm in the field), then the analyst's values
   on top; section score (annex 3) and level; route score (annex 4).
4. Black spots (points noirs) by rule, worded as in the annex 2 road-book.

Values that cannot be measured stay empty: they are out of the score (criteria.section_score),
never guessed as favourable.
"""
from __future__ import annotations

import math
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from typing import Callable, Dict, List, Optional, Sequence, Set, Tuple

import numpy as np

from app.modules.m15_road_risk import criteria as K
from app.modules.m15_road_risk import geometry as G
from app.modules.m15_road_risk.osm_index import is_flyover

LatLon = Tuple[float, float]

UNIT_M = 500.0
MIN_SECTION_KM = 6.0
POTHOLE_DAMAGE_M = 15.0          # road length one validated pothole stands for (until v2 measures areas)
FILMED_SHARE = 0.5               # dashcam criteria only on sections filmed over at least half
BLACK_SPOT_MERGE_M = 150.0
POTHOLE_CLUSTER_M = 300.0
POTHOLE_CLUSTER_MIN = 3
BRIDGE_AFTER_BEND_M = 100.0       # bridge starting this close after the end of a bend …
BRIDGE_BEND_RADIUS_M = 200.0      # … of radius under this
SECTION_TOLERANCE_M = 2.0     # a section's line on the maps keeps every bend departing more than this
PLACE_NEAR_M = 3000.0         # localities listed on the route (names for the analyst's segment ends)
CENTRE_PLACES = {"city": 1500.0, "town": 1500.0, "village": 300.0}   # place kind → max offset (m) to be "on the road"
SPEED_SIGN_PREFIXES = ("speed_limit", "limit", "maxspeed", "b14", "c14")

CATS_ALL = ["infrastructure", "users", "environment", "traffic", "accidents"]


@dataclass
class Point:
    """Something placed on the route."""
    along_m: float
    lat: float
    lon: float
    kind: str                                     # pothole, traffic_sign, parked_vehicle, accident, hotspot, …
    sub: Optional[str] = None
    ref: Optional[str] = None                     # hazard code, report id, grid cell
    info: Dict[str, object] = field(default_factory=dict)


@dataclass
class Inputs:
    points: Sequence[LatLon]                      # the route line
    junction_turns_m: Sequence[float] = ()        # OSRM manoeuvres (turns at junctions)
    osm: Optional[object] = None                  # osm_index.OsmIndex, or None (no extract on this server)
    items: Sequence[Point] = ()                   # hazards, accidents, fleet black spots
    fleet_units: Sequence[Tuple[float, float, float, bool]] = ()   # (from_m, to_m, score, has_data)
    filmed_m: Sequence[Tuple[float, float]] = ()  # stretches covered by dashcam videos
    cuts_km: Optional[Sequence[float]] = None     # analyst's section limits (replaces the automatic ones)
    values: Dict[str, Dict[str, dict]] = field(default_factory=dict)   # section start km "12.5" → criterion → {value, note}
    spot_notes: Dict[str, dict] = field(default_factory=dict)          # black-spot id → {note, hidden}
    manual_spots: Sequence[dict] = ()             # analyst's own black spots {id, km, label, categories, lat, lon}
    observed: Sequence[dict] = ()                 # places seen on the journey videos (road_service.along_route)
    views: Sequence[dict] = ()                    # pictures along the route {along_m, url, at}
    fleet_detail: Sequence[dict] = ()             # fleet stretches {from_m, to_m, score, events, by_type}
    segments: Sequence[Tuple[str, float, float]] = ()   # the analyst's segments (id, from_m, to_m): own grid each


# ── helpers ─────────────────────────────────────────────────────────────────────────────────

def _worst(codes: Sequence[Tuple[Optional[str], float]], criterion: str, min_share: float = 0.3) -> Optional[str]:
    """Most unfavourable option covering ≥ min_share of the length; else the most common one."""
    c = K.BY_KEY[criterion]
    total = sum(w for v, w in codes if v is not None)
    if total <= 0:
        return None
    share: Dict[str, float] = defaultdict(float)
    for v, w in codes:
        if v is not None:
            share[v] += w / total
    for o in c.options:
        if share.get(o.code, 0) >= min_share:
            return o.code
    return max(share, key=share.get)


def road_type_of(way: dict) -> str:
    hw = way.get("highway") or ""
    if hw.startswith("motorway"):
        return "motorway"
    if hw.startswith(("trunk", "primary")) and way.get("oneway"):
        return "expressway"                       # dual carriageway: each direction a one-way road
    return "two_way"


def surface_of(way: dict) -> Optional[str]:
    s = (way.get("surface") or "").lower()
    if s in ("asphalt", "paved", "concrete", "concrete:plates", "chipseal", "paving_stones", "sett", "cobblestone"):
        return "paved"
    if s in ("gravel", "fine_gravel", "compacted", "pebblestone"):
        return "gravel"
    if s in ("unpaved", "dirt", "ground", "earth", "sand", "mud", "laterite", "grass"):
        return "track"
    if not s and (way.get("highway") or "") == "track":
        return "track"
    return None


def _maxspeed(v) -> Optional[float]:
    try:
        return float(str(v).split()[0])
    except (TypeError, ValueError, IndexError):
        return None


@dataclass
class Unit:
    start_m: float
    end_m: float
    attrs: Dict[str, object] = field(default_factory=dict)

    @property
    def length_m(self) -> float:
        return self.end_m - self.start_m


# ── 1. units ────────────────────────────────────────────────────────────────────────────────

def _overlap(a: float, b: float, spans: Sequence[Tuple[float, float]]) -> float:
    return sum(max(0.0, min(b, y) - max(a, x)) for x, y in spans)


def build_units(length_m: float, bends: List[G.Bend], series: List[G.Series], road: Optional[dict],
                features: Dict[str, list], buildings: Optional[List[dict]], items: Sequence[Point],
                fleet_units, filmed_m) -> List[Unit]:
    n = max(1, int(math.ceil(length_m / UNIT_M)))
    step = length_m / n
    units = [Unit(i * step, (i + 1) * step) for i in range(n)]
    for i, u in enumerate(units):
        a, b = u.start_m, u.end_m
        km = max(u.length_m / 1000, 1e-6)
        ub = [x for x in bends if a <= x.apex_m < b]
        at = u.attrs
        at["bends_winding"] = sum(1 for x in ub if x.radius_m < G.WINDING_RADIUS_M)
        at["bends_sharp"] = sum(1 for x in ub if x.sharp)
        at["in_series"] = any(s.start_m < b and s.end_m > a for s in series)
        at["filmed"] = min(1.0, _overlap(a, b, filmed_m) / max(u.length_m, 1))
        kinds = Counter(p.kind for p in items if a <= p.along_m < b)
        at["potholes"] = kinds.get("pothole", 0)
        at["signs"] = kinds.get("traffic_sign", 0)
        at["speed_signs"] = sum(1 for p in items if p.kind == "traffic_sign" and a <= p.along_m < b
                                and (p.sub or "").lower().startswith(SPEED_SIGN_PREFIXES))
        at["parked"] = kinds.get("parked_vehicle", 0)
        at["accidents"] = kinds.get("accident", 0)
        fl = [(s, has) for (x, y, s, has) in fleet_units if x < b and y > a]
        at["fleet_score"] = max((s for s, _ in fl), default=0.0)
        at["fleet_data"] = any(has for _, has in fl)
        if road is not None:
            sel = (road["along"] >= a) & (road["along"] < b)
            ws = [road["ways"].get(int(w)) for w in road["way"][sel] if w >= 0]
            ws = [w for w in ws if w]
            n_all = int(sel.sum())
            at["osm_matched"] = len(ws) / n_all if n_all else 0.0
            if ws:
                at["road_type"] = Counter(road_type_of(w) for w in ws).most_common(1)[0][0]
                at["rank"] = Counter(w["rank"] for w in ws).most_common(1)[0][0]
                sf = [surface_of(w) for w in ws]
                known = [s for s in sf if s]
                at["surface"] = Counter(known).most_common(1)[0][0] if len(known) >= 0.5 * len(sf) else None
                lanes = [w["lanes"] for w in ws if w.get("lanes")]
                at["lanes"] = Counter(lanes).most_common(1)[0][0] if len(lanes) >= 0.5 * len(ws) else None
                widths = [w["width"] for w in ws if w.get("width")]
                at["width"] = float(np.median(widths)) if len(widths) >= 0.5 * len(ws) else None
                lit = [w.get("lit") for w in ws if w.get("lit")]
                at["lit_share"] = (sum(1 for x in lit if x == "yes") / len(ws)) if len(lit) >= 0.5 * len(ws) else None
                at["maxspeed_share"] = sum(1 for w in ws if _maxspeed(w.get("maxspeed"))) / len(ws)
                sw = [w.get("sidewalk") for w in ws if w.get("sidewalk")]
                at["sidewalk"] = (sum(1 for x in sw if x not in ("no", "none")) / len(ws)) if len(sw) >= 0.5 * len(ws) else None
                names = Counter((w.get("ref") or w.get("name")) for w in ws if (w.get("ref") or w.get("name")))
                at["road_name"] = names.most_common(1)[0][0] if names else None
        if buildings is not None:
            at["buildings_per_km"] = buildings[i]["buildings"] / km
            at["shops_per_km"] = buildings[i]["shops"] / km
        for kind, lst in features.items():
            at["n_" + kind] = sum(1 for f in lst if a <= f.along_m < b)
        places = [f for f in features.get("place", []) if
                  abs(f.along_m - (a + b) / 2) <= u.length_m / 2 + 200 and
                  f.offset_m <= CENTRE_PLACES.get(f.info.get("raw"), -1)]
        at["place"] = places[0].name if places else None
        at["habitation"] = habitation_of(at) if buildings is not None else None
    return units


def habitation_of(at: dict) -> str:
    bpk = at.get("buildings_per_km") or 0.0
    if bpk >= 60 or (at.get("place") and bpk >= 25):
        return "residential"
    if bpk >= 8 or at.get("place"):
        return "scattered"
    return "none"


# ── 2. sections ─────────────────────────────────────────────────────────────────────────────

def _signature(u: Unit) -> Tuple:
    at = u.attrs
    winding = at.get("bends_winding", 0) / max(u.length_m / 1000, 1e-6) >= 1.0 or at.get("in_series")
    return (at.get("road_type"), at.get("surface"), bool(winding), at.get("habitation"))


def _common(a: Tuple, b: Tuple) -> int:
    n = 0
    for x, y in zip(a, b):
        if x != y:
            break
        n += 1
    return n


def auto_sections(units: List[Unit], min_km: float = MIN_SECTION_KM) -> List[Tuple[float, float]]:
    groups: List[dict] = []
    for u in units:
        sig = _signature(u)
        if groups and groups[-1]["sig"] == sig:
            groups[-1]["units"].append(u)
        else:
            groups.append({"sig": sig, "units": [u]})

    def km(g):
        return sum(u.length_m for u in g["units"]) / 1000

    while len(groups) > 1:
        i = min(range(len(groups)), key=lambda k: km(groups[k]))
        if km(groups[i]) >= min_km:
            break
        cand = [j for j in (i - 1, i + 1) if 0 <= j < len(groups)]
        j = max(cand, key=lambda k: (_common(groups[i]["sig"], groups[k]["sig"]), km(groups[k])))
        a, b = sorted((i, j))
        keep = groups[b] if km(groups[b]) > km(groups[a]) else groups[a]
        groups[a] = {"sig": keep["sig"], "units": groups[a]["units"] + groups[b]["units"]}
        del groups[b]
        # neighbours that now carry the same signature become one section
        k = 0
        while k < len(groups) - 1:
            if groups[k]["sig"] == groups[k + 1]["sig"]:
                groups[k]["units"] += groups[k + 1]["units"]
                del groups[k + 1]
            else:
                k += 1
    return [(g["units"][0].start_m, g["units"][-1].end_m) for g in groups]


def manual_sections(cuts_km: Sequence[float], length_m: float) -> List[Tuple[float, float]]:
    cuts = sorted({round(c * 1000, 1) for c in cuts_km if 0 < c * 1000 < length_m})
    edges = [0.0] + cuts + [length_m]
    return [(a, b) for a, b in zip(edges, edges[1:]) if b - a > 1]


# ── 3. criteria ─────────────────────────────────────────────────────────────────────────────

def _v(value: Optional[str], evidence: str, check: bool = False) -> dict:
    return {"value": value, "evidence": evidence, "check": check}


def auto_values(us: List[Unit], spots_in: List[dict], features: Dict[str, list], a: float, b: float,
                have_osm: bool) -> Dict[str, dict]:
    """Criterion → {value, evidence, check} measured on the units of one section."""
    out: Dict[str, dict] = {}
    km = max((b - a) / 1000, 1e-6)
    w = [u.length_m for u in us]

    def pick(key: str, attr: str, fn: Callable = lambda x: x):
        return _worst([(fn(u.attrs.get(attr)) if u.attrs.get(attr) is not None else None, wi)
                       for u, wi in zip(us, w)], key)

    filmed = sum(u.attrs.get("filmed", 0) * wi for u, wi in zip(us, w)) / max(sum(w), 1)
    in_sec = lambda kind: [f for f in features.get(kind, []) if a <= f.along_m < b]   # noqa: E731

    if have_osm:
        matched = sum(u.attrs.get("osm_matched", 0) * wi for u, wi in zip(us, w)) / max(sum(w), 1)
        if matched >= 0.5:
            rt = pick("road_type", "road_type")
            if rt:
                out["road_type"] = _v(rt, "OpenStreetMap")
            sf = pick("surface", "surface")
            if sf:
                out["surface"] = _v(sf, "OpenStreetMap (surface)")
                if sf in ("track", "gravel"):
                    out["slippery"] = _v("seasonal", "Piste / gravillon : glissant en saison des pluies")
                if sf == "track":
                    out["vehicle_impact"] = _v("dust", "Piste : poussière soulevée par les autres véhicules")
            ln = pick("lanes", "lanes", lambda x: "2" if x <= 2 else "3" if x == 3 else "4")
            if ln:
                out["lanes"] = _v(ln, "OpenStreetMap (lanes)")
            wd = pick("width", "width", lambda x: "narrow" if x < 5.7 else "normal" if x < 8 else "wide")
            if wd:
                out["width"] = _v(wd, "OpenStreetMap (width)")
            lit = [u.attrs.get("lit_share") for u in us if u.attrs.get("lit_share") is not None]
            if lit and len(lit) >= 0.5 * len(us):
                m = float(np.mean(lit))
                out["lighting"] = _v("full" if m >= 0.8 else "junctions" if m > 0 else "absent",
                                     f"OpenStreetMap (lit) : {m:.0%} éclairé")
            sw = [u.attrs.get("sidewalk") for u in us if u.attrs.get("sidewalk") is not None]
            if sw and len(sw) >= 0.5 * len(us):
                m = float(np.mean(sw))
                out["delimitation"] = _v("separated" if m >= 0.8 else "divided" if m > 0 else "none",
                                         f"OpenStreetMap (trottoirs) : {m:.0%}")
            ms = float(np.mean([u.attrs.get("maxspeed_share", 0) for u in us]))
            speed_signs = sum(u.attrs.get("speed_signs", 0) for u in us)
            if ms >= 0.7:
                out["speed_limit"] = _v("permanent", f"OpenStreetMap : limitation sur {ms:.0%} du tronçon", True)
            elif ms > 0 or speed_signs:
                out["speed_limit"] = _v("occasional", f"Limitation sur {ms:.0%} (OSM), {speed_signs} panneau(x) détecté(s)")
            elif filmed >= FILMED_SHARE:
                out["speed_limit"] = _v("absent", "Aucune limitation (OSM) ni panneau détecté sur la vidéo", True)
        hb = pick("habitation", "habitation")
        if hb:
            bpk = float(np.average([u.attrs.get("buildings_per_km", 0) for u in us], weights=w))
            out["habitation"] = _v(hb, f"OpenStreetMap : {bpk:.0f} bâtiments / km à moins de 100 m")
        places = sorted({u.attrs["place"] for u in us if u.attrs.get("place")})
        out["residential_centre"] = _v("yes" if places else "no",
                                       (f"{len(places)} localité(s) traversée(s) : " + ", ".join(places[:6]) +
                                        (" …" if len(places) > 6 else "")) if places else "Aucune localité (OSM)")
        schools = in_sec("school")
        out["school_zone"] = _v("yes" if schools else "no",
                                f"{len(schools)} école(s) à moins de 150 m (OSM)" if schools else "Aucune école (OSM)",
                                check=not schools)
        markets = in_sec("market")
        shops = float(np.average([u.attrs.get("shops_per_km", 0) for u in us], weights=w))
        if shops >= 20:
            out["market"] = _v("permanent", f"{shops:.0f} commerces / km (OSM)")
        elif markets:
            out["market"] = _v("regular", f"{len(markets)} marché(s) (OSM)", True)
        elif hb == "none":
            out["market"] = _v("none", "Pas d'habitation (OSM)")
        bus = in_sec("bus_stop")
        if bus:
            out["bus_stop"] = _v("on_road", f"{len(bus)} arrêt(s) de bus (OSM)", True)
        cross = in_sec("crossing")
        signals = in_sec("traffic_signals")
        if any((c.info.get("raw") or "") == "traffic_signals" for c in cross) or signals:
            out["pedestrian_crossing"] = _v("protected", f"{len(cross)} passage(s) piéton(s), feux (OSM)")
        elif cross:
            out["pedestrian_crossing"] = _v("signed", f"{len(cross)} passage(s) piéton(s) (OSM)")
        elif hb == "residential":
            out["pedestrian_crossing"] = _v("uncontrolled", "Zone habitée sans passage piéton connu (OSM)", True)
        jn = [j for j in in_sec("junction") if int(j.info.get("side_rank", 99)) <= 6]
        if jn:
            order = {"four_way": 0, "y": 1, "t": 2}
            worst = min((j.info["layout"] for j in jn), key=lambda x: order.get(x, 9))
            c = Counter(j.info["layout"] for j in jn)
            out["junction_type"] = _v(worst, f"{len(jn)} carrefour(s) : " +
                                      ", ".join(f"{n} {k.replace('four_way', 'à 4 branches').replace('y', 'en Y').replace('t', 'en T')}"
                                                for k, n in c.items()))
        rb = in_sec("roundabout")
        if rb:
            out["roundabout"] = _v("unsigned", f"{len(rb)} rond(s)-point(s) (OSM) — signalisation à vérifier", True)
        br = in_sec("bridge")
        if br:
            def blanes(f):
                ln, wd = f.info.get("lanes"), f.info.get("width")
                if ((ln and ln <= 1) or (wd and wd < 6)) and not f.info.get("ramp"):
                    return "one_lane"
                if ln and ln >= 3:
                    return "three_plus"
                return "two_lanes"
            worst = min((blanes(f) for f in br), key=lambda x: ["one_lane", "two_lanes", "three_plus"].index(x))
            unknown = any(not f.info.get("lanes") and not f.info.get("width") for f in br)
            out["bridge"] = _v(worst, f"{len(br)} pont(s) (OSM)" + (" — nombre de voies non renseigné" if unknown else ""),
                               unknown)
        tn = in_sec("tunnel")
        if tn:
            out["tunnel"] = _v("two_lanes", f"{len(tn)} tunnel(s) (OSM)", True)
        lc = in_sec("level_crossing")
        if lc:
            prot = all(f.info.get("raw") for f in lc)
            out["rail_crossing"] = _v("protected" if prot else "uncontrolled",
                                      f"{len(lc)} passage(s) à niveau (OSM)", not prot)
        gr = in_sec("guard_rail")
        if gr:
            out["safety_barrier"] = _v("insufficient", f"Glissières présentes par endroits (OSM, {len(gr)} points)", True)

    winding = sum(u.attrs.get("bends_winding", 0) for u in us)
    sharp = sum(u.attrs.get("bends_sharp", 0) for u in us)
    series = any(u.attrs.get("in_series") for u in us)
    out["bends"] = _v("winding" if winding / km >= 0.5 or series else "straight",
                      f"{winding} virage(s) de rayon < 250 m ({winding / km:.1f} / km), dont {sharp} très serré(s)"
                      + (" ; succession de virages" if series else ""))

    if filmed >= FILMED_SHARE:
        pot = sum(u.attrs.get("potholes", 0) for u in us)
        dmg = min(1.0, pot * POTHOLE_DAMAGE_M / max(filmed * (b - a), 1))
        out["surface_condition"] = _v("damaged_gt25" if dmg > 0.25 else "damaged_lt25" if pot else "good",
                                      f"{pot} nid(s) de poule validé(s) sur {filmed:.0%} du tronçon filmé "
                                      f"(≈ {dmg:.0%} endommagé ; zones dégradées avec le modèle v2)", check=not pot)
        signs = sum(u.attrs.get("signs", 0) for u in us)
        out["signs"] = _v("present" if signs else "absent",
                          f"{signs} panneau(x) détecté(s) sur la vidéo", check=not signs)
        parked = sum(u.attrs.get("parked", 0) for u in us)
        if parked:
            out["shoulder_use"] = _v("permanent" if parked / km >= 1 else "occasional",
                                     f"{parked} véhicule(s) stationné(s) validé(s)")

    fleet = [u for u in us if u.attrs.get("fleet_data")]
    acc = sum(u.attrs.get("accidents", 0) for u in us)
    if fleet or acc:
        score = max((u.attrs.get("fleet_score", 0) for u in us), default=0)
        v = "above" if score >= 0.5 or acc >= 2 else "average" if score >= 0.25 or acc else "below"
        out["accident_zone"] = _v(v, f"Exceptions de conduite : risque {score:.0%} ; {acc} accident(s) signalé(s)")
    n = len(spots_in)
    out["black_spot"] = _v("several" if n > 1 else "one" if n else "none",
                           (f"{n} point(s) noir(s) : " + "; ".join(f"PK {s['km']:.1f} {s['label']}" for s in spots_in[:4]))
                           if n else "Aucun point noir détecté", check=not n)
    return out


# ── 4. black spots ──────────────────────────────────────────────────────────────────────────

MAP_KIND = {"bend": "sharp_bend", "series": "bend_series", "bridge_after_bend": "bridge_after_bend"}
REJECT_M = 100.0


def _video_evidence(p: dict) -> str:
    st, n = p.get("stats") or {}, p.get("passes") or 0
    head = f"Observé sur {n} passage(s) vidéo"
    if p["kind"] == "bend":
        bits = [f"virage à {'droite' if st.get('direction') == 'right' else 'gauche'}"
                + (f" de {st['deflection_deg']:.0f}°" if st.get("deflection_deg") else ""),
                f"rayon ≈ {st['radius_m']:.0f} m" if st.get("radius_m") else None]
    elif p["kind"] == "series":
        bits = [f"{st.get('bends') or '?'} virages enchaînés",
                f"rayon mini ≈ {st['min_radius_m']:.0f} m" if st.get("min_radius_m") else None]
    else:
        bits = [f"pont {st['gap_m']:.0f} m après un virage" if st.get("gap_m") is not None else "pont après un virage",
                f"rayon ≈ {st['bend_radius_m']:.0f} m" if st.get("bend_radius_m") else None,
                st.get("bridge_name")]
    if st.get("entry_kmh") is not None:
        bits.append(f"vitesse d'entrée {st['entry_kmh']:.0f} km/h" +
                    (f", mini {st['min_kmh']:.0f} km/h" if st.get("min_kmh") is not None else ""))
    if st.get("lateral_g"):
        bits.append(f"accélération latérale {st['lateral_g']:.2f} g")
    return head + " : " + ", ".join(b for b in bits if b)


def black_spots(bends: List[G.Bend], series: List[G.Series], features: Dict[str, list], items: Sequence[Point],
                units: List[Unit], line_point: Callable[[float], LatLon], observed: Sequence[dict] = ()) -> List[dict]:
    spots: List[dict] = []

    def add(m, kind, label, cats, evidence, lat=None, lon=None, **extra):
        la, lo = (lat, lon) if lat is not None else line_point(m)
        spots.append({"km": round(m / 1000, 2), "along_m": m, "latitude": round(la, 6), "longitude": round(lo, 6),
                      "kinds": [kind], "label": label, "categories": list(cats), "evidence": [evidence],
                      "source": extra.pop("source", "map"), **extra})

    def unit_at(m) -> Optional[Unit]:
        for u in units:
            if u.start_m <= m < u.end_m:
                return u
        return units[-1] if units else None

    for bd in bends:
        if bd.sharp:
            add(bd.apex_m, "sharp_bend", "Virage dangereux et très aigu", ["infrastructure", "users"],
                f"Virage à {'droite' if bd.direction == 'right' else 'gauche'} de {abs(bd.deflection_deg):.0f}°, "
                f"rayon ≈ {bd.radius_m:.0f} m", *bd.apex)
    for s in series:
        mid = (s.start_m + s.end_m) / 2
        built = any((unit_at(x.apex_m) and unit_at(x.apex_m).attrs.get("habitation") in ("residential", "scattered"))
                    for x in s.bends)
        first = "gauche" if s.bends[0].direction == "left" else "droite"
        second = "droite" if first == "gauche" else "gauche"
        label = f"Succession de virages de {first} à {second}" + (" traversant une agglomération" if built else "")
        add(mid, "bend_series", label, ["infrastructure", "users"] + (["environment"] if built else []),
            f"{len(s.bends)} virages enchaînés sur {(s.end_m - s.start_m):.0f} m")
    bends_sorted = sorted(bends, key=lambda x: x.end_m)
    for f in features.get("bridge", []):
        before = [x for x in bends_sorted if f.along_m - BRIDGE_AFTER_BEND_M <= x.end_m <= f.along_m + 10
                  and x.radius_m < BRIDGE_BEND_RADIUS_M]
        if before and not is_flyover(f):                 # an interchange is not a bridge after a bend
            x = before[-1]
            add(f.along_m, "bridge_after_bend", "Pont immédiatement à la sortie d'un virage", CATS_ALL,
                f"Pont {max(0, f.along_m - x.end_m):.0f} m après un virage de rayon ≈ {x.radius_m:.0f} m"
                + (f" ({f.name})" if f.name else ""), f.lat, f.lon)
        ln, wd = f.info.get("lanes"), f.info.get("width")
        if ((ln and ln <= 1) or (wd and wd < 6)) and not f.info.get("ramp"):
            add(f.along_m, "one_lane_bridge", "Pont à voie unique", ["infrastructure", "traffic"],
                f"Pont {('« ' + f.name + ' » ') if f.name else ''}: {ln or '?'} voie(s), largeur {wd or '?'} m",
                f.lat, f.lon)
    for f in features.get("level_crossing", []):
        if not f.info.get("raw"):
            add(f.along_m, "level_crossing", "Passage à niveau sans barrière", ["infrastructure", "traffic"],
                "Passage à niveau sans barrière ni feux renseignés (OSM)", f.lat, f.lon)
    pots = sorted((p for p in items if p.kind == "pothole"), key=lambda p: p.along_m)
    degraded_road = [p for p in items if p.kind == "degraded_road"]
    i = 0
    while i < len(pots):
        j = i
        while j + 1 < len(pots) and pots[j + 1].along_m - pots[i].along_m <= POTHOLE_CLUSTER_M:
            j += 1
        if j - i + 1 >= POTHOLE_CLUSTER_MIN:
            grp = pots[i:j + 1]
            mid = grp[len(grp) // 2]
            # "chaussée fortement dégradée" only when a degraded road surface was itself detected there;
            # potholes alone are only potholes
            a, b = grp[0].along_m - POTHOLE_CLUSTER_M / 2, grp[-1].along_m + POTHOLE_CLUSTER_M / 2
            degraded = sum(1 for d in degraded_road if a <= d.along_m <= b)
            label = "Nids de poule et chaussée fortement dégradée" if degraded else "Nids de poule rapprochés"
            add(mid.along_m, "potholes", label, ["infrastructure", "users", "traffic"],
                f"{len(grp)} nids de poule validés sur {grp[-1].along_m - grp[0].along_m:.0f} m"
                + (f", {degraded} chaussée(s) dégradée(s) validée(s)" if degraded else ""), mid.lat, mid.lon,
                source="detections")
            i = j + 1
        else:
            i += 1
    for p in items:
        if p.kind == "accident":
            add(p.along_m, "accident", "Point d'accident", CATS_ALL,
                "Accident signalé" + (f" : {p.info.get('description')}" if p.info.get("description") else ""), p.lat, p.lon,
                source="report")
        elif p.kind == "hotspot":
            add(p.along_m, "fleet_hotspot", "Zone accidentogène (exceptions de conduite répétées)",
                ["traffic", "accidents"], f"Risque {float(p.info.get('score', 0)):.0%} sur 150 m, "
                                          f"{p.info.get('events', 0)} exception(s)", p.lat, p.lon, source="fleet")

    # places seen on the videos: a rejected one removes the map spot of the same kind there
    rejected = [(MAP_KIND[p["kind"]], p["along_m"]) for p in observed if p["status"] == "rejected"]
    spots = [s for s in spots if not any(k in s["kinds"] and abs(s["along_m"] - m) <= REJECT_M for k, m in rejected)]
    flyovers = [(f.along_m, f.end_m or f.along_m) for f in features.get("bridge", []) if is_flyover(f)]
    for p in observed:
        if p["status"] == "rejected":
            continue
        # a place kept from before the interchanges were told apart; one a person confirmed stays
        if p["kind"] == "bridge_after_bend" and p["status"] != "confirmed" and any(
                a - REJECT_M <= p["along_m"] <= b + REJECT_M for a, b in flyovers):
            continue
        st = p.get("stats") or {}
        u = unit_at(p["along_m"])
        built = bool(u and u.attrs.get("habitation") in ("residential", "scattered"))
        if p["kind"] == "bend":
            if st.get("sharp"):
                label, cats = "Virage dangereux et très aigu", ["infrastructure", "users"]
            elif st.get("fast"):
                label, cats = "Virage abordé à vitesse élevée", ["infrastructure", "traffic"]
            else:
                continue
        elif p["kind"] == "series":
            first = "gauche" if st.get("first") == "left" else "droite"
            label = (f"Succession de virages de {first} à {'droite' if first == 'gauche' else 'gauche'}"
                     + (" traversant une agglomération" if built else ""))
            cats = ["infrastructure", "users"] + (["environment"] if built else [])
        else:
            label, cats = "Pont immédiatement à la sortie d'un virage", CATS_ALL
        frames = p.get("frames") or []
        pic = next((f for f in frames if f.get("role") in ("approach", "bridge")), frames[0] if frames else None)
        add(p["along_m"], MAP_KIND[p["kind"]], label, cats, _video_evidence(p), p["lat"], p["lon"], source="video",
            place_id=p["id"], status=p["status"], passes=p.get("passes"), frames=frames,
            interval={"from_km": round(min(p["from_m"], p["to_m"]) / 1000, 3), "to_km": round(max(p["from_m"], p["to_m"]) / 1000, 3),
                      "start": list(p["start"]), "end": list(p["end"])},
            **({"photo": {"image_url": pic["url"], "distance_m": 0, "source": "video", "role": pic.get("role")}} if pic else {}))

    # one spot per place: merge those closer than BLACK_SPOT_MERGE_M
    spots.sort(key=lambda s: (s["along_m"], s.get("source") != "video"))
    for s in spots:
        s["sources"] = [s.get("source") or "map"]          # every origin of a merged spot (map, video, detections…)
    merged: List[dict] = []
    for s in spots:
        m = merged[-1] if merged else None
        if m and s["along_m"] - m["along_m"] <= BLACK_SPOT_MERGE_M:
            if s["label"] not in m["label"]:
                m["label"] += " ; " + s["label"][0].lower() + s["label"][1:]
            m["kinds"] += [k for k in s["kinds"] if k not in m["kinds"]]
            m["categories"] = [c for c in CATS_ALL if c in m["categories"] or c in s["categories"]]
            m["evidence"] += s["evidence"]
            m["sources"] += [x for x in s["sources"] if x not in m["sources"]]
            if s.get("source") != m.get("source") and "video" in (s.get("source"), m.get("source")):
                m["source"] = "video+map"
            for k in ("place_id", "status", "passes", "frames", "interval", "photo"):
                if s.get(k) is not None and m.get(k) is None:
                    m[k] = s[k]
        else:
            merged.append(s)
    for s in merged:
        s["id"] = f"{s['kinds'][0]}@{s['along_m']:.0f}"
    return merged


# ── the whole analysis ──────────────────────────────────────────────────────────────────────

def analyse(inp: Inputs) -> dict:
    from app.modules.m15_road_risk.osm_index import RouteLine

    line = RouteLine(inp.points, 10.0)
    length = line.length_m
    cum = line.s

    def line_point(m: float) -> LatLon:
        k = int(np.clip(np.searchsorted(cum, m), 0, len(cum) - 1))
        return float(line.lat[k]), float(line.lon[k])

    def section_line(a: float, b: float) -> Tuple[List[LatLon], List[float]]:
        """The road from a to b as drawn on the maps: the route's 10 m samples, those on a straight
        dropped (a point every 100 m cut across the bends), with each point's km."""
        i0, i1 = int(np.searchsorted(cum, a)), int(np.searchsorted(cum, b))
        idx = list(range(min(i0, len(cum) - 1), min(i1, len(cum))))
        last = min(i1, len(cum) - 1)
        if not idx or idx[-1] != last:
            idx.append(last)
        pts = [(float(line.lat[k]), float(line.lon[k])) for k in idx]
        kms = [float(cum[k]) for k in idx]
        kms[0], kms[-1] = a, max(b, kms[0])
        keep = G.keep_shape(pts, SECTION_TOLERANCE_M)
        return ([(round(p[0], 6), round(p[1], 6)) for p, k in zip(pts, keep) if k],
                [round(m / 1000, 3) for m, k in zip(kms, keep) if k])

    bends = G.find_bends(inp.points, inp.junction_turns_m)
    series = G.find_series(bends)

    road = None
    features: Dict[str, list] = defaultdict(list)
    buildings = None
    osm_meta = None
    if inp.osm is not None:
        osm_meta = inp.osm.meta()
        along, way = inp.osm.match(line)
        ways = inp.osm.ways(way.tolist())
        road = {"along": along, "way": way, "ways": ways}
        route_ways: Set[int] = {int(w) for w in way if w >= 0}
        for f in inp.osm.structures(line, route_ways):
            features[f.kind].append(f)
        for f in inp.osm.points(line, ["place", "school", "market", "bus_stop", "crossing", "traffic_signals",
                                       "level_crossing", "guard_rail"]):
            features[f.kind].append(f)

        def near(m: float) -> Set[int]:
            sel = (along >= m - 60) & (along <= m + 60)
            return {int(w) for w in way[sel] if w >= 0}
        for f in inp.osm.junctions(line, near):
            features["junction"].append(f)
        n = max(1, int(math.ceil(length / UNIT_M)))
        step = length / n
        buildings = inp.osm.building_density(line, [i * step for i in range(n)], [(i + 1) * step for i in range(n)])

    units = build_units(length, bends, series, road, features, buildings, inp.items, inp.fleet_units, inp.filmed_m)
    spots = black_spots(bends, series, features, inp.items, units, line_point, inp.observed)
    for ms in inp.manual_spots:
        m = float(ms.get("km", 0)) * 1000
        la, lo = (ms["latitude"], ms["longitude"]) if ms.get("latitude") is not None else line_point(m)
        spots.append({"id": ms["id"], "km": round(m / 1000, 2), "along_m": m, "latitude": la, "longitude": lo,
                      "kinds": ["manual"], "label": ms.get("label") or "Point noir", "manual": True,
                      "categories": ms.get("categories") or [], "evidence": ["Ajouté par l'analyste"]})
    for s in spots:
        note = inp.spot_notes.get(s["id"]) or {}
        s["note"] = note.get("note")
        s["hidden"] = bool(note.get("hidden"))
    spots.sort(key=lambda s: s["along_m"])
    visible = [s for s in spots if not s["hidden"]]

    spans = manual_sections(inp.cuts_km, length) if inp.cuts_km else auto_sections(units)
    sections = []
    for idx, (a, b) in enumerate(spans, 1):
        us = [u for u in units if u.start_m < b and u.end_m > a] or units[:1]
        sp = [s for s in visible if a <= s["along_m"] < b or (idx == len(spans) and s["along_m"] >= a)]
        auto = auto_values(us, sp, features, a, b, inp.osm is not None)
        key = f"{a / 1000:.2f}"
        saved = inp.values.get(key, {})
        values: Dict[str, dict] = {}
        for c in K.CRITERIA:
            av = auto.get(c.key)
            sv = saved.get(c.key)
            v = {"auto": av["value"] if av else None, "evidence": av["evidence"] if av else None,
                 "check": bool(av and av.get("check")), "overridden": sv is not None and "value" in sv,
                 "note": (sv or {}).get("note")}
            v["value"] = sv["value"] if v["overridden"] else v["auto"]
            values[c.key] = v
        score = K.section_score({k: v["value"] for k, v in values.items()})
        geom, geom_km = section_line(a, b)
        sections.append({
            "index": idx, "key": key, "from_km": round(a / 1000, 2), "to_km": round(b / 1000, 2),
            "length_km": round((b - a) / 1000, 2), "start": line_point(a), "end": line_point(min(b, length - 1)),
            "values": values, **score, "black_spots": [s["id"] for s in sp],
            "places": sorted({u.attrs["place"] for u in us if u.attrs.get("place")}),
            "road": Counter(u.attrs.get("road_name") for u in us if u.attrs.get("road_name")).most_common(1)[0][0]
            if any(u.attrs.get("road_name") for u in us) else None,
            "filmed": round(sum(u.attrs.get("filmed", 0) * u.length_m for u in us) / max(sum(u.length_m for u in us), 1), 3),
            "photo": _section_photo(inp.views, a, b),
            "geometry": geom, "geometry_km": geom_km,
        })
    rs = K.route_score(sections)
    # the analyst's segments: each scored on its own annex 3 grid, from what lies inside it (as a section);
    # field-survey values from the section covering most of it
    seg_grids: Dict[str, dict] = {}
    for sid, a, b in inp.segments:
        a, b = max(0.0, float(a)), min(length, float(b))
        if b - a < 50:
            continue
        us = [u for u in units if u.start_m < b and u.end_m > a] or units[:1]
        sp = [s for s in visible if a <= s["along_m"] <= b]
        auto = auto_values(us, sp, features, a, b, inp.osm is not None)
        main = max(sections, key=lambda x: min(b, x["to_km"] * 1000) - max(a, x["from_km"] * 1000)) if sections else None
        saved = inp.values.get(main["key"], {}) if main else {}
        values = {}
        for c in K.CRITERIA:
            av = auto.get(c.key)
            sv = saved.get(c.key)
            v = {"auto": av["value"] if av else None, "evidence": av["evidence"] if av else None,
                 "check": bool(av and av.get("check")), "overridden": sv is not None and "value" in sv,
                 "note": (sv or {}).get("note")}
            v["value"] = sv["value"] if v["overridden"] else v["auto"]
            values[c.key] = v
        seg_grids[sid] = {"values": values, **K.section_score({k: v["value"] for k, v in values.items()}),
                          "from_m": round(a, 1), "to_m": round(b, 1),
                          "survey_section": main["index"] if main else None, "survey_key": main["key"] if main else None}
    bridges = [{"km": round(f.along_m / 1000, 2), "length_m": round((f.end_m or f.along_m) - f.along_m),
                "name": f.name, "lanes": f.info.get("lanes"), "width": f.info.get("width"),
                "latitude": round(f.lat, 6), "longitude": round(f.lon, 6)} for f in features.get("bridge", [])]
    places: Dict[str, dict] = {}
    for f in features.get("place", []):
        if f.name and f.offset_m <= PLACE_NEAR_M and (f.name not in places or f.offset_m < places[f.name]["offset_m"]):
            places[f.name] = {"name": f.name, "km": round(f.along_m / 1000, 2), "kind": f.info.get("raw"),
                              "offset_m": round(f.offset_m), "latitude": round(f.lat, 6), "longitude": round(f.lon, 6)}
    out = {
        "length_km": round(length / 1000, 2), "sections": sections, "black_spots": spots,
        "places": sorted(places.values(), key=lambda p: p["km"]),
        "route_score": rs, "bridges": bridges, "segment_grids": seg_grids,
        "bends": [b.as_dict() for b in bends if b.radius_m < G.WINDING_RADIUS_M],
        "series": [{"from_km": round(s.start_m / 1000, 2), "to_km": round(s.end_m / 1000, 2), "bends": len(s.bends)}
                   for s in series],
        "counts": {"sections": len(sections), "black_spots": len(visible), "bridges": len(bridges),
                   "junctions": len([j for j in features.get("junction", []) if int(j.info.get("side_rank", 99)) <= 6]),
                   "level_crossings": len(features.get("level_crossing", [])),
                   "schools": len(features.get("school", [])),
                   "places": len({f.name for f in features.get("place", []) if f.offset_m <= CENTRE_PLACES.get(f.info.get("raw"), -1)}),
                   "sharp_bends": sum(1 for b in bends if b.sharp), "bend_series": len(series),
                   "potholes": sum(1 for p in inp.items if p.kind == "pothole"),
                   "observed": sum(1 for p in inp.observed if p["status"] != "rejected"),
                   "accidents": sum(1 for p in inp.items if p.kind == "accident")},
        "data": {"osm": osm_meta, "filmed_km": round(_overlap(0, length, inp.filmed_m) / 1000, 2),
                 "fleet_km": round(sum(min(y, length) - x for x, y, s, has in inp.fleet_units if has) / 1000, 2),
                 "manual_sections": bool(inp.cuts_km)},
    }
    # everything placed on the route, by its km: what a segment of the analyst finds inside it
    out["events"] = [{
        "kind": p.kind, "sub": p.sub, "km": round(p.along_m / 1000, 3), "lat": round(p.lat, 6),
        "lon": round(p.lon, 6), "ref": p.ref, "info": p.info or None,
    } for p in sorted(inp.items, key=lambda p: p.along_m) if 0 <= p.along_m <= length] + [{
        "kind": f"observed_{o['kind']}", "sub": "sharp" if (o.get("stats") or {}).get("sharp") else None,
        "km": round(o["along_m"] / 1000, 3), "lat": round(o["lat"], 6), "lon": round(o["lon"], 6),
        "ref": o["id"], "info": {"status": o["status"], "passes": o.get("passes")},
    } for o in inp.observed if o["status"] != "rejected" and 0 <= o["along_m"] <= length]
    out["fleet"] = [{"from_km": round(f["from_m"] / 1000, 3), "to_km": round(f["to_m"] / 1000, 3),
                     "score": f["score"], "events": f["events"], "by_type": f["by_type"]}
                    for f in inp.fleet_detail if f["to_m"] > f["from_m"]]
    out["observation"] = observation(out)
    return out


def _section_photo(views: Sequence[dict], a: float, b: float) -> Optional[dict]:
    """The video picture closest to the middle of the section (most recent first on ties)."""
    mid = (a + b) / 2
    inside = [v for v in views if a <= v["along_m"] < b]
    if not inside:
        return None
    v = min(inside, key=lambda x: abs(x["along_m"] - mid))
    return {"image_url": v["url"], "km": round(v["along_m"] / 1000, 2), "at": v.get("at")}


def observation(r: dict) -> str:
    """The road-book's general observation (annex 2), drafted from the findings."""
    c = r["counts"]
    parts = [f"Itinéraire de {r['length_km']:.0f} km découpé en {c['sections']} tronçon(s)"]
    lv = r["route_score"].get("level")
    if lv:
        parts[0] += (f", niveau de risque {'provisoire ' if r['route_score'].get('provisional') else ''}"
                     f"{K.LEVEL_LABELS[lv]['fr'].lower()} ({r['route_score']['pct']:.0%})")
        if r["route_score"].get("provisional"):
            parts[0] += " — grille de cotation incomplète, relevé terrain à compléter"
    parts[0] += "."
    found = []
    if c["sharp_bends"]:
        found.append(f"{c['sharp_bends']} virage(s) dangereux très aigu(s)")
    if c["bend_series"]:
        found.append(f"{c['bend_series']} succession(s) de virages")
    if c["bridges"]:
        found.append(f"{c['bridges']} pont(s)")
    if c["level_crossings"]:
        found.append(f"{c['level_crossings']} passage(s) à niveau")
    if c["potholes"]:
        found.append(f"{c['potholes']} nid(s) de poule validé(s)")
    if c["accidents"]:
        found.append(f"{c['accidents']} accident(s) signalé(s)")
    if c["places"]:
        found.append(f"traversée de {c['places']} localité(s)")
    if c["schools"]:
        found.append(f"{c['schools']} école(s) en bordure de route")
    if found:
        parts.append("Présence de " + ", ".join(found) + ".")
    parts.append(f"{c['black_spots']} point(s) noir(s) relevé(s).")
    if r["data"]["filmed_km"] < 0.5 * r["length_km"]:
        parts.append(f"Seuls {r['data']['filmed_km']:.0f} km ont été filmés : l'état de la chaussée et la "
                     "signalisation restent à relever sur le reste.")
    return " ".join(parts)
