"""
§4 — preliminary road-risk analysis: the overall risk an entity is exposed to in a country / area.

Each of the 12 data of §4.1.2 is rated moderate = 1, medium = 2, high = 4 (4, not 3, "pour répondre à
l'objectif de représentativité"); global rating = Σ ÷ 48 (the maximum) in %; level (§4.1.2 grid):
% ≥ 60 → C (high), 40 ≤ % < 60 → B (medium), % < 40 → A (moderate).
Options are listed from the most favourable (1) to the least (4).
"""
from __future__ import annotations

from typing import Dict, List, Optional

SCORES = (1, 2, 4)

DATA = (
    ("accidents_country", "Accidentologie pays / zone", "Country / area accident rate",
     (("Faible", "Low"), ("Moyen", "Medium"), ("Fort", "High"))),
    ("accidents_entity", "Accidentologie entité (accident avec LTI ou retournement)",
     "Entity accidents (lost-time injury or roll-over)",
     (("Aucun depuis plus de 10 ans", "None for more than 10 years"), ("Entre 5 et 10 ans", "5 to 10 years ago"),
      ("Moins de cinq ans", "Less than five years ago"))),
    ("deaths_entity", "Décès entité", "Entity fatalities",
     (("Aucun accident mortel depuis plus de 10 ans", "No fatal accident for more than 10 years"),
      ("Entre 5 et 10 ans", "5 to 10 years ago"), ("Moins de cinq ans", "Less than five years ago"))),
    ("light_vehicles", "Utilisation de véhicules légers", "Light-vehicle use",
     (("Aucune", "None"), ("Occasionnelle", "Occasional"),
      ("Permanente (chauffeurs contractés et/ou personnel itinérant)", "Permanent (contract drivers / travelling staff)"))),
    ("bus", "Transport par bus", "Bus transport",
     (("Absence ou occasionnel", "None or occasional"), ("Fréquent", "Frequent"), ("Permanent", "Permanent"))),
    ("products", "Transport de produit", "Product transport",
     (("Absence ou occasionnel", "None or occasional"), ("Fréquent", "Frequent"), ("Permanent", "Permanent"))),
    ("equipment", "Transport d'équipement", "Equipment transport",
     (("Absence ou occasionnel", "None or occasional"), ("Fréquent", "Frequent"), ("Permanent", "Permanent"))),
    ("network", "État du réseau routier", "Road network condition",
     (("Bon", "Good"), ("Moyen", "Average"), ("Faible", "Poor"))),
    ("regulation", "Niveau de la réglementation routière applicable", "Road regulations in force",
     (("Bon", "Good"), ("Moyen", "Average"), ("Inexistant ou faible", "None or weak"))),
    ("enforcement", "Niveau d'application / respect de la réglementation", "Enforcement / compliance",
     (("Bon", "Good"), ("Moyen", "Average"), ("Inexistant ou faible", "None or weak"))),
    ("fleet", "État général du parc de véhicules dans le pays ou la zone", "General state of the vehicle fleet",
     (("Standard international", "International standard"), ("Au-dessous du standard international", "Below standard"),
      ("Très insuffisant", "Very poor"))),
    ("conditions", "Conditions spécifiques (climat, etc.)", "Specific conditions (climate, etc.)",
     (("Tempéré", "Mild"), ("Moyenne", "Moderate"), ("Extrême", "Extreme"))),
)
MAX = 4 * len(DATA)                      # 48


def level_of(pct: float) -> str:
    return "C" if pct >= 0.6 else "B" if pct >= 0.4 else "A"


LEVEL_LABELS = {"A": {"fr": "Modéré", "en": "Moderate"}, "B": {"fr": "Moyen", "en": "Medium"},
                "C": {"fr": "Élevé", "en": "High"}}


def catalogue(lang: str = "fr") -> List[dict]:
    i = 0 if lang == "fr" else 1
    return [{"key": k, "label": fr if i == 0 else en,
             "options": [{"score": s, "label": o[i]} for s, o in zip(SCORES, opts)]} for k, fr, en, opts in DATA]


def score(values: Dict[str, Optional[int]]) -> dict:
    keys = {k for k, *_ in DATA}
    rated = {k: int(v) for k, v in values.items() if k in keys and v in SCORES}
    total = sum(rated.values())
    pct = total / MAX
    return {"total": total, "max": MAX, "pct": round(pct, 4), "rated": len(rated), "of": len(DATA),
            "level": level_of(pct) if len(rated) == len(DATA) else None}
