"""
Which direction of traffic a hazard concerns (app.modules.m06_hazards.travel_side).
A recording vehicle heading north (0°): its own lane is around the camera, the next lane 3.5 m to its left.
"""
from types import SimpleNamespace as NS

import pytest

from app.modules.m03_maps.osrm.client import OSRMUnavailableError
from app.modules.m06_hazards import object_position, travel_side
from app.modules.m06_hazards.travel_side import affected_bearing, lateral_of, road_divided

M = 1 / 111_320


def test_lateral_is_the_part_across_the_heading():
    # object 12 m ahead and 3 m to the left of a vehicle heading north, then heading east
    assert lateral_of(3.8, 11.5, 3.8 + 12 * M, 11.5 - 3 * M / 0.99780, 0.0) == pytest.approx(-3.0, abs=0.05)
    assert lateral_of(3.8, 11.5, 3.8 + 3 * M, 11.5 + 12 * M / 0.99780, 90.0) == pytest.approx(-3.0, abs=0.05)
    assert lateral_of(3.8, 11.5, 3.8 - 2 * M, 11.5 + 12 * M / 0.99780, 90.0) == pytest.approx(2.0, abs=0.05)


def test_pothole_in_the_recording_vehicles_lane_concerns_its_direction():
    assert affected_bearing("pothole", 40.0, 0.4, None) == 40.0
    assert affected_bearing("pothole", 40.0, -1.3, None) == 40.0
    assert affected_bearing("pothole", 40.0, 4.0, True) == 40.0            # on its right-hand edge


def test_pothole_in_the_next_lane_of_an_undivided_road_concerns_the_oncoming_traffic():
    assert affected_bearing("pothole", 40.0, -3.4, False) == 220.0
    assert affected_bearing("pothole", 350.0, -2.2, False) == 170.0


def test_pothole_in_the_next_lane_of_a_divided_road_stays_with_the_same_direction():
    # two lanes one way: the lane on the left carries the same traffic
    assert affected_bearing("pothole", 40.0, -3.4, True) == 40.0


def test_side_not_decided_concerns_every_direction():
    assert affected_bearing("pothole", 40.0, -1.8, False) is None          # on the centre line
    assert affected_bearing("pothole", 40.0, -3.4, None) is None           # road not known
    assert affected_bearing("pothole", 40.0, None, False) is None          # no camera calibration
    assert affected_bearing("pothole", None, 0.5, False) is None           # vehicle stopped: no heading


def test_a_sign_faces_the_traffic_it_applies_to_and_a_speed_bump_crosses_the_road():
    assert affected_bearing("traffic_sign", 95.0, 6.0, None) == 95.0
    assert affected_bearing("traffic_sign", 95.0, None, None) == 95.0
    assert affected_bearing("speed_bump", 95.0, 0.2, False) is None


def test_parked_vehicle_follows_the_same_rule_as_a_pothole():
    assert affected_bearing("parked_vehicle", 10.0, 3.5, None) == 10.0     # on the right-hand edge
    assert affected_bearing("parked_vehicle", 10.0, -5.0, False) == 190.0  # on the other edge, no divider


class _Client:
    """Stands for the road map: `answers` maps a bearing (rounded) to the snapped (lat, lon) or None."""
    profile = "driving"

    def __init__(self, answers, fail=False):
        self.answers, self.fail, self.asked = answers, fail, []

    async def _get(self, path):
        if self.fail:
            raise OSRMUnavailableError("down")
        bearing = int(path.split("bearings=")[1].split(",")[0])
        self.asked.append(bearing)
        at = self.answers.get(bearing)
        data = {"code": "NoSegment"} if at is None else {"code": "Ok", "waypoints": [{"location": [at[1], at[0]]}]}
        return NS(data=data)


async def test_both_directions_on_one_line_is_an_undivided_road():
    c = _Client({40: (3.8, 11.5), 220: (3.8, 11.5)})
    assert await road_divided(3.8, 11.5, 40.0, c) is False and c.asked == [40, 220]


async def test_opposite_direction_on_a_separate_line_is_a_divided_road():
    assert await road_divided(3.8, 11.5, 40.0, _Client({40: (3.8, 11.5), 220: (3.8, 11.5 + 11 * M)})) is True


async def test_no_opposite_direction_near_is_a_divided_or_one_way_road():
    assert await road_divided(3.8, 11.5, 40.0, _Client({40: (3.8, 11.5)})) is True


async def test_the_road_map_cannot_say():
    assert await road_divided(3.8, 11.5, 40.0, _Client({})) is None                      # no road near
    assert await road_divided(3.8, 11.5, 40.0, _Client({}, fail=True)) is None           # service unreachable


async def test_fill_stores_heading_lateral_and_the_divided_road_flag():
    c = _Client({0: (3.8, 11.5), 180: (3.8, 11.5)})
    own = NS(type="pothole", latitude=3.8, longitude=11.5)
    await travel_side.fill(own, 0.0, 0.4, c)
    # asked for a pothole of its own lane too: the other direction must know whether it sees it at all
    assert (own.travel_heading, own.lateral_offset_m, own.road_divided) == (0.0, 0.4, False) and c.asked == [0, 180]
    assert travel_side.of_detection(own) == 0.0
    bump = NS(type="speed_bump", latitude=3.8, longitude=11.5)
    await travel_side.fill(bump, 0.0, 0.1, c)
    assert bump.road_divided is None and len(c.asked) == 2                 # no side: the road map is not asked
    other = NS(type="pothole", latitude=3.8, longitude=11.5)
    await travel_side.fill(other, 0.0, -3.456, c)
    assert other.road_divided is False and other.lateral_offset_m == -3.46 and travel_side.of_detection(other) == 180.0
    stopped = NS(type="pothole", latitude=3.8, longitude=11.5)
    await travel_side.fill(stopped, None, None, c)
    assert stopped.travel_heading is None and travel_side.of_detection(stopped) is None


def test_the_object_position_estimate_keeps_the_lateral_part():
    from app.modules.m05_ai_detection.parked_vehicle.settings import ParkedVehicleSettings
    cam = ParkedVehicleSettings().camera
    # a box low in the picture, left of its centre
    est = object_position.estimate("pothole", (300, 500, 420, 560), 1280, 720, 3.8, 11.5, 0.0, cam)
    assert est.source == object_position.ESTIMATED and est.lateral_m is not None and est.lateral_m < 0
    assert lateral_of(3.8, 11.5, est.latitude, est.longitude, 0.0) == pytest.approx(est.lateral_m, abs=0.1)
    # a parked vehicle located by its own pipeline: the lateral part is read from that position
    target = {"latitude": 3.8 + 20 * M, "longitude": 11.5 + 4 * M / 0.99780}
    est = object_position.estimate("parked_vehicle", None, None, None, 3.8, 11.5, 0.0, cam, target=target)
    assert est.lateral_m == pytest.approx(4.0, abs=0.05)


def test_a_map_pin_forgets_the_side_read_on_the_image():
    det = NS(latitude=3.8, longitude=11.5, object_latitude=3.80001, object_longitude=11.5, object_position_source="estimated",
             lateral_offset_m=-3.2)
    object_position.on_location_fix(det, 3.8, 11.5, "map_pin")
    assert det.lateral_offset_m is None and det.object_latitude is None
