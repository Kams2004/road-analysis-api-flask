"""
Community-reporting demo seed (presentations): ~80 community reports (signalements) across
Cameroon's main towns and roads — every report type, every status and every vote situation the
console and the app can show. Nothing else is created (no detections, no fleet exceptions).

  live      ~30 reports dated a few minutes ago (status `actif`, fresh for their type's TTL):
            Douala, Yaoundé, Bafoussam, Limbé / Buea, the N3 Douala–Edéa, Kribi, the north…
            with photos, confirmations ("still there" votes), a few "not there" votes, two
            `uncertain` ones (devices passed without voting), three merged reports (a primary
            counting 2–4 reports + the merged ones, hidden from the app), invalid (too far) votes
  history  ~40 reports over the last 30 days (`actif`, expired by now) — statistics, trends,
            top places, per-type and per-town breakdowns
  hidden    community-hidden (3 counted "not there" → `annule`) and admin-cancelled reports
  rejected  `rejete` by a moderator, with a note

Tagging (what --purge removes, and nothing else):
  * signalements whose id ends with "-c0ffee5eed11" (+ their votes and passes, cascade);
  * MinIO signalements/seed-community/…

Run on the server (API container of the stack, here project viasafe-v2):
    docker compose -p viasafe-v2 -f docker-compose.v2.yml --env-file .env exec -T api \\
        python -m app.demo.seed_community            (purge the previous seed, seed, summary)
    … --refresh   re-date the live reports to "a few minutes ago" (do it right before the talk:
                  traffic jams last 1 h, police 2 h, accidents 3 h …)
    … --purge     remove everything this script created
"""
from __future__ import annotations

import argparse
import asyncio
import json
import math
import random
import urllib.request
import uuid
from datetime import datetime, timedelta
from typing import Optional

from sqlalchemy import delete, func, select, update

from app.demo import seed_web_test as wt   # registers every mapper; synthetic scenes
from app.demo.seed_presentation import REPORT_TEXT as _BASE_TEXT, report_image
from app.core.config import settings
from app.core.db.session import AsyncSessionLocal
from app.core.storage.minio_service import get_minio, upload_signalement_image
from app.modules.m11_community.models.signalement import Signalement, SignalementStatus, SignalementType
from app.modules.m11_community.models.signalement_vote import SignalementPass, SignalementVote

TAG = "seed-community"
SUFFIX = "c0ffee5eed11"
LIVE, HISTORY, MODERATED = "1", "2", "3"     # first character of the id: which group a report is in
OSRM = settings.OSRM_BASE_URL.rstrip("/")

# (latitude, longitude, location name, environment) — approximate, snapped to the nearest road.
PLACES = {
    "douala": [
        (4.0480, 9.6990, "Boulevard de la Liberté, Akwa, Douala", "town"),
        (4.0636, 9.7106, "Rond-point Deido, Douala", "town"),
        (4.0420, 9.7395, "Carrefour Ndokoti, Douala", "town"),
        (4.0700, 9.6800, "Pont du Wouri, Bonabéri, Douala", "town"),
        (4.0870, 9.7420, "Carrefour Bonamoussadi, Douala", "town"),
        (4.0640, 9.7290, "Bépanda, Douala", "town"),
        (4.0170, 9.7470, "Carrefour Village, Douala", "town"),
        (4.0060, 9.7900, "Yassa, Douala", "town"),
        (4.0320, 9.7050, "Bonanjo, Douala", "town"),
        (4.0560, 9.7550, "Carrefour Logbessou, Douala", "town"),
    ],
    "yaounde": [
        (3.8667, 11.5167, "Poste centrale, Yaoundé", "town"),
        (3.8720, 11.5130, "Carrefour Warda, Yaoundé", "town"),
        (3.8270, 11.5200, "Carrefour Mvan, Yaoundé", "town"),
        (3.8820, 11.5240, "Etoa-Meki, Yaoundé", "town"),
        (3.8350, 11.4850, "Biyem-Assi, Yaoundé", "town"),
        (3.8380, 11.5140, "Nsam, Yaoundé", "town"),
        (3.8800, 11.5000, "Marché Mokolo, Yaoundé", "town"),
        (3.9010, 11.5350, "Carrefour Nlongkak, Yaoundé", "town"),
    ],
    "west": [
        (5.4778, 10.4176, "Marché A, Bafoussam", "town"),
        (5.4700, 10.4220, "Carrefour Total, Bafoussam", "town"),
        (5.4450, 10.0530, "Dschang", "town"),
        (5.9600, 10.1500, "Commercial Avenue, Bamenda", "town"),
        (4.9540, 9.9400, "Nkongsamba", "town"),
        (5.2500, 10.1000, "Col de Bana (N5)", "mountain"),
    ],
    "southwest": [
        (4.0150, 9.2060, "Limbé", "town"),
        (4.0280, 9.2400, "Mile 4, Limbé", "town"),
        (4.1550, 9.2900, "Molyko, Buea", "town"),
        (4.6360, 9.4460, "Kumba", "town"),
        (4.1000, 9.4000, "Route Limbé–Douala (Tiko)", "road"),
    ],
    "roads": [
        (3.8000, 10.1300, "Pont de la Sanaga, Edéa", "road"),
        (3.9500, 9.9500, "N3 Douala–Edéa, Dibamba", "road"),
        (3.7000, 10.6000, "N3 Edéa–Yaoundé, Pouma", "road"),
        (2.9400, 9.9100, "Kribi", "town"),
        (3.5170, 11.5010, "Mbalmayo", "town"),
        (4.1670, 11.5330, "Obala", "town"),
        (4.5770, 13.6850, "Bertoua", "town"),
        (7.3200, 13.5840, "Ngaoundéré", "town"),
        (9.3000, 13.4000, "Garoua", "town"),
    ],
}

REPORT_TEXT = {
    **_BASE_TEXT,
    "route_fermee": ["Route fermée par la gendarmerie, déviation par le marché", "Pont fermé à la circulation"],
    "voie_bloquee": ["Une voie bloquée par un camion renversé", "Voie de gauche bloquée par des travaux"],
    "probleme_de_carte": ["La route indiquée n'existe plus", "Nouveau sens unique pas sur la carte"],
    "mauvais_temps": ["Forte pluie, visibilité très réduite", "Brouillard épais dans la descente"],
    "prix_carburant": ["Super à 840 FCFA à la station Total", "Gasoil à 828 FCFA, pas de file"],
    "assistance_route": ["Besoin d'aide : crevaison sans roue de secours", "Véhicule en panne, besoin d'un dépanneur"],
    "autre": ["Feu tricolore en panne au carrefour", "Marché débordant sur la chaussée"],
}

# What happens where (weights), to look like real reports.
TOWN_MIX = {"embouteillage": 6, "police": 4, "accident": 3, "nid_de_poule": 4, "obstacle": 2, "vehicule_panne": 2,
            "dos_d_ane": 1, "inondation": 2, "voie_bloquee": 1, "travaux": 2, "autre": 1, "prix_carburant": 1,
            "probleme_de_carte": 1, "assistance_route": 1, "vehicule_dangereux": 1}
ROAD_MIX = {"accident": 3, "police": 3, "nid_de_poule": 3, "vehicule_panne": 3, "danger": 2, "animaux": 2,
            "travaux": 2, "route_glissante": 1, "mauvais_temps": 1, "vehicule_dangereux": 2, "route_fermee": 1}
MOUNTAIN_MIX = {"eboulement": 2, "route_glissante": 3, "danger": 2, "accident": 2, "mauvais_temps": 2,
                "vehicule_panne": 1}
MIX = {"town": TOWN_MIX, "road": ROAD_MIX, "mountain": MOUNTAIN_MIX}
CLOSING = ("accident", "travaux", "eboulement", "route_fermee", "voie_bloquee")


def sid(group: str) -> str:
    h = uuid.uuid4().hex
    return f"{group}{h[1:8]}-{h[8:12]}-{h[12:16]}-{h[16:20]}-{SUFFIX}"


def snap(lat: float, lon: float) -> tuple[float, float]:
    try:
        with urllib.request.urlopen(f"{OSRM}/nearest/v1/driving/{lon:.6f},{lat:.6f}?number=1", timeout=20) as r:
            d = json.load(r)
        if d.get("code") == "Ok" and d["waypoints"] and d["waypoints"][0]["distance"] < 400:
            lo, la = d["waypoints"][0]["location"]
            return la, lo
    except Exception:
        pass
    return lat, lon


def jitter(lat: float, lon: float, rng: random.Random, max_m: float) -> tuple[float, float]:
    d, b = rng.uniform(0, max_m), rng.uniform(0, 2 * math.pi)
    return lat + d * math.cos(b) / 111_320, lon + d * math.sin(b) / (111_320 * math.cos(math.radians(lat)))


def pick_type(env: str, rng: random.Random) -> str:
    mix = MIX[env]
    return rng.choices(list(mix), weights=list(mix.values()))[0]


def make(rng, now: datetime, group: str, place, stype: str, reported: datetime, photo: bool, **extra) -> Signalement:
    lat, lon, name, _env = place
    lat, lon = snap(*jitter(lat, lon, rng, 350))
    s_id = sid(group)
    image_url = None
    if photo:
        osd = f"{wt.local_naive(reported):%Y/%m/%d %H:%M}"
        image_url = upload_signalement_image(report_image(rng, stype, osd), f"{TAG}/{s_id}.jpg")
    return Signalement(
        id=s_id, type=SignalementType(stype), status=extra.pop("status", SignalementStatus.actif),
        latitude=round(lat, 7), longitude=round(lon, 7), description=rng.choice(REPORT_TEXT.get(stype, ["—"])),
        image_url=image_url, reported_by="demo", location_name=name,
        blocked_bearing=round(rng.uniform(0, 360), 1) if stype in CLOSING else None,
        reported_at=reported, last_reported_at=reported, report_count=1, **extra)


def votes(sig: Signalement, rng, present: int, absent: int, invalid: int, last_at: datetime) -> list:
    """Vote rows matching the counters (counted ones within the vote distance, invalid ones too far)."""
    out = []
    for kind, n, counted in (("present", present, True), ("absent", absent, True), ("present", invalid, False)):
        for _ in range(n):
            la, lo = jitter(sig.latitude, sig.longitude, rng, 120 if counted else 900)
            out.append(SignalementVote(
                signalement_id=sig.id, voter_device_id=f"{TAG}-dev-{rng.randrange(1, 40):02d}", vote=kind,
                latitude=la, longitude=lo, distance_m=round(rng.uniform(15, 250) if counted else rng.uniform(600, 2500), 1),
                counted=counted, reason=None if counted else "too_far",
                created_at=last_at - timedelta(minutes=rng.uniform(0, 20))))
    sig.present_count = sig.confirmations = present
    sig.absent_count = sig.not_there_votes = absent
    sig.invalid_vote_count = invalid
    sig.last_confirmed_at = last_at if present else None
    return out


# ── purge ─────────────────────────────────────────────────────────────────────

async def purge(db) -> dict:
    ids = list((await db.execute(select(Signalement.id).where(Signalement.id.like(f"%-{SUFFIX}")))).scalars().all())
    opts = {"synchronize_session": False}
    for model in (SignalementVote, SignalementPass):
        await db.execute(delete(model).where(model.signalement_id.in_(ids or ["-"])).execution_options(**opts))
    await db.execute(delete(Signalement).where(Signalement.id.in_(ids or ["-"])).execution_options(**opts))
    await db.commit()
    removed = 0
    try:
        client = get_minio()
        for obj in client.list_objects(settings.MINIO_BUCKET_SIGNALEMENTS, prefix=f"{TAG}/", recursive=True):
            client.remove_object(settings.MINIO_BUCKET_SIGNALEMENTS, obj.object_name)
            removed += 1
    except Exception as exc:
        print(f"  ! MinIO cleanup failed: {exc}")
    out = {"signalements": len(ids), "minio_objects": removed}
    print(f"[purge] {out}")
    return out


# ── seed ──────────────────────────────────────────────────────────────────────

async def seed(db, rng: random.Random, now: datetime) -> dict:
    sigs: list = []
    rows: list = []
    every = [p for ps in PLACES.values() for p in ps]

    # live: the big towns get most of them; each a few minutes old
    live_places = (PLACES["douala"] * 1 + PLACES["yaounde"] * 1 + PLACES["west"][:4] + PLACES["southwest"][:4]
                   + PLACES["roads"][:5])
    for i, place in enumerate(live_places):
        stype = pick_type(place[3], rng)
        reported = now - timedelta(minutes=rng.uniform(3, 40))
        s = make(rng, now, LIVE, place, stype, reported, photo=i % 4 != 3)
        present = rng.choice([0, 1, 2, 2, 3, 4, 5, 7])
        absent = 1 if i % 7 == 2 else 0
        invalid = 1 if i % 9 == 4 else 0
        rows += votes(s, rng, present, absent, invalid, now - timedelta(minutes=rng.uniform(0.5, 3)))
        if i in (5, 14):                      # devices drove past without voting → uncertain
            s.ignore_count, s.uncertain = 6, True
            for k in range(6):
                la, lo = jitter(s.latitude, s.longitude, rng, 80)
                rows.append(SignalementPass(signalement_id=s.id, device_id=f"{TAG}-dev-{50 + k}", latitude=la,
                                            longitude=lo, distance_m=round(rng.uniform(10, 120), 1), counted=True,
                                            created_at=now - timedelta(minutes=rng.uniform(1, 15))))
        sigs.append(s)

    # merged reports: a primary counting several reports of the same thing, the others hidden
    for place, stype, n in ((PLACES["douala"][2], "embouteillage", 4), (PLACES["yaounde"][1], "accident", 3),
                            (PLACES["roads"][1], "nid_de_poule", 2)):
        first = now - timedelta(minutes=rng.uniform(25, 45))
        p = make(rng, now, LIVE, place, stype, first, photo=True)
        rows += votes(p, rng, rng.randint(2, 6), 0, 0, now - timedelta(minutes=1))
        latest = first
        for _ in range(n - 1):
            latest = latest + timedelta(minutes=rng.uniform(3, 10))
            c = make(rng, now, LIVE, place, stype, latest, photo=False)
            c.latitude, c.longitude = jitter(p.latitude, p.longitude, rng, 25)
            c.merged_into_id = p.id
            sigs.append(c)
        p.report_count, p.last_reported_at = n, latest
        sigs.append(p)

    # history: the last 30 days (expired by now), more on weekdays at rush hours
    for _ in range(42):
        place = rng.choice(every)
        stype = pick_type(place[3], rng)
        day = now - timedelta(days=rng.randint(1, 30))
        hour = rng.choices([7, 8, 9, 12, 13, 17, 18, 19, 22], weights=[3, 4, 2, 2, 1, 4, 4, 2, 1])[0]
        reported = day.replace(hour=hour, minute=rng.randrange(60))
        s = make(rng, now, HISTORY, place, stype, reported, photo=rng.random() < 0.6)
        rows += votes(s, rng, rng.choice([0, 1, 2, 3, 5]), rng.choice([0, 0, 0, 1]), 0,
                      reported + timedelta(minutes=rng.uniform(5, 50)))
        sigs.append(s)

    # moderated: hidden by the community, cancelled / rejected by an administrator
    for i in range(10):
        place = rng.choice(every)
        stype = pick_type(place[3], rng)
        reported = now - timedelta(hours=rng.uniform(2, 24 * 12))
        s = make(rng, now, MODERATED, place, stype, reported, photo=i % 2 == 0)
        if i < 4:
            s.status = SignalementStatus.annule
            rows += votes(s, rng, rng.choice([0, 1]), 3, 0, reported + timedelta(minutes=40))
            s.moderation_note = "Masqué par la communauté : 3 votes « n'est plus là »"
        elif i < 6:
            s.status = SignalementStatus.annule
            s.moderated_by, s.moderated_at = "demo-admin", reported + timedelta(hours=1)
            s.moderation_note = rng.choice(["Situation rétablie, retiré par l'administrateur", "Doublon d'un autre signalement"])
        else:
            s.status = SignalementStatus.rejete
            s.moderated_by, s.moderated_at = "demo-admin", reported + timedelta(minutes=30)
            s.moderation_note = rng.choice(["Fausse alerte", "Signalement abusif", "Photo sans rapport avec la route"])
        sigs.append(s)

    db.add_all(sigs)
    await db.flush()
    db.add_all(rows)
    await db.commit()
    by_status: dict = {}
    for s in sigs:
        by_status[s.status.value] = by_status.get(s.status.value, 0) + 1
    return {"reports": len(sigs), "live": sum(1 for s in sigs if s.id[0] == LIVE and not s.merged_into_id),
            "merged_hidden": sum(1 for s in sigs if s.merged_into_id), "history": sum(1 for s in sigs if s.id[0] == HISTORY),
            "by_status": by_status, "types": len({s.type for s in sigs}), "photos": sum(1 for s in sigs if s.image_url),
            "votes_and_passes": len(rows)}


async def refresh(db, rng: random.Random) -> None:
    """Re-date the live reports (and their votes) to a few minutes ago, keeping their order."""
    now = datetime.utcnow().replace(microsecond=0)
    live = (await db.execute(select(Signalement).where(Signalement.id.like(f"{LIVE}%-{SUFFIX}")))).scalars().all()
    if not live:
        print("[refresh] no live demo reports — seed first")
        return
    newest = max(s.last_reported_at or s.reported_at for s in live)
    shift = now - timedelta(minutes=3) - newest
    for s in live:
        s.reported_at += shift
        s.last_reported_at = (s.last_reported_at or s.reported_at) + shift
        if s.last_confirmed_at:
            s.last_confirmed_at += shift
        if s.status != SignalementStatus.actif:
            s.status = SignalementStatus.actif
    ids = [s.id for s in live]
    for model in (SignalementVote, SignalementPass):
        await db.execute(update(model).where(model.signalement_id.in_(ids))
                         .values(created_at=model.created_at + shift).execution_options(synchronize_session=False))
    await db.commit()
    print(f"[refresh] {len(live)} live reports re-dated by {shift}")


async def summary(db) -> None:
    rows = (await db.execute(select(Signalement.status, func.count()).where(Signalement.id.like(f"%-{SUFFIX}"))
                             .group_by(Signalement.status))).all()
    print("[summary] demo reports by status: " + ", ".join(f"{s.value if hasattr(s, 'value') else s}={n}" for s, n in rows))


async def main() -> None:
    ap = argparse.ArgumentParser(description="Community-reporting demo seed")
    ap.add_argument("--purge", action="store_true", help="remove the community demo seed and exit")
    ap.add_argument("--refresh", action="store_true", help="re-date the live reports to a few minutes ago")
    ap.add_argument("--seed", type=int, default=2026)
    args = ap.parse_args()
    rng = random.Random(args.seed)
    async with AsyncSessionLocal() as db:
        if args.purge:
            await purge(db)
            return
        if args.refresh:
            await refresh(db, rng)
            await summary(db)
            return
        await purge(db)
        out = await seed(db, rng, datetime.utcnow().replace(microsecond=0))
        print(f"[seed] {out}")
        await summary(db)


if __name__ == "__main__":
    asyncio.run(main())
