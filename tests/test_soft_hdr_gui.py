"""Software HDR in the real window, on a simulator without a sensor HDR mode."""

from __future__ import annotations

import pytest

pytest.importorskip("PySide6")

from simple_astro_cap.pipeline import soft_hdr  # noqa: E402

from .conftest import open_window, shut_window, wait_for  # noqa: E402


@pytest.fixture
def soft(tmp_path, monkeypatch):
    """``(app, MainWindow)``: 16-bit, 160x120, planet gain 10, star gain 100."""
    monkeypatch.setattr(soft_hdr, "_QUIET_S", 0.1)  # the simulator answers at once
    app, win, _ = open_window(tmp_path, monkeypatch, native_hdr=False, bits=16, size=(160, 120))
    panel = win._camera_panel
    panel.gain_spin.setValue(10)
    panel.star_gain_spin.setValue(100)
    yield app, win
    shut_window(app, win)


def merged(win) -> int:
    return win._soft_hdr.status().merged if win._soft_hdr is not None else 0


def test_a_camera_without_sensor_hdr_offers_software_hdr_in_16_bit(soft):
    _, win = soft
    panel = win._camera_panel
    assert not panel.hdr_check.isHidden() and panel.hdr_check.isEnabled()
    assert panel.hdr_check.text() == "HDR (software)"
    assert not panel.star_gain_spin.isHidden() and panel.star_gain_spin.isEnabled()


def test_software_hdr_needs_16_bit(tmp_path, monkeypatch):
    app, win, _ = open_window(tmp_path, monkeypatch, native_hdr=False, bits=8)
    try:
        panel = win._camera_panel
        assert not panel.hdr_check.isHidden() and not panel.hdr_check.isEnabled()
        assert "16-bit" in panel.hdr_check.toolTip()
        assert not panel.star_gain_spin.isEnabled()
        # A disabled checkbox can still be checked programmatically.
        panel.soft_auto_exposure_check.click()
        panel.hdr_check.setChecked(True)
        assert not panel.hdr_check.isChecked() and win._soft_hdr is None
        assert win._soft_auto is not None
        win._on_hdr_toggled(True)
        assert win._soft_hdr is None and win._hdr_stretch is None
        assert "16-bit" in win._status_rec.text()
    finally:
        shut_window(app, win)


def test_a_camera_with_sensor_hdr_keeps_the_hardware_checkbox(window):
    _, win, _ = window
    panel = win._camera_panel
    assert panel.hdr_check.text() == "HDR"
    assert panel.star_gain_spin.isHidden()


def test_a_camera_whose_hdr_is_fixed_at_connect_reconnects_to_change_it(tmp_path, monkeypatch):
    """A QHY's HDR is a read mode, chosen before the camera is initialised."""
    app, win, dialogs = open_window(tmp_path, monkeypatch, hdr_at_connect=True, bits=16, size=(160, 120))
    try:
        cam, panel = win._camera, win._camera_panel
        assert panel.hdr_check.text() == "HDR" and panel.hdr_check.isEnabled()
        assert panel.star_gain_spin.isHidden() and win._soft_hdr is None     # hardware is preferred
        assert cam.connects == 1 and not cam.get_hdr()
        roi = cam.get_roi()

        panel.hdr_check.setChecked(True)
        assert cam.connects == 2 and cam.is_connected() and cam.get_hdr()
        assert panel.hdr_check.isChecked() and win._status_hdr.text() == "HDR"
        assert cam.get_roi() == roi and win._harness.is_running()
        assert win._settings.hdr is True and win._soft_hdr is None

        panel.hdr_check.setChecked(False)
        assert cam.connects == 3 and cam.is_connected() and not cam.get_hdr()
        assert not panel.hdr_check.isChecked() and win._status_hdr.text() == ""
        assert cam.get_roi() == roi and win._harness.is_running()
        assert win._settings.hdr is False and dialogs == []
    finally:
        shut_window(app, win)


def test_a_saved_hdr_setting_connects_such_a_camera_in_hdr_the_first_time(tmp_path, monkeypatch):
    app, win, _ = open_window(tmp_path, monkeypatch, hdr_at_connect=True, bits=16, connect=False)
    try:
        win._settings.hdr = True
        win._on_connect()
        assert win._camera.connects == 1 and win._camera.get_hdr()
        assert win._camera_panel.hdr_check.isChecked() and win._status_hdr.text() == "HDR"
    finally:
        shut_window(app, win)


def test_such_a_camera_is_not_put_in_hdr_at_8_bit(tmp_path, monkeypatch):
    app, win, _ = open_window(tmp_path, monkeypatch, hdr_at_connect=True, bits=8, connect=False)
    try:
        win._settings.hdr = True
        win._on_connect()
        assert win._camera.connects == 1 and not win._camera.get_hdr()
        assert not win._camera_panel.hdr_check.isChecked() and not win._camera_panel.hdr_check.isEnabled()
        assert win._settings.hdr is True        # kept for the next 16-bit connect
    finally:
        shut_window(app, win)


def test_ticking_hdr_alternates_the_gain_and_shows_merged_frames(soft):
    app, win = soft
    win._camera_panel.hdr_check.setChecked(True)
    wait_for(app, lambda: merged(win) >= 3, timeout=20)
    status = win._soft_hdr.status()
    # The simulator's brightness is proportional to gain: 100 / 10.
    assert status.gain_ratio == pytest.approx(10.0, rel=0.02)
    wait_for(app, lambda: win._status_hdr.text().startswith("HDR x"), timeout=5)
    assert float(win._status_hdr.text()[5:]) == pytest.approx(10.0, rel=0.02)
    # What is shown is in the planet gain's units: its disc is not clipped,
    # where the star gain alone puts it at full scale.
    assert win._latest_seq <= status.frames + 50  # numbered as HDR frames, from 1


def test_unticking_hdr_puts_the_gain_back_and_shows_camera_frames_again(soft):
    app, win = soft
    panel = win._camera_panel
    panel.hdr_check.setChecked(True)
    wait_for(app, lambda: merged(win) >= 1, timeout=20)
    panel.hdr_check.setChecked(False)
    assert win._soft_hdr is None
    assert win._camera.get_gain() == 10
    assert win._status_hdr.text() == ""
    seen = win._latest_seq
    wait_for(app, lambda: win._latest_seq > seen + 20, timeout=5)


def test_the_gain_field_is_the_planet_gain_while_hdr_is_on(soft):
    app, win = soft
    panel = win._camera_panel
    panel.hdr_check.setChecked(True)
    wait_for(app, lambda: merged(win) >= 1, timeout=20)
    assert panel.gain_spin.isEnabled()
    panel.gain_spin.setValue(20)
    wait_for(app, lambda: (win._soft_hdr.status().gain_ratio or 0) == pytest.approx(5.0, rel=0.02),
             timeout=20)
    panel.star_gain_spin.setValue(80)
    wait_for(app, lambda: (win._soft_hdr.status().gain_ratio or 0) == pytest.approx(4.0, rel=0.02),
             timeout=20)


def test_software_hdr_takes_over_from_software_auto_exposure(soft):
    _, win = soft
    panel = win._camera_panel
    panel.soft_auto_exposure_check.setChecked(True)
    panel.hdr_check.setChecked(True)
    assert not panel.soft_auto_exposure_check.isChecked()
    assert not panel.soft_auto_exposure_check.isEnabled()
    assert win._soft_auto is None
    assert not panel.offset_spin.isEnabled() and not panel.bin_combo.isEnabled()
    panel.hdr_check.setChecked(False)
    assert panel.soft_auto_exposure_check.isEnabled() and panel.offset_spin.isEnabled()


def test_a_software_hdr_recording_says_what_it_is_in_the_session_file(soft, tmp_path):
    app, win = soft
    win._recording_panel.format_combo.setCurrentText("SER")
    win._camera_panel.hdr_check.setChecked(True)
    wait_for(app, lambda: merged(win) >= 1, timeout=20)
    win._on_start_recording()
    wait_for(app, lambda: win._recorder is not None and win._recorder.frames_written() >= 3,
             timeout=20)
    win._finish_recording()
    wait_for(app, lambda: win._recorder is None, timeout=10)
    text = next((tmp_path / "captures").rglob("*.txt")).read_text()
    assert "hdr: software" in text
    assert "start_gain: 10" in text and "hdr_star_gain: 100" in text
    assert "hdr_gain_ratio: 10" in text
    assert "frames_lost_host: 0" in text
    written = int(text.split("frames_written: ")[1].split()[0])
    assert f"hdr_frames_merged: {written} of {written}" in text


def test_hdr_and_the_star_gain_are_remembered_for_the_next_run(soft, tmp_path, monkeypatch):
    app, win = soft
    win._camera_panel.hdr_check.setChecked(True)
    saved = win._gather_settings()
    assert saved.hdr is True and saved.star_gain == 100
    from simple_astro_cap.settings import save_settings
    save_settings(saved)
    app2, win2, _ = open_window(tmp_path, monkeypatch, native_hdr=False, bits=16, size=(160, 120))
    try:
        assert win2._camera_panel.star_gain_spin.value() == 100
        assert win2._camera_panel.hdr_check.isChecked()
        assert win2._soft_hdr is not None
    finally:
        shut_window(app2, win2)


def test_saved_gains_above_100_survive_startup(tmp_path, monkeypatch):
    # A QHY's gain goes to 230; the fields used to start out limited to 100.
    (tmp_path / "settings.json").write_text('{"gain": 150, "star_gain": 196}')
    app, win, _ = open_window(tmp_path, monkeypatch, native_hdr=False, connect=False)
    try:
        assert win._camera_panel.gain_spin.value() == 150
        assert win._camera_panel.star_gain_spin.value() == 196
    finally:
        shut_window(app, win)


def test_a_first_run_suggests_a_star_gain_above_the_planet_gain(tmp_path, monkeypatch):
    app, win, _ = open_window(tmp_path, monkeypatch, native_hdr=False, bits=16)
    try:
        panel = win._camera_panel
        assert panel.star_gain_spin.value() > panel.gain_spin.value()
    finally:
        shut_window(app, win)
