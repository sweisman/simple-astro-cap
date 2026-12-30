"""ASI, Player One, Touptek and MultiCamera against SDKs that fail or surprise."""

from __future__ import annotations

import ctypes
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from simple_astro_cap.camera.abc import ROI, CameraInfo, Param
from simple_astro_cap.camera.asi.backend import AsiCamera
from simple_astro_cap.camera.asi.constants import ImgType
from simple_astro_cap.camera.asi.sdk import AsiError, AsiSdk
from simple_astro_cap.camera.multi import MultiCamera
from simple_astro_cap.camera.playerone.backend import PlayerOneCamera
from simple_astro_cap.camera.playerone.constants import POAErrors
from simple_astro_cap.camera.playerone.sdk import PlayerOneError, PlayerOneSdk
from simple_astro_cap.camera.touptek.backend import ToupcamCamera
from simple_astro_cap.camera.touptek.sdk import ToupcamSdk

STOP_FAILURES = [
    (AsiCamera, "stop_video_capture", AsiError("ASIStopVideoCapture", 16)),
    (PlayerOneCamera, "stop_exposure", PlayerOneError("POAStopExposure", 16)),
]


def _streaming(cls, monkeypatch, sdk):
    cam = cls()
    cam._connected = cam._live = True
    cam._camera_id = 3
    cam._roi = ROI(0, 0, 8, 4)
    cam._frame_buf = (ctypes.c_uint8 * 32)()
    monkeypatch.setattr(cam, "_get_sdk", lambda: sdk)
    return cam


def _info(width: int, height: int) -> CameraInfo:
    return CameraInfo(camera_id="cam-3", model="cam", sensor_width=width,
                      sensor_height=height, pixel_width_um=2.0, pixel_height_um=2.0,
                      max_bit_depth=16, is_color=False)


@pytest.mark.parametrize("cls,read,write", [
    (AsiCamera, "get_control_value", "set_control_value"),
    (PlayerOneCamera, "get_config", "set_config"),
])
def test_auto_flags_follow_only_successful_writes_and_clear_on_disconnect(
        cls, read, write, monkeypatch):
    sdk = Mock()
    cam = _streaming(cls, monkeypatch, sdk)
    getattr(sdk, read).return_value = (20, False)
    setter = getattr(sdk, write)
    setter.side_effect = RuntimeError("control rejected")
    for change in (cam.set_auto_gain, cam.set_auto_exposure):
        with pytest.raises(RuntimeError):
            change(True)
    setter.side_effect = None
    cam.set_gain(25)
    cam.set_exposure(4000)
    assert not any(c.kwargs["auto"] for c in setter.call_args_list[-2:])
    cam.set_auto_gain(True)
    cam.set_auto_exposure(True)
    cam.disconnect()
    assert not cam._auto_gain and not cam._auto_exposure


@pytest.mark.parametrize("cls,stop_call,error", STOP_FAILURES)
def test_a_failed_stop_still_leaves_the_stream_marked_stopped(
        monkeypatch, cls, stop_call, error):
    sdk = Mock()
    getattr(sdk, stop_call).side_effect = error
    cam = _streaming(cls, monkeypatch, sdk)
    with pytest.raises(type(error)):
        cam.stop_live()
    assert not cam.is_live()


@pytest.mark.parametrize("cls,stop_call,error", STOP_FAILURES)
def test_disconnect_closes_the_camera_when_it_cannot_be_stopped(
        monkeypatch, cls, stop_call, error):
    """Unplug, then Disconnect: the handle must be released, not kept forever."""
    sdk = Mock()
    getattr(sdk, stop_call).side_effect = error
    cam = _streaming(cls, monkeypatch, sdk)
    cam.disconnect()
    sdk.close_camera.assert_called_once_with(3)
    assert not cam.is_connected() and not cam.is_live()


def test_multicamera_forgets_a_backend_whose_disconnect_failed(monkeypatch):
    monkeypatch.setattr(MultiCamera, "_try_add_backend", lambda self, name, factory: None)
    multi = MultiCamera()
    backend = Mock()
    backend.disconnect.side_effect = RuntimeError("close failed")
    backend.is_connected.return_value = True
    multi._active = backend
    with pytest.raises(RuntimeError):
        multi.disconnect()
    assert not multi.is_connected()


def test_asi_binned_size_is_rounded_to_what_the_sdk_accepts(monkeypatch):
    """ASISetROIFormat requires width % 8 == 0 and height % 2 == 0."""
    sdk = Mock()
    cam = _streaming(AsiCamera, monkeypatch, sdk)
    cam._live = False
    cam._info = _info(1936, 1096)  # bin 3 -> 645 x 365
    cam.set_bin_mode(3)
    sdk.set_roi_format.assert_called_once_with(3, 640, 364, 3, ImgType.RAW8)
    assert cam.get_roi() == ROI(0, 0, 640, 364)
    assert ctypes.sizeof(cam._frame_buf) == 640 * 364


def test_asi_buffer_follows_the_size_the_sdk_accepted_when_positioning_fails(monkeypatch):
    sdk = Mock()
    sdk.set_start_pos.side_effect = AsiError("ASISetStartPos", 13)
    cam = _streaming(AsiCamera, monkeypatch, sdk)
    cam._live = False
    with pytest.raises(AsiError):
        cam.set_roi(ROI(8, 8, 64, 48))
    roi = cam.get_roi()
    assert (roi.width, roi.height) == (64, 48)  # what the camera now delivers
    assert ctypes.sizeof(cam._frame_buf) == 64 * 48


def test_player_one_temperature_is_read_as_degrees(monkeypatch):
    """POA_TEMPERATURE is VAL_FLOAT in C, not an integer in tenths."""
    sdk = PlayerOneSdk.__new__(PlayerOneSdk)
    sdk._lib = Mock()

    def get_config(cam_id, config_id, value, is_auto):
        value._obj.floatValue = 23.5
        return 0

    sdk._lib.POAGetConfig.side_effect = get_config
    cam = _streaming(PlayerOneCamera, monkeypatch, sdk)
    assert cam.get_sensor_temperature() == pytest.approx(23.5)


def test_player_one_size_is_aligned_before_the_sdk_adjusts_it(monkeypatch):
    """POASetImageSize silently changes sizes that are not width%4, height%2."""
    sdk = Mock()
    cam = _streaming(PlayerOneCamera, monkeypatch, sdk)
    cam._live = False
    cam._info = _info(1936, 1097)  # bin 3 -> 645 x 365
    cam.set_bin_mode(3)
    sdk.set_image_size.assert_called_once_with(3, 644, 364)
    assert cam.get_roi() == ROI(0, 0, 644, 364)
    assert ctypes.sizeof(cam._frame_buf) == 644 * 364


def test_player_one_error_codes_match_the_vendor_header():
    assert {code.name: int(code) for code in POAErrors if int(code) >= 8} == {
        "ERROR_EXPOSURE_FAILED": 8, "ERROR_TIMEOUT": 9, "ERROR_SIZE_LESS": 10,
        "ERROR_EXPOSING": 11, "ERROR_POINTER": 12, "ERROR_CONF_CANNOT_WRITE": 13,
        "ERROR_CONF_CANNOT_READ": 14, "ERROR_ACCESS_DENIED": 15,
        "ERROR_OPERATION_FAILED": 16, "ERROR_MEMORY_FAILED": 17,
    }


def _touptek(monkeypatch, sdk):
    cam = ToupcamCamera()
    monkeypatch.setattr(cam, "_get_sdk", lambda: sdk)
    monkeypatch.setattr(cam, "_parse_device_id", lambda camera_id: b"dev")
    monkeypatch.setattr(cam, "_query_info", lambda camera_id, handle: _info(64, 48))
    return cam


def test_touptek_buffer_is_sized_from_what_the_camera_will_deliver(monkeypatch):
    """PullImage is not told the buffer length; a smaller requested ROI must
    not shrink the buffer below the frame the SDK writes."""
    sdk = Mock()
    sdk.get_size.return_value = (64, 48)
    sdk.get_exp_time_range.return_value = sdk.get_expo_again_range.return_value = (1, 2, 1)
    cam = _touptek(monkeypatch, sdk)
    cam.set_connect_bit_depth(16)
    cam.set_connect_roi(ROI(16, 12, 32, 24))
    cam.connect("Touptek-dev")
    assert cam.get_roi() == ROI(0, 0, 64, 48)
    assert ctypes.sizeof(cam._frame_buf) >= 64 * 48 * 2

    sdk.get_size.return_value = (128, 96)  # the SDK picked another preset
    cam.set_roi(ROI(0, 0, 100, 80))
    assert cam.get_roi() == ROI(0, 0, 128, 96)
    assert ctypes.sizeof(cam._frame_buf) >= 128 * 96 * 2


def test_touptek_offers_16_bit_output_on_12_and_14_bit_sensors(monkeypatch):
    sdk = Mock()
    sdk.get_max_bit_depth.return_value = 12
    cam = _touptek(monkeypatch, sdk)
    cam._connected = True
    assert cam.get_supported_bit_depths() == [8, 16]


def test_touptek_sdk_wrapper_matches_the_vendor_header():
    sdk = ToupcamSdk.__new__(ToupcamSdk)
    sdk._lib = Mock()
    # Toupcam_get_MonoMode: S_OK (0) is mono, S_FALSE (1) is colour.
    sdk._lib.Toupcam_get_MonoMode.return_value = 0
    assert sdk.get_mono_mode(object()) is True
    sdk._lib.Toupcam_get_MonoMode.return_value = 1
    assert sdk.get_mono_mode(object()) is False
    # rowPitch -1: rows are never padded past width * bytes-per-pixel.
    sdk._lib.Toupcam_PullImageV3.return_value = 0
    sdk.pull_image_v3(object(), (ctypes.c_uint8 * 4)(), 8)
    assert sdk._lib.Toupcam_PullImageV3.call_args.args[4] == -1


ASI_ID = "ZWO ASI678MM-3"


def _asi_session(cam: AsiCamera) -> None:
    """Everything the GUI does to a camera between selecting and releasing it."""
    cam.pre_open(ASI_ID)
    cam.set_connect_bit_depth(16)
    cam.connect(ASI_ID)
    cam.get_info()
    cam.get_supported_bin_modes()
    cam.get_supported_bit_depths()
    cam.get_param_range(Param.GAIN)
    cam.set_exposure(1000.0)
    cam.set_gain(10.0)
    cam.get_exposure()
    cam.get_sensor_temperature()
    cam.supports_auto_exposure()
    cam.start_live()
    assert cam.get_live_frame(timeout_ms=10).data.shape == (48, 64)
    cam.sdk_dropped_frames()
    cam.stop_live()
    cam.set_bin_mode(2)
    cam.start_live()
    cam.stop_live()
    cam.disconnect()


@pytest.mark.parametrize("failing_call", [n for n in dir(AsiSdk) if not n.startswith("_")])
def test_any_one_asi_sdk_call_failing_is_survivable(monkeypatch, failing_call):
    """Whatever the SDK refuses, the backend raises a clean error, can still
    be disconnected, and works again once the SDK does."""
    sdk = Mock(spec=AsiSdk)
    sdk.get_num_cameras.return_value = 1
    sdk.get_camera_property.return_value = SimpleNamespace(
        Name=b"ZWO ASI678MM", CameraID=3, MaxWidth=64, MaxHeight=48, PixelSize=2.0,
        BitDepth=12, IsColorCam=0, BayerPattern=0,
        SupportedBins=[1, 2, 4, 0], SupportedVideoFormat=[0, 2, -1])
    sdk.get_control_value.return_value = (30, False)
    sdk.get_num_controls.return_value = 0
    sdk.get_video_data.return_value = True
    sdk.get_dropped_frames.return_value = 0
    monkeypatch.setattr(AsiCamera, "_sdk", sdk)
    cam = AsiCamera()
    call = getattr(sdk, failing_call)
    call.side_effect = AsiError(failing_call, 16)
    try:
        _asi_session(cam)
    except RuntimeError:  # AsiError is one; anything else is a backend bug
        pass
    cam.disconnect()
    assert not cam.is_connected() and not cam.is_live()

    call.side_effect = None
    _asi_session(cam)
    assert not cam.is_connected()
