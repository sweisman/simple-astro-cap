"""The USB traffic field: the camera's own rate control, remembered per camera model."""

from __future__ import annotations

import time

import pytest

pytest.importorskip("PySide6")

from simple_astro_cap import settings  # noqa: E402
from simple_astro_cap.camera.abc import Param  # noqa: E402
from simple_astro_cap.camera.sim.backend import SimCamera  # noqa: E402

from .conftest import open_window, shut_window, wait_for  # noqa: E402


def pump(app, secs: float) -> None:
    end = time.monotonic() + secs
    wait_for(app, lambda: time.monotonic() >= end, timeout=secs + 2)


def test_the_field_has_the_cameras_name_for_it_and_its_range(window):
    _, win, _ = window
    panel = win._camera_panel
    spin = panel.usb_traffic_spin
    assert not spin.isHidden() and spin.isEnabled()
    assert panel._form.labelForField(spin).text() == "USB traffic:"
    assert (spin.minimum(), spin.maximum(), spin.value()) == (0, 100, 0)
    assert "fastest" in spin.toolTip()


def test_changing_it_reaches_the_camera_and_slows_the_frames(window):
    app, win, _ = window
    win._camera_panel.usb_traffic_spin.setValue(50)  # 50 ms a frame in the simulator
    assert win._camera.get_param(Param.USB_TRAFFIC) == 50
    before = win._camera._seq
    pump(app, 0.5)
    assert 3 <= win._camera._seq - before <= 12  # about 9; over 60 without it


def test_it_is_remembered_for_the_camera_model_and_put_back_on_connect(tmp_path, monkeypatch):
    app, win, _ = open_window(tmp_path, monkeypatch)
    win._camera_panel.usb_traffic_spin.setValue(10)
    assert win._gather_settings().usb_traffic == {"Simulator": 10.0}
    shut_window(app, win)  # closing saves the settings
    app, win, _ = open_window(tmp_path, monkeypatch)
    try:
        assert win._camera_panel.usb_traffic_spin.value() == 10
        assert win._camera.get_param(Param.USB_TRAFFIC) == 10
    finally:
        shut_window(app, win)


def test_a_value_saved_for_another_camera_is_kept_but_not_applied(tmp_path, monkeypatch):
    # The vendors' controls run in opposite directions: a QHY's 10 is nearly
    # its fastest, 10 percent on an ASI would be its slowest.
    (tmp_path / "settings.json").write_text('{"usb_traffic": {"QHY5III585M": 10}}')
    app, win, _ = open_window(tmp_path, monkeypatch)
    try:
        assert win._camera_panel.usb_traffic_spin.value() == 0
        assert win._camera.get_param(Param.USB_TRAFFIC) == 0
        assert win._gather_settings().usb_traffic == {"QHY5III585M": 10.0}
    finally:
        shut_window(app, win)


def test_a_saved_value_outside_the_cameras_range_is_brought_inside_it(tmp_path, monkeypatch):
    (tmp_path / "settings.json").write_text('{"usb_traffic": {"Simulator": 255}}')
    app, win, _ = open_window(tmp_path, monkeypatch)
    try:
        assert win._camera.get_param(Param.USB_TRAFFIC) == 100
        assert win._camera_panel.usb_traffic_spin.value() == 100
    finally:
        shut_window(app, win)


def test_a_camera_without_the_control_does_not_show_the_field(tmp_path, monkeypatch):
    real = SimCamera.get_param_range
    monkeypatch.setattr(SimCamera, "get_param_range",
                        lambda self, p: None if p == Param.USB_TRAFFIC else real(self, p))
    app, win, _ = open_window(tmp_path, monkeypatch)
    try:
        assert win._camera_panel.usb_traffic_spin.isHidden()
        assert win._gather_settings().usb_traffic == {}
    finally:
        shut_window(app, win)


def test_the_field_goes_away_with_the_camera(window):
    _, win, _ = window
    win._on_disconnect()
    assert win._camera_panel.usb_traffic_spin.isHidden()


def test_a_camera_that_refuses_the_value_is_reported_and_nothing_is_saved(window, monkeypatch):
    _, win, _ = window

    def refuse(self, param, value):
        raise RuntimeError("bandwidth refused")

    monkeypatch.setattr(SimCamera, "set_param", refuse)
    win._camera_panel.usb_traffic_spin.setValue(30)
    assert "bandwidth refused" in win._status_rec.text()
    assert win._gather_settings().usb_traffic == {}


def test_the_session_file_has_the_value_and_any_change_during_the_recording(window, tmp_path):
    app, win, _ = window
    win._camera_panel.usb_traffic_spin.setValue(5)
    win._on_start_recording()
    wait_for(app, lambda: win._recorder is not None and win._recorder.frames_written() >= 2)
    win._camera_panel.usb_traffic_spin.setValue(20)
    win._finish_recording()
    wait_for(app, lambda: win._recorder is None, timeout=10)
    text = next((tmp_path / "captures").rglob("session.txt")).read_text()
    assert "usb_traffic: 5\n" in text
    assert "usb_traffic=20" in text


def test_settings_keep_one_value_per_camera_model(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "_SETTINGS_DIR", tmp_path)
    monkeypatch.setattr(settings, "_SETTINGS_FILE", tmp_path / "settings.json")
    wanted = {"QHY5III585M": 10.0, "ZWO ASI678MM": 80.0}
    settings.save_settings(settings.AppSettings(usb_traffic=wanted))
    assert settings.load_settings().usb_traffic == wanted
    assert settings.AppSettings().usb_traffic == {}


@pytest.mark.parametrize("value", ["[]", '"10"', "10", '{"cam": "fast"}', '{"cam": true}',
                                   '{"cam": null}'])
def test_an_unusable_usb_traffic_entry_falls_back_alone(tmp_path, monkeypatch, value):
    monkeypatch.setattr(settings, "_SETTINGS_DIR", tmp_path)
    monkeypatch.setattr(settings, "_SETTINGS_FILE", tmp_path / "settings.json")
    (tmp_path / "settings.json").write_text('{"gain": 77, "usb_traffic": %s}' % value)
    loaded = settings.load_settings()
    assert loaded.usb_traffic == {} and loaded.gain == 77
