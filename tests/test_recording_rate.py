"""Recorders at their edges: a disk that fills mid-frame, a long rate-limited run."""

from __future__ import annotations

import resource
import struct

import pytest

from simple_astro_cap.recording.ser_recorder import SerRecorder
from simple_astro_cap.util.units import ExposureUnit

from .conftest import BASE_UTC_NS, make_frame

SER_HEADER = 178


def test_ser_keeps_its_complete_frames_when_the_disk_fills_mid_frame(tmp_path):
    """RLIMIT_FSIZE stands in for ENOSPC: the write stops part-way through frame 3."""
    w, h = 512, 384
    frame_bytes = w * h * 2
    path = tmp_path / "full.ser"
    rec = SerRecorder()
    rec.start(path, width=w, height=h, bit_depth=16)
    soft, hard = resource.getrlimit(resource.RLIMIT_FSIZE)
    resource.setrlimit(resource.RLIMIT_FSIZE,
                       (SER_HEADER + 2 * frame_bytes + frame_bytes // 2, hard))
    try:
        for i in range(4):
            rec.on_frame(make_frame(i + 1, w=w, h=h, bits=16, mono_ns=i * 10_000_000,
                                    utc_ns=BASE_UTC_NS + i * 10_000_000))
    finally:
        resource.setrlimit(resource.RLIMIT_FSIZE, (soft, hard))
    assert isinstance(rec.error, OSError)
    assert not rec.is_recording()
    data = path.read_bytes()
    assert struct.unpack_from("<I", data, 38)[0] == 2, "header frame count"
    assert len(data) == SER_HEADER + 2 * frame_bytes + 2 * 8


@pytest.mark.parametrize("camera_fps,expected", [(30, 100), (10, 100)])
def test_fps_limit_holds_its_rate_over_a_long_recording(tmp_path, camera_fps, expected):
    """10 s limited to 10 fps, from a camera whose frame times jitter by 0.5 ms."""
    rec = SerRecorder()
    rec.start(tmp_path / "gated.ser", width=8, height=4, bit_depth=16, target_fps=10.0)
    period = 1_000_000_000 / camera_fps
    for i in range(camera_fps * 10):
        jitter = ((i * 7919) % 1000 - 500) * 1000
        rec.on_frame(make_frame(i + 1, mono_ns=10**9 + round(i * period) + jitter))
    rec.stop()
    assert rec.frames_written() == pytest.approx(expected, abs=2)


def test_unit_conversion_does_not_leak_binary_rounding():
    """2.01 ms is 2010 us, not 2009.9999999999998 (which backends truncate to 2009)."""
    for hundredths in range(1, 100_001):
        ms = hundredths / 100
        assert ExposureUnit.MILLISECONDS.to_us(ms) == hundredths * 10, ms
    assert ExposureUnit.SECONDS.to_us(1.1) == 1_100_000
    assert ExposureUnit.MICROSECONDS.to_us(990.0) == 990.0
