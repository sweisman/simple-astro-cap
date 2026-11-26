"""The main window against a camera that fails underneath it.

Every case here is something a first hardware session can produce: the SDK
rejecting a value, the stream refusing to (re)start, the USB cable coming out.
The window must say so and stay usable, never raise into the Qt event loop.
"""

from __future__ import annotations

from unittest.mock import Mock

import pytest

pytest.importorskip("PySide6")

from .conftest import make_frame, wait_for


def failing(message: str) -> Mock:
    return Mock(side_effect=RuntimeError(message))


def test_a_stream_that_will_not_start_is_reported_and_leaves_the_ui_disconnected(
        window, monkeypatch):
    app, win, dialogs = window
    win._on_disconnect()
    monkeypatch.setattr(win._camera, "start_live", failing("BeginLive failed"))
    win._on_connect()
    assert len(dialogs) == 1 and "BeginLive failed" in dialogs[0]
    assert not win._camera.is_connected()
    assert win._harness is None
    assert not win._recording_panel.isEnabled()
    assert win._status_cam.text() == "Connection failed"


def test_a_camera_that_fails_right_after_connecting_is_reported(window, monkeypatch):
    app, win, dialogs = window
    win._on_disconnect()
    monkeypatch.setattr(win._camera, "get_roi", failing("SDK error 7"))
    win._on_connect()
    assert len(dialogs) == 1 and "SDK error 7" in dialogs[0]
    assert not win._camera.is_connected()
    assert win._harness is None


@pytest.mark.parametrize("slot,method,value", [
    ("_on_exposure_changed", "set_exposure", 2000.0),
    ("_on_gain_changed", "set_gain", 10.0),
    ("_on_offset_changed", "set_param", 5.0),
])
def test_a_rejected_parameter_is_reported_in_the_status_bar(
        window, monkeypatch, slot, method, value):
    app, win, dialogs = window
    monkeypatch.setattr(win._camera, method, failing("SDK error 7"))
    win._on_start_recording()
    getattr(win, slot)(value)
    assert "SDK error 7" in win._status_rec.text()
    assert win._rec_events == []  # a change the camera refused is not a change


@pytest.mark.parametrize("change", ["binning", "hdr"])
def test_a_failed_stream_restart_after_reconfiguring_is_reported(window, monkeypatch, change):
    app, win, dialogs = window
    monkeypatch.setattr(win._camera, "start_live", failing("BeginLive failed"))
    if change == "binning":
        win._on_bin_changed(2)
    else:
        win._on_hdr_toggled(True)
    assert len(dialogs) == 1 and "BeginLive failed" in dialogs[0]
    assert "BeginLive failed" in win._status_rec.text()


def test_disconnect_completes_when_the_camera_is_already_gone(window, monkeypatch):
    app, win, dialogs = window
    real_disconnect = win._camera.disconnect

    def disconnect_then_fail():
        real_disconnect()
        raise RuntimeError("close failed")

    monkeypatch.setattr(win._camera, "stop_live", failing("usb gone"))
    monkeypatch.setattr(win._camera, "disconnect", disconnect_then_fail)
    win._on_disconnect()
    assert win._harness is None
    assert win._status_cam.text() == "Disconnected"
    assert not win._recording_panel.isEnabled()


def test_a_snapshot_that_cannot_read_camera_state_is_reported(window, monkeypatch):
    app, win, dialogs = window
    monkeypatch.setattr(win._camera, "get_gain", failing("SDK error 7"))
    win._snap_pending = True
    win._save_snapshot(make_frame(1, w=32, h=24, bits=8))
    assert len(dialogs) == 1 and "SDK error 7" in dialogs[0]


def test_a_failing_temperature_readout_does_not_break_the_status_timer(window, monkeypatch):
    app, win, dialogs = window
    monkeypatch.setattr(win._camera, "get_sensor_temperature", failing("SDK error 7"))
    win._on_start_recording()
    win._update_fps()
    assert win._status_rec.text().startswith("REC")  # the rest of the tick still ran
    assert win._status_temp.text() == ""


def test_a_recording_can_still_be_stopped_when_the_drop_counter_fails(window, monkeypatch):
    app, win, dialogs = window
    win._on_start_recording()
    monkeypatch.setattr(win._camera, "sdk_dropped_frames", failing("usb gone"))
    win._on_stop_recording()
    wait_for(app, lambda: win._recorder is None)
    assert "Saved" in win._status_rec.text()


def test_snapshot_then_stop_writes_one_snapshot_and_keeps_recording_state(window):
    app, win, dialogs = window
    win._on_capture_single()
    wait_for(app, lambda: win._status_rec.text().startswith("Snap saved"))
    snaps = list((win._recording_panel.output_dir / "snapshots").iterdir())
    assert len(snaps) == 1
    assert not dialogs
