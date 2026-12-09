"""
Which stored detections get their position replaced by the trajectory's
(app.modules.m06_hazards.position_backfill.wanted). A vehicle driving north at 20 m/s, one fix a second.
"""
from types import SimpleNamespace as NS

from app.modules.m05_ai_detection.gps_path import distance_m
from app.modules.m06_hazards.position_backfill import wanted

M = 1 / 111_320
LON = 11.5
FIXES = [(float(t), 3.8 + 20 * t * M, LON) for t in range(0, 21)]


def det(t=10.5, lat=3.8 + 210 * M, lon=LON, source="ocr", interpolated=False):
    return NS(video_time_s=t, latitude=lat, longitude=lon, location_source=source, gps_interpolated=interpolated)


def test_a_position_the_trajectory_agrees_with_is_left_alone():
    assert wanted(det(), FIXES) is None
    assert wanted(det(lat=3.8 + 195 * M), FIXES) is None                   # 15 m: one read late, not wrong


def test_the_median_of_old_reads_is_replaced():
    pos = wanted(det(lat=3.8 + 160 * M, source="interpolated", interpolated=True), FIXES)
    assert distance_m(*pos, 3.8 + 210 * M, LON) < 0.5


def test_an_approximate_position_is_replaced_even_when_it_happens_to_be_close():
    assert wanted(det(source="interpolated", interpolated=True), FIXES) is not None


def test_a_misread_position_is_replaced():
    pos = wanted(det(lon=LON + 900 * M), FIXES)
    assert distance_m(*pos, 3.8 + 210 * M, LON) < 0.5
    assert wanted(det(lon=LON + 900 * M, source="ocr_neighbour"), FIXES) is not None


def test_a_detection_without_position_gets_one():
    assert wanted(det(lat=None, lon=None, source="none"), FIXES) is not None


def test_a_position_set_by_a_person_is_never_replaced():
    for source in ("map_pin", "trajectory", "ocr_text"):
        assert wanted(det(lon=LON + 900 * M, source=source), FIXES) is None


def test_nothing_without_a_fix_on_each_side_or_without_a_video_time():
    assert wanted(det(t=30.0, lon=LON + 900 * M), FIXES) is None
    assert wanted(det(t=None, lon=LON + 900 * M), FIXES) is None
