"""What is left standing when the camera, the disk or the process itself fails."""

from __future__ import annotations

import collections
import json
import shutil
import struct
import subprocess
import threading
import time
from unittest.mock import Mock

import numpy as np
import pytest

from simple_astro_cap.camera import multi as multi_module
from simple_astro_cap.camera.abc import Frame, ParamRange
from simple_astro_cap.camera.multi import CameraBusyError, MultiCamera
from simple_astro_cap.pipeline import auto_exposure, simple
from simple_astro_cap.pipeline.auto_exposure import SoftwareAutoExposure
from simple_astro_cap.pipeline.simple import SimpleHarness
from simple_astro_cap.recording import ser_recorder
from simple_astro_cap.recording.abc import utc_iso
from simple_astro_cap.recording.mkv_recorder import MkvRecorder
from simple_astro_cap.recording.ser_recorder import SerRecorder

from .conftest import BASE_UTC_NS, make_frame

needs_mkv_tools = pytest.mark.skipif(
    not (shutil.which("ffmpeg") and shutil.which("ffprobe") and shutil.which("mkvmerge")),
    reason="needs ffmpeg, ffprobe and mkvmerge",
)


class _Feed:
    """A camera that hands over the frames a test gives it, then nothing."""

    def __init__(self, frames=()):
        self.frames = collections.deque(frames)
        self.hang = threading.Event()  # set: the next poll never returns
        self.release = threading.Event()

    def start_live(self):
        pass

    def stop_live(self):
        pass

    def get_live_frame(self, timeout_ms=500):
        if self.hang.is_set():
            self.release.wait(30)
            return None
        if self.frames:
            return self.frames.popleft()
        time.sleep(0.002)
        return None


class _Consumer:
    def __init__(self, delay=0.0):
        self.delay = delay
        self.count = 0
        self.block = threading.Event()
        self.block.set()

    def on_frame(self, frame):
        self.block.wait(30)
        time.sleep(self.delay)
        self.count += 1


def _until(predicate, timeout=3.0):
    deadline = time.monotonic() + timeout
    while not predicate() and time.monotonic() < deadline:
        time.sleep(0.005)
    assert predicate()


# --- stopping a recording whose writer is behind ---

def test_drain_gives_a_slow_writer_as_long_as_it_keeps_delivering():
    feed = _Feed(make_frame(i) for i in range(1, 11))
    slow = _Consumer(delay=0.03)
    harness = SimpleHarness(feed)
    harness.add_consumer(slow, queued=True)
    harness.start()
    try:
        _until(lambda: not feed.frames)
        # 0.3 s of work with a 0.1 s limit: the limit is on silence, not on work.
        assert harness.drain(timeout=0.1) == 0
        assert slow.count == 10
    finally:
        assert harness.stop()


def test_drain_gives_up_on_a_writer_that_has_stopped_delivering():
    feed = _Feed(make_frame(i) for i in range(1, 4))
    stuck = _Consumer()
    stuck.block.clear()
    harness = SimpleHarness(feed)
    harness.add_consumer(stuck, queued=True)
    harness.start()
    try:
        _until(lambda: not feed.frames)
        started = time.monotonic()
        assert harness.drain(timeout=0.1) == 3
        assert time.monotonic() - started < 1.0
    finally:
        stuck.block.set()
        assert harness.stop()


# --- a camera that goes silent or hangs ---

def test_harness_reports_how_long_the_camera_has_been_silent():
    feed = _Feed([make_frame(1)])
    harness = SimpleHarness(feed)
    assert harness.seconds_since_frame() is None
    harness.start()
    try:
        time.sleep(0.15)
        assert 0.1 < harness.seconds_since_frame() < 1.0
        feed.frames.append(make_frame(2))
        _until(lambda: harness.seconds_since_frame() < 0.1)
    finally:
        assert harness.stop()
    assert harness.seconds_since_frame() is None


def test_a_second_stop_does_not_wait_out_a_hung_capture_thread_again(monkeypatch):
    monkeypatch.setattr(simple, "_JOIN_WARN_S", 0.1)
    monkeypatch.setattr(simple, "_JOIN_GIVE_UP_S", 0.6)
    feed = _Feed()
    feed.hang.set()
    harness = SimpleHarness(feed)
    harness.start()
    started = time.monotonic()
    assert harness.stop() is False
    assert time.monotonic() - started >= 0.5
    started = time.monotonic()
    assert harness.stop() is False
    assert time.monotonic() - started < 0.4
    feed.release.set()
    _until(lambda: harness.stop())


def test_bit_depth_and_region_chosen_after_a_disconnect_apply_to_the_next_connect():
    """Seen on a QHY5III585M: Disconnect, choose Full and 8-bit, Connect gave the
    previous session's 1920x1080 16-bit while the status bar showed the new choice.
    Nothing was active after the disconnect, so the choices went nowhere."""
    from simple_astro_cap.camera.abc import ROI

    cam = MultiCamera()
    backend = Mock()
    cam._camera_map["cam-1"] = backend
    cam.pre_open("cam-1")
    cam.set_connect_bit_depth(16)
    cam.set_connect_roi(ROI(0, 0, 1920, 1080))
    cam.connect("cam-1")
    cam.disconnect()
    backend.reset_mock()

    cam.set_connect_bit_depth(8)
    cam.set_connect_roi(ROI(0, 0, 3856, 2180))
    cam.connect("cam-1")
    backend.set_connect_bit_depth.assert_called_once_with(8)
    backend.set_connect_roi.assert_called_once_with(ROI(0, 0, 3856, 2180))
    order = [call[0] for call in backend.method_calls]
    assert order.index("set_connect_bit_depth") < order.index("connect")
    assert order.index("set_connect_roi") < order.index("connect")


def test_a_hung_sdk_call_makes_gui_calls_fail_instead_of_freezing(monkeypatch):
    monkeypatch.setattr(MultiCamera, "_try_add_backend", lambda self, name, factory: None)
    monkeypatch.setattr(multi_module, "_CALL_TIMEOUT_S", 0.1)
    cam = MultiCamera()
    entered, release = threading.Event(), threading.Event()
    backend = Mock()

    def hung(timeout_ms=0):
        entered.set()
        release.wait(30)

    backend.get_live_frame.side_effect = hung
    backend.get_sensor_temperature.return_value = 21.0
    cam._active = backend
    worker = threading.Thread(target=cam.get_live_frame, daemon=True)
    worker.start()
    assert entered.wait(1)
    try:
        started = time.monotonic()
        with pytest.raises(CameraBusyError):
            cam.get_sensor_temperature()  # a status poll barely waits at all
        assert time.monotonic() - started < 0.08
        with pytest.raises(CameraBusyError):
            cam.set_gain(5.0)  # a user action waits out the timeout, once
        # Known to be unresponsive now: later calls must not queue up behind it.
        started = time.monotonic()
        with pytest.raises(CameraBusyError):
            cam.set_exposure(1000.0)
        assert time.monotonic() - started < 0.05
        backend.set_gain.assert_not_called()
        backend.set_exposure.assert_not_called()
    finally:
        release.set()
        worker.join(2)
    assert cam.get_sensor_temperature() == 21.0


# --- software auto-exposure ---

class _ExposureCamera:
    def __init__(self, exposure_us):
        self.exposure_us = exposure_us

    def get_exposure(self):
        return self.exposure_us

    def set_exposure(self, microseconds):
        self.exposure_us = microseconds

    def get_param_range(self, param):
        return ParamRange(min_val=1.0, max_val=3.6e9, step=1.0)


def _flat(value: int) -> Frame:
    return Frame(data=np.full((4, 8), value, np.uint16), width=8, height=4, bit_depth=16,
                 capture_mono_ns=0, capture_utc_ns=0, sequence=1)


def _evaluate(ae: SoftwareAutoExposure, frame: Frame) -> None:
    ae._last_eval = 0.0
    ae.on_frame(frame)


def test_auto_exposure_moves_at_most_one_stop_per_step():
    cam = _ExposureCamera(20_000.0)
    ae = SoftwareAutoExposure(cam)
    _evaluate(ae, _flat(0))  # one black frame (a passing cloud, a slewing mount)
    assert cam.exposure_us == pytest.approx(40_000.0)
    _evaluate(ae, _flat(65535))
    assert 20_000.0 <= cam.exposure_us < 40_000.0


def test_auto_exposure_stops_at_a_ceiling_that_keeps_live_view_alive():
    cam = _ExposureCamera(20_000.0)
    ae = SoftwareAutoExposure(cam)
    for _ in range(40):
        _evaluate(ae, _flat(0))
    assert cam.exposure_us == auto_exposure.MAX_EXPOSURE_US


# --- what a killed process leaves on disk ---

def test_ser_is_readable_and_keeps_its_timestamps_if_the_process_dies(tmp_path, monkeypatch):
    monkeypatch.setattr(ser_recorder, "_CHECKPOINT_INTERVAL_S", 0.0)
    path = tmp_path / "crash.ser"
    rec = SerRecorder()
    rec.start(path, width=8, height=4, bit_depth=16)
    for i in range(3):
        rec.on_frame(make_frame(i + 1, mono_ns=i * 10_000_000,
                                utc_ns=BASE_UTC_NS + i * 10_000_000))
    # No stop(): this is what kill -9 leaves behind.
    data = path.read_bytes()
    assert struct.unpack_from("<I", data, 38)[0] == 3
    assert len(data) == 178 + 3 * 64
    sidecar = rec.partial_timestamps_path
    ticks = [int(line) for line in sidecar.read_text().splitlines()
             if not line.startswith("#")]
    assert len(ticks) == 3

    rec.stop()
    data = path.read_bytes()
    assert list(struct.unpack_from("<3q", data, 178 + 3 * 64)) == ticks
    assert not sidecar.exists(), "the trailer holds them once the file is complete"


@needs_mkv_tools
def test_mkv_capture_times_are_on_disk_while_recording_and_exact_afterwards(tmp_path):
    offsets_us = [0, 333, 1250, 40_000]
    rec = MkvRecorder()
    rec.start(tmp_path / "live.mkv", width=8, height=4, bit_depth=16)
    for i, us in enumerate(offsets_us):
        rec.on_frame(make_frame(i + 1, mono_ns=us * 1000, utc_ns=BASE_UTC_NS + us * 1000))
    # Before stop(): a killed process must not take the capture times with it.
    lines = rec.timestamps_path.read_text().splitlines()
    assert lines[0] == "# timestamp format v2"
    assert utc_iso(BASE_UTC_NS) in lines[1]  # the timeline's absolute origin
    assert [float(line) for line in lines if not line.startswith("#")] == [
        us / 1000 for us in offsets_us]

    rec.stop()
    assert rec.error is None
    probe = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
         "frame=pts_time", "-of", "json", str(tmp_path / "live.mkv")],
        capture_output=True, check=True, text=True)
    pts_us = [round(float(f["pts_time"]) * 1e6) for f in json.loads(probe.stdout)["frames"]]
    assert pts_us == offsets_us  # microseconds survive, not just milliseconds
