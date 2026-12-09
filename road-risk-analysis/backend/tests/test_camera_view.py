"""
Inside view or road view (app.modules.m05_ai_detection.camera_view): `judge()` on the people found
in frames spread over a video. Boxes are (x1, y1, x2, y2) as shares of the frame.
"""
import cv2
import numpy as np
import pytest

from app.modules.m05_ai_detection import camera_view
from app.modules.m05_ai_detection.camera_view import Person, judge

DRIVER = (0.30, 0.12, 0.72, 0.98)          # someone in the seat, facing the camera
FAR_WALKER = (0.10, 0.40, 0.14, 0.55)      # a pedestrian on the roadside


def _driver(i=0, conf=0.88, face=True, by=0.02):
    """The driver, a little elsewhere from frame to frame (leaning, turning the head)."""
    d = by * ((i % 5) - 2) / 2
    return Person((DRIVER[0] + d, DRIVER[1] + d / 2, DRIVER[2] + d, DRIVER[3]), conf, face)


def test_driver_in_the_seat_in_most_frames_is_an_inside_view():
    v = judge([[_driver(i)] for i in range(40)])
    assert v.inside and v.frames == 40 and v.anchored_frames == 40 and v.share == 1.0 and v.face_share == 1.0


def test_seat_empty_for_part_of_the_video_is_still_an_inside_view():
    # driver out of the cabin during 55 % of the frames (stops)
    v = judge([[_driver(i)] if i % 20 < 9 else [] for i in range(40)])
    assert v.inside and v.person_frames == 18 and v.share == 0.45


def test_the_face_need_not_be_found_in_every_frame():
    # looking aside, on the phone, a hand over the face: found in one frame of four
    v = judge([[_driver(i, face=i % 4 == 0)] for i in range(40)])
    assert v.inside and v.face_frames == 10 and v.face_share == 0.25


def test_a_passenger_beside_the_driver_changes_nothing():
    frames = [[_driver(i), Person((0.02, 0.30, 0.20, 0.80), 0.8)] for i in range(40)]
    assert judge(frames).inside


def test_clothes_on_the_dashboard_read_as_a_person_are_a_road_view():
    # a jacket in front of the lens: a large "person" at the same place in most frames, read with a
    # middling confidence, and no face in it (two road videos of 2026-12-09 were like this)
    frames = [[Person((0.0, 0.42, 0.62, 1.0), 0.45 + 0.006 * i)] for i in range(40)]      # 0.45 … 0.68
    v = judge(frames)
    assert not v.inside and v.person_frames == 0


def test_something_person_like_without_any_face_is_a_road_view():
    # even read with a high confidence: no face is ever found in it
    v = judge([[Person((0.0, 0.42, 0.62, 1.0), 0.9)] for _ in range(40)])
    assert v.share == 1.0 and v.face_frames == 0 and not v.inside


def test_road_view_with_far_pedestrians_is_a_road_view():
    frames = [[Person(FAR_WALKER, 0.9), Person((0.6 + 0.005 * i, 0.42, 0.63 + 0.005 * i, 0.56), 0.9)] for i in range(40)]
    v = judge(frames)
    assert not v.inside and v.person_frames == 0


def test_road_view_without_anybody_is_a_road_view():
    v = judge([[] for _ in range(40)])
    assert not v.inside and v.share == 0.0 and v.anchor is None


def test_people_close_to_the_windscreen_for_a_while_are_not_an_inside_view():
    # a stop in a market: somebody stands right in front of the lorry in 8 of 40 frames
    frames = [[Person((0.25, 0.20, 0.55, 0.95), 0.9, True)] if 10 <= i < 18 else [Person(FAR_WALKER, 0.9)] for i in range(40)]
    v = judge(frames)
    assert not v.inside and v.person_frames == 8 and v.share == 0.2


def test_close_people_each_at_another_place_are_not_an_inside_view():
    # close people in most frames (a crowd crossed slowly) but never at the same place
    places = [(0.00, 0.30, 0.22, 0.95), (0.78, 0.25, 1.00, 0.95), (0.40, 0.45, 0.62, 0.90), (0.20, 0.05, 0.42, 0.50)]
    v = judge([[Person(places[i % 4], 0.9, True)] for i in range(40)])
    assert v.person_frames == 40 and not v.inside


def test_too_few_frames_give_no_verdict():
    assert judge([[_driver()]] * 5) is None


def test_the_share_wanted_is_a_setting():
    frames = [[_driver()] if i < 10 else [] for i in range(40)]          # 25 %
    assert not judge(frames).inside
    assert judge(frames, min_share=0.2).inside


def test_details_kept_in_the_job_history():
    d = judge([[_driver()]] * 20).details()
    assert d["frames"] == 20 and d["same_place_frames"] == 20 and d["face_frames"] == 20
    assert d["share"] == 1.0 and d["face_share"] == 1.0 and len(d["place"]) == 4


class _Boxes:
    def __init__(self, rows, conf):
        self.xyxy = np.array(rows, dtype=float).reshape(-1, 4)
        self.conf = np.array([conf] * len(self.xyxy))


class _Result:
    def __init__(self, rows, conf):
        self.boxes = _Boxes(rows, conf)


class _Model:
    """Stands for the COCO detector: one person box per frame, in pixels."""
    names = {0: "person", 2: "car"}

    def __init__(self, box, conf=0.9):
        self.box, self.conf, self.calls = box, conf, []

    def predict(self, frames, classes=None, **kw):
        self.calls.append((len(frames), classes))
        return [_Result([self.box], self.conf) for _ in frames]


def test_people_are_read_from_the_detector_as_shares_of_the_frame(monkeypatch):
    seen = []
    monkeypatch.setattr(camera_view, "_face_cascades", lambda: [object()])
    monkeypatch.setattr(camera_view, "has_face", lambda frame, box: seen.append(tuple(box)) or True)
    model = _Model([192, 54, 460, 353])                      # in a 640 × 360 frame
    frames = [np.zeros((360, 640, 3), np.uint8)] * 20
    people = camera_view.close_people(model, frames, batch=8)
    assert len(people) == 20 and model.calls == [(8, [0]), (8, [0]), (4, [0])]
    assert np.allclose(people[0][0].box, (0.3, 0.15, 0.71875, 0.98056), atol=1e-4)
    assert people[0][0].conf == 0.9 and people[0][0].face and seen[0] == (192, 54, 460, 353)
    assert camera_view.from_frames(model, frames).inside


def test_a_face_is_only_looked_for_in_a_close_person(monkeypatch):
    monkeypatch.setattr(camera_view, "_face_cascades", lambda: [object()])
    monkeypatch.setattr(camera_view, "has_face", lambda frame, box: 1 / 0)       # must not be called
    model = _Model([64, 144, 90, 198])                       # a far pedestrian
    people = camera_view.close_people(model, [np.zeros((360, 640, 3), np.uint8)] * 12)
    assert not people[0][0].face and not camera_view.judge(people).inside


def test_without_the_face_cascades_there_is_no_verdict(monkeypatch):
    # an OpenCV package without them: the video is analysed as before rather than judged on one sign
    monkeypatch.setattr(camera_view, "_face_cascades", lambda: [])
    assert camera_view.from_frames(_Model([192, 54, 460, 353]), [np.zeros((360, 640, 3), np.uint8)] * 20) is None


@pytest.mark.skipif(not camera_view._face_cascades(), reason="this OpenCV package has no face cascades")
def test_no_face_is_found_in_a_plain_picture():
    frame = np.full((360, 640, 3), 90, np.uint8)
    cv2.rectangle(frame, (200, 60), (440, 350), (200, 200, 200), -1)
    assert camera_view.has_face(frame, (192, 54, 460, 353)) is False
    assert camera_view.has_face(frame, (10, 10, 30, 30)) is False             # too small to hold a face


def test_a_model_without_the_person_class_gives_no_verdict():
    model = _Model([0, 0, 1, 1])
    model.names = {0: "car", 1: "truck"}
    assert camera_view.from_frames(model, [np.zeros((36, 64, 3), np.uint8)] * 20) is None
