"""
Camera view — is this video a view of the road at all?

A recorder has several cameras: the one looking at the road, and one looking at the driver or
at the cabin. A file of the inside camera can arrive by mistake (wrong channel exported, wrong
folder; the file name does not tell them apart): the detectors then "find" potholes and signs
on a face, a seat belt, a seat. `judge()` recognises such a video before it is analysed, so the
job stops there and stores nothing.

What tells an inside view from a road view, on frames spread over the whole video:

  close person   a person box of the stock COCO detector (the `vehicles` model) at least
                 `min_height` of the frame high and `min_area` of it large, read with a confidence
                 of `min_conf` or more — someone sitting in front of the camera. On the road, a
                 pedestrian that large is one standing against the windscreen; a jacket or a bag
                 left on the dashboard is also read as a "person", with a lower confidence
                 (≤ 0.70 on the videos measured, against 0.85–0.91 for a driver);
  same place     the driver stays in the seat: the close-person boxes of the video overlap one
                 common box (IoU ≥ `anchor_iou` with the median box). People met on the road are
                 each somewhere else in the picture;
  most of it     in at least `min_share` of the frames looked at, minutes apart. The seat may be
                 empty for a part of the video (driver out during a stop);
  a face         in at least `min_face_share` of the frames, a face is found in that person's box
                 (OpenCV's frontal and profile face cascades) — the second, independent sign that
                 keeps a road video with something person-like stuck in front of the lens from
                 being refused.

Measured on 16 videos of the production queue of 2026-12-09 (40 frames each): the two inside views
0.55 and 0.88 of the frames, a face found in 0.55 and 0.80; the 14 road views 0.00–0.05 and no
face, three of them with clothes on the dashboard read as a person in up to 0.78 of the frames when
any confidence from 0.4 is taken.

Not recognised (the video is then analysed as before): an inside view where nobody faces the camera
for most of the video (vehicle parked and empty), or whose driver's face is never found (seen from
behind). `judge()` is pure (people in, verdict out); `close_people()` runs the detectors.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Optional, Sequence

import cv2
import numpy as np

logger = logging.getLogger(__name__)

MIN_FRAMES = 12               # fewer frames looked at: no verdict
PERSON = "person"
READ_CONF = 0.4               # person boxes read from the detector (the rule asks for `min_conf`)

Box = tuple[float, float, float, float]      # x1, y1, x2, y2 as shares of the frame (0–1)


@dataclass(frozen=True)
class Person:
    box: Box
    conf: float = 1.0
    face: bool = False         # a face was found in the box


@dataclass
class ViewVerdict:
    inside: bool               # the camera looks at the driver / the cabin, not at the road
    frames: int                # frames looked at
    person_frames: int         # frames with a close person
    anchored_frames: int       # … at the common place
    face_frames: int           # … with a face found
    share: float               # anchored_frames / frames
    face_share: float          # face_frames / frames
    anchor: Optional[Box] = None

    def details(self) -> dict:
        """What is kept in the job's history."""
        out = {"frames": self.frames, "close_person_frames": self.person_frames,
               "same_place_frames": self.anchored_frames, "face_frames": self.face_frames,
               "share": self.share, "face_share": self.face_share}
        if self.anchor:
            out["place"] = [round(v, 3) for v in self.anchor]
        return out


def _iou(a: Box, b: Box) -> float:
    w = min(a[2], b[2]) - max(a[0], b[0])
    h = min(a[3], b[3]) - max(a[1], b[1])
    if w <= 0 or h <= 0:
        return 0.0
    inter = w * h
    return inter / ((a[2] - a[0]) * (a[3] - a[1]) + (b[2] - b[0]) * (b[3] - b[1]) - inter)


def _area(box: Box) -> float:
    return (box[2] - box[0]) * (box[3] - box[1])


def is_close(box: Box, min_height: float = 0.40, min_area: float = 0.07) -> bool:
    return box[3] - box[1] >= min_height and _area(box) >= min_area


def judge(frames: Sequence[Sequence[Person]], *, min_share: float = 0.35, min_face_share: float = 0.10,
          min_conf: float = 0.75, min_height: float = 0.40, min_area: float = 0.07, anchor_iou: float = 0.25,
          min_frames: int = MIN_FRAMES) -> Optional[ViewVerdict]:
    """Verdict from the people of each frame looked at (one list per frame), or None when too
    few frames were looked at."""
    n = len(frames)
    if n < min_frames:
        return None
    # The largest close person of each frame (None: nobody close).
    close: list[Optional[Person]] = []
    for people in frames:
        big = [p for p in people if p.conf >= min_conf and is_close(p.box, min_height, min_area)]
        close.append(max(big, key=lambda p: _area(p.box)) if big else None)
    seen = [p for p in close if p is not None]
    if not seen:
        return ViewVerdict(False, n, 0, 0, 0, 0.0, 0.0)
    anchor: Box = tuple(float(v) for v in np.median(np.array([p.box for p in seen]), axis=0))   # type: ignore[assignment]
    anchored = [p for p in seen if _iou(p.box, anchor) >= anchor_iou]
    faces = sum(1 for p in anchored if p.face)
    share, face_share = round(len(anchored) / n, 3), round(faces / n, 3)
    return ViewVerdict(share >= min_share and face_share >= min_face_share, n, len(seen), len(anchored), faces,
                       share, face_share, anchor)


def person_class_ids(model) -> list[int]:
    names = getattr(model, "names", None) or {}
    items = names.items() if isinstance(names, dict) else enumerate(names)
    return [int(i) for i, name in items if str(name).lower() == PERSON]


_cascades: Optional[list] = None


def _face_cascades() -> list:
    """OpenCV's frontal and profile face cascades (files shipped with the cv2 package). Empty when
    this OpenCV has none — the 5.x packages dropped them from the main module (the image runs 4.11)."""
    global _cascades
    if _cascades is None:
        found = []
        make = getattr(cv2, "CascadeClassifier", None)
        folder = getattr(getattr(cv2, "data", None), "haarcascades", None)
        if make is not None and folder:
            for name in ("haarcascade_frontalface_default.xml", "haarcascade_profileface.xml"):
                c = make(folder + name)
                if not c.empty():
                    found.append(c)
        _cascades = found
    return _cascades


def has_face(frame: np.ndarray, box: Sequence[float]) -> bool:
    """A face in the person box (pixels): frontal, or in profile turned either way."""
    h, w = frame.shape[:2]
    x1, y1, x2, y2 = (int(max(0, v)) for v in box)
    crop = frame[y1:min(y2, h), x1:min(x2, w)]
    if crop.size == 0 or min(crop.shape[:2]) < 40:
        return False
    grey = crop if crop.ndim == 2 else cv2.cvtColor(crop, cv2.COLOR_BGR2GRAY)
    scale = 360 / grey.shape[0]
    if scale < 1:                                      # a person box is searched at 360 px high at most
        grey = cv2.resize(grey, (max(1, round(grey.shape[1] * scale)), 360), interpolation=cv2.INTER_AREA)
    grey = cv2.equalizeHist(grey)
    smallest = max(24, int(grey.shape[0] * 0.15))      # a face is at least 15 % of the person's height
    cascades = _face_cascades()
    for i, cascade in enumerate(cascades):
        views = (grey,) if i == 0 else (grey, cv2.flip(grey, 1))     # the profile cascade knows one side
        for view in views:
            if len(cascade.detectMultiScale(view, 1.1, 5, minSize=(smallest, smallest))):
                return True
    return False


def close_people(model, frames: Sequence[np.ndarray], *, imgsz: int = 640, batch: int = 8,
                 min_height: float = 0.40, min_area: float = 0.07) -> Optional[list[list[Person]]]:
    """The people of every frame (normalised boxes, confidence, face found for the close ones), from
    the COCO detector and the face cascades. None when the model has no `person` class (a fine-tuned
    vehicles model) or the face cascades are missing: no verdict then."""
    ids = person_class_ids(model)
    if not ids or not _face_cascades():
        logger.warning("Camera view not checked: %s", "the vehicles model has no person class" if not ids
                       else "OpenCV's face cascades are missing")
        return None
    out: list[list[Person]] = []
    frames = [f for f in frames if f is not None and f.size]
    for i in range(0, len(frames), batch):
        chunk = list(frames[i:i + batch])
        for frame, res in zip(chunk, model.predict(chunk, classes=ids, conf=READ_CONF, imgsz=imgsz, verbose=False)):
            h, w = frame.shape[:2]
            people = []
            if res.boxes is not None:
                for (x1, y1, x2, y2), conf in zip(res.boxes.xyxy.tolist(), res.boxes.conf.tolist()):
                    box = (x1 / w, y1 / h, x2 / w, y2 / h)
                    face = is_close(box, min_height, min_area) and has_face(frame, (x1, y1, x2, y2))
                    people.append(Person(box, float(conf), face))
            out.append(people)
    return out


def from_frames(model, frames: Sequence[np.ndarray], **kw) -> Optional[ViewVerdict]:
    people = close_people(model, frames)
    return None if people is None else judge(people, **kw)


if __name__ == "__main__":       # pragma: no cover - manual check on a video
    import sys

    from ultralytics import YOLO

    from app.modules.m05_ai_detection import cabin_mask

    video, weights = sys.argv[1], sys.argv[2]
    import cv2
    total = int(cv2.VideoCapture(video).get(cv2.CAP_PROP_FRAME_COUNT))
    verdict = from_frames(YOLO(weights), cabin_mask.sample_frames(video, total, 40))
    print("no verdict" if verdict is None else ("INSIDE view" if verdict.inside else "road view"), verdict)
