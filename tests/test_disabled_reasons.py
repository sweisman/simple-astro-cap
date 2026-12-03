"""A greyed control says why, on a line of its own under the control.

Not when it is greyed only because no camera is connected or a recording is
running: the window shows both of those already.
"""

from __future__ import annotations

import pytest

pytest.importorskip("PySide6")

from PySide6.QtWidgets import QWidget  # noqa: E402

from simple_astro_cap.pipeline import soft_hdr  # noqa: E402

from .conftest import open_window, shut_window  # noqa: E402

# Greyed once connected; the line under Resolution speaks for them.
COVERED_BY_ANOTHER_LINE = {"camera", "bit_depth"}


def control(panel, field):
    return panel.exposure_spin if field.name == "exposure" else field.widget


def greyed_without_a_reason(panel) -> list[str]:
    return [f.name for f in panel._fields
            if not f.widget.isHidden() and not control(panel, f).isEnabled()
            and f.name not in COVERED_BY_ANOTHER_LINE and not panel.reason(f.name)]


def live_with_a_reason(panel) -> list[str]:
    return [f.name for f in panel._fields
            if control(panel, f).isEnabled() and panel.reason(f.name)]


@pytest.fixture
def native(tmp_path, monkeypatch):
    """``(app, MainWindow)`` on a camera with a sensor HDR mode, 16-bit."""
    app, win, _ = open_window(tmp_path, monkeypatch, bits=16, size=(160, 120))
    yield app, win
    shut_window(app, win)


def test_hdr_says_it_needs_16_bit_while_the_bit_depth_can_still_be_changed(tmp_path, monkeypatch):
    app, win, _ = open_window(tmp_path, monkeypatch, bits=8, connect=False)
    try:
        panel = win._camera_panel
        assert not panel.hdr_check.isHidden() and not panel.hdr_check.isEnabled()
        assert "16-bit" in panel.reason("hdr") and "before connecting" in panel.reason("hdr")
        panel.bit_depth_combo.setCurrentText("16")
        assert panel.reason("hdr") == ""  # greyed now only for want of a connection
        panel.bit_depth_combo.setCurrentText("8")
        win._on_connect()
        assert "16-bit" in panel.reason("hdr") and "disconnect" in panel.reason("hdr").lower()
    finally:
        shut_window(app, win)


def test_what_hdr_locks_says_so_and_stops_saying_so(native):
    _, win = native
    panel = win._camera_panel
    assert panel.reason("binning") == panel.reason("gain") == panel.reason("offset") == ""
    panel.hdr_check.setChecked(True)
    for name in ("binning", "gain", "offset"):
        assert "HDR" in panel.reason(name)
    panel.hdr_check.setChecked(False)
    assert panel.reason("binning") == panel.reason("gain") == panel.reason("offset") == ""


def test_exposure_and_gain_say_what_is_setting_them(native):
    _, win = native
    panel = win._camera_panel
    panel.soft_auto_exposure_check.setChecked(True)
    assert "auto-exposure" in panel.reason("exposure")
    panel.soft_auto_exposure_check.setChecked(False)
    assert panel.reason("exposure") == ""
    if panel.auto_gain_check.isEnabled():
        panel.auto_gain_check.setChecked(True)
        assert "auto-gain" in panel.reason("gain")
        panel.auto_gain_check.setChecked(False)
        assert panel.reason("gain") == ""
    else:
        assert "Not supported" in panel.reason("auto_gain")


def test_nothing_is_greyed_without_saying_why(native):
    _, win = native
    panel = win._camera_panel

    def check(state: str) -> None:
        assert greyed_without_a_reason(panel) == [], state
        assert live_with_a_reason(panel) == [], state

    check("connected")
    assert "Disconnect" in panel.reason("resolution")
    for box in (panel.hdr_check, panel.soft_auto_exposure_check,
                panel.auto_exposure_check, panel.auto_gain_check):
        if box.isEnabled():
            box.setChecked(True)
            check(f"{box.text()} on")
            box.setChecked(False)
            check(f"{box.text()} off again")
    if panel.bin_combo.count() > 1:
        panel.bin_combo.setCurrentIndex(panel.bin_combo.count() - 1)
        check("binned")
        assert "1x1" in panel.reason("hdr")  # the sensor mode is unbinned only


def test_software_hdr_explains_its_locks_too(tmp_path, monkeypatch):
    monkeypatch.setattr(soft_hdr, "_QUIET_S", 0.1)
    app, win, _ = open_window(tmp_path, monkeypatch, native_hdr=False, bits=16, size=(160, 120))
    try:
        panel = win._camera_panel
        panel.hdr_check.setChecked(True)
        assert greyed_without_a_reason(panel) == [] and live_with_a_reason(panel) == []
        assert panel.gain_spin.isEnabled() and panel.reason("gain") == ""  # the planet gain
        assert "HDR" in panel.reason("soft_auto_exposure")
        panel.hdr_check.setChecked(False)
        assert greyed_without_a_reason(panel) == [] and live_with_a_reason(panel) == []
    finally:
        shut_window(app, win)


def test_recording_and_no_connection_need_no_explaining(native):
    _, win = native
    panel = win._camera_panel
    panel.set_recording(True)
    assert not panel.bin_combo.isEnabled() and not panel.hdr_check.isEnabled()
    assert panel.reason("binning") == panel.reason("offset") == panel.reason("hdr") == ""
    panel.set_recording(False)
    win._on_disconnect()
    assert [f.name for f in panel._fields if panel.reason(f.name)] == []


def test_battery_saver_says_when_it_can_be_used(native):
    _, win = native
    rec = win._recording_panel
    assert not rec.battery_saver_check.isEnabled()
    assert "recording" in rec.battery_saver_why.text() and not rec.battery_saver_why.isHidden()
    rec.set_recording(True)
    assert rec.battery_saver_check.isEnabled() and rec.battery_saver_why.isHidden()
    rec.set_recording(False)


def test_the_reason_lines_fit_the_panel_and_cover_nothing(native):
    app, win = native
    panel = win._camera_panel
    win.resize(1100, 800)
    win.show()
    app.processEvents()
    width, need = panel.width(), panel.minimumSizeHint().width()

    panel.hdr_check.setChecked(True)
    app.processEvents()
    lines = [line for line in panel._why.values() if line.isVisible()]
    assert len(lines) >= 4  # resolution, binning, gain, offset
    assert panel.width() == width and panel.minimumSizeHint().width() == need
    rows = [w for w in panel.findChildren(QWidget) if w.parent() is panel and w.isVisible()]
    for line in lines:
        assert panel.contentsRect().contains(line.geometry()), line.text()
        # All of the text shows, on a row no taller than it needs.
        assert line.height() == line.heightForWidth(line.width()), line.text()
        longest = max(line.text().split(), key=len)
        assert line.fontMetrics().horizontalAdvance(longest) <= line.width(), line.text()
        for other in rows:
            assert other is line or not line.geometry().intersects(other.geometry()), (
                line.text(), other)
