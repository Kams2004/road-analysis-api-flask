"""
The ARR data sheet (annex 1) and its scoring (annex 3).

Every criterion lists its options from the MOST unfavourable to the most favourable; scoring is in
demerit (§5.1.5): the worst option takes the highest score, i.e. option i of n scores n − i
(3 / 2 / 1, or 2 / 1, or 4 / 3 / 2 / 1 for the slope), and the criterion's maximum is n — as in the
annex 3 example (road type /3, bends /2, slope /4, vertical signs /2, …).

A section's score = Σ scores ÷ Σ maxima of the criteria that APPLY to it (filled in); a criterion
left empty (no bridge on the section, not surveyed yet) is out of both sums. Section level: < 25 % →
1 (low), < 50 % → 2 (medium), < 75 % → 3 (high), else 4 (very high).

Where an annex 1 criterion offers several scales ("ou bien"), the one used by the annex 3 example
is kept, else the first one.

`status` says how the platform fills the criterion today — the "what we measure" panel:
  auto     measured automatically (source in `source`)
  partial  measured automatically when the data exists (OSM tag present, road filmed), else to enter
  v2       will be measured with pothole model v2 (degraded_road sections)
  todo     planned automatic measurement, not built yet (terrain heights, dashcam traffic counts)
  survey   field survey (§5.1.1: the 2-person data-collection team) — entered in the console
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Dict, List, Optional, Tuple

CATEGORIES: Tuple[str, ...] = ("infrastructure", "users", "environment", "traffic", "accidents")

CATEGORY_LABELS = {
    "infrastructure": {"fr": "Infrastructure routière", "en": "Road infrastructure"},
    "users":          {"fr": "Autres usagers", "en": "Other road users"},
    "environment":    {"fr": "Environnement immédiat", "en": "Immediate surroundings"},
    "traffic":        {"fr": "Trafic", "en": "Traffic"},
    "accidents":      {"fr": "Accidentologie / points noirs", "en": "Accidents / black spots"},
}

STATUSES = ("auto", "partial", "v2", "todo", "survey")


@dataclass(frozen=True)
class Option:
    code: str
    fr: str
    en: str


@dataclass(frozen=True)
class Criterion:
    key: str
    category: str
    fr: str
    en: str
    options: Tuple[Option, ...]
    status: str = "survey"
    source: str = ""                  # where the automatic value comes from
    presence: bool = False            # applies only where the feature exists (bridge, tunnel, …)
    in_annex3: bool = False           # part of the annex 3 example grid

    @property
    def max(self) -> int:
        return len(self.options)

    def score(self, code: Optional[str]) -> Optional[int]:
        for i, o in enumerate(self.options):
            if o.code == code:
                return len(self.options) - i
        return None


def _o(*opts: Tuple[str, str, str]) -> Tuple[Option, ...]:
    return tuple(Option(*o) for o in opts)


C = Criterion
CRITERIA: Tuple[Criterion, ...] = (
    # ── Infrastructure ────────────────────────────────────────────────────────────────────────
    C("road_type", "infrastructure", "Type de route", "Road type", _o(
        ("two_way", "Route à deux sens sans séparation", "Two-way road, no separation"),
        ("expressway", "Voie rapide", "Expressway"),
        ("motorway", "Autoroute", "Motorway")),
      "auto", "OpenStreetMap (highway, sens unique / chaussées séparées)", in_annex3=True),
    C("surface", "infrastructure", "Revêtement de la route", "Road surface", _o(
        ("track", "Piste", "Dirt track"),
        ("gravel", "Gravillon", "Gravel"),
        ("paved", "Bitume", "Tarmac")),
      "partial", "OpenStreetMap (surface) ; sinon type de route", in_annex3=True),
    C("surface_condition", "infrastructure", "État du revêtement", "Surface condition", _o(
        ("damaged_gt25", "Revêtement endommagé à plus de 25 %", "More than 25 % damaged"),
        ("damaged_lt25", "Revêtement endommagé à moins de 25 %", "Less than 25 % damaged"),
        ("good", "Revêtement en bon état", "Good condition")),
      "v2", "IA dashcam : nids de poule validés (aujourd'hui), zones dégradées (modèle v2)", in_annex3=True),
    C("lanes", "infrastructure", "Nombre de voies", "Number of lanes", _o(
        ("2", "2", "2"), ("3", "3", "3"), ("4", "4", "4")),
      "partial", "OpenStreetMap (lanes)"),
    C("lane_lines", "infrastructure", "Lignes de séparation des voies", "Lane separation lines", _o(
        ("absent", "Absence", "None"), ("present", "Existe", "Present")),
      "survey"),
    C("width", "infrastructure", "Largeur de la route", "Road width", _o(
        ("narrow", "Étroite (< 5,7 m)", "Narrow (< 5.7 m)"),
        ("normal", "Normale (5,7 – 7,9 m)", "Normal (5.7 – 7.9 m)"),
        ("wide", "Large (> 8 m)", "Wide (> 8 m)")),
      "partial", "OpenStreetMap (width, rarement renseigné)", in_annex3=True),
    C("narrowing", "infrastructure", "Rétrécissement temporaire", "Temporary narrowing", _o(
        ("no_crossing", "Croisement de deux véhicules impossible", "Two vehicles cannot pass"),
        ("crossing_ok", "Rétrécissement, croisement possible", "Narrowing, vehicles can pass"),
        ("none", "Non", "None")),
      "survey"),
    C("delimitation", "infrastructure", "Délimitation de la route", "Road delimitation", _o(
        ("none", "Pas de division", "No division"),
        ("divided", "Divisée sans séparation avec la zone piéton", "Divided, no separation from pedestrians"),
        ("separated", "Divisée et séparée de la zone piéton", "Divided and separated from pedestrians")),
      "partial", "OpenStreetMap (trottoirs : sidewalk / footway)", in_annex3=True),
    C("emergency_lane", "infrastructure", "Bande d'arrêt d'urgence", "Hard shoulder", _o(
        ("absent", "Absence", "None"), ("present", "Existe", "Present")),
      "survey"),
    C("escape_lane", "infrastructure", "Voie de détresse", "Escape lane", _o(
        ("absent", "Absence", "None"), ("present", "Existe", "Present")),
      "survey"),
    C("shoulder", "infrastructure", "Accotement", "Shoulder", _o(
        ("absent", "Absence ou mou", "None or soft"),
        ("narrow", "Largeur < 2,5 m et dur", "Narrower than 2.5 m, firm"),
        ("sufficient", "Largeur > 2,5 m et dur", "Wider than 2.5 m, firm")),
      "survey"),
    C("shoulder_drop", "infrastructure", "Dénivelé route / accotement", "Road-to-shoulder drop", _o(
        ("large", "Grande différence de niveau (> 10 cm)", "Large drop (> 10 cm)"),
        ("small", "Faible différence de niveau (≤ 10 cm)", "Small drop (≤ 10 cm)"),
        ("none", "Pas de différence de niveau", "No drop")),
      "survey", in_annex3=True),
    C("slope", "infrastructure", "Pente de la route", "Road gradient", _o(
        ("gt10", "Pente > 10 %", "Over 10 %"),
        ("5_9", "Pente comprise entre 9 et 5 %", "Between 5 and 9 %"),
        ("2_5", "Pente comprise entre 2 et 5 %", "Between 2 and 5 %"),
        ("lt2", "Pente inférieure à 2 %", "Under 2 %")),
      "todo", "Modèle numérique de terrain (à construire)", in_annex3=True),
    C("bends", "infrastructure", "Virages – géométrie", "Bends – geometry", _o(
        ("winding", "Route sinueuse", "Winding road"),
        ("straight", "Route droite", "Straight road")),
      "auto", "Géométrie de l'itinéraire (rayon des virages)", in_annex3=True),
    C("bend_visibility", "infrastructure", "Virages – visibilité", "Bends – visibility", _o(
        ("low", "Virage avec faible visibilité", "Bend with poor visibility"),
        ("medium", "Virage avec visibilité moyenne", "Bend with average visibility"),
        ("good", "Virage avec visibilité", "Bend with good visibility")),
      "todo", "Modèle numérique de terrain + géométrie (à construire)"),
    C("discontinuities", "infrastructure", "Gestion des discontinuités", "Discontinuity management", _o(
        ("absent", "Absence", "None"),
        ("insufficient", "Insuffisant (2 voies → 1 voie sans signalisation…)", "Insufficient (2 lanes → 1, unsigned…)"),
        ("sufficient", "Suffisant", "Sufficient")),
      "survey"),
    C("overtaking", "infrastructure", "Zone de dépassement", "Overtaking zones", _o(
        ("absent", "Absence", "None"),
        ("rare", "Rares ou non signalées", "Rare or unsigned"),
        ("regular", "Régulières et signalées", "Regular and signed")),
      "survey", in_annex3=True),
    C("overtaking_quality", "infrastructure", "Zone de dépassement – qualité", "Overtaking zones – quality", _o(
        ("dangerous", "Zone dangereuse", "Dangerous"),
        ("medium", "Zone moyennement dangereuse", "Moderately dangerous"),
        ("good", "Zone bien aménagée", "Well laid out")),
      "survey"),
    C("visibility", "infrastructure", "Visibilité", "Visibility", _o(
        ("none", "Absence de visibilité (< 50 m)", "No visibility (< 50 m)"),
        ("medium", "Visibilité moyenne (51 – 100 m)", "Average (51 – 100 m)"),
        ("good", "Bonne visibilité (> 101 m)", "Good (> 101 m)")),
      "todo", "Modèle numérique de terrain : sommets de côte, virages (à construire)", in_annex3=True),
    C("lighting", "infrastructure", "Éclairage de la route", "Street lighting", _o(
        ("absent", "Absence", "None"),
        ("junctions", "Uniquement aux intersections", "At junctions only"),
        ("full", "Sur l'ensemble de la route", "Along the whole road")),
      "partial", "OpenStreetMap (lit)"),
    C("markings", "infrastructure", "Marquage horizontal", "Road markings", _o(
        ("absent", "Absence", "None"), ("present", "Existence", "Present")),
      "survey", in_annex3=True),
    C("signs", "infrastructure", "Signalisation verticale", "Road signs", _o(
        ("absent", "Absence", "None"), ("present", "Existence", "Present")),
      "partial", "IA dashcam : panneaux détectés (tronçons filmés)", in_annex3=True),
    C("junction_signs", "infrastructure", "Signalisation des carrefours", "Junction signage", _o(
        ("absent", "Absence", "None"),
        ("insufficient", "Existe mais insuffisant", "Present but insufficient"),
        ("acceptable", "Acceptable", "Acceptable")),
      "survey", presence=True),
    C("junction_type", "infrastructure", "Carrefours – configuration", "Junctions – layout", _o(
        ("four_way", "Quatre routes", "Four-way"),
        ("y", "Trois routes en Y", "Three-way, Y"),
        ("t", "Trois routes en T", "Three-way, T")),
      "auto", "OpenStreetMap (intersections avec les routes principales)", presence=True),
    C("junction_visibility", "infrastructure", "Carrefours – visibilité", "Junctions – visibility", _o(
        ("bad", "Mauvaise visibilité", "Poor visibility"),
        ("medium", "Visibilité moyenne", "Average visibility"),
        ("good", "Bonne visibilité", "Good visibility")),
      "survey", presence=True, in_annex3=True),
    C("roundabout", "infrastructure", "Rond-point", "Roundabout", _o(
        ("no_centre", "Rond-point sans centre", "No central island"),
        ("unsigned", "Avec centre, sans signalisation", "Central island, unsigned"),
        ("signed", "Avec centre et signalisation", "Central island, signed")),
      "partial", "OpenStreetMap (junction=roundabout) ; signalisation à vérifier", presence=True),
    C("drainage", "infrastructure", "Drainage de la chaussée", "Road drainage", _o(
        ("absent", "Absence", "None"),
        ("insufficient", "Insuffisant", "Insufficient"),
        ("sufficient", "Suffisant", "Sufficient")),
      "survey", in_annex3=True),
    C("slippery", "infrastructure", "Route glissante", "Slippery road", _o(
        ("permanent", "Glissante en permanence", "Always slippery"),
        ("seasonal", "Glissante selon la saison", "Slippery in the rainy season"),
        ("no", "Non glissante", "Not slippery")),
      "partial", "Revêtement (pistes et gravillon : selon la saison)"),
    C("bridge", "infrastructure", "Pont", "Bridge", _o(
        ("one_lane", "Voie unique", "Single lane"),
        ("two_lanes", "Deux voies", "Two lanes"),
        ("three_plus", "Trois voies ou plus", "Three lanes or more")),
      "auto", "OpenStreetMap (bridge, lanes, width)", presence=True, in_annex3=True),
    C("tunnel", "infrastructure", "Tunnel", "Tunnel", _o(
        ("one_lane", "Voie unique", "Single lane"),
        ("two_lanes", "Deux voies", "Two lanes"),
        ("three_plus", "Trois voies ou plus", "Three lanes or more")),
      "auto", "OpenStreetMap (tunnel)", presence=True),
    C("rail_crossing", "infrastructure", "Traversée de chemin de fer", "Railway crossing", _o(
        ("uncontrolled", "Présence sans contrôle", "Uncontrolled"),
        ("signed", "Avec contrôle (signalisation)", "Signed"),
        ("protected", "Avec contrôle (barrières, feux, passage dénivelé)", "Barriers / lights / grade-separated")),
      "auto", "OpenStreetMap (railway=level_crossing, crossing:barrier)", presence=True),
    # ── Other road users ──────────────────────────────────────────────────────────────────────
    C("other_vehicles", "users", "Autres véhicules", "Other vehicles", _o(
        ("slow", "Véhicules lents (tracteurs, engins…)", "Slow vehicles (tractors, plant…)"),
        ("large", "Véhicules de taille importante (grumiers…)", "Large vehicles (log trucks…)"),
        ("none", "Pas de véhicule particulier", "Nothing particular")),
      "todo", "IA dashcam : comptage des véhicules (à construire)", in_annex3=True),
    C("pedestrian_crossing", "users", "Traversée de piétons", "Pedestrian crossings", _o(
        ("uncontrolled", "Présence sans contrôle", "Uncontrolled"),
        ("signed", "Avec contrôle (signalisation)", "Signed"),
        ("protected", "Avec contrôle (feux, passage dénivelé)", "Lights / grade-separated")),
      "partial", "OpenStreetMap (passages piétons, feux) + zone habitée", in_annex3=True),
    C("school_zone", "users", "Zone d'école avec traversée d'enfants", "School zone", _o(
        ("yes", "Oui", "Yes"), ("no", "Non", "No")),
      "auto", "OpenStreetMap (écoles à moins de 150 m)"),
    C("vehicle_impact", "users", "Impact des autres véhicules", "Impact of other vehicles", _o(
        ("low_visibility", "Faible visibilité", "Reduced visibility"),
        ("dust", "Poussière soulevée", "Dust raised"),
        ("none", "Aucun impact", "No impact")),
      "partial", "Revêtement (pistes : poussière)"),
    C("two_wheelers", "users", "Deux-roues", "Two-wheelers", _o(
        ("heavy", "Trafic important", "Heavy"),
        ("normal", "Trafic normal", "Normal"),
        ("occasional", "Présence occasionnelle", "Occasional")),
      "todo", "IA dashcam : comptage des motos (à construire)", in_annex3=True),
    C("carts", "users", "Charrettes", "Carts", _o(
        ("permanent", "Présence permanente", "Always"),
        ("occasional", "Présence occasionnelle", "Occasional"),
        ("absent", "Absence", "None")),
      "survey"),
    C("bus_stop", "users", "Arrêt de bus", "Bus stops", _o(
        ("on_road", "Présent sur la route", "On the road"),
        ("off_road", "Présent en dehors de la route", "Off the road"),
        ("none", "Pas d'arrêt de bus", "None")),
      "partial", "OpenStreetMap (highway=bus_stop)"),
    # ── Immediate surroundings ────────────────────────────────────────────────────────────────
    C("habitation", "environment", "Zone d'habitation", "Built-up area", _o(
        ("residential", "Zone résidentielle", "Residential"),
        ("scattered", "Habitat dispersé", "Scattered houses"),
        ("none", "Pas d'habitation", "No houses")),
      "auto", "OpenStreetMap (bâtiments à moins de 100 m, localités)", in_annex3=True),
    C("residential_centre", "environment", "Centre d'une zone résidentielle sur la route",
      "Town centre on the road", _o(
        ("yes", "Existence", "Yes"), ("no", "Absence", "No")),
      "auto", "OpenStreetMap (localités : ville, village)"),
    C("shoulder_use", "environment", "Utilisation des accotements", "Use of the shoulders", _o(
        ("permanent", "Activité permanente", "Permanent activity"),
        ("occasional", "Activité occasionnelle", "Occasional activity"),
        ("none", "Pas d'activité", "No activity")),
      "partial", "IA dashcam : véhicules stationnés validés ; sinon relevé terrain"),
    C("market", "environment", "Marché / activité commerciale", "Market / commerce", _o(
        ("permanent", "Activité commerciale permanente le long de la route", "Permanent roadside trade"),
        ("regular", "Marché régulier", "Regular market"),
        ("none", "Pas d'activité", "None")),
      "partial", "OpenStreetMap (marchés, commerces)", in_annex3=True),
    C("animals", "environment", "Animaux", "Animals", _o(
        ("permanent", "Présence permanente", "Always"),
        ("occasional", "Présence occasionnelle", "Occasional"),
        ("absent", "Absence", "None")),
      "survey", in_annex3=True),
    C("safety_barrier", "environment", "Barrière de sécurité", "Safety barriers", _o(
        ("absent", "Absence", "None"),
        ("insufficient", "Insuffisant", "Insufficient"),
        ("sufficient", "Suffisant", "Sufficient")),
      "partial", "OpenStreetMap (barrier=guard_rail, rare) ; sinon relevé terrain", in_annex3=True),
    C("roadside_obstacles", "environment", "Obstacles en bordure de route", "Roadside obstacles", _o(
        ("lt4", "Obstacles rigides à moins de 4 m", "Rigid obstacles within 4 m"),
        ("4_10", "Obstacles rigides entre 4 et 10 m", "Rigid obstacles 4 – 10 m away"),
        ("none", "Pas d'obstacle à moins de 10 m", "None within 10 m")),
      "survey"),
    C("ditch", "environment", "Fossé", "Ditch", _o(
        ("lt2_5", "À moins de 2,5 m de la route", "Within 2.5 m of the road"),
        ("gt2_5", "À plus de 2,5 m", "More than 2.5 m away"),
        ("absent", "Absence", "None")),
      "survey"),
    C("roadside_drop", "environment", "Dénivelé en bordure de route", "Roadside drop", _o(
        ("gt4", "Dénivelé supérieur à 4 m", "Over 4 m"),
        ("lt4", "Dénivelé inférieur à 4 m", "Under 4 m"),
        ("absent", "Absence", "None")),
      "todo", "Modèle numérique de terrain (à construire)", in_annex3=True),
    # ── Traffic ───────────────────────────────────────────────────────────────────────────────
    C("traffic_density", "traffic", "Densité du trafic", "Traffic density", _o(
        ("high", "Élevée (> 500 véh./h)", "High (> 500 veh/h)"),
        ("medium", "Moyenne (251 – 500 véh./h)", "Medium (251 – 500 veh/h)"),
        ("low", "Faible (< 250 véh./h)", "Low (< 250 veh/h)")),
      "todo", "IA dashcam : véhicules par minute de vidéo (à construire) ; classe de route", in_annex3=True),
    C("speed_limit", "traffic", "Limitation de vitesse", "Speed limits", _o(
        ("absent", "Absence", "None"),
        ("occasional", "Occasionnelle et/ou non adaptée", "Occasional or unsuitable"),
        ("permanent", "Permanente et adaptée", "Permanent and suitable")),
      "partial", "OpenStreetMap (maxspeed) + panneaux de limitation détectés"),
    C("slow_lane", "traffic", "Pente – voie pour véhicules lents", "Gradient – slow-vehicle lane", _o(
        ("absent", "Pas de voie pour véhicules lents", "No slow-vehicle lane"),
        ("present", "Voie pour véhicules lents", "Slow-vehicle lane")),
      "survey"),
    # ── Accidents / black spots ───────────────────────────────────────────────────────────────
    C("accident_zone", "accidents", "Zone accidentogène", "Accident-prone area", _o(
        ("above", "Supérieure à la moyenne", "Above average"),
        ("average", "Moyenne", "Average"),
        ("below", "Inférieure à la moyenne", "Below average")),
      "auto", "Exceptions de conduite de la flotte + accidents signalés", in_annex3=True),
    C("black_spot", "accidents", "Point noir", "Black spot", _o(
        ("several", "Plus d'un point noir", "More than one"),
        ("one", "Un seul point noir", "One"),
        ("none", "Pas de point noir", "None")),
      "auto", "Points noirs détectés (géométrie, ponts, nids de poule, accidents, exceptions)", in_annex3=True),
)

BY_KEY: Dict[str, Criterion] = {c.key: c for c in CRITERIA}


def level_of(pct: float) -> int:
    """§5.1.5 / annex 4 grid: < 25 % → 1, < 50 % → 2, < 75 % → 3, else 4."""
    return 4 if pct >= 0.75 else 3 if pct >= 0.5 else 2 if pct >= 0.25 else 1


LEVEL_LABELS = {
    1: {"fr": "Faible", "en": "Low"},
    2: {"fr": "Moyen", "en": "Medium"},
    3: {"fr": "Élevé", "en": "High"},
    4: {"fr": "Très élevé", "en": "Very high"},
}


def section_score(values: Dict[str, Optional[str]]) -> dict:
    """Annex 3: Σ scores / Σ maxima over the criteria filled in (unknown codes ignored)."""
    total = mx = 0
    for key, code in values.items():
        c = BY_KEY.get(key)
        s = c.score(code) if c else None
        if s is not None:
            total += s
            mx += c.max
    pct = total / mx if mx else 0.0
    grid = sum(1 for c in CRITERIA if c.in_annex3 and c.score(values.get(c.key)) is not None)
    return {"total": total, "max": mx, "pct": round(pct, 4), "level": level_of(pct) if mx else None,
            "filled": sum(1 for k, v in values.items() if k in BY_KEY and BY_KEY[k].score(v) is not None),
            "grid_filled": grid, "grid_total": GRID_TOTAL, "provisional": grid < PROVISIONAL_BELOW * GRID_TOTAL}


GRID_TOTAL = sum(1 for c in CRITERIA if c.in_annex3)
# Until this share of the annex 3 example grid is filled in, a level is provisional: the criteria the
# platform measures alone are mostly "risk present" factors (junctions, built-up area, bridges), the
# favourable ones come with the field survey.
PROVISIONAL_BELOW = 0.6


def route_score(sections: List[dict]) -> dict:
    """Annex 4: Σ(level × km) ÷ (4 × route km), level by the same grid. Sections without a level
    (nothing filled in) are left out of both sums."""
    num = sum(s["level"] * s["length_km"] for s in sections if s.get("level"))
    km = sum(s["length_km"] for s in sections if s.get("level"))
    pct = num / (4 * km) if km else 0.0
    return {"weighted": round(num, 2), "max": round(4 * km, 2), "pct": round(pct, 4),
            "level": level_of(pct) if km else None, "scored_km": round(km, 2),
            "provisional": any(s.get("provisional") for s in sections)}


def catalogue(lang: str = "fr") -> List[dict]:
    """The criteria for the console / exports, labels in `lang` (fr, else en)."""
    lg = "fr" if lang == "fr" else "en"
    return [{
        "key": c.key, "category": c.category, "label": getattr(c, lg), "max": c.max,
        "status": c.status, "source": c.source, "presence": c.presence, "in_annex3": c.in_annex3,
        "options": [{"code": o.code, "label": getattr(o, lg), "score": c.max - i} for i, o in enumerate(c.options)],
    } for c in CRITERIA]
