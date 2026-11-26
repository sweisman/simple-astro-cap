"""Main-window orderings a user can produce with ordinary clicks and keys."""

from __future__ import annotations

import json
import signal
import threading
from datetime import datetime, timezone
from unittest.mock import Mock

import pytest

pytest.importorskip("PySide6")
from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QApplication, QMessageBox

from simple_astro_cap.camera.multi import CameraBusyError

from .conftest import close_window, wait_for


def test_a_capture_failure_during_recording_is_not_reported_as_saved(window):
    app, win, dialogs = window
    win._on_start_recording()
    txt_path = win._rec_meta["txt_path"]
    win._harness.error = RuntimeError("usb gone")
    win._on_harness_error()
    wait_for(app, lambda: win._recorder is None)
    assert "Saved" not in win._status_rec.text()
    assert "usb gone" in txt_path.read_text()


def test_the_live_view_is_not_redrawn_for_every_frame_of_a_fast_camera(window, monkeypatch):
    """Redrawing all 85 frames a second from an ASI678MM (16-bit 1080p) took
    enough CPU from capture to lose a third of the frames while recording."""
    import time

    from .conftest import make_frame

    app, win, _ = window
    drawn = []
    monkeypatch.setattr(win._live_view, "update_frame", lambda frame: drawn.append(frame))
    bits = win._camera.get_bit_depth()

    def offer(seq: int) -> None:
        win._display_bridge.on_frame(make_frame(seq, w=32, h=24, bits=bits))
        win._on_display_frame()

    win._last_display_time = 0.0
    for seq in (1001, 1002, 1003):  # three frames in well under a thirtieth of a second
        offer(seq)
    assert len(drawn) == 1

    win._last_display_time = time.monotonic() - 0.2  # a slow camera: every frame is shown
    offer(1004)
    assert len(drawn) == 2


def test_a_smaller_resolution_is_taken_from_the_middle_of_the_sensor(window):
    """It used to be the top-left corner, away from the optical axis."""
    app, win, _ = window
    info, roi = win._camera.get_info(), win._camera.get_roi()
    assert (roi.width, roi.height) == (32, 24)
    assert (roi.x, roi.y) == ((info.sensor_width - 32) // 2 // 4 * 4,
                              (info.sensor_height - 24) // 2 // 4 * 4)


def test_a_centred_region_starts_on_a_multiple_of_four_and_full_frame_at_the_origin():
    from simple_astro_cap.camera.abc import ROI, centered_roi

    assert centered_roi(3856, 2180, 1920, 1080) == ROI(968, 548, 1920, 1080)
    assert centered_roi(3840, 2160, 3840, 2160) == ROI(0, 0, 3840, 2160)
    assert centered_roi(64, 48, 100, 100) == ROI(0, 0, 100, 100)  # never negative


def test_arrow_keys_cannot_change_binning_while_recording(window):
    app, win, dialogs = window
    panel = win._camera_panel
    panel.focus_field("binning")
    win._on_start_recording()
    assert not panel.bin_combo.isEnabled()
    panel.adjust_right()
    assert panel.bin_combo.currentIndex() == 0
    assert win._camera.get_bin_mode() == 1
    assert win._recorder is not None and win._recorder.error is None


def test_a_second_connect_click_delivered_mid_connect_is_ignored(window, monkeypatch):
    """_on_connect pumps the event loop; a queued click must not connect twice."""
    app, win, dialogs = window
    win._on_disconnect()
    connects = []
    real_connect = win._camera.connect
    monkeypatch.setattr(win._camera, "connect",
                        lambda camera_id: (connects.append(camera_id), real_connect(camera_id)))
    delivered = []
    QTimer.singleShot(0, lambda: (delivered.append(True), win._on_connect()))
    win._on_connect()
    assert delivered, "the queued click was meant to arrive during the connect"
    assert len(connects) == 1
    assert win._camera.is_connected()


@pytest.mark.parametrize("exposure_us", [2500.0, 1_500_000.0, 250.0, 12_340.0])
def test_saved_exposure_is_restored_exactly(tmp_path, monkeypatch, exposure_us):
    from simple_astro_cap import settings
    from simple_astro_cap.camera.sim.backend import SimCamera
    from simple_astro_cap.gui.main_window import MainWindow

    app = QApplication.instance() or QApplication([])
    monkeypatch.setattr(settings, "_SETTINGS_DIR", tmp_path)
    monkeypatch.setattr(settings, "_SETTINGS_FILE", tmp_path / "settings.json")
    (tmp_path / "settings.json").write_text(json.dumps({"exposure_us": exposure_us}))
    win = MainWindow(SimCamera())
    try:
        assert win._camera_panel.get_exposure_us() == exposure_us
    finally:
        close_window(app, win)


@pytest.mark.parametrize("signame", ["SIGINT", "SIGTERM", "SIGHUP"])
def test_termination_signals_close_the_window_from_the_event_loop(signame):
    """The handler interrupts whatever the GUI thread was doing (possibly an
    SDK call holding the camera lock), so it may only schedule the close."""
    from simple_astro_cap.app import install_signal_handlers

    app = QApplication.instance() or QApplication([])
    signum = getattr(signal, signame)
    previous = {s: signal.getsignal(s) for s in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)}
    window = Mock()
    try:
        install_signal_handlers(window)
        signal.getsignal(signum)(signum, None)
        assert not window.close.called
        wait_for(app, lambda: window.close.called)
    finally:
        for s, handler in previous.items():
            signal.signal(s, handler)


def _busy():
    raise CameraBusyError("Camera is busy or not responding")


def _record_a_few_frames(app, win):
    win._on_start_recording()
    txt_path = win._rec_meta["txt_path"]
    wait_for(app, lambda: win._recorder.frames_written() >= 2)
    return txt_path


def _stop_and_wait(app, win):
    win._on_stop_recording()
    wait_for(app, lambda: win._recorder is None)


def test_space_does_not_snapshot_while_recording(window):
    """The Snap button is disabled while recording; its shortcut must agree."""
    app, win, dialogs = window
    win._on_start_recording()
    assert not win._recording_panel.snap_btn.isEnabled()
    win._on_capture_single()
    assert not win._snap_pending
    assert win._status_rec.text() != "Snap: waiting for next frame..."


def test_no_file_or_folder_name_contains_a_colon(window):
    """exFAT and NTFS, the usual capture-drive formats, cannot store one."""
    app, win, dialogs = window
    win._on_capture_single()
    wait_for(app, lambda: win._status_rec.text().startswith("Snap saved"))
    _record_a_few_frames(app, win)
    _stop_and_wait(app, win)
    names = [p.name for p in win._recording_panel.output_dir.rglob("*")]
    assert len(names) > 4
    assert not [n for n in names if ":" in n]


def test_session_file_says_why_it_stopped_and_when_its_frames_were_taken(window):
    app, win, dialogs = window
    txt_path = _record_a_few_frames(app, win)
    _stop_and_wait(app, win)
    fields = dict(line.split(": ", 1) for line in txt_path.read_text().splitlines()
                  if ": " in line)
    assert fields["stop_reason"] == "manual"
    first = datetime.fromisoformat(fields["first_frame_utc"])
    last = datetime.fromisoformat(fields["last_frame_utc"])
    assert first < last
    assert abs((datetime.now(timezone.utc) - last).total_seconds()) < 60


def test_a_camera_that_goes_silent_is_called_out_and_noted_in_the_session_file(
        window, monkeypatch):
    app, win, dialogs = window
    model = win._status_cam.text()
    txt_path = _record_a_few_frames(app, win)
    monkeypatch.setattr(win._harness, "seconds_since_frame", lambda: 42.0)
    win._update_fps()
    assert win._status_cam.text().startswith("NO FRAMES for 42 s")
    assert win._recorder is not None, "a stall warns; ending the recording is the user's call"
    monkeypatch.setattr(win._harness, "seconds_since_frame", lambda: 0.01)
    win._update_fps()
    assert win._status_cam.text() == model
    _stop_and_wait(app, win)
    text = txt_path.read_text()
    assert "no frames for 42 s" in text and "frames resumed" in text
    assert not dialogs


def test_a_long_exposure_is_not_mistaken_for_a_stalled_camera(window, monkeypatch):
    app, win, dialogs = window
    monkeypatch.setattr(win._camera_panel, "get_exposure_us", lambda: 30_000_000.0)
    monkeypatch.setattr(win._harness, "seconds_since_frame", lambda: 42.0)
    win._update_fps()
    assert "NO FRAMES" not in win._status_cam.text()


def test_a_busy_camera_keeps_the_last_temperature_on_screen(window, monkeypatch):
    app, win, dialogs = window
    monkeypatch.setattr(win._camera, "get_sensor_temperature", lambda: -5.0)
    win._update_fps()
    assert win._status_temp.text() == "-5.0°C"
    monkeypatch.setattr(win._camera, "get_sensor_temperature", _busy)
    win._update_fps()
    assert win._status_temp.text() == "-5.0°C"


def test_a_window_whose_camera_never_answers_can_still_be_closed(window, monkeypatch):
    app, win, dialogs = window
    asked, answer = [], [QMessageBox.StandardButton.No]
    monkeypatch.setattr(QMessageBox, "question",
                        lambda *args, **kwargs: (asked.append(args[2]), answer[0])[1])
    real_stop = win._harness.stop
    disconnect = Mock()
    monkeypatch.setattr(win._harness, "stop", lambda: False)  # stuck inside the SDK
    monkeypatch.setattr(win._camera, "disconnect", disconnect)
    try:
        win.close()
        assert len(asked) == 1 and "not responding" in asked[0]
        assert win.isVisible() and not win.force_quit  # declined: still open

        answer[0] = QMessageBox.StandardButton.Yes
        win.close()
        assert not win.isVisible() and win.force_quit
        # Closing the camera under a thread inside the SDK can crash it.
        disconnect.assert_not_called()
    finally:
        # The application exits at this point. Here the threads must be
        # stopped by hand: Qt sends no further close event to a closed window.
        monkeypatch.setattr(win._harness, "stop", real_stop)
        win._on_disconnect()


def test_a_second_close_request_can_abandon_a_recording_that_will_not_finish(
        window, monkeypatch):
    app, win, dialogs = window
    asked = []
    monkeypatch.setattr(
        QMessageBox, "question",
        lambda *args, **kwargs: (asked.append(args[2]), QMessageBox.StandardButton.Yes)[1])
    win._on_start_recording()
    recorder = win._recorder
    gate = threading.Event()
    real_stop = recorder.stop
    # A disk or encoder that never answers.
    monkeypatch.setattr(recorder, "stop", lambda: (gate.wait(30), real_stop())[1])
    try:
        win.close()
        assert win.isVisible() and not asked, "the first request waits for the file"
        win.close()
        assert len(asked) == 1 and "still being written" in asked[0]
        assert not win.isVisible() and win.force_quit
        assert recorder._cancel_io.is_set()
    finally:
        gate.set()
    wait_for(app, lambda: win._recorder is None)
    win._on_disconnect()  # as above: a closed window gets no second close event
