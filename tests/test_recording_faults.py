"""Recorders against the failures a real capture night produces."""

from __future__ import annotations

import io
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from simple_astro_cap.recording import abc as rec_abc
from simple_astro_cap.recording.mkv_recorder import MkvRecorder
from simple_astro_cap.recording.png_recorder import PngRecorder
from simple_astro_cap.recording.ser_recorder import SerRecorder

from .conftest import make_frame

SER_HEADER = 178


def test_reported_fps_is_the_capture_rate_not_diluted_by_finalisation(tmp_path, monkeypatch):
    clock = [100_000_000_000]
    monkeypatch.setattr("time.monotonic_ns", lambda: clock[0])
    monkeypatch.setattr("time.monotonic", lambda: clock[0] / 1e9)
    rec = PngRecorder()
    rec.start(tmp_path)
    for i in range(11):  # 10 fps for one second
        rec.on_frame(make_frame(i, mono_ns=clock[0] + i * 100_000_000))
    clock[0] += 1_000_000_000
    rec.stop()
    clock[0] += 30_000_000_000  # queue flush / remux finishes long before the GUI reads it
    assert rec.frames_written() == 11
    assert rec.actual_fps == pytest.approx(10.0, rel=0.05)


def test_low_disk_stop_fires_before_a_fast_recording_runs_the_disk_dry(tmp_path, monkeypatch):
    margin = 1024 * 1024
    monkeypatch.setattr(rec_abc, "MIN_FREE_BYTES", margin)
    frame_bytes = 64 * 64 * 2
    free = [margin + 64 * frame_bytes]
    monkeypatch.setattr(rec_abc.shutil, "disk_usage",
                        lambda path: SimpleNamespace(total=0, used=0, free=free[0]))
    rec = SerRecorder()
    rec.start(tmp_path / "fast.ser", width=64, height=64, bit_depth=16)
    original = rec._write_frame

    def write_and_consume(frame):
        original(frame)
        free[0] -= frame.data.nbytes

    rec._write_frame = write_and_consume
    # 400 frames arrive in far less than the 2 s between timed space checks.
    for i in range(400):
        rec.on_frame(make_frame(i, w=64, h=64, bits=16))
    assert rec.stop_reason == "disk_low"
    assert free[0] > 0, "recording ran the disk dry before the low-space stop fired"


@pytest.mark.parametrize("w,h,bits", [(16, 8, 16), (8, 4, 8), (4, 8, 16)])
def test_ser_refuses_a_frame_that_does_not_match_its_header(tmp_path, w, h, bits):
    path = tmp_path / "mismatch.ser"
    rec = SerRecorder()
    rec.start(path, width=8, height=4, bit_depth=16)
    rec.on_frame(make_frame(1, w=8, h=4, bits=16))
    rec.on_frame(make_frame(2, w=w, h=h, bits=bits))
    assert rec.stop_reason == "error"
    assert "8x4" in str(rec.error)
    assert rec.frames_written() == 1
    assert path.stat().st_size == SER_HEADER + 8 * 4 * 2 + 8  # one frame, one timestamp


def test_mkv_refuses_a_frame_that_does_not_match_its_stream(tmp_path):
    rec = MkvRecorder()
    rec._path = tmp_path / "mismatch.mkv"
    rec._part_path = tmp_path / "mismatch.part.mkv"
    rec._part_path.write_bytes(b"")
    rec._frame_geometry = (8, 4, 16)
    rec._proc = Mock(returncode=0)
    rec._proc.poll.return_value = 0
    rec._stderr = io.BytesIO()
    rec._begin()
    rec.on_frame(make_frame(1, w=16, h=8, bits=16))
    assert rec.stop_reason == "error"
    assert "8x4" in str(rec.error)
    assert rec.frames_written() == 0
