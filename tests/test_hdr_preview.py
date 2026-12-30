"""Check the actual screen shades, including the final 8-bit conversion."""

from __future__ import annotations

import struct

import numpy as np
import pytest

from simple_astro_cap.gui.hdr_stretch import HdrStretch

from .conftest import make_frame, open_window, shut_window, wait_for


@pytest.fixture(params=[True, False], ids=["sensor", "software"])
def hdr_window(tmp_path, monkeypatch, request):
    app, win, _ = open_window(tmp_path, monkeypatch, bits=16, size=(100, 100),
                              native_hdr=request.param, hdr_at_connect=request.param)
    try:
        win._camera_panel.hdr_check.setChecked(True)
        # Feed known values through the real display bridge without another
        # frame from the simulator racing them into its mailbox.
        assert win._harness.stop()
        win._display_bridge.take()
        yield win
    finally:
        shut_window(app, win)


def qhy_scene():
    # Approximate the distribution measured at 100 ms on a QHY5III585M.
    # The old display put the shadows at 1 and even the brightest light at 16.
    frame = make_frame(1, w=100, h=100)
    levels = [408, 419, 428, 443, 2653, 3411, 3854, 4332]
    frame.data.flat = np.repeat(levels, [100, 2000, 5000, 2700, 180, 15, 4, 1])
    frame.data[0, :len(levels)] = levels
    return frame


def show(win, frame):
    win._last_display_time = 0
    win._display_bridge.on_frame(frame)
    image = win._live_view._image_widget._pixmap.toImage()
    return [image.pixelColor(x, 0).red() for x in range(8)]


def test_hdr_separates_shadows_and_preserves_detail_in_lights(hdr_window):
    frame = qhy_scene()
    original = frame.data.copy()
    shades = show(hdr_window, frame)
    assert shades[3] - shades[1] >= 15, shades
    assert 160 < shades[4] < shades[5] < shades[6] < shades[7], shades
    assert shades[7] - shades[4] >= 30, shades
    np.testing.assert_array_equal(frame.data, original)


def test_reduced_preview_preserves_a_star_between_sampling_points(hdr_window):
    frame = make_frame(1, w=100, h=100)
    frame.data.fill(0)
    frame.data[11, 11] = 65535
    hdr_window._on_zoom_changed(0.5)
    show(hdr_window, frame)
    widget = hdr_window._live_view._image_widget
    assert widget.grab().toImage().pixelColor(5, 5).red() > 0


def test_stretch_can_be_bypassed_without_changing_hdr(hdr_window):
    win = hdr_window
    frame = qhy_scene()
    win._hdr_stretch_check.setChecked(False)
    assert show(win, frame) == [1, 1, 1, 1, 10, 13, 15, 16]
    assert win._camera_panel.hdr_check.isChecked()
    win._hdr_stretch_check.setChecked(True)
    normal = show(win, frame)
    win._brightness_spin.setValue(10)
    assert show(win, frame)[2] == normal[2] + 10


def test_linear_preview_returns_when_hdr_is_turned_off(hdr_window):
    win = hdr_window
    win._camera_panel.hdr_check.setChecked(False)
    assert win._harness.stop()
    win._display_bridge.take()
    assert win._hdr_stretch_check.isHidden()
    assert show(win, qhy_scene()) == [1, 1, 1, 1, 10, 13, 15, 16]


def test_one_hot_pixel_does_not_dim_the_scene():
    data = qhy_scene().data
    expected = HdrStretch().lookup(data)
    data[1, 0] = 65535
    actual = HdrStretch().lookup(data)
    np.testing.assert_array_equal(actual[data[0]], expected[data[0]])


def test_small_changes_are_smoothed_but_a_large_exposure_step_takes_effect_at_once():
    data = qhy_scene().data
    stretch = HdrStretch()
    before = stretch.lookup(data)[2653]
    data[data > 3000] += 1000
    # The unchanged object at 2653 should dim gradually as the peak rises.
    after = HdrStretch().lookup(data)[2653]
    first = stretch.lookup(data)[2653]
    second = stretch.lookup(data)[2653]
    assert before > first > second >= after
    data *= 4
    np.testing.assert_array_equal(stretch.lookup(data), HdrStretch().lookup(data))


@pytest.mark.parametrize("value", [0, 32768, 65535])
def test_flat_field_keeps_its_brightness(value):
    data = np.full((32, 32), value, dtype=np.uint16)
    assert HdrStretch().lookup(data)[value] == value >> 8


def test_highlights_smaller_than_the_sampling_grid_still_have_detail():
    data = qhy_scene().data
    shades = HdrStretch().lookup(data)
    # A few bright points can fall between all the samples used to set
    # the stretch. They should not all come out saturated.
    assert shades[8000] < shades[30000] < shades[65535] == 255


def test_recording_with_stretch_preserves_the_simulators_16_bit_pixels(tmp_path, monkeypatch):
    app, win, _ = open_window(tmp_path, monkeypatch, bits=16, size=(160, 120))
    try:
        win._camera_panel.hdr_check.setChecked(True)
        win._brightness_spin.setValue(20)
        win._contrast_spin.setValue(70)
        expected = win._camera.capture_single().data.copy()
        win._recording_panel.format_combo.setCurrentText("SER")
        win._recording_panel.frame_count_spin.setValue(3)
        win._on_start_recording()
        path = win._rec_meta["txt_path"].with_suffix(".ser")
        wait_for(app, lambda: win._recorder is None)
        with path.open("rb") as stream:
            assert struct.unpack_from("<4I", stream.read(178), 26) == (160, 120, 16, 3)
            for _ in range(3):
                pixels = np.fromfile(stream, dtype="<u2", count=160 * 120)
                np.testing.assert_array_equal(pixels.reshape(120, 160), expected)
    finally:
        shut_window(app, win)
