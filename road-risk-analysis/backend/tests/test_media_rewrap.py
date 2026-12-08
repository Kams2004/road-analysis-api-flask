"""Recorder files (HEVC in ASF) are accepted and rewrapped as MP4 before processing."""
import subprocess
from pathlib import Path

import pytest

from app.modules.m07_ingestion import cloud_providers, job_service, media_rewrap, sftp_core
from app.modules.m07_ingestion.media_rewrap import ASF_HEADER, RewrapError, readable_video


def fake_ffmpeg(monkeypatch, fail_formats=(), calls=None):
    def run(cmd, **kw):
        if calls is not None:
            calls.append(cmd)
        fmt = cmd[cmd.index("-f") + 1]
        if fmt in fail_formats:
            return subprocess.CompletedProcess(cmd, 1, "", "line one\nCould not write header (incorrect codec parameters ?)\n")
        Path(cmd[-1]).write_bytes(b"\x00\x00\x00\x18ftypisom" + b"v" * 64)
        return subprocess.CompletedProcess(cmd, 0, "", "")
    monkeypatch.setattr(media_rewrap.subprocess, "run", run)


def test_asf_is_an_accepted_video_everywhere_videos_come_in():
    assert ".asf" in job_service.VIDEO_EXTS and ".asf" in cloud_providers.VIDEO_EXTS
    assert sftp_core.is_video_name("T120045000000.ASF") and sftp_core.video_mime("a.asf") == "video/x-ms-asf"
    assert cloud_providers.local_ext("T120045000000.asf") == ".asf"


def test_other_files_are_left_alone(tmp_path, monkeypatch):
    calls = []
    fake_ffmpeg(monkeypatch, calls=calls)
    mp4 = tmp_path / "a.mp4"
    mp4.write_bytes(b"\x00\x00\x00\x18ftypisom" + b"x" * 32)
    assert readable_video(str(mp4)) == str(mp4) and mp4.exists() and not calls
    assert readable_video(str(tmp_path / "missing.mp4")) == str(tmp_path / "missing.mp4")


def test_asf_is_rewrapped_by_content_whatever_its_name(tmp_path, monkeypatch):
    calls = []
    fake_ffmpeg(monkeypatch, calls=calls)
    # a drive import can store the recording under ".mp4": the content decides
    for name in ("T120045000000.asf", "abc123.mp4"):
        src = tmp_path / name
        src.write_bytes(ASF_HEADER + b"z" * 100)
        out = readable_video(str(src))
        assert out == str(tmp_path / f"{src.stem}.rewrap.mp4") and Path(out).exists() and not src.exists()
        # asked again after the original is gone (an attempt stopped before the job was saved): the copy
        assert readable_video(str(src)) == out
    cmd = calls[0]
    assert cmd[:1] == ["ffmpeg"] and cmd[cmd.index("-c") + 1] == "copy" and "-an" in cmd       # no re-encoding, no audio
    assert cmd[cmd.index("-map") + 1] == "0:v:0" and not list(tmp_path.glob("*.part"))


def test_a_codec_mp4_cannot_hold_goes_to_matroska_and_a_dead_file_says_why(tmp_path, monkeypatch):
    src = tmp_path / "old.asf"
    src.write_bytes(ASF_HEADER + b"z" * 100)
    fake_ffmpeg(monkeypatch, fail_formats=("mp4",))
    assert readable_video(str(src)) == str(tmp_path / "old.rewrap.mkv")

    src.write_bytes(ASF_HEADER + b"z" * 100)
    (tmp_path / "old.rewrap.mkv").unlink()
    fake_ffmpeg(monkeypatch, fail_formats=("mp4", "matroska"))
    with pytest.raises(RewrapError, match="Could not write header"):
        readable_video(str(src))
    assert src.exists() and not list(tmp_path.glob("*.part")) and not list(tmp_path.glob("*.rewrap.*"))

    def gone(cmd, **kw):
        raise FileNotFoundError("ffmpeg")
    monkeypatch.setattr(media_rewrap.subprocess, "run", gone)
    with pytest.raises(RewrapError, match="not installed"):
        readable_video(str(src))
