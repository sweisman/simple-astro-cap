"""ZWO backend behaviour found on the first hardware run (ASI678MM, SDK 1.41)."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import Mock, call

import pytest

from simple_astro_cap.camera.abc import ROI
from simple_astro_cap.camera.asi.backend import AsiCamera
from simple_astro_cap.camera.asi.constants import ControlType, ImgType
from simple_astro_cap.camera.asi.sdk import AsiError, AsiSdk

ASI_ID = "ZWO ASI678MM-3"


@pytest.fixture
def sdk(monkeypatch):
    fake = Mock(spec=AsiSdk)
    fake.get_num_cameras.return_value = 1
    fake.get_camera_property.return_value = SimpleNamespace(
        Name=b"ZWO ASI678MM", CameraID=3, MaxWidth=3840, MaxHeight=2160, PixelSize=2.0,
        BitDepth=12, IsColorCam=0, BayerPattern=0,
        SupportedBins=[1, 2, 3, 4, 0], SupportedVideoFormat=[0, 2, -1])
    fake.get_control_value.return_value = (30, False)
    monkeypatch.setattr(AsiCamera, "_sdk", fake)
    return fake


def _connect(roi: ROI | None = None) -> AsiCamera:
    cam = AsiCamera()
    cam.pre_open(ASI_ID)
    if roi is not None:
        cam.set_connect_roi(roi)
    cam.connect(ASI_ID)
    return cam


def test_connect_does_not_throttle_the_frame_rate(sdk):
    """Measured at full frame, 8-bit: bandwidth 100 gives 47 fps, 70 gives 34, 40 gave 19."""
    _connect()
    assert call(3, ControlType.BANDWIDTHOVERLOAD, 100) in sdk.set_control_value.call_args_list


def test_connect_turns_on_hardware_binning(sdk):
    """2x2 at full frame: 75 fps on the sensor, 18 in the SDK's software (which
    dropped as many frames again)."""
    _connect()
    assert call(3, ControlType.HARDWARE_BIN, 1) in sdk.set_control_value.call_args_list


def test_a_camera_without_hardware_binning_still_connects(sdk):
    def refuse(camera_id, control, value, auto=False):
        if control == ControlType.HARDWARE_BIN:
            raise AsiError("ASISetControlValue", 3)

    sdk.set_control_value.side_effect = refuse
    assert _connect().is_connected()


def test_binning_keeps_the_region_chosen_at_connect(sdk):
    """2x2 on a 1920x1080 region switched to the whole sensor; 1x1 then stayed there."""
    cam = _connect(ROI(960, 540, 1920, 1080))
    sdk.reset_mock()

    cam.set_bin_mode(2)
    sdk.set_roi_format.assert_called_once_with(3, 960, 540, 2, ImgType.RAW8)
    sdk.set_start_pos.assert_called_once_with(3, 480, 270)  # binned coordinates
    assert cam.get_roi() == ROI(480, 270, 960, 540)

    cam.set_bin_mode(1)
    assert cam.get_roi() == ROI(960, 540, 1920, 1080)
    sdk.set_start_pos.assert_called_with(3, 960, 540)


def test_a_binned_region_is_rounded_to_what_the_sdk_accepts(sdk):
    """ASISetROIFormat requires width % 8 == 0 and height % 2 == 0."""
    cam = _connect(ROI(960, 540, 1920, 1080))
    cam.set_bin_mode(3)  # 640 x 360 fits; x, y round down
    assert cam.get_roi() == ROI(320, 180, 640, 360)
    cam.set_bin_mode(4)
    assert cam.get_roi() == ROI(240, 135, 480, 270)


def test_a_region_set_while_binned_is_the_one_binning_returns_to(sdk):
    cam = _connect()
    cam.set_bin_mode(2)
    cam.set_roi(ROI(100, 50, 800, 600))  # binned pixels
    cam.set_bin_mode(1)
    assert cam.get_roi() == ROI(200, 100, 1600, 1200)
