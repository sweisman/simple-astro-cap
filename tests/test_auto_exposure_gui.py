"""Software auto-exposure feedback and manual handoff."""

from __future__ import annotations

import pytest

from .conftest import make_frame


def test_software_auto_explains_why_the_exposure_is_holding(window):
    _, win, _ = window
    panel = win._camera_panel
    assert win._harness.stop()
    panel.soft_auto_exposure_check.setChecked(True)
    frame = make_frame(1)
    frame.data.fill(27232)  # 41.55%, as seen on the QHY5III585M at 100 ms
    before = win._camera.get_exposure()
    win._soft_auto.on_frame(frame)
    win._poll_auto_values()
    assert win._camera.get_exposure() == before
    why = panel.reason("exposure")
    assert "41.6%" in why and "40%" in why and "Holding" in why
    panel.soft_auto_exposure_check.setChecked(False)
    assert panel.reason("exposure") == "" and panel.gain_spin.isEnabled()


def test_software_auto_reports_limit_and_displays_the_full_exposure(window):
    _, win, _ = window
    panel = win._camera_panel
    assert win._harness.stop()
    win._camera.set_exposure(1_500_000)
    panel.soft_auto_exposure_check.setChecked(True)
    frame = make_frame(1, bits=8)
    frame.data.fill(0)
    win._soft_auto.on_frame(frame)
    win._poll_auto_values()
    assert win._camera.get_exposure() == panel.get_exposure_us() == 2_000_000
    assert "limit" in panel.reason("exposure")
    panel.soft_auto_exposure_check.setChecked(False)
    assert panel.get_exposure_us() == 2_000_000


def test_turning_auto_off_between_polls_keeps_the_last_adjustment(window):
    _, win, _ = window
    panel = win._camera_panel
    assert win._harness.stop()
    panel.soft_auto_exposure_check.setChecked(True)
    frame = make_frame(1, bits=8)
    frame.data.fill(0)
    win._soft_auto.on_frame(frame)
    panel.soft_auto_exposure_check.setChecked(False)
    assert panel.get_exposure_us() == win._camera.get_exposure()


def test_switching_to_software_actually_turns_off_hardware_auto(window, monkeypatch):
    _, win, _ = window
    panel = win._camera_panel
    writes = []
    monkeypatch.setattr(win._camera, "supports_auto_exposure", lambda: True)
    monkeypatch.setattr(win._camera, "set_auto_exposure", writes.append)
    panel.set_auto_capabilities(True, False)
    panel.auto_exposure_check.click()
    panel.soft_auto_exposure_check.click()
    assert writes == [True, False]
    assert win._soft_auto is not None and not panel.auto_exposure_check.isChecked()


@pytest.mark.parametrize("us", [350, 25_000, 1_500_000])
def test_auto_readout_changes_units_without_writing_back(window, us):
    _, win, _ = window
    panel = win._camera_panel
    changes = []
    panel.exposure_changed.connect(changes.append)
    panel.display_exposure_us(us)
    assert panel.get_exposure_us() == us and changes == []
    assert panel.exposure_spin.value() == {350: 350, 25_000: 25, 1_500_000: 1.5}[us]


def test_software_auto_shows_a_camera_refusal_and_recovers(window, monkeypatch):
    _, win, _ = window
    panel = win._camera_panel
    assert win._harness.stop()
    panel.soft_auto_exposure_check.setChecked(True)
    frame = make_frame(1, bits=8)
    frame.data.fill(0)
    start = win._camera.get_exposure()

    def refuse(us):
        raise RuntimeError("busy")

    with monkeypatch.context() as patch:
        patch.setattr(win._camera, "set_exposure", refuse)
        win._soft_auto.on_frame(frame)
        win._poll_auto_values()
        assert "failed" in panel.reason("exposure")
    win._soft_auto._last_eval = 0
    win._soft_auto.on_frame(frame)
    win._poll_auto_values()
    assert panel.get_exposure_us() == 2 * start
    assert "failed" not in panel.reason("exposure")
