"""
Runtime-editable collision-prevention thresholds (Settings → Collision
prevention, section `collision`).

The detector (Step 4) and the alert engine (Step 5) are pure functions; they
read `current()` — an in-process snapshot — instead of env constants. The
async orchestrators (trajectory/collision/alert services) call `refresh()`
first, which reloads the section from Postgres at most every CACHE_TTL_S
seconds, so an administrator's change reaches every API/worker process
within ~10 s. The env values in app/core/config.py (COLLISION_*, ALERT_*,
TRAJECTORY_*_TELEMETRY_S) are only the defaults.

Per-level semantics (one entry per alert level):
  max_distance_m   distance-at-closest-approach floor: a conflict that close
                   is at least this level …
  distance_ttc_s   … provided its time to closest approach is also within
                   this many seconds (null = no time condition)
  max_ttc_s        TTC band: a conflict whose time to closest approach is at
                   or below this is at least this level (null = no band)
A conflict reaches a level only when BOTH its distance at closest approach
is within max_distance_m AND its time to closest approach is within the
level's TTC limit (max_ttc_s; legacy distance_ttc_s values are folded into
max_ttc_s on load — the larger of the two wins). CRITICAL therefore needs a
short TTC *and* a small miss distance.
Scenario multipliers scale every distance/TTC threshold for one encounter
geometry (>1 = alert earlier, <1 = later): head-on (relative heading
≥135°), crossing (45–135°), same direction (<45°).

Genuine-conflict gates (see detector.assess_conflict):
  min_closing_speed_mps      vehicles must approach each other at least this
                             fast (average range rate toward the CPA) —
                             separating pairs are never alerted
  max_horizon_s              the CPA must lie in the future, within this many
                             seconds
  road_link_margin_m         two predicted road paths closer than this are
                             considered connected (same road / junction);
                             farther apart + both reliably map-matched =
                             unrelated roads → no alert
  unrelated_monitor_distance_m  …except MONITOR when the CPA on unrelated
                             roads is still this close
  lateral_margin_m           opposite-direction vehicles on the same road
                             whose lateral (lane) separation is at least this
                             are passing, not colliding → no alert
  lateral_max_accuracy_m     lateral offsets are only trusted when both GPS
                             fixes report an accuracy at or below this
Hysteresis (alerts/engine.py, alert_service.py):
  deescalate_after_s         a lower level must persist this long before the
                             alert de-escalates (escalation is immediate)
  resolve_after_s            a pair that merely dropped below the thresholds
                             is resolved after this long (separating /
                             passing / unrelated-road pairs resolve at once)
Reliability of layer 1 (docs/COLLISION-PREVENTION.md):
  assumed_accuracy_m         GPS accuracy assumed when a ping carries none
                             (instead of distrusting the fix)
  stationary_speed_mps       at or below this a vehicle is stopped: two
                             stopped vehicles never alert; a vehicle closing
                             on a stopped one ahead (queue, red light) only
                             alerts when the deceleration it needs to stop
                             queue_safety_gap_m short of it once the driver
                             reacts (queue_reaction_time_s: alert delivery +
                             reaction, travelled at full speed),
                             v² / (2 · (gap − queue_safety_gap_m − v · t_react)), reaches
                             queue_comfort_decel_mps2 (WARNING),
                             queue_high_decel_mps2 (HIGH_WARNING),
                             queue_critical_decel_mps2 (CRITICAL)
  heading_tolerance_deg      headings within this of 0° / 180° are "same
                             direction" / "opposite" for the same-road rule
  same_road_name_margin_m    a shared road name (supporting signal only)
                             accepts predicted paths up to this far apart
  divided_min_separation_m   opposite headings on paths at least this far
                             apart = the two carriageways of a divided road →
                             passing, no alert
  lane_window_s              the lane position of a vehicle (its offset from the centreline) is
                             the mean of its fixes of the last lane_window_s — one GPS fix cannot
                             tell a lane; a clear change of lane restarts it
  lane_split_m               two vehicles on the same road are in the same lane when their lane
                             positions differ by less than this, in different lanes above
                             (half a lane width), with a margin in standard errors:
                             lane_confidence_z to say "different lanes", lane_same_z — stricter —
                             to say "same lane" between two vehicles facing each other (a wrong
                             "same lane" is a false head-on alarm, and with many vehicles around
                             a 1-in-100 reading happens every minute); in between, unknown
  lane_accuracy_floor        share of the reported GPS accuracy that averaging cannot remove
                             (an error common to consecutive fixes)
  lane_unknown_level         highest level of an opposite-direction pair on the same road whose
                             lanes are unknown — two vehicles simply meeting, most of the time
                             (`MONITOR`, `WARNING`, or `NONE` for no limit: the former behaviour)
                             Same direction: only a pair clearly in different lanes is cleared.
  crawl_speed_mps            both vehicles at or below this speed (a queue creeping forward):
                             MONITOR at most
  stopped_unsure_min_speed_mps  a stopped vehicle that is not surely in the path is announced
                             (WARNING) only to a vehicle arriving above this speed; below
                             (a motorbike filtering past a queue, town traffic): MONITOR
  stopped_hold_s             a vehicle that was stopped at its last fix and went silent stays
                             where it stopped for this long (announced as a stopped vehicle,
                             WARNING at most) instead of vanishing with its telemetry
  crossing_clear_gap_s       two crossing vehicles that reach the crossing point at least this
                             many seconds apart: MONITOR at most
  headway_min_s              following in the same lane above headway_min_speed_mps with a time
                             gap under this: WARNING (following distance), even when not closing;
                             0 = off
  stopped_notice_s           a stopped vehicle in the path that ordinary braking still suffices for
                             is said (MONITOR) once the mover is this many seconds from it — it used
                             to stay silent until hard braking was needed (3 s away at 25 km/h);
                             not below stopped_notice_min_speed_mps (a queue closing up); 0 = off
  together_gap_m             units that travel together — several phones in one vehicle, a vehicle
                             staying right behind another — never alert each other
                             (collision/together.py): mean offset of their fixes over
                             together_min_s within together_gap_m + together_time_slack_s × speed,
                             same speed, same way; kept together_hold_s without news; 0 = off
  candidate_cap              at most this many nearest approaching vehicles
                             are assessed per ping
  pair_cache_ttl_s           a pair assessed from the same two telemetry
                             fixes is reused (not recomputed) for this long
  context                    Context Risk Index (context_settings.py)
"""
import logging
import time
from typing import Optional

from pydantic import BaseModel, Field, model_validator

from app.core.config import settings
from app.modules.m10_collision.collision.context_settings import ContextSettings

logger = logging.getLogger(__name__)

CACHE_TTL_S = 10.0
LEVELS = ("CRITICAL", "HIGH_WARNING", "WARNING", "MONITOR")   # most severe first
SCENARIOS = ("head_on", "crossing", "same_direction")


class CollisionLevel(BaseModel):
    max_distance_m: float = Field(..., gt=0, le=5000)
    distance_ttc_s: Optional[float] = Field(None, gt=0, le=120)
    max_ttc_s:      Optional[float] = Field(None, gt=0, le=120)


def _default_levels() -> dict[str, CollisionLevel]:
    return {
        "CRITICAL": CollisionLevel(max_distance_m=settings.COLLISION_CRITICAL_DISTANCE_M,
                                   distance_ttc_s=settings.COLLISION_CRITICAL_TTC_S,
                                   max_ttc_s=settings.ALERT_HIGH_WARNING_TTC_S),
        "HIGH_WARNING": CollisionLevel(max_distance_m=settings.COLLISION_HIGH_DISTANCE_M,
                                       distance_ttc_s=settings.COLLISION_HIGH_TTC_S,
                                       max_ttc_s=settings.ALERT_WARNING_TTC_S),
        "WARNING": CollisionLevel(max_distance_m=settings.COLLISION_MODERATE_DISTANCE_M,
                                  max_ttc_s=settings.ALERT_SAFE_TTC_S),
        "MONITOR": CollisionLevel(max_distance_m=settings.COLLISION_LOW_DISTANCE_M),
    }


def _default_multipliers() -> dict[str, float]:
    # Same direction: half the distance / time of the other encounters. A vehicle catching another
    # closes at the difference of their speeds and its driver sees it; with the full thresholds every
    # ordinary catch-up before an overtaking was an immediate warning 8 s ahead.
    return {"head_on": 1.0, "crossing": 1.0, "same_direction": 0.5}


def _fold_ttc(level: CollisionLevel) -> CollisionLevel:
    """One TTC limit per level: fold the legacy distance_ttc_s into max_ttc_s
    (the larger wins) so a level is simply 'distance ≤ X AND TTC ≤ Y'."""
    if level.distance_ttc_s is None:
        return level
    ttcs = [v for v in (level.distance_ttc_s, level.max_ttc_s) if v is not None]
    return CollisionLevel(max_distance_m=level.max_distance_m, distance_ttc_s=None, max_ttc_s=max(ttcs))


class CollisionSettings(BaseModel):
    candidate_radius_m:        float = Field(default_factory=lambda: settings.COLLISION_CANDIDATE_RADIUS_M, ge=50, le=10000)
    fresh_after_s:             float = Field(default_factory=lambda: settings.TRAJECTORY_FRESH_TELEMETRY_S, gt=0, le=300)
    stale_after_s:             float = Field(default_factory=lambda: settings.TRAJECTORY_STALE_TELEMETRY_S, gt=0, le=600)
    min_confidence_to_report:  float = Field(default_factory=lambda: settings.COLLISION_MIN_CONFIDENCE_TO_REPORT, ge=0, le=1)
    segment_trust_confidence:  float = Field(default_factory=lambda: settings.COLLISION_SEGMENT_TRUST_CONFIDENCE, ge=0, le=1)
    min_closing_speed_mps:     float = Field(0.5, ge=0, le=20)
    max_horizon_s:             float = Field(default_factory=lambda: float(max(settings.TRAJECTORY_HORIZONS_S)), gt=0, le=120)
    road_link_margin_m:        float = Field(8.0, ge=0, le=100)
    unrelated_monitor_distance_m: float = Field(10.0, ge=0, le=200)
    lateral_margin_m:          float = Field(2.5, ge=0, le=20)
    lateral_max_accuracy_m:    float = Field(10.0, gt=0, le=100)
    deescalate_after_s:        float = Field(3.0, ge=0, le=60)
    resolve_after_s:           float = Field(3.0, ge=0, le=120)
    assumed_accuracy_m:        float = Field(10.0, gt=0, le=100)
    stationary_speed_mps:      float = Field(1.0, ge=0, le=5)
    queue_safety_gap_m:        float = Field(2.0, ge=0, le=20)
    queue_reaction_time_s:     float = Field(1.5, ge=0, le=5)
    queue_comfort_decel_mps2:  float = Field(3.0, gt=0, le=15)
    queue_high_decel_mps2:     float = Field(4.5, gt=0, le=15)
    queue_critical_decel_mps2: float = Field(6.0, gt=0, le=15)
    heading_tolerance_deg:     float = Field(30.0, ge=5, le=60)
    same_road_name_margin_m:   float = Field(15.0, ge=0, le=100)
    divided_min_separation_m:  float = Field(5.0, ge=1, le=100)
    lane_window_s:             float = Field(6.0, ge=1, le=30)
    lane_split_m:              float = Field(1.75, ge=0.5, le=5)
    lane_confidence_z:         float = Field(1.0, ge=0, le=3)
    lane_same_z:               float = Field(1.5, ge=0, le=4)
    lane_accuracy_floor:       float = Field(0.15, ge=0, le=1)
    lane_unknown_level:        str   = Field("MONITOR", pattern="^(NONE|MONITOR|WARNING)$")
    crawl_speed_mps:           float = Field(4.5, ge=0, le=15)
    stopped_unsure_min_speed_mps: float = Field(10.0, ge=0, le=40)
    stopped_hold_s:            float = Field(120.0, ge=0, le=900)
    crossing_clear_gap_s:      float = Field(4.0, ge=0, le=30)
    stopped_notice_s:          float = Field(8.0, ge=0, le=30)
    stopped_notice_min_speed_mps: float = Field(4.5, ge=0, le=40)
    together_gap_m:            float = Field(10.0, ge=0, le=50)
    together_time_slack_s:     float = Field(1.0, ge=0, le=3)
    together_min_s:            float = Field(8.0, ge=3, le=60)
    together_hold_s:           float = Field(30.0, ge=0, le=300)
    headway_min_s:             float = Field(0.7, ge=0, le=3)
    headway_min_speed_mps:     float = Field(13.9, ge=0, le=60)
    candidate_cap:             int   = Field(30, ge=1, le=500)
    pair_cache_ttl_s:          float = Field(5.0, ge=0, le=60)
    context:                   ContextSettings = Field(default_factory=ContextSettings)
    levels:                    dict[str, CollisionLevel] = Field(default_factory=_default_levels)
    scenario_multipliers:      dict[str, float] = Field(default_factory=_default_multipliers)

    @model_validator(mode="after")
    def _consistent(self):
        unknown = set(self.levels) - set(LEVELS)
        if unknown:
            raise ValueError(f"levels: unknown level(s) {sorted(unknown)}")
        defaults = _default_levels()
        self.levels = {lvl: _fold_ttc(self.levels.get(lvl, defaults[lvl])) for lvl in LEVELS}
        # thresholds must widen from CRITICAL to MONITOR
        dists = [self.levels[l].max_distance_m for l in LEVELS]
        if dists != sorted(dists):
            raise ValueError("levels: max_distance_m must increase from CRITICAL to MONITOR")
        ttcs = [self.levels[l].max_ttc_s for l in LEVELS if self.levels[l].max_ttc_s is not None]
        if ttcs != sorted(ttcs):
            raise ValueError("levels: max_ttc_s must increase from CRITICAL to MONITOR")
        unknown = set(self.scenario_multipliers) - set(SCENARIOS)
        if unknown:
            raise ValueError(f"scenario_multipliers: unknown scenario(s) {sorted(unknown)}")
        for key, v in self.scenario_multipliers.items():
            if not isinstance(v, (int, float)) or not 0.25 <= v <= 4:
                raise ValueError(f"scenario_multipliers.{key} must be between 0.25 and 4")
        self.scenario_multipliers = {s: float(self.scenario_multipliers.get(s, 1.0)) for s in SCENARIOS}
        if self.fresh_after_s >= self.stale_after_s:
            raise ValueError("fresh_after_s must be lower than stale_after_s")
        if not self.queue_comfort_decel_mps2 <= self.queue_high_decel_mps2 <= self.queue_critical_decel_mps2:
            raise ValueError("queue decelerations must increase: comfort ≤ high ≤ critical")
        return self

    @staticmethod
    def merge_patch(current: dict, patch: dict) -> dict:
        """settings_service.update_section: a patch of `context` changes only the keys it
        names (its `weights` too) instead of resetting the rest of the nested section."""
        merged = {**current, **patch}
        if isinstance(patch.get("context"), dict):
            ctx = {**(current.get("context") or {}), **patch["context"]}
            for key in ("weights", "history_type_weights", "report_kind_weights"):
                if isinstance(patch["context"].get(key), dict):
                    ctx[key] = {**((current.get("context") or {}).get(key) or {}), **patch["context"][key]}
            merged["context"] = ctx
        return merged

    def multiplier(self, relative_heading_deg: Optional[float]) -> float:
        s = scenario(relative_heading_deg)
        return self.scenario_multipliers.get(s, 1.0) if s else 1.0


def scenario(relative_heading_deg: Optional[float]) -> Optional[str]:
    if relative_heading_deg is None:
        return None
    if relative_heading_deg >= 135:
        return "head_on"
    if relative_heading_deg >= 45:
        return "crossing"
    return "same_direction"


# ── process-wide snapshot ────────────────────────────────────────────────────
_current: Optional[CollisionSettings] = None
_loaded_at: float = 0.0


def current() -> CollisionSettings:
    """Thresholds to use right now — the last loaded section, or the env
    defaults until one has been loaded (pure code and unit tests)."""
    return _current if _current is not None else CollisionSettings()


def set_current(cfg: Optional[CollisionSettings]) -> None:
    """Install a snapshot (after an admin update, or None to reset to defaults)."""
    global _current, _loaded_at
    _current = cfg
    _loaded_at = time.monotonic() if cfg is not None else 0.0


def expire() -> None:
    """Make the next refresh() reload (another process saved new thresholds — cache_bus)."""
    global _loaded_at
    _loaded_at = 0.0


async def refresh(db=None, force: bool = False) -> CollisionSettings:
    """Reload from the settings table if the snapshot is older than CACHE_TTL_S.
    A database error keeps the previous snapshot (never breaks the pipeline)."""
    global _loaded_at
    if not force and _loaded_at > 0 and time.monotonic() - _loaded_at < CACHE_TTL_S:
        return current()
    from app.core.settings_service import get_section
    try:
        if db is not None:
            cfg = await get_section(db, "collision")
        else:
            from app.core.db.session import AsyncSessionLocal
            async with AsyncSessionLocal() as session:
                cfg = await get_section(session, "collision")
        set_current(cfg)  # type: ignore[arg-type]
    except Exception:
        logger.warning("Collision thresholds reload failed — keeping the previous values", exc_info=True)
        _loaded_at = time.monotonic()   # don't hammer a failing database
    return current()
