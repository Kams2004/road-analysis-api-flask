"""
Cabin mask — the parts of the frame that belong to the recording vehicle itself
(dashboard, bonnet, wiper at rest, ornaments hanging on the windscreen, stickers,
pillars), found per video so that no detection is taken on them — plus
`on_vehicle()`: a pothole / speed-bump box standing on another vehicle.

A dashcam is fixed to the vehicle: while the vehicle drives, the road, the
roadside and the sky change from one moment to the next, the cabin does not.
`build()` compares frames spread over the whole video (minutes apart) after a
per-frame brightness / contrast normalisation (auto-exposure, tunnels, dusk):

  static     pixel within `tol_z` of its median value in ≥ `static_share` of
             the frames;
  textured   an edge present at the same place in most frames (the median of
             the per-frame gradients is high) — an ornament, a dashboard edge,
             a sticker; a uniform overcast sky has no such edge and is never
             masked (traffic signs are seen against it);
  attached   a static area connected to the bottom border in the lower half
             of the frame (bonnet / dashboard, often uniform).

mask = static ∧ (textured ∨ attached), plus the smooth static inside of an
outlined object (≤ `fill_max` of the frame: a shiny ornament, a sticker), cleaned
(closing, opening, small parts dropped, slight dilation). An ornament swinging
with the vibrations is only partly caught. A mask covering more than `max_coverage` of the frame
means the vehicle barely moved during the video (traffic jam, parked) — no
mask then rather than a wrong one.

Pure numpy + OpenCV; `sample_frames()` reads the frames, the processor calls
`covers()` for every box. Run on a video to see the mask:

    python -m app.modules.m05_ai_detection.cabin_mask VIDEO.mp4 OUT.png
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Optional, Sequence

import cv2
import numpy as np

WORK_W = 192                  # analysis width (px); the mask is mapped back to any frame size


@dataclass
class CabinMask:
    mask: np.ndarray          # bool, (h, w) at WORK_W
    coverage: float           # share of the frame masked
    frames: int               # frames compared

    def covers(self, box: Sequence[float], frame_w: int, frame_h: int, min_overlap: float = 0.5) -> bool:
        """True when at least `min_overlap` of the box area lies on the cabin."""
        h, w = self.mask.shape
        x1, y1, x2, y2 = box
        sx, sy = w / max(frame_w, 1), h / max(frame_h, 1)
        a, b = int(np.clip(np.floor(x1 * sx), 0, w - 1)), int(np.clip(np.ceil(x2 * sx), 1, w))
        c, d = int(np.clip(np.floor(y1 * sy), 0, h - 1)), int(np.clip(np.ceil(y2 * sy), 1, h))
        if b <= a or d <= c:
            return False
        return float(self.mask[c:d, a:b].mean()) >= min_overlap

    def overlay(self, frame: np.ndarray) -> np.ndarray:
        """The frame with the mask shaded in magenta (debug / review)."""
        m = cv2.resize(self.mask.astype(np.uint8), (frame.shape[1], frame.shape[0]),
                       interpolation=cv2.INTER_NEAREST).astype(bool)
        out = frame.copy()
        out[m] = (0.45 * out[m] + 0.55 * np.array([255, 0, 255])).astype(np.uint8)
        return out


def _prep(frame: np.ndarray) -> np.ndarray:
    """Grey, WORK_W wide, zero mean / unit variance (auto-exposure removed)."""
    g = frame if frame.ndim == 2 else cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
    h = max(1, round(g.shape[0] * WORK_W / g.shape[1]))
    g = cv2.resize(g, (WORK_W, h), interpolation=cv2.INTER_AREA).astype(np.float32)
    g = cv2.GaussianBlur(g, (3, 3), 0)
    return (g - g.mean()) / (g.std() + 1e-6)


def _grad(z: np.ndarray) -> np.ndarray:
    gx = cv2.Sobel(z, cv2.CV_32F, 1, 0, ksize=3)
    gy = cv2.Sobel(z, cv2.CV_32F, 0, 1, ksize=3)
    return np.sqrt(gx * gx + gy * gy)


def build(frames: Sequence[np.ndarray], *, tol_z: float = 0.35, static_share: float = 0.85,
          edge_z: float = 0.9, max_coverage: float = 0.40, min_part: float = 0.002, fill_max: float = 0.06,
          min_frames: int = 12) -> Optional[CabinMask]:
    """Cabin mask from frames spread over a video, or None when it cannot be trusted
    (too few frames, or the vehicle hardly moved)."""
    zs = [_prep(f) for f in frames if f is not None and f.size]
    if len(zs) < min_frames:
        return None
    shape = zs[0].shape
    zs = [z for z in zs if z.shape == shape]          # resolution change mid-file: keep the main one
    if len(zs) < min_frames:
        return None
    stack = np.stack(zs)                                  # (n, h, w)
    med = np.median(stack, axis=0)
    static = (np.abs(stack - med) < tol_z).mean(axis=0) >= static_share
    edges = np.median(np.stack([_grad(z) for z in zs]), axis=0) > edge_z
    textured = cv2.dilate(edges.astype(np.uint8), np.ones((5, 5), np.uint8)).astype(bool)

    h, w = shape
    # Bonnet / dashboard: per column, the static pixels below the bonnet line — the highest edge of
    # the lower band that sits at the same place in every frame. A road has no such fixed edge
    # (markings and texture move), so a smooth tarmac strip is never taken for the bonnet.
    attached = np.zeros(shape, bool)
    band = int(h * 0.55)
    for c in range(w):
        rows = np.nonzero(edges[band:, c])[0]
        if rows.size:
            attached[band + rows.min():, c] = True
    attached &= static

    mask = (static & (textured | attached)).astype(np.uint8)
    # Smooth inside of an object whose outline was found (a shiny red ornament, a plain sticker):
    # static areas touching the mask and no larger than `fill_max` of the frame — the sky or a
    # tarmac strip are far larger and stay out.
    rest = (static & ~mask.astype(bool)).astype(np.uint8)
    n, labels, stats, _ = cv2.connectedComponentsWithStats(rest, connectivity=4)
    near = cv2.dilate(mask, np.ones((3, 3), np.uint8)).astype(bool)
    for i in range(1, n):
        if stats[i, cv2.CC_STAT_AREA] <= fill_max * h * w:
            part = labels == i
            if (part & near).any():
                mask[part] = 1
    mask = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, np.ones((5, 5), np.uint8))
    mask = cv2.morphologyEx(mask, cv2.MORPH_OPEN, np.ones((3, 3), np.uint8))
    n, labels, stats, _ = cv2.connectedComponentsWithStats(mask, connectivity=8)
    keep = np.zeros(shape, np.uint8)
    for i in range(1, n):
        if stats[i, cv2.CC_STAT_AREA] >= min_part * h * w:
            keep[labels == i] = 1
    keep = cv2.dilate(keep, np.ones((3, 3), np.uint8)).astype(bool)
    coverage = float(keep.mean())
    if coverage > max_coverage:
        return None
    return CabinMask(keep, round(coverage, 4), len(zs))


def on_vehicle(box: Sequence[float], vehicles: Sequence[Sequence[float]]) -> bool:
    """Bottom-centre of the box inside a vehicle box of the same frame, the vehicle's lowest 15 %
    excluded (the road under its wheels stays) — a "pothole" on the back of a lorry ahead, on a car
    being overtaken, in traffic."""
    x1, y1, x2, y2 = box
    cx = (x1 + x2) / 2
    return any(vx1 <= cx <= vx2 and vy1 <= y2 <= vy1 + 0.85 * (vy2 - vy1) for vx1, vy1, vx2, vy2 in vehicles)


def sample_frames(path: str, total: int, n: int = 40) -> list[np.ndarray]:
    """`n` frames evenly spread over 5–95 % of a video file (own capture: the caller's
    reader position is untouched). Empty for streams / single images."""
    if total < n * 2:
        return []
    cap = cv2.VideoCapture(path)
    out: list[np.ndarray] = []
    try:
        for pos in np.linspace(total * 0.05, total * 0.95, n).astype(int):
            cap.set(cv2.CAP_PROP_POS_FRAMES, int(pos))
            ok, frame = cap.read()
            if ok and frame is not None:
                out.append(frame)
    finally:
        cap.release()
    return out


def from_video(path: str, n: int = 40, **kw) -> Optional[CabinMask]:
    cap = cv2.VideoCapture(path)
    total = int(cap.get(cv2.CAP_PROP_FRAME_COUNT)) or 0
    cap.release()
    return build(sample_frames(path, total, n), **kw)


if __name__ == "__main__":       # pragma: no cover - manual check on a video
    import sys

    video, out_png = sys.argv[1], sys.argv[2]
    frames = sample_frames(video, int(cv2.VideoCapture(video).get(cv2.CAP_PROP_FRAME_COUNT)), 40)
    m = build(frames)
    if m is None:
        print("no reliable cabin mask (too few frames, or the vehicle hardly moved)")
        sys.exit(1)
    print(f"coverage {m.coverage:.1%} from {m.frames} frames")
    cv2.imwrite(out_png, m.overlay(frames[len(frames) // 2]))
