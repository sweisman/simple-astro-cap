"""Regression checks across the camera router, live window and recorded files."""

import threading
import time
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from PIL import Image

pytest.importorskip("PySide6")

from PySide6.QtCore import Qt

from simple_astro_cap import settings
from simple_astro_cap.camera.abc import Param
from simple_astro_cap.camera.asi.backend import AsiCamera
from simple_astro_cap.camera.asi.constants import ControlType
from simple_astro_cap.camera.asi.sdk import AsiSdk
from simple_astro_cap.camera.multi import MultiCamera
from simple_astro_cap.camera.qhy.backend import QhyCamera
from simple_astro_cap.camera.qhy.constants import ControlId
from simple_astro_cap.gui.live_view import compute_zoom_steps

from .conftest import open_window, shut_window, wait_for
from .test_qhy_backend import CAMERA, HDR_MODES, sdk


@pytest.fixture
def prepare(tmp_path, monkeypatch):
    windows = []
    monkeypatch.setattr(MultiCamera, "_try_add_backend", lambda *args: None)

    def start(backend=None, *, bits=16, size=(160, 120), **kwargs):
        app, win, dialogs = open_window(tmp_path, monkeypatch, bits=bits,
                                        size=size, connect=False, **kwargs)
        windows.append((app, win))
        panel = win._camera_panel
        if backend is not None:
            win._camera = MultiCamera()
            win._camera._backends = [backend]
            win._refresh_cameras()
            panel.camera_combo.setCurrentIndex(1)
            panel.bit_depth_combo.setCurrentText(str(bits))
            if isinstance(backend, QhyCamera):
                panel.resolution_combo.setCurrentIndex(3)
        win._on_connect()
        assert not dialogs and win._camera.is_connected(), dialogs
        win._recording_panel.format_combo.setCurrentText("SER")
        return app, win, panel

    yield start
    for app, win in windows:
        shut_window(app, win)


@pytest.fixture
def qhy(prepare, sdk):
    sdk.get_chip_info.return_value = (0., 0., 3856, 2180, 2.9, 2.9, 16)
    sdk.get_effective_area.return_value = (0, 0, 3856, 2180)
    sdk.scan.return_value = 1
    sdk.get_id.return_value = CAMERA
    sdk.get_param_min_max_step.return_value = (0, 600, 1)
    sdk.get_read_mode_names.return_value = HDR_MODES
    sdk.get_param.side_effect = lambda h, ctrl: 9 if ctrl == ControlId.GAIN else 5000
    sdk.is_control_available.side_effect = lambda h, ctrl: ctrl != ControlId.CAM_IS_COLOR
    return prepare(QhyCamera())


def test_native_hdr_keeps_centered_crop(qhy, sdk):
    app, win, panel = qhy
    before = win._camera.get_roi()
    assert before.x > 0 and before.y > 0
    panel.hdr_check.click()
    assert win._camera.get_hdr()
    after = sdk.set_resolution.call_args.args[1:]
    assert after == (before.x, before.y, before.width, before.height)
    panel.hdr_check.click()
    assert not win._camera.get_hdr()
    assert win._camera.get_roi() == before


def test_native_hdr_failure_cannot_leave_unlabelled_hdr(qhy, sdk):
    app, win, panel = qhy
    writes = []

    def reject_repeat(h, ctrl, val):
        if ctrl == ControlId.CONTROL_HDR:
            writes.append(val)
            if len(writes) == 2:
                raise RuntimeError("injected rejection of repeated splice command")

    sdk.set_param.side_effect = reject_repeat
    panel.hdr_check.click()
    assert win._camera.get_hdr() and panel.hdr_check.isChecked()
    assert win._hdr_stretch is not None and len(writes) == 1


@pytest.mark.parametrize("failure", ["stop", "write", "after_write"])
def test_runtime_hdr_errors_follow_camera_state(prepare, monkeypatch, failure):
    app, win, panel = prepare()
    cam = win._camera
    original = cam.set_hdr

    def fail(enabled):
        if failure == "after_write":
            original(enabled)
        raise RuntimeError("write failed")

    with monkeypatch.context() as mp:
        if failure == "stop":
            mp.setattr(win._harness, "stop", lambda: False)
        else:
            mp.setattr(cam, "set_hdr", fail)
        panel.hdr_check.click()
    actual = cam.get_hdr()
    assert panel.hdr_check.isChecked() == actual == win._settings.hdr
    assert panel.gain_spin.isEnabled() != actual
    assert panel.bin_combo.isEnabled() != actual
    assert (win._hdr_stretch is not None) == actual


def test_failed_hdr_reconnect_restores_previous_preference(qhy, sdk):
    app, win, panel = qhy
    sdk.set_read_mode.side_effect = RuntimeError("read mode refused")
    panel.hdr_check.click()
    assert not win._camera.is_connected()
    assert not win._settings.hdr and not panel.hdr_check.isChecked()
    sdk.set_read_mode.side_effect = None
    win._on_connect()
    assert win._camera.is_connected() and not win._camera.get_hdr()


def test_native_hdr_reconnect_keeps_software_auto(prepare):
    app, win, panel = prepare(hdr_at_connect=True)
    panel.soft_auto_exposure_check.click()
    panel.hdr_check.click()
    assert win._camera.get_hdr()
    assert win._soft_auto is not None and panel.soft_auto_exposure_check.isChecked()
    assert not panel.exposure_spin.isEnabled()


def test_native_hdr_does_not_log_unused_manual_gain(qhy, sdk):
    app, win, panel = qhy
    panel.gain_spin.setValue(122)
    panel.hdr_check.click()
    assert win._camera.get_hdr() and win._camera.get_gain() == 9

    def frame(h, buf):
        time.sleep(0.03)
        return (*panel.selected_resolution, 16, 1)

    sdk.get_live_frame.side_effect = frame
    win._on_start_recording()
    path = win._rec_meta["txt_path"]
    wait_for(app, lambda: win._recorder.frames_written() >= 2)
    win._finish_recording()
    wait_for(app, lambda: win._recorder is None)
    lines = path.read_text().splitlines()
    assert "hdr: hardware" in lines
    assert "start_gain: camera-controlled" in lines
    assert "end_gain: camera-controlled" in lines


@pytest.fixture
def asi_controls(monkeypatch):
    fake = Mock(spec=AsiSdk)
    fake.get_num_cameras.return_value = 1
    fake.get_camera_property.return_value = SimpleNamespace(
        Name=b"ZWO ASI678MM", CameraID=3, MaxWidth=64, MaxHeight=48, PixelSize=2.,
        BitDepth=12, IsColorCam=0, BayerPattern=0, SupportedBins=[1, 2, 4, 0],
        SupportedVideoFormat=[0, 2, -1])
    values = {}
    fake.get_control_value.side_effect = lambda c, which: values.get(which, (30, False))

    def write(c, which, value, auto=False):
        values[which] = (value, auto)

    fake.set_control_value.side_effect = write
    controls = [ControlType.GAIN, ControlType.EXPOSURE, ControlType.BANDWIDTHOVERLOAD]
    fake.get_num_controls.return_value = len(controls)
    fake.get_control_caps.side_effect = lambda c, i: SimpleNamespace(
        ControlType=controls[i], IsAutoSupported=i < 2,
        MinValue=40 if i == 2 else 0, MaxValue=100 if i == 2 else 10000)
    fake.get_video_data.side_effect = lambda *args: (time.sleep(0.01) or True)
    fake.get_dropped_frames.return_value = 0
    monkeypatch.setattr(AsiCamera, "_sdk", fake)
    return fake


def test_asi_manual_controls_stay_manual_after_reconnect(prepare, asi_controls):
    fake = asi_controls
    app, win, panel = prepare(AsiCamera())
    panel.auto_exposure_check.click()
    panel.auto_gain_check.click()
    assert panel.auto_exposure_check.isChecked() and panel.auto_gain_check.isChecked()
    win._on_disconnect()
    fake.set_control_value.reset_mock()
    win._on_connect()
    assert not panel.auto_exposure_check.isChecked() and not panel.auto_gain_check.isChecked()
    assert panel.hdr_check.isEnabled()
    panel.hdr_check.click()
    wait_for(app, lambda: len([call for call in fake.set_control_value.call_args_list
                              if call.args[1] == ControlType.GAIN]) >= 3)
    unintended = [call for call in fake.set_control_value.call_args_list
                  if call.kwargs.get("auto")]
    assert not unintended


def test_asi678mm_bandwidth_changes_only_with_capture_mode(prepare, asi_controls):
    app, win, panel = prepare(AsiCamera(), bits=8)
    spin = panel.usb_traffic_spin

    def check(expected):
        assert spin.isEnabled() and spin.value() == expected
        assert win._camera.get_param(Param.USB_TRAFFIC) == expected

    check(60)
    assert not panel.hdr_check.isEnabled()
    spin.setValue(73)
    win._on_disconnect()
    win._on_connect()
    check(73)
    win._on_disconnect()
    panel.bit_depth_combo.setCurrentText("16")
    win._on_connect()
    check(100)
    spin.setValue(81)
    win._on_start_recording()
    path = win._rec_meta["txt_path"]
    wait_for(app, lambda: win._recorder.frames_written() >= 2)
    check(81)
    spin.setValue(68)
    win._finish_recording()
    wait_for(app, lambda: win._recorder is None)
    check(68)
    assert "usb_traffic: 81\n" in path.read_text()
    assert "usb_traffic=68" in path.read_text()
    panel.hdr_check.click()
    check(40)
    spin.setValue(51)
    panel.star_gain_spin.setValue(360)
    check(51)
    win._on_disconnect()
    win._on_connect()
    assert panel.hdr_check.isChecked()
    check(51)
    panel.hdr_check.click()
    check(100)
    panel.hdr_check.click()
    check(40)
    win._on_disconnect()
    panel.bit_depth_combo.setCurrentText("8")
    win._on_connect()
    check(60)
    assert not panel.hdr_check.isEnabled()


def test_asi678mm_saved_override_belongs_to_the_active_mode(prepare, asi_controls, tmp_path):
    (tmp_path / "settings.json").write_text(
        '{"bit_depth": 16, "hdr": true, "usb_traffic": {"QHY5III585M": 12}}')
    _, win, panel = prepare(AsiCamera())
    assert panel.hdr_check.isChecked() and panel.usb_traffic_spin.value() == 40
    panel.usb_traffic_spin.setValue(53)
    win._on_disconnect()
    settings.save_settings(win._gather_settings())
    _, restored, panel = prepare(AsiCamera())
    assert panel.hdr_check.isChecked() and panel.usb_traffic_spin.value() == 53
    assert restored._camera.get_param(Param.USB_TRAFFIC) == 53
    panel.hdr_check.click()
    assert panel.usb_traffic_spin.value() == 100
    assert restored._gather_settings().usb_traffic == {"QHY5III585M": 12}


def test_asi678mm_refused_preset_leaves_control_usable(prepare, asi_controls):
    _, win, panel = prepare(AsiCamera())
    write = asi_controls.set_control_value.side_effect

    def reject_preset(camera_id, control, value, auto=False):
        if control == ControlType.BANDWIDTHOVERLOAD and value == 40:
            raise RuntimeError("bandwidth refused")
        write(camera_id, control, value, auto)

    asi_controls.set_control_value.side_effect = reject_preset
    panel.hdr_check.click()
    assert "bandwidth refused" in win._status_rec.text()
    assert panel.hdr_check.isChecked() and panel.usb_traffic_spin.value() == 100
    assert panel.usb_traffic_spin.isEnabled()
    panel.usb_traffic_spin.setValue(52)
    assert win._camera.get_param(Param.USB_TRAFFIC) == 52


@pytest.mark.parametrize("model", [b"ZWO ASI678MC", b"ZWO ASI678MM Pro", b"ZWO ASI585MM"])
def test_other_asi_models_keep_their_usb_bandwidth(prepare, asi_controls, model):
    asi_controls.get_camera_property.return_value.Name = model
    _, win, panel = prepare(AsiCamera(), bits=8)
    assert panel.usb_traffic_spin.value() == 100
    panel.usb_traffic_spin.setValue(74)
    win._on_disconnect()
    panel.bit_depth_combo.setCurrentText("16")
    win._on_connect()
    panel.hdr_check.click()
    assert panel.usb_traffic_spin.value() == win._camera.get_param(Param.USB_TRAFFIC) == 74


@pytest.fixture
def software(prepare, monkeypatch):
    monkeypatch.setattr("simple_astro_cap.pipeline.soft_hdr._QUIET_S", 0.1)
    app, win, panel = prepare(native_hdr=False)
    panel.gain_spin.setValue(10)
    panel.star_gain_spin.setValue(100)
    panel.hdr_check.click()
    wait_for(app, lambda: win._soft_hdr.status().merged >= 2, timeout=8)
    return app, win, panel


def test_software_hdr_summary_counts_frames_in_file_after_fps_limit(software):
    app, win, panel = software
    win._recording_panel.frame_count_spin.setValue(3)
    win._recording_panel.time_spin.setValue(3)
    win._on_start_recording()
    path = win._rec_meta["txt_path"]
    wait_for(app, lambda: win._recorder is None, timeout=10)
    lines = path.read_text().splitlines()
    assert "frames_written: 3" in lines
    assert path.with_suffix(".ser").stat().st_size == 178 + 3 * (160 * 120 * 2 + 8)
    actual = next(line for line in lines if line.startswith("hdr_frames_merged:"))
    assert actual == "hdr_frames_merged: 3 of 3"


def test_snapshot_and_recording_start_with_a_fresh_pair(software, monkeypatch):
    app, win, panel = software
    waiting, resume = threading.Event(), threading.Event()
    poll = win._camera.get_live_frame

    def hold_star_frame(*args, **kwargs):
        if win._camera.get_gain() == 100 and not waiting.is_set():
            waiting.set()
            resume.wait(3.)
        return poll(*args, **kwargs)

    monkeypatch.setattr(win._camera, "get_live_frame", hold_star_frame)
    try:
        wait_for(app, waiting.is_set)
        start_ns = time.time_ns()
        win._on_capture_single()
        win._on_start_recording()
    finally:
        resume.set()
    wait_for(app, lambda: win._recorder.frames_written() >= 1 and not win._snap_pending)
    ser_ns = win._recorder.first_frame_utc_ns
    folder = win._recording_panel.output_dir / "snapshots"
    with Image.open(next(folder.glob("*.png"))) as image:
        snapshot_ns = int(image.info["CaptureUnixNs"])
    assert min(ser_ns, snapshot_ns) >= start_ns, (ser_ns - start_ns, snapshot_ns - start_ns)


def test_snapshot_retains_hdr_metadata_while_gui_is_busy(software):
    app, win, panel = software

    delivered = threading.Event()
    win._display_bridge.snapshot_ready.connect(lambda _: delivered.set(),
                                               Qt.ConnectionType.DirectConnection)
    win._on_capture_single()
    assert delivered.wait(2) and win._snap_pending
    panel.hdr_check.click()
    wait_for(app, lambda: not win._snap_pending)
    folder = win._recording_panel.output_dir / "snapshots"
    with Image.open(next(folder.glob("*.png"))) as image:
        assert "software" in image.info.get("Hdr", ""), image.info
        assert image.info["Gain"] == "10" and image.info["HdrStarGain"] == "100"
        assert int(image.info["HdrStarCaptureUnixNs"]) > int(image.info["CaptureUnixNs"])


def test_fallback_session_counts_only_written_merges(software):
    app, win, panel = software
    panel.star_gain_spin.setValue(5)
    wait_for(app, lambda: win._soft_hdr.status().state == "same")
    win._on_start_recording()
    path = win._rec_meta["txt_path"]
    wait_for(app, lambda: win._recorder.frames_written() >= 3)
    win._finish_recording()
    wait_for(app, lambda: win._recorder is None)
    fields = dict(line.split(": ", 1) for line in path.read_text().splitlines() if ": " in line)
    assert fields["hdr_frames_merged"] == f"0 of {fields['frames_written']}"
    assert fields["hdr_gain_ratio"] == "not measured"
    assert "each frame is one pair merged" not in fields["hdr"]


def test_failed_manual_gain_restore_leaves_hdr_active(software, monkeypatch):
    app, win, panel = software

    def fail(value):
        raise RuntimeError("Gain refused")

    monkeypatch.setattr(win._camera, "set_gain", fail)
    panel.hdr_check.click()
    assert panel.hdr_check.isChecked() and win._soft_hdr is not None
    assert not panel.bin_combo.isEnabled() and "Gain refused" in win._status_rec.text()


def test_keyboard_honors_software_auto_exposure(prepare):
    app, win, panel = prepare(hdr_at_connect=True)
    panel.hdr_check.click()
    panel.soft_auto_exposure_check.click()
    assert win._soft_auto is not None and not panel.exposure_spin.isEnabled()
    panel.focus_field("exposure")
    before = panel.get_exposure_us()
    panel.adjust_right()
    assert panel.get_exposure_us() == before


def test_coupled_hardware_auto_gain_disables_software_exposure(prepare):
    app, win, panel = prepare(bits=8)
    cam = win._camera
    cam.supports_auto_gain = lambda: True
    cam.supports_auto_exposure = lambda: True
    cam.auto_exposure_gain_coupled = lambda: True
    calls = []
    cam.set_auto_gain = calls.append
    cam.set_auto_exposure = calls.append
    panel.set_auto_capabilities(True, True)
    panel.soft_auto_exposure_check.click()
    panel.auto_gain_check.click()
    assert calls == [True] and panel.auto_exposure_check.isChecked()
    assert win._soft_auto is None and not panel.soft_auto_exposure_check.isChecked()
    assert not panel.exposure_spin.isEnabled() and not panel.gain_spin.isEnabled()
    panel.soft_auto_exposure_check.click()
    assert calls == [True, False]
    assert not panel.auto_gain_check.isChecked() and panel.gain_spin.isEnabled()


def test_hardware_rejection_does_not_switch_exposure_controller(prepare, monkeypatch):
    app, win, panel = prepare(bits=8)
    cam = win._camera
    monkeypatch.setattr(cam, "supports_auto_exposure", lambda: True)
    panel.set_auto_capabilities(True, False)
    calls = []
    monkeypatch.setattr(cam, "set_auto_exposure", calls.append)
    panel.auto_exposure_check.click()
    assert calls == [True]

    def fail(enabled):
        raise RuntimeError("write rejected")

    monkeypatch.setattr(cam, "set_auto_exposure", fail)
    panel.soft_auto_exposure_check.click()
    assert panel.auto_exposure_check.isChecked() and not panel.soft_auto_exposure_check.isChecked()
    assert win._soft_auto is None
    monkeypatch.setattr(cam, "set_auto_exposure", calls.append)
    panel.soft_auto_exposure_check.click()
    assert win._soft_auto is not None
    monkeypatch.setattr(cam, "set_auto_exposure", fail)
    panel.auto_exposure_check.click()
    assert not panel.auto_exposure_check.isChecked() and panel.soft_auto_exposure_check.isChecked()
    assert win._soft_auto is not None


def test_fixed_zoom_uses_sensor_dimensions(prepare):
    app, win, panel = prepare(size=(160, 120))
    panel.hdr_check.click()
    levels = compute_zoom_steps(160, 120, 60, 45)
    panel.set_zoom_levels(levels)
    panel.zoom_combo.setCurrentIndex(1)
    assert win._live_view.zoom_scale == 0.50
    widget = win._live_view._image_widget
    wait_for(app, lambda: widget._pixmap is not None)
    assert (widget.width(), widget.height()) == (80, 60)
