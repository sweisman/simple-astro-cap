"""Soak: 4K 16-bit frames from the simulator through each recorder.

    python -m pytest tests/test_stress.py -m stress -s

Writes about STRESS_GB (default 2; PNG a quarter of that) of frames per format
into the pytest temp directory, deletes them again, and prints what a first
hardware night would otherwise have to reveal: memory growth, leaked threads,
queue depth, lost frames, and how much a busy writer disturbs capture timing.
"""

from __future__ import annotations

import gc
import os
import shutil
import struct
import threading
import time
from pathlib import Path

import numpy as np
import pytest

from simple_astro_cap.camera.abc import ROI
from simple_astro_cap.camera.sim.backend import SimCamera
from simple_astro_cap.pipeline.simple import SimpleHarness
from simple_astro_cap.recording.mkv_recorder import MkvRecorder
from simple_astro_cap.recording.png_recorder import PngRecorder
from simple_astro_cap.recording.ser_recorder import SerRecorder

pytestmark = pytest.mark.stress

W, H = 3840, 2160
FRAME_BYTES = W * H * 2
BUDGET = int(float(os.environ.get("STRESS_GB", "2")) * 1024 ** 3)
MB = 1024 * 1024


class _Probe:
    """Inline consumer: when did the capture thread hand over each frame?"""

    def __init__(self) -> None:
        self.times: list[int] = []

    def on_frame(self, frame) -> None:
        self.times.append(frame.capture_mono_ns)


def _memory_mb(field: str) -> float:
    for line in Path("/proc/self/status").read_text().splitlines():
        if line.startswith(field + ":"):
            return int(line.split()[1]) / 1024
    return 0.0


def _intervals(times: list[int]) -> str:
    if len(times) < 3:
        return "n/a"
    ms = np.diff(np.array(times, dtype=np.int64)) / 1e6
    return f"{np.median(ms):.0f}/{np.percentile(ms, 99):.0f}/{ms.max():.0f}"


@pytest.mark.parametrize("fmt", ["SER", "MKV", "PNG"])
def test_soak_4k_16bit(tmp_path, fmt):
    wanted = max(8, (BUDGET // 4 if fmt == "PNG" else BUDGET) // FRAME_BYTES)
    cam = SimCamera()
    cam.set_connect_bit_depth(16)
    cam.set_connect_roi(ROI(0, 0, W, H))
    cam.connect("SIM-001")
    cam.set_exposure(20_000.0)
    harness = SimpleHarness(cam)
    probe = _Probe()
    harness.add_consumer(probe)
    threads_before = threading.active_count()
    rss_before = _memory_mb("VmRSS")
    rec = {"SER": SerRecorder, "MKV": MkvRecorder, "PNG": PngRecorder}[fmt]()
    target = tmp_path / "frames" if fmt == "PNG" else tmp_path / f"soak.{fmt.lower()}"
    harness.start()
    try:
        time.sleep(3)  # capture alone, as the baseline for timing
        mark = len(probe.times)
        started = time.monotonic()
        rec.start(target, width=W, height=H, bit_depth=16, max_frames=wanted)
        harness.add_consumer(rec, queued=True)
        while rec.is_recording() and time.monotonic() - started < 900:
            time.sleep(0.2)
        recording_times = probe.times[mark:]
        harness.remove_consumer(rec)
        harness.drain(timeout=120)
        rec.stop()
        elapsed = time.monotonic() - started
    finally:
        stopped = harness.stop()
        cam.disconnect()
    try:
        files = [f for f in tmp_path.rglob("*") if f.is_file()]
        out_bytes = sum(f.stat().st_size for f in files)
        written = rec.frames_written()
        gc.collect()
        rss_after = _memory_mb("VmRSS")
        print(f"\n[{fmt}] wrote {written}/{wanted} frames, {out_bytes / MB:.0f} MB in "
              f"{elapsed:.1f} s ({written * FRAME_BYTES / MB / elapsed:.0f} MB/s raw); "
              f"captured meanwhile {len(recording_times)}; queue overflows "
              f"{harness.queue_overflows}, peak {harness.queue_peak_bytes / MB:.0f} MB; "
              f"capture interval ms median/p99/max idle {_intervals(probe.times[:mark])} "
              f"-> recording {_intervals(recording_times)}; RSS {rss_before:.0f} -> "
              f"{rss_after:.0f} MB (process peak {_memory_mb('VmHWM'):.0f}); threads "
              f"{threads_before} -> {threading.active_count()}")
        assert rec.error is None
        assert stopped
        assert written == wanted
        assert threading.active_count() <= threads_before
        assert rss_after - rss_before < 600, "frames are being kept alive somewhere"
        if fmt == "SER":
            data_end = 178 + written * FRAME_BYTES
            assert out_bytes == data_end + written * 8
            with open(target, "rb") as f:
                f.seek(38)
                assert struct.unpack("<I", f.read(4))[0] == written
        elif fmt == "MKV":
            assert [f.name for f in files if f.suffix == ".mkv"] == ["soak.mkv"]
        else:
            assert len([f for f in files if f.suffix == ".png"]) == written
    finally:
        shutil.rmtree(tmp_path, ignore_errors=True)
