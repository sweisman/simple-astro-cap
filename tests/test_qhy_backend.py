"""QHY backend against a scripted SDK, and its constants against the vendor header."""

from __future__ import annotations

import shutil
import subprocess
import time
from pathlib import Path
from unittest.mock import Mock

import pytest

from simple_astro_cap.camera.abc import ROI, Param
from simple_astro_cap.camera.qhy.backend import QhyCamera
from simple_astro_cap.camera.qhy.constants import QHYCCD_ERROR, ControlId, HdrMode
from simple_astro_cap.camera.qhy.sdk import QhyError, QhySdk
from simple_astro_cap.pipeline.simple import SimpleHarness

W, H = 32, 24
CAMERA = "QHY5III585M-0123456789abcdef"

# Python names that differ from the header by more than a CONTROL_ prefix.
_HEADER_NAMES = {
    "HUMIDITY": "CAM_HUMIDITY",
    "PRESSURE": "CAM_PRESSURE",
    "CAM_AUTOEXPOSURE": "CONTROL_AUTOEXPOSURE",
    "CONTROL_HDR_L_K": "CONTROL_HDR_L_k",
    "CONTROL_HDR_L_B": "CONTROL_HDR_L_b",
    "CONTROL_HDR_X": "CONTROL_HDR_x",
    "CONTROL_HDR_SHOWKB": "CONTROL_HDR_showKB",
}


def _header_name(member: ControlId) -> str:
    name = member.name
    if name in _HEADER_NAMES:
        return _HEADER_NAMES[name]
    return name if name.startswith(("CAM_", "CONTROL_")) else "CONTROL_" + name


@pytest.fixture
def sdk(monkeypatch):
    """A QhySdk stand-in that accepts everything until a test says otherwise."""
    fake = Mock(spec=QhySdk)
    fake.open.side_effect = lambda camera_id: object()
    fake.get_chip_info.return_value = (0.0, 0.0, W, H, 2.9, 2.9, 16)
    fake.get_effective_area.return_value = (0, 0, W, H)
    fake.get_mem_length.return_value = W * H * 2
    fake.is_control_available.return_value = True
    fake.get_live_frame.return_value = None
    fake.get_read_mode_names.return_value = ["Full Resolution"]
    fake.get_read_mode.return_value = 0
    monkeypatch.setattr(QhyCamera, "_sdk", fake)
    monkeypatch.setattr(QhyCamera, "_sdk_initialized", True)
    return fake


def test_control_ids_match_the_vendor_header(tmp_path):
    """The header's /*NN*/ comments drift; only the compiler knows the values."""
    headers = sorted(Path(__file__).resolve().parents[1].glob(
        "vendor-cache/*/usr/local/include/qhyccdstruct.h"))
    compiler = shutil.which("g++")
    if not headers or compiler is None:
        pytest.skip("needs the fetched QHY SDK headers and g++")
    lines = ["#include <stdio.h>", '#include "qhyccdstruct.h"', "int main(){"]
    lines += [f'printf("{m.name} %d\\n", (int){_header_name(m)});' for m in ControlId]
    lines.append("return 0;}")
    source = tmp_path / "ids.cpp"
    source.write_text("\n".join(lines))
    exe = tmp_path / "ids"
    subprocess.run([compiler, "-I", str(headers[-1].parent), "-o", str(exe), str(source)],
                   check=True, capture_output=True)
    compiled = dict(line.split() for line in subprocess.run(
        [str(exe)], check=True, capture_output=True, text=True).stdout.splitlines())
    wrong = {m.name: (int(m), int(compiled[m.name]))
             for m in ControlId if int(m) != int(compiled[m.name])}
    assert not wrong, f"(ours, header): {wrong}"


def test_capability_ids_the_backend_relies_on():
    # Pinned from the compiled SDK 25.09.29 header, for checkouts without it.
    assert {m.name: int(m) for m in (
        ControlId.CAM_BIN1X1MODE, ControlId.CAM_BIN2X2MODE, ControlId.CAM_BIN3X3MODE,
        ControlId.CAM_BIN4X4MODE, ControlId.CAM_8BITS, ControlId.CAM_16BITS,
        ControlId.CAM_IS_COLOR, ControlId.CAM_AUTOEXPOSURE, ControlId.CONTROL_HDR,
    )} == {
        "CAM_BIN1X1MODE": 21, "CAM_BIN2X2MODE": 22, "CAM_BIN3X3MODE": 23,
        "CAM_BIN4X4MODE": 24, "CAM_8BITS": 34, "CAM_16BITS": 35,
        "CAM_IS_COLOR": 59, "CAM_AUTOEXPOSURE": 88, "CONTROL_HDR": 1029,
    }


@pytest.mark.parametrize("pre_opened", [True, False])
def test_a_failed_connect_keeps_the_open_handle_for_the_retry(sdk, pre_opened):
    cam = QhyCamera()
    if pre_opened:
        cam.pre_open(CAMERA)
    sdk.init_camera.side_effect = QhyError("InitQHYCCD", QHYCCD_ERROR)
    with pytest.raises(QhyError):
        cam.connect(CAMERA)
    assert not cam.is_connected()

    sdk.init_camera.side_effect = None
    cam.connect(CAMERA)
    assert cam.is_connected()
    # Opening twice leaks the first handle; close-then-reopen breaks the SDK.
    assert sdk.open.call_count == 1
    assert sdk.close.call_count == 0


def test_a_handle_kept_after_a_failed_connect_is_released_for_another_camera(sdk):
    cam = QhyCamera()
    sdk.init_camera.side_effect = QhyError("InitQHYCCD", QHYCCD_ERROR)
    with pytest.raises(QhyError):
        cam.connect(CAMERA)
    first = sdk.open.call_args_list
    cam.pre_open("QHY5III678M-ffff")
    assert len(first) == 2 and sdk.close.call_count == 1


def test_frame_buffer_holds_a_full_16_bit_frame_whatever_the_sdk_reports(sdk):
    sdk.get_mem_length.return_value = 10
    cam = QhyCamera()
    cam.connect(CAMERA)
    assert len(cam._frame_buf) >= W * H * 2


def test_probing_bin_modes_puts_the_resolution_back(sdk):
    cam = QhyCamera()
    cam.connect(CAMERA)
    sdk.reset_mock()
    assert cam.get_supported_bin_modes() == [1, 2, 3, 4]
    names = [call[0] for call in sdk.method_calls]
    assert names[-2:] == ["set_bin_mode", "set_resolution"]
    assert sdk.set_resolution.call_args.args[1:] == (0, 0, W, H)


def test_an_idle_camera_does_not_spin_the_capture_thread(sdk):
    """GetQHYCCDLiveFrame returns immediately when no frame is ready."""
    cam = QhyCamera()
    cam.connect(CAMERA)
    harness = SimpleHarness(cam)
    harness.start()
    time.sleep(0.2)
    assert harness.stop()
    assert sdk.get_live_frame.call_count < 400  # ~1 kHz, not a busy loop


def test_a_parameter_the_sdk_cannot_read_is_an_error_not_a_value():
    sdk = QhySdk.__new__(QhySdk)
    sdk._lib = Mock()
    sdk._lib.GetQHYCCDParam.return_value = float(QHYCCD_ERROR)
    with pytest.raises(QhyError):
        sdk.get_param(object(), ControlId.EXPOSURE)
    sdk._lib.GetQHYCCDParam.return_value = 20000.0
    assert sdk.get_param(object(), ControlId.EXPOSURE) == 20000.0


@pytest.mark.parametrize("bits", [8, 16])
def test_585m_does_not_offer_the_sdks_inert_auto_controls(sdk, bits):
    cam = QhyCamera()
    cam.set_connect_bit_depth(bits)
    cam.connect(CAMERA)
    assert not cam.supports_auto_exposure()
    assert not cam.supports_auto_gain()
    with pytest.raises(NotImplementedError):
        cam.set_auto_exposure(True)
    with pytest.raises(NotImplementedError):
        cam.set_auto_gain(True)


def test_other_qhy_hardware_auto_is_8_bit_only_and_uses_the_combined_mode(sdk):
    cam = QhyCamera()
    cam.connect("QHY-other")
    assert cam.supports_auto_exposure() and cam.supports_auto_gain()
    cam.set_auto_exposure(True)
    assert sdk.set_param.call_args.args[1:] == (ControlId.CAM_AUTOEXPOSURE, 3.0)
    cam.set_auto_gain(False)
    assert sdk.set_param.call_args.args[1:] == (ControlId.CAM_AUTOEXPOSURE, 0.0)
    cam.disconnect()
    cam.set_connect_bit_depth(16)
    cam.connect("QHY-other")
    assert not cam.supports_auto_exposure() and not cam.supports_auto_gain()


def test_auto_exposure_reads_as_off_when_the_sdk_cannot_say(sdk):
    cam = QhyCamera()
    cam.connect(CAMERA)
    sdk.get_param.side_effect = QhyError("GetQHYCCDParam(88)", QHYCCD_ERROR)
    assert cam.get_auto_exposure() is False


HDR_MODES = ["Full Resolution", "Linearity HDR"]


def test_hdr_is_offered_when_the_camera_has_an_hdr_read_mode(sdk):
    """The SDK reports CONTROL_HDR as available on every IMX585 body and
    accepts writes to it, but ignores them outside the "Linearity HDR" read
    mode. A QHY5III585M listed only "Full Resolution" with FPGA 23.11.11 and
    both modes with 24.12.6."""
    cam = QhyCamera()
    cam.pre_open(CAMERA)
    assert cam.get_pre_open_info().has_hdr is False
    cam.set_connect_bit_depth(16)
    cam.set_connect_hdr(True)
    cam.connect(CAMERA)
    assert cam.supports_hdr() is False and cam.get_hdr() is False
    sdk.set_read_mode.assert_not_called()       # a camera without the mode is left alone
    cam.disconnect()

    sdk.get_read_mode_names.return_value = HDR_MODES
    cam.pre_open(CAMERA)
    assert cam.get_pre_open_info().has_hdr is True
    cam.set_connect_hdr(False)
    cam.connect(CAMERA)
    assert cam.supports_hdr() is True and cam.get_hdr() is False


def test_hdr_is_the_read_mode_chosen_before_the_camera_is_initialised(sdk):
    sdk.get_read_mode_names.return_value = HDR_MODES
    cam = QhyCamera()
    cam.set_connect_bit_depth(16)
    cam.set_connect_hdr(True)
    cam.connect(CAMERA)
    order = [c[0] for c in sdk.mock_calls if c[0] in ("set_stream_mode", "set_read_mode", "init_camera")]
    assert order == ["set_stream_mode", "set_read_mode", "init_camera"]
    assert sdk.set_read_mode.call_args.args[1] == 1
    assert cam.get_hdr() is True and cam.hdr_needs_reconnect() is True
    # On is "splice". "Calibrate" returned the low-gain channel alone on the camera.
    cam.set_hdr(True)
    written = {c.args[2] for c in sdk.set_param.call_args_list if c.args[1] == ControlId.CONTROL_HDR}
    assert written == {float(HdrMode.SPLICE)}
    with pytest.raises(RuntimeError, match="reconnect"):
        cam.set_hdr(False)
    cam.disconnect()
    assert cam.get_hdr() is False

    cam.set_connect_hdr(False)
    cam.connect(CAMERA)
    assert sdk.set_read_mode.call_args.args[1] == 0     # back to Full Resolution, not left in HDR
    assert cam.get_hdr() is False
    cam.set_hdr(False)                                  # confirming what connect chose is fine
    with pytest.raises(RuntimeError, match="reconnect"):
        cam.set_hdr(True)


def test_the_hdr_read_mode_is_not_taken_at_8_bit(sdk):
    sdk.get_read_mode_names.return_value = HDR_MODES
    cam = QhyCamera()
    cam.set_connect_bit_depth(8)
    cam.set_connect_hdr(True)
    cam.connect(CAMERA)
    assert sdk.set_read_mode.call_args.args[1] == 0 and cam.get_hdr() is False


def test_native_hdr_keeps_one_by_one_after_splicing_is_enabled(sdk):
    sdk.get_read_mode_names.return_value = HDR_MODES
    cam = QhyCamera()
    cam.set_connect_bit_depth(16)
    cam.set_connect_hdr(True)
    cam.connect(CAMERA)
    sdk.set_bin_mode.reset_mock()
    assert cam.get_supported_bin_modes() == [1]
    sdk.set_bin_mode.assert_not_called()
    cam.disconnect()


def test_hdr_is_not_offered_when_the_read_modes_cannot_be_queried(sdk):
    sdk.get_read_mode_names.side_effect = QhyError("GetQHYCCDNumberOfReadModes", QHYCCD_ERROR)
    cam = QhyCamera()
    cam.connect(CAMERA)
    assert cam.supports_hdr() is False


def test_connect_does_not_throttle_the_frame_rate(sdk):
    """USB traffic 30 held a QHY5III585M to 6 fps at full frame; 0 gives 41."""
    cam = QhyCamera()
    cam.connect(CAMERA)
    traffic = [call.args[2] for call in sdk.set_param.call_args_list
               if call.args[1] == ControlId.USBTRAFFIC]
    assert traffic == [0.0]


def test_usb_traffic_set_with_the_stream_stopped_waits_for_the_stream(sdk):
    """Changed between two live sessions it made the SDK return stale and
    all-zero frames and corrupt its heap (QHY5III585M). While streaming it
    is safe."""
    cam = QhyCamera()
    cam.connect(CAMERA)
    sdk.reset_mock()
    cam.set_param(Param.USB_TRAFFIC, 10.0)
    assert sdk.set_param.call_args_list == []
    assert cam.get_param(Param.USB_TRAFFIC) == 10.0  # what the camera is going to
    cam.start_live()
    assert [c.args[1:] for c in sdk.set_param.call_args_list] == [(ControlId.USBTRAFFIC, 10.0)]
    order = [c[0] for c in sdk.method_calls]
    assert order.index("begin_live") < order.index("set_param")
    cam.set_param(Param.USB_TRAFFIC, 5.0)  # streaming: goes at once
    assert sdk.set_param.call_args.args[1:] == (ControlId.USBTRAFFIC, 5.0)
    cam.stop_live()
    cam.start_live()
    assert sdk.set_param.call_count == 2  # nothing was waiting: not written again


def test_usb_traffic_that_the_camera_then_refuses_does_not_stop_the_stream(sdk):
    cam = QhyCamera()
    cam.connect(CAMERA)
    cam.set_param(Param.USB_TRAFFIC, 10.0)
    sdk.set_param.side_effect = QhyError("SetQHYCCDParam", QHYCCD_ERROR)
    cam.start_live()
    assert cam.is_live()


def test_binning_keeps_the_region_chosen_at_connect(sdk):
    """Seen on a QHY5III585M: 2x2 on a 1920x1080 region switched to the whole
    sensor (1928x1090), and going back to 1x1 left it at full frame."""
    region = ROI(8, 4, 16, 12)
    cam = QhyCamera()
    cam.set_connect_roi(region)
    cam.connect(CAMERA)
    cam.set_bin_mode(2)
    assert cam.get_roi() == ROI(4, 2, 8, 6)
    assert sdk.set_resolution.call_args.args[1:] == (4, 2, 8, 6)
    cam.set_bin_mode(1)
    assert cam.get_roi() == region
    assert sdk.set_resolution.call_args.args[1:] == (8, 4, 16, 12)


def test_pre_open_reports_the_deepest_bit_depth_not_the_last_one_used(sdk):
    """GetQHYCCDChipInfo's bpp is the current transfer depth: 8 after an
    8-bit session, although the camera does 16."""
    sdk.get_chip_info.return_value = (0.0, 0.0, W, H, 2.9, 2.9, 8)
    cam = QhyCamera()
    cam.pre_open(CAMERA)
    assert cam.get_pre_open_info().max_bit_depth == 16


def _session(cam: QhyCamera) -> None:
    """Everything the GUI does to a camera between selecting and releasing it."""
    cam.pre_open(CAMERA)
    cam.set_connect_bit_depth(16)
    cam.connect(CAMERA)
    cam.get_info()
    cam.get_supported_bin_modes()
    cam.get_supported_bit_depths()
    cam.get_param_range(Param.GAIN)
    cam.set_exposure(1000.0)
    cam.set_gain(10.0)
    cam.get_exposure()
    cam.get_sensor_temperature()
    cam.supports_auto_exposure()
    cam.get_hdr()
    cam.start_live()
    assert cam.get_live_frame(timeout_ms=10).data.shape == (H, W)
    cam.stop_live()
    cam.set_bin_mode(2)
    cam.start_live()
    cam.stop_live()
    cam.disconnect()


@pytest.mark.parametrize("failing_call", [n for n in dir(QhySdk) if not n.startswith("_")])
def test_any_one_sdk_call_failing_is_survivable(sdk, failing_call):
    """Whatever the SDK refuses, the backend raises a clean error, can still
    be disconnected, and works again once the SDK does."""
    sdk.get_live_frame.return_value = (W, H, 16, 1)
    sdk.get_param.return_value = 30.0
    sdk.get_param_min_max_step.return_value = (0.0, 100.0, 1.0)
    cam = QhyCamera()
    call = getattr(sdk, failing_call)
    healthy = call.side_effect
    call.side_effect = QhyError(failing_call, QHYCCD_ERROR)
    try:
        _session(cam)
    except RuntimeError:  # QhyError is one; anything else is a backend bug
        pass
    cam.disconnect()
    assert not cam.is_live()

    call.side_effect = healthy
    _session(cam)
    assert not cam.is_connected()
