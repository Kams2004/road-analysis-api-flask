"""Pothole false-positive rules (static_check.pothole_rule_check) and their
settings / decision in the modes (ai_validation.rule_reject)."""
import pytest
from pydantic import ValidationError

from app.modules.m05_ai_detection import ai_validation as av
from app.modules.m05_ai_detection import static_check as sc
from app.core.settings_service import AiValidationSettings, ValidationSettings

W, H = 720, 576
DEFAULTS = sc.pothole_rule_kwargs(AiValidationSettings())


def check(box, **over):
    return sc.pothole_rule_check(box, W, H, **{**DEFAULTS, **over})


def codes(box, **over):
    return [c for c, _ in check(box, **over)[0]]


def test_settings_defaults_and_validation():
    s = AiValidationSettings()
    assert (s.pothole_off_road_action, s.pothole_max_width_ratio, s.pothole_max_area_ratio,
            s.pothole_reject_edge_touching) == ("reject", 0.40, 0.12, True)
    assert DEFAULTS == {"min_y_ratio": 0.45, "off_road_action": "reject", "max_width_ratio": 0.40,
                        "max_area_ratio": 0.12, "reject_edge_touching": True}
    for bad in ({"pothole_off_road_action": "drop"}, {"pothole_max_width_ratio": 0},
                {"pothole_max_area_ratio": 1.5}):
        with pytest.raises(ValidationError):
            AiValidationSettings(**bad)


def test_small_road_pothole_passes_every_rule():
    rejects, reasons = check((300, 400, 380, 440))          # 11 % wide, centre at 0.73
    assert rejects == []
    assert [r["code"] for r in reasons] == ["pothole_road_area", "pothole_box_width", "pothole_box_area",
                                            "pothole_side_edge"]
    assert all(r["passed"] for r in reasons)


def test_off_road_box_rejected_or_left_to_review():
    tree = (300, 50, 360, 150)                               # centre at 0.17 of the height
    rejects, _ = check(tree)
    assert [c for c, _ in rejects] == [sc.AI_OFF_ROAD]
    assert "above the road-area line 0.45" in rejects[0][1]
    # action "review": no rejection here, assess() still blocks the auto-accept
    assert check(tree, off_road_action="review")[0] == []
    t = sc.Track(label="pothole", sightings=[sc.Sighting(1, tree, 0.5), sc.Sighting(2, tree, 0.6)])
    assert [c for c, _ in sc.assess("pothole", t, H, min_frames=2, max_drift_m=8, min_y_ratio=0.45)] == \
        [sc.OFF_ROAD_AREA]


def test_box_too_wide_or_too_large():
    assert codes((100, 420, 450, 470)) == [sc.AI_BOX_TOO_LARGE]            # 49 % wide, area 4 %
    assert codes((200, 250, 480, 550)) == [sc.AI_BOX_TOO_LARGE]            # 39 % wide but area 20 %
    _, reasons = check((200, 250, 480, 550))
    by = {r["code"]: r for r in reasons}
    assert by["pothole_box_width"]["passed"] and not by["pothole_box_area"]["passed"]
    # ratio 1 = rule off
    assert codes((100, 420, 450, 470), max_width_ratio=1.0) == []


def test_wide_box_touching_the_side_is_roadside():
    box = (0, 380, 200, 470)                                 # 28 % wide, area 4 %, touches the left side
    assert codes(box) == [sc.AI_BOX_TOO_LARGE]
    assert "touches the image side" in check(box)[0][0][1]
    assert codes(box, reject_edge_touching=False) == []
    assert codes((0, 400, 150, 470)) == []                   # touches the side but only 21 % wide
    assert codes((W - 200, 380, W - 3, 470)) == [sc.AI_BOX_TOO_LARGE]   # within 1 % of the right side


def test_both_rules_and_degenerate_frame():
    rejects, _ = check((0, 0, 400, 300))                     # above the line AND huge
    assert [c for c, _ in rejects] == [sc.AI_OFF_ROAD, sc.AI_BOX_TOO_LARGE]
    assert sc.pothole_rule_check((0, 0, 10, 10), 0, 0, **DEFAULTS) == ([], [])
    assert sc.pothole_rule_rejects((300, 400, 380, 440), W, H, **DEFAULTS) == []


def test_box_ratios():
    r = sc.box_ratios((0, 288, 360, 576), W, H)
    assert r == {"width_ratio": 0.5, "area_ratio": 0.25, "centre_y_ratio": 0.75, "touches_side": True}


@pytest.mark.parametrize("mode,status,ai_decision,code", [
    ("assisted", "rejected", "auto_reject", "ai_box_too_large"),
    ("automatic", "rejected", "auto_reject", "ai_box_too_large"),
    ("manual", "pending", "review", None),
])
def test_rule_reject_only_automatic_outside_manual_mode(mode, status, ai_decision, code):
    policy = av.build_policy(AiValidationSettings(mode=mode, audit_sample_rate=0.0), ValidationSettings(), {})
    d = av.rule_reject(policy, "ai_box_too_large", "ai_box_too_large: width 49% > 40%", "confirmed", 0.5)
    assert (d.status, d.ai_decision, d.rejection_code) == (status, ai_decision, code)
    if mode == "manual":
        assert d.reason.startswith("manual mode — AI suggests reject (ai_box_too_large:")


def test_rule_reject_audit_sample_stays_pending():
    policy = av.build_policy(AiValidationSettings(audit_sample_rate=0.5), ValidationSettings(), {})
    d = av.rule_reject(policy, "ai_off_road", "ai_off_road: …", None, 0.1)
    assert (d.status, d.ai_decision, d.audit_sample) == ("location_pending", "auto_reject", True)


def test_large_box_goes_to_review_when_the_classifier_is_sure():
    from app.modules.m05_ai_detection.static_check import AI_BOX_TOO_LARGE, AI_OFF_ROAD, large_box_to_review
    big = (AI_BOX_TOO_LARGE, "width 67% of the frame > 40%")
    assert large_box_to_review(big, 0.90, 0.8)                 # the LTTR case: classifier 90 %
    assert not large_box_to_review(big, 0.44, 0.8)             # roadside earth: classifier unsure → rejected
    assert not large_box_to_review(big, None, 0.8)             # no classifier → rule unchanged
    assert not large_box_to_review(big, 0.99, 1.0)             # 1 = always reject
    assert not large_box_to_review((AI_OFF_ROAD, "above the road line"), 0.99, 0.8)
    assert not large_box_to_review(None, 0.99, 0.8)


# ── near view, too far, same object again, boxes on road users ───────────────────────────────

def test_near_view_score_prefers_the_closest_sighting():
    far, near = (300, 250, 330, 262), (280, 470, 380, 520)        # frame 704 x 576
    assert sc.near_view_score(near, 0.50, 576) > sc.near_view_score(far, 0.80, 576)
    # … but a much more confident far box still wins over a barely seen near one
    assert sc.near_view_score(far, 0.90, 576) > sc.near_view_score(near, 0.30, 576)


def test_tracker_keeps_the_best_scored_payload():
    tr = sc.Tracker()
    boxes = [((300, 250, 330, 262), 0.80), ((295, 300, 345, 320), 0.60), ((280, 470, 380, 520), 0.55)]
    for n, (b, c) in enumerate(boxes):
        tr.observe(sc.Sighting(n * 5, b, c), "pothole", 5, lambda b=b: b, score=sc.near_view_score(b, c, 576))
    tracks = tr.flush()
    assert sum(len(t.sightings) for t in tracks) == 3 and tracks[-1].best == boxes[2][0]


def test_stretch_rank_prefers_the_large_clear_pothole():
    small_far, big_near = (428, 290, 449, 307), (467, 375, 550, 431)      # frame 704 x 576, same picture
    assert sc.stretch_rank(big_near, 0.38, 704, 576) > sc.stretch_rank(small_far, 0.44, 704, 576)
    # measured widths, when the camera is calibrated, replace the pixel size
    assert sc.stretch_rank(small_far, 0.33, 704, 576, 0.60) < sc.stretch_rank(big_near, 0.68, 704, 576, 1.40)
    # a box a false-positive rule rejects never represents the stretch while another one can
    assert sc.stretch_rank(big_near, 0.90, 704, 576, 3.0, rule_reject=True) < sc.stretch_rank(small_far, 0.30, 704, 576, 0.35)
    # the size counts within 0.3 … 2 m only: a huge box does not outrank a confident wide one
    assert sc.stretch_rank(big_near, 0.40, 704, 576, 6.0) < sc.stretch_rank(big_near, 0.50, 704, 576, 2.0)


@pytest.fixture
def processor():
    pytest.importorskip("ultralytics")             # the worker module imports it
    pytest.importorskip("cv2")
    from app.modules.m07_ingestion import pipeline as proc
    proc._unload_models()
    yield proc
    proc._unload_models()


async def test_one_pothole_per_stretch_is_the_best_not_the_first(processor, monkeypatch):
    """Potholes of the same 60 m: the first finished track (small, far) used to be stored and the
    others dropped; the best one is stored now, once the vehicle has left the stretch."""
    import numpy as np
    from types import SimpleNamespace
    stored = []

    async def fake_store(db, ctx, det_id, key, det_type, subtype, conf, frame_num, box, osd, img, crop, ann,
                         score=None, **kw):
        stored.append((frame_num, tuple(box), conf))

    async def no_repeat(*a, **k):
        return False
    monkeypatch.setattr(processor, "_store_detection", fake_store)
    monkeypatch.setattr(processor, "upload_image", lambda data, path: f"s3://{path}")
    monkeypatch.setattr(processor, "_save_crop", lambda *a, **k: None)
    monkeypatch.setattr(processor, "_repeated_observation", no_repeat)
    ctx = processor._JobContext(SimpleNamespace(id="job-1"), "/tmp/x.mp4", 20.0, ValidationSettings(), None)
    ctx.clusters = SimpleNamespace(radius_for=lambda lat, lon, det_type: 60.0)
    stats = processor._Stats()
    geo_seen = {k: [] for k in processor._DETECTORS}
    px_seen = {k: [] for k in processor._DETECTORS}
    lat0, m = 3.8, 1 / 111_320.0                    # the vehicle drives north, 1 m = `m` degrees

    def track(frame_num, box, conf, metres):
        osd = SimpleNamespace(latitude=lat0 + metres * m, longitude=11.0, vehicle_id=None, layout=None,
                              gps_interpolated=False)
        t = sc.Track(label="pothole", sightings=[sc.Sighting(frame_num, box, conf, osd.latitude, osd.longitude)])
        t.best = processor._Best(np.zeros((576, 704, 3), dtype=np.uint8), frame_num, box, conf, osd, "pothole")
        return t

    def here(metres):
        return SimpleNamespace(latitude=lat0 + metres * m, longitude=11.0)

    async def feed(tracks, frame_num, metres):
        await processor._store_potholes(None, ctx, tracks, geo_seen, px_seen, stats, True)
        if processor._stretch_left(ctx, frame_num, here(metres)):
            await processor._close_stretch(None, ctx, geo_seen, px_seen, stats, True)

    small, big, other = (428, 320, 449, 337), (467, 375, 550, 431), (300, 400, 380, 450)
    await feed([track(100, small, 0.44, 0)], 110, 5)            # the far one is lost first …
    assert stored == [] and ctx.stretch is not None             # … and waits for the rest of the stretch
    await feed([track(130, big, 0.38, 12)], 150, 25)            # the large one, same stretch
    await feed([track(200, other, 0.30, 40)], 220, 70)          # a third one; the vehicle is 70 m on: still open
    assert stored == []
    await feed([], 260, 95)                                     # 1.5 radii away: the stretch is closed
    assert [(f, b) for f, b, _c in stored] == [(130, big)] and ctx.stretch is None
    assert stats.same_stretch == {"pothole": 2} and stats.by_model == {"pothole": 1}
    # the large one started right after the small one ended, lower in the same column ("same object
    # found again"): inside a stretch that no longer drops it — the two views compete
    assert stats.same_object == {}
    # a track finishing late whose view was taken inside the stretch is still a duplicate of it
    await feed([track(210, (60, 400, 140, 450), 0.9, 55)], 270, 100)
    assert len(stored) == 1 and stats.same_stretch == {"pothole": 3}
    # the next stretch starts beyond the radius; the end of the video stores what is held
    await feed([track(300, small, 0.50, 130)], 310, 135)
    assert len(stored) == 1
    await processor._close_stretch(None, ctx, geo_seen, px_seen, stats, True)
    assert [f for f, _b, _c in stored] == [130, 300]
    # without a GPS fix nothing is held: stored at once, pixel rule as before
    t = track(400, big, 0.6, 0)
    t.best.osd.latitude = t.best.osd.longitude = None
    await feed([t], 410, 300)
    assert [f for f, _b, _c in stored] == [130, 300, 400]
    # a vehicle that stops: the stretch is closed after STRETCH_MAX_HOLD_S
    await feed([track(500, big, 0.6, 400)], 510, 400)
    assert len(stored) == 3
    await feed([], 500 + int(processor.STRETCH_MAX_HOLD_S * 20.0) + 1, 400)
    assert len(stored) == 4 and stats.event_details()["same_stretch"] == {"pothole": 3}


def test_too_far():
    assert sc.too_far((300, 250, 330, 262), 576, 0.50, 0.02)          # bottom at 0.45
    assert sc.too_far((300, 330, 330, 338), 576, 0.50, 0.02)          # 8 px high = 1.4 %
    assert sc.too_far((280, 470, 380, 520), 576, 0.50, 0.02) is None
    assert sc.too_far((300, 250, 330, 262), 576, 0, 0) is None        # rules off


def test_ground_size():
    # 704x576 frame shown 16:9, horizon at 0.335 of the height, lens 1.92 m above the road
    w_m, cm_px = sc.ground_size((300, 400, 342, 420), 704, 576, 0.335, 1.92, 16 / 9)
    assert 0.50 < w_m < 0.56 and 1.2 < cm_px < 1.35             # 42 px wide at 0.71 of the height
    far = sc.ground_size((300, 250, 342, 262), 704, 576, 0.335, 1.92, 16 / 9)
    assert far[1] > 4.0 and far[0] > w_m                           # same pixels, further away: more road per pixel
    assert sc.ground_size((300, 180, 342, 200), 704, 576, 0.335, 1.92, 16 / 9) is None   # at / above the horizon
    assert sc.ground_size((300, 400, 342, 420), 704, 576, 0.335, 0, 16 / 9) is None      # no camera height
    # a camera pitched up (horizon at 0.675): the same box is much further away
    assert sc.ground_size((300, 400, 342, 420), 704, 576, 0.675, 1.83, 16 / 9)[1] > 10


def test_ground_size_reject():
    assert sc.ground_size_reject(0.52, 1.3, 0.30, 2.5) is None
    assert sc.ground_size_reject(0.22, 1.3, 0.30, 2.5)[0] == "too_small"
    assert sc.ground_size_reject(0.52, 3.1, 0.30, 2.5)[0] == "too_far"
    assert sc.ground_size_reject(0.10, 3.1, 0.30, 2.5)[0] == "too_far"     # distance is judged first
    assert sc.ground_size_reject(0.22, 3.1, 0, 0) is None                   # both rules off
    assert sc.ground_size_reject(0.22, 1.3, 0, 2.5) is None                 # width rule off (degraded road)


def test_oversized_sign_box():
    assert sc.oversized((0, 0, 160, 160), 704, 576, 0.025)            # cloth hung on the camera: 6.3 %
    assert not sc.oversized((500, 150, 540, 190), 704, 576, 0.025)    # a sign: 0.4 %
    assert not sc.oversized((0, 0, 160, 160), 704, 576, 0)            # rule off


def test_sign_view_score_prefers_the_nearest_whole_view():
    far = sc.sign_view_score((500, 200, 514, 214), 0.80, 704, 576)        # 14 px, the detector's favourite
    near = sc.sign_view_score((600, 150, 632, 182), 0.50, 704, 576)       # 32 px, a lower confidence
    cut = sc.sign_view_score((664, 120, 704, 160), 0.80, 704, 576)        # larger still, cut by the right border
    assert near > far and near > cut
    assert sc.sign_view_score((600, 150, 640, 190), 0.5, 704, 576) == sc.sign_view_score((600, 150, 680, 230), 0.5, 704, 576)
    assert sc.sign_view_score((0, 0, 10, 10), 0.7, 0, 0) == 0.7           # unknown frame size: the confidence


def test_sign_too_far():
    assert sc.sign_too_far((500, 200, 512, 230), 576, 0.025)              # 12 px wide: cannot be read
    assert not sc.sign_too_far((500, 200, 516, 216), 576, 0.025)
    assert not sc.sign_too_far((500, 200, 505, 205), 576, 0)              # rule off


def test_ground_too_narrow():
    assert sc.ground_too_narrow((300, 400, 328, 420), 704, 0.05)          # 28 px of 704 = 4 %
    assert not sc.ground_too_narrow((300, 400, 352, 430), 704, 0.05)      # 7.4 %
    assert not sc.ground_too_narrow((300, 400, 310, 410), 704, 0)         # rule off


def test_narrow_pothole_is_not_kept_but_a_degraded_stretch_is(processor):
    import numpy as np
    from types import SimpleNamespace
    frame = np.zeros((576, 704, 3), np.uint8)
    ai = SimpleNamespace(pothole_min_width_ratio=0.05, pothole_min_bottom_ratio=0.0, pothole_min_height_ratio=0.0)
    ctx = SimpleNamespace(ai=ai)

    def kept(box, cls=None):
        stats = processor._Stats()
        track = SimpleNamespace(best=SimpleNamespace(box=box, cls=cls))
        return processor._ground_judgeable(ctx, "pothole", track, frame, stats), stats.too_small
    assert kept((300, 400, 328, 420)) == (False, {"pothole": 1})
    assert kept((300, 400, 360, 430)) == (True, {})
    assert kept((300, 400, 328, 420), cls=processor.DEGRADED_ROAD) == (True, {})


def test_same_object_again():
    S = sc.Sighting
    prev = S(100, (300, 300, 350, 330), 0.5)
    assert sc.same_object_again(prev, S(120, (290, 360, 360, 400), 0.5), 704, 576, 50)      # lower, same column
    assert not sc.same_object_again(prev, S(120, (300, 240, 330, 255), 0.5), 704, 576, 50)  # higher = further
    assert not sc.same_object_again(prev, S(120, (560, 360, 640, 400), 0.5), 704, 576, 50)  # other side
    assert not sc.same_object_again(prev, S(200, (290, 360, 360, 400), 0.5), 704, 576, 50)  # too late


def test_on_road_user():
    person = (500, 250, 560, 430)
    # pothole "on" a pedestrian's body, and a box drawn around a rider
    assert sc.on_road_user((510, 300, 550, 340), [person], ground=True)
    assert sc.on_road_user((490, 240, 570, 440), [person], ground=True)
    # a hole at the person's feet stays
    assert not sc.on_road_user((480, 420, 600, 450), [person], ground=True)
    # sign / light: inside a lorry → ignored; a sign next to it stays; a sign larger than a far person stays
    lorry = (100, 100, 400, 400)
    assert sc.on_road_user((200, 150, 240, 200), [lorry], ground=False)
    assert not sc.on_road_user((420, 150, 460, 200), [lorry], ground=False)
    assert not sc.on_road_user((500, 240, 570, 330), [(520, 270, 540, 320)], ground=False)


def test_label_studio_rotated_rectangle_becomes_its_enclosing_box():
    from app.modules.m06_hazards.training_data.labelstudio import ls_result_boxes
    r = {"type": "rectanglelabels", "original_width": 1000, "original_height": 500,
         "value": {"x": 50, "y": 50, "width": 20, "height": 10, "rotation": 90, "rectanglelabels": ["degraded_road"]}}
    (b,) = ls_result_boxes([r])
    assert b["class_name"] == "degraded_road"
    assert (round(b["cx"], 3), round(b["cy"], 3), round(b["w"], 3), round(b["h"], 3)) == (0.475, 0.7, 0.05, 0.4)


def test_detector_confidence_comes_from_the_card_when_it_gives_one(monkeypatch):
    from app.core.config import settings
    from app.modules.m05_ai_detection import model_registry
    from app.modules.m07_ingestion import pipeline as proc
    card = model_registry.parse_card({"model_type": "detector", "name": "pothole_det", "version": "v4",
                                      "min_confidence": 0.15})
    plain = model_registry.parse_card({"model_type": "detector", "name": "signs_det", "version": "v2"})
    monkeypatch.setattr(proc, "_model_cards", {"pothole": card, "signs": plain})
    assert proc._detector_conf("pothole") == 0.15
    assert proc._detector_conf("signs") == settings.CONF_THRESHOLD        # no value on the card
    assert proc._detector_conf("speedbump") == settings.CONF_THRESHOLD    # no card at all
