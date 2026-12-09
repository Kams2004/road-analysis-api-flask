"""
Position of a detection from the vehicle's trajectory (app.modules.m05_ai_detection.gps_path).
A vehicle driving north at 20 m/s along longitude 11.5: one fix per second.
"""
from app.modules.m05_ai_detection.gps_path import distance_m, drop_jumps, position_at, refine

M = 1 / 111_320            # one metre of latitude, in degrees
LON = 11.5


def path(seconds, speed=20.0, start=3.8):
    return [(float(t), start + speed * t * M, LON) for t in seconds]


def test_position_between_two_fixes_is_interpolated_in_time():
    lat, lon = position_at(path(range(0, 11)), 4.4)
    assert abs(lat - (3.8 + 88 * M)) < 2e-6 and lon == LON          # 88 m after the start


def test_a_fix_at_the_very_time_is_returned():
    lat, _ = position_at(path(range(0, 11)), 6.0)
    assert abs(lat - (3.8 + 120 * M)) < 2e-6


def test_a_misread_fix_is_dropped_and_the_path_used_instead():
    # the fix of second 5 has one digit wrong: 550 m to the side
    fixes = path(range(0, 11))
    fixes[5] = (5.0, fixes[5][1], LON + 550 * M)
    assert len(drop_jumps(fixes)) == 10
    lat, lon = position_at(fixes, 5.0)
    assert distance_m(lat, lon, 3.8 + 100 * M, LON) < 0.5


def test_a_real_turn_is_not_taken_for_a_misread():
    # a sharp bend at 20 m/s: the fix at the corner is 14 m from the chord between its neighbours
    fixes = [(0.0, 3.8, LON), (1.0, 3.8 + 20 * M, LON), (2.0, 3.8 + 20 * M, LON + 20 * M)]
    assert len(drop_jumps(fixes)) == 3


def test_the_median_of_old_reads_is_what_this_replaces():
    # frame at 10.5 s whose overlay could not be read: the old fallback gave the median of the last
    # five reads (second 8 → 50 m behind); the path gives the place where the vehicle was
    fixes = path([6, 7, 8, 9, 10, 11, 12])
    lat, lon = position_at(fixes, 10.5)
    assert distance_m(lat, lon, 3.8 + 210 * M, LON) < 0.5
    assert distance_m(3.8 + 160 * M, LON, 3.8 + 210 * M, LON) > 49


def test_no_fix_on_one_side_gives_no_position():
    assert position_at(path(range(0, 6)), 7.5) is None               # nothing after
    assert position_at(path(range(5, 11)), 3.0) is None              # nothing before
    assert position_at([], 3.0) is None


def test_fixes_too_far_in_time_are_not_used():
    assert position_at(path([0, 12]), 6.0) is None                   # 6 s on each side
    assert position_at(path([3, 9]), 6.0) is not None                # 3 s on each side


def test_sides_that_disagree_give_no_position():
    fixes = [(4.0, 3.8, LON), (6.0, 3.8 + 2000 * M, LON)]            # 2 km in 2 s
    assert position_at(fixes, 5.0) is None


def test_stopped_vehicle_keeps_its_place():
    fixes = [(float(t), 3.8, LON) for t in range(0, 8)]
    assert position_at(fixes, 3.3) == (3.8, LON)


def test_refine_keeps_the_source_of_a_good_read_and_removes_its_delay():
    # frame at 4.6 s carrying the read of second 4 (the overlay is read once a second): 12 m late
    lat, lon, source = refine(3.8 + 80 * M, LON, False, "ocr", path(range(0, 11)), 4.6)
    assert source == "ocr" and distance_m(lat, lon, 3.8 + 92 * M, LON) < 0.5


def test_refine_replaces_the_median_of_old_reads():
    lat, lon, source = refine(3.8 + 160 * M, LON, True, "interpolated", path([6, 7, 8, 9, 10, 11, 12]), 10.5)
    assert source == "ocr_neighbour" and distance_m(lat, lon, 3.8 + 210 * M, LON) < 0.5


def test_refine_replaces_a_misread_frame():
    fixes = path(range(0, 11))
    bad = (5.0, fixes[5][1], LON + 900 * M)
    fixes[5] = bad
    lat, lon, source = refine(bad[1], bad[2], False, "ocr", fixes, 5.0)
    assert source == "ocr_neighbour" and distance_m(lat, lon, 3.8 + 100 * M, LON) < 0.5


def test_refine_gives_a_position_to_a_frame_without_any():
    lat, lon, source = refine(None, None, False, None, path(range(0, 11)), 3.5)
    assert source == "ocr_neighbour" and distance_m(lat, lon, 3.8 + 70 * M, LON) < 0.5


def test_refine_leaves_the_read_alone_without_a_trajectory():
    assert refine(3.8, LON, False, "ocr", path(range(0, 3)), 9.0) is None
    assert refine(3.8, LON, True, "interpolated", [], 9.0) is None
