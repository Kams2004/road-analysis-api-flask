"""
The routes of the specification (§5.1.2), added once to the ARR module. Stop coordinates are the
OpenStreetMap places of those names (town centres); the depots (SCDP, SONARA) and the ENEO sites are
placed at their town — move them to the exact gate in the console. Places OpenStreetMap does not know
are left out and named in `notes`.
"""
from __future__ import annotations

from typing import Dict, List


def _s(label: str, lat: float, lon: float) -> Dict[str, object]:
    return {"label": label, "lat": lat, "lon": lon}


DOUALA_SCDP = _s("Douala (dépôt SCDP)", 4.0429, 9.7062)
YAOUNDE_SCDP = _s("Yaoundé (dépôt SCDP)", 3.8690, 11.5213)
GAROUA_SCDP = _s("Garoua (dépôt SCDP)", 9.3071, 13.3935)
LIMBE_SONARA = _s("Limbé (SONARA)", 4.0103, 9.2071)
YAOUNDE = _s("Yaoundé", 3.8690, 11.5213)
BERTOUA = _s("Bertoua", 4.5776, 13.6844)
GAROUA = _s("Garoua", 9.3071, 13.3935)
GAROUA_BOULAI = _s("Garoua-Boulaï", 5.8948, 14.5472)
MEIGANGA = _s("Meiganga", 6.5172, 14.2948)
NGAOUNDERE = _s("Ngaoundéré", 7.3212, 13.5878)
DOUALA = _s("Douala", 4.0429, 9.7062)
NKONGSAMBA = _s("Nkongsamba", 4.9525, 9.9392)
BAFOUSSAM = _s("Bafoussam", 5.4759, 10.4218)
BAMENDA = _s("Bamenda", 5.9614, 10.1517)
MAKENENE = _s("Makénéné", 4.8826, 10.8086)
BAFIA = _s("Bafia", 4.7399, 11.2206)
YABASSI = _s("Yabassi", 4.4604, 9.9709)
NKONDJOCK = _s("Nkondjock (ENEO)", 4.8632, 10.2415)
SONGLOULOU = _s("Songloulou (ENEO)", 4.1012, 10.4675)
KUMBA = _s("Kumba", 4.6378, 9.4409)
GUIDER = _s("Guider", 9.9303, 13.9468)
FIGUIL = _s("Figuil", 9.7605, 13.9600)
YAGOUA = _s("Yagoua", 10.3444, 15.2266)
MAROUA = _s("Maroua", 10.6033, 14.3282)
OBALA = _s("Obala", 4.1657, 11.5347)
SAA = _s("Sa'a", 4.3615, 11.4399)
NKOLMESSENG = _s("Nkolmesseng", 4.3700, 11.4580)
MBANGASSINA = _s("Mbangassina", 4.5557, 11.3920)
NTUI = _s("Ntui", 4.4459, 11.6281)
NGORO = _s("Ngoro", 4.9592, 11.3846)
MBALMAYO = _s("Mbalmayo", 3.5152, 11.5031)
SANGMELIMA = _s("Sangmélima", 2.9362, 11.9756)
DJOUM = _s("Djoum", 2.6723, 12.6781)
MBALAM = _s("Mbalam", 2.2236, 13.8160)
BELABO = _s("Bélabo", 4.9203, 13.2910)
MINTA = _s("Minta", 4.5604, 12.8282)
PELA = _s("Péla", 4.9656, 12.8840)
AKONOLINGA = _s("Akonolinga", 3.7734, 12.2449)
ABONG_MBANG = _s("Abong-Mbang", 3.9884, 13.1717)
BATOURI = _s("Batouri", 4.4356, 14.3647)
YOKADOUMA = _s("Yokadouma", 3.5153, 15.0510)
MOLOUNDOU = _s("Moloundou", 2.0436, 15.2166)
BATCHENGA = _s("Batchenga", 4.2867, 11.6543)
YOKO = _s("Yoko", 5.5407, 12.3186)
DIMAKO = _s("Dimako", 4.3786, 13.5780)
MINDOUROU = _s("Mindourou", 3.5644, 13.4044)
LOMIE = _s("Lomié", 3.1598, 13.6183)
ZOULABOT = _s("Zoulabot 1", 2.7197, 13.9756)
LOKOMO = _s("Lokomo", 2.6831, 15.3146)
MBANG = _s("Mbang", 3.9692, 14.2680)
NTAM = _s("Ntam", 3.4256, 14.3209)
KENTZOU = _s("Kentzou", 4.1740, 15.0320)

DEPOT_NOTE = "Dépôts et sites placés au centre de la ville : à déplacer sur l'entrée exacte."

SEED_ROUTES: List[dict] = [
    {"key": "douala-garoua", "region": "Axes principaux",
     "name": "Douala (SCDP) – Yaoundé – Bertoua – Garoua-Boulaï – Meiganga – Ngaoundéré – Garoua (SCDP)",
     "stops": [DOUALA_SCDP, YAOUNDE, BERTOUA, GAROUA_BOULAI, MEIGANGA, NGAOUNDERE, GAROUA_SCDP]},
    {"key": "limbe-bamenda", "region": "Axes principaux",
     "name": "Limbé (SONARA) – Douala – Nkongsamba – Bafoussam – Bamenda",
     "stops": [LIMBE_SONARA, DOUALA, NKONGSAMBA, BAFOUSSAM, BAMENDA]},
    {"key": "bafoussam-yaounde", "region": "Ouest et Centre",
     "name": "Bafoussam – Makénéné – Bafia – Yaoundé", "stops": [BAFOUSSAM, MAKENENE, BAFIA, YAOUNDE]},
    {"key": "douala-nkondjock", "region": "Littoral",
     "name": "Douala (SCDP) – Yabassi – ENEO Nkondjock", "stops": [DOUALA_SCDP, YABASSI, NKONDJOCK]},
    {"key": "douala-songloulou", "region": "Littoral",
     "name": "Douala (SCDP) – ENEO Songloulou", "stops": [DOUALA_SCDP, SONGLOULOU]},
    {"key": "limbe-kumba", "region": "Sud-Ouest",
     "name": "Limbé (SONARA) – Kumba", "stops": [LIMBE_SONARA, KUMBA]},
    {"key": "garoua-guider", "region": "Nord et Extrême-Nord",
     "name": "Garoua – Guider", "stops": [GAROUA, GUIDER]},
    {"key": "garoua-yagoua", "region": "Nord et Extrême-Nord",
     "name": "Garoua – Figuil – Yagoua", "stops": [GAROUA, FIGUIL, YAGOUA]},
    {"key": "garoua-maroua", "region": "Nord et Extrême-Nord",
     "name": "Garoua – Figuil – Maroua", "stops": [GAROUA, FIGUIL, MAROUA]},
    {"key": "yaounde-ngoro", "region": "Centre et Est",
     "name": "Yaoundé (SCDP) – Obala – Sa'a – Nkolmesseng – Mbangassina – Ntui – Ngoro",
     "stops": [YAOUNDE_SCDP, OBALA, SAA, NKOLMESSENG, MBANGASSINA, NTUI, NGORO]},
    {"key": "yaounde-mbalam", "region": "Centre et Est",
     "name": "Yaoundé (SCDP) – Mbalmayo – Sangmélima – Djoum – Mbalam",
     "stops": [YAOUNDE_SCDP, MBALMAYO, SANGMELIMA, DJOUM, MBALAM]},
    {"key": "belabo-pela", "region": "Centre et Est",
     "name": "Bélabo – Bouam – Minta – Péla", "stops": [BELABO, MINTA, PELA],
     "notes": "Bouam n'existe pas sur OpenStreetMap : à ajouter comme étape une fois localisé."},
    {"key": "douala-belabo", "region": "Centre et Est",
     "name": "Douala (SCDP) – Yaoundé – Bertoua – Bélabo", "stops": [DOUALA_SCDP, YAOUNDE, BERTOUA, BELABO]},
    {"key": "yaounde-moloundou", "region": "Centre et Est",
     "name": "Yaoundé (SCDP) – Akonolinga – Abong-Mbang – Bertoua – Batouri – Yokadouma – Moloundou",
     "stops": [YAOUNDE_SCDP, AKONOLINGA, ABONG_MBANG, BERTOUA, BATOURI, YOKADOUMA, MOLOUNDOU]},
    {"key": "yaounde-yoko", "region": "Centre et Est",
     "name": "Yaoundé (SCDP) – Ntui – Batchenga – Yoko", "stops": [YAOUNDE_SCDP, BATCHENGA, NTUI, YOKO],
     "notes": "Étapes dans l'ordre géographique (Batchenga avant Ntui en venant de Yaoundé)."},
    {"key": "bertoua-zoulabot", "region": "Est",
     "name": "Bertoua – Dimako – Abong-Mbang – Mindourou – Lomié – Zoulabot 1",
     "stops": [BERTOUA, DIMAKO, ABONG_MBANG, MINDOUROU, LOMIE, ZOULABOT],
     "notes": "Plusieurs villages « Zoulabot » existent : celui retenu (2,720 ; 13,976) est à vérifier."},
    {"key": "bertoua-moloundou", "region": "Est",
     "name": "Bertoua – Batouri – Mékel – Lokomo – Moloundou", "stops": [BERTOUA, BATOURI, LOKOMO, MOLOUNDOU],
     "notes": "Mékel n'existe pas sur OpenStreetMap : à ajouter comme étape une fois localisé."},
    {"key": "bertoua-ntam", "region": "Est",
     "name": "Bertoua – Dimako – Mbang – Ntam / Mintom", "stops": [BERTOUA, DIMAKO, MBANG, NTAM],
     "notes": "Arrivée à Ntam (3,426 ; 14,321) ; Mintom (3,430 ; 15,002) en variante."},
    {"key": "bertoua-kentzou", "region": "Est",
     "name": "Bertoua – Batouri – Kentzou", "stops": [BERTOUA, BATOURI, KENTZOU]},
]
for _r in SEED_ROUTES:
    if any("SCDP" in str(s["label"]) or "SONARA" in str(s["label"]) or "ENEO" in str(s["label"]) for s in _r["stops"]):
        _r["notes"] = ((_r.get("notes") or "") + " " + DEPOT_NOTE).strip()
