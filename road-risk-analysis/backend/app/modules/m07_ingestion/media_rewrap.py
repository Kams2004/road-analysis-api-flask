"""
Videos the processor cannot open as they are, made readable without touching the picture.

Some recorders (BESAFE MDVR) write HEVC video in a Microsoft ASF container (`.asf`). The video
library of the processor (OpenCV with its own FFmpeg) does not recognise that pairing — "could not
find decoder" — while the `ffmpeg` tool of the image reads it. `readable_video` rewraps such a file
as MP4: the video stream is copied bit for bit (no re-encoding, a fraction of a second per 100 MB),
the audio and the recorder's private data stream are left out. Any other file is returned as is.

The file is recognised by its content, not its name: a drive import may store it under another
extension (cloud_providers.local_ext).
"""
from __future__ import annotations

import logging
import os
import subprocess
from pathlib import Path

logger = logging.getLogger(__name__)

ASF_HEADER = bytes.fromhex("3026b2758e66cf11a6d900aa0062ce6c")     # ASF Header Object GUID: the first 16 bytes
SUFFIX = ".rewrap"                                                  # <name>.rewrap.mp4 next to the original
TIMEOUT_S = 1800
# MP4 first; Matroska for a codec MP4 cannot hold (old Windows Media video) — OpenCV reads both.
TARGETS = ((".mp4", ["-movflags", "+faststart"]), (".mkv", []))


class RewrapError(Exception):
    """The file is of a kind that needs rewrapping and it could not be done."""


def is_asf(path: str) -> bool:
    try:
        with open(path, "rb") as fh:
            return fh.read(16) == ASF_HEADER
    except OSError:
        return False


def _rewrapped(path: Path) -> list[Path]:
    return [path.with_name(f"{path.stem}{SUFFIX}{ext}") for ext, _ in TARGETS]


def readable_video(path: str) -> str:
    """The path of a file the processor can open: `path` itself, or its rewrapped copy (the
    original is then deleted). When `path` is gone and its rewrapped copy is there (an earlier
    attempt stopped before the job was saved), that copy. Raises RewrapError."""
    p = Path(path)
    if not p.exists():
        return next((str(o) for o in _rewrapped(p) if o.exists() and o.stat().st_size > 0), path)
    if not is_asf(path):
        return path
    last = ""
    for (ext, flags), out in zip(TARGETS, _rewrapped(p)):
        tmp = out.with_name(out.name + ".part")
        cmd = ["ffmpeg", "-v", "error", "-nostdin", "-y", "-i", str(p), "-map", "0:v:0", "-c", "copy", "-an",
               *flags, "-f", "mp4" if ext == ".mp4" else "matroska", str(tmp)]
        try:
            done = subprocess.run(cmd, capture_output=True, text=True, timeout=TIMEOUT_S)
        except FileNotFoundError:
            raise RewrapError("This video is an ASF recording and the ffmpeg tool needed to read it is not installed")
        except subprocess.TimeoutExpired:
            tmp.unlink(missing_ok=True)
            raise RewrapError("This ASF recording took too long to convert")
        if done.returncode == 0 and tmp.exists() and tmp.stat().st_size > 0:
            os.replace(tmp, out)
            size = p.stat().st_size
            p.unlink(missing_ok=True)
            logger.info("[REWRAP] %s (%.0f MB, ASF) → %s", p.name, size / 1e6, out.name)
            return str(out)
        last = (done.stderr or "").strip().splitlines()[-1:] or [""]
        last = last[0][:200]
        tmp.unlink(missing_ok=True)
    raise RewrapError(f"This ASF recording could not be converted for processing ({last or 'no video stream'})")
