"""Cabin mask (app.modules.m05_ai_detection.cabin_mask) and the "on another vehicle" rule — synthetic frames."""
import numpy as np
import pytest

cv2 = pytest.importorskip("cv2")

from app.modules.m05_ai_detection import cabin_mask as cm  # noqa: E402

W, H = 384, 288


def _frames(n=40, moving=True, seed=1):
    """Dashcam-like frames: flat overcast sky (top third), a changing road scene below, a fixed
    textured ornament hanging top-left, a uniform bonnet along the bottom."""
    rng = np.random.default_rng(seed)
    ornament = rng.integers(0, 255, (60, 40), dtype=np.uint8)          # fluffy, textured
    out = []
    for i in range(n):
        f = np.zeros((H, W), np.uint8)
        f[: H // 3] = 200 + (i % 3)                                     # overcast sky: flat, near constant
        r = rng if moving else np.random.default_rng(99)            # parked: the same scene every time
        coarse = r.integers(0, 255, ((H - H // 3) // 16, W // 16)).astype(np.float32)
        scene = cv2.resize(coarse, (W, H - H // 3), interpolation=cv2.INTER_CUBIC)   # trees, lorries, shadows
        f[H // 3:] = np.clip(scene + r.normal(0, 12, scene.shape), 0, 255).astype(np.uint8)
        f[30:90, 40:80] = ornament                                      # ornament on the windscreen
        f[H - 40:] = 25                                                 # bonnet
        gain = 0.8 + 0.4 * (i % 5) / 4                                  # auto-exposure
        out.append(cv2.cvtColor(np.clip(f * gain, 0, 255).astype(np.uint8), cv2.COLOR_GRAY2BGR))
    return out


def test_masks_ornament_and_bonnet_not_sky_nor_road():
    m = cm.build(_frames())
    assert m is not None and 0 < m.coverage < 0.4
    assert m.covers((42, 32, 78, 88), W, H)                 # ornament
    assert m.covers((100, H - 35, 200, H - 5), W, H)        # bonnet
    assert not m.covers((150, 10, 250, 80), W, H)           # sky: traffic signs are seen against it
    assert not m.covers((150, 150, 230, 200), W, H)         # road


def test_no_mask_when_the_vehicle_did_not_move():
    assert cm.build(_frames(moving=False)) is None          # the whole scene static: no reliable mask


def test_no_mask_from_too_few_frames():
    assert cm.build(_frames(n=5)) is None


def test_covers_maps_any_frame_size():
    m = cm.build(_frames())
    assert m.covers((42 * 5, 32 * 5, 78 * 5, 88 * 5), W * 5, H * 5)   # same place on a 5x larger frame


def test_box_on_another_vehicle():
    on_vehicle = cm.on_vehicle
    lorry = [(100, 50, 300, 250)]
    assert on_vehicle((180, 100, 220, 140), lorry)          # on the lorry's back
    assert not on_vehicle((180, 230, 220, 248), lorry)      # road under the wheels (lowest 15 %)
    assert not on_vehicle((10, 200, 60, 240), lorry)        # beside it
