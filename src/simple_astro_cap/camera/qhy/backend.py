"""QHY camera backend implementing CameraBase."""

from __future__ import annotations

import ctypes
import logging
import time

import numpy as np

from ..abc import CameraBase, CameraInfo, Frame, Param, ParamRange, ROI, stamp_now
from .constants import ControlId, HdrMode, StreamMode
from .sdk import QhyError, QhySdk

log = logging.getLogger(__name__)

# Map our vendor-neutral Param to QHY ControlId
_PARAM_MAP: dict[Param, ControlId] = {
    Param.EXPOSURE: ControlId.EXPOSURE,
    Param.GAIN: ControlId.GAIN,
    Param.OFFSET: ControlId.OFFSET,
    Param.USB_TRAFFIC: ControlId.USBTRAFFIC,
    Param.SPEED: ControlId.SPEED,
    Param.BRIGHTNESS: ControlId.BRIGHTNESS,
    Param.CONTRAST: ControlId.CONTRAST,
    Param.GAMMA: ControlId.GAMMA,
    Param.COOLER_TARGET: ControlId.COOLER,
}

_BIN_CONTROL_MAP: dict[int, ControlId] = {
    1: ControlId.CAM_BIN1X1MODE,
    2: ControlId.CAM_BIN2X2MODE,
    3: ControlId.CAM_BIN3X3MODE,
    4: ControlId.CAM_BIN4X4MODE,
}


class QhyCamera(CameraBase):
    """QHY camera backend using libqhyccd.so via ctypes.

    The QHY SDK requires this initialization order:
      1. OpenQHYCCD
      2. SetQHYCCDStreamMode (before InitQHYCCD)
      3. SetQHYCCDReadMode (before InitQHYCCD)
      4. InitQHYCCD
      5. SetQHYCCDBitsMode
      6. SetQHYCCDBinMode
      7. SetQHYCCDResolution
      8. SetQHYCCDParam (exposure, gain, etc.)
      9. BeginQHYCCDLive

    Bit depth, binning, and resolution must all be set before
    starting live capture. Changing them requires disconnect/reconnect.
    """

    _sdk: QhySdk | None = None
    _sdk_initialized: bool = False

    def __init__(self, lib_path: str | None = None):
        self._lib_path = lib_path
        self._handle = None
        self._pre_open_handle = None
        self._pre_open_camera_id: str | None = None
        self._pre_open_info: CameraInfo | None = None
        self._info: CameraInfo | None = None
        self._connected = False
        self._live = False
        self._pending_traffic: float | None = None  # USB traffic to set once streaming
        self._frame_buf: ctypes.Array | None = None
        self._frame_seq = 0
        self._bit_depth = 8
        self._bin_mode = 1
        self._roi: ROI | None = None
        self._unbinned_roi: ROI | None = None  # the same region in 1x1 pixels
        self._effective_area: tuple[int, int, int, int] | None = None
        # Pre-connect settings (must be set before connect)
        self._pending_bit_depth: int = 8
        self._pending_roi: ROI | None = None
        self._pending_hdr = False
        self._hdr_active = False  # connected in the camera's HDR read mode

    @classmethod
    def _get_sdk(cls, lib_path: str | None = None) -> QhySdk:
        if cls._sdk is None:
            cls._sdk = QhySdk(lib_path)
        return cls._sdk

    @classmethod
    def _ensure_init(cls, lib_path: str | None = None) -> QhySdk:
        sdk = cls._get_sdk(lib_path)
        if not cls._sdk_initialized:
            sdk.init_resource()
            cls._sdk_initialized = True
        return sdk

    @staticmethod
    def enumerate(lib_path: str | None = None) -> list[CameraInfo]:
        sdk = QhyCamera._ensure_init(lib_path)
        count = sdk.scan()
        cameras = []
        for i in range(count):
            cam_id = sdk.get_id(i)
            model = cam_id.split("-")[0] if "-" in cam_id else cam_id
            # NOTE: Do NOT open/close the camera here. Opening then closing
            # corrupts the QHY SDK's internal USB state, causing all subsequent
            # SetStreamMode/InitQHYCCD calls to fail until the camera is
            # physically replugged. Sensor info will be populated on connect().
            cameras.append(
                CameraInfo(
                    camera_id=cam_id,
                    model=model,
                    sensor_width=0,
                    sensor_height=0,
                    pixel_width_um=0.0,
                    pixel_height_um=0.0,
                    max_bit_depth=16,
                    is_color=False,
                )
            )
        return cameras

    def pre_open(self, camera_id: str) -> None:
        """Open camera to query chip info. Handle is kept for connect().

        Do NOT close and reopen — that corrupts QHY SDK USB state.
        """
        sdk = self._ensure_init(self._lib_path)

        # Close previous pre-open if different camera
        if self._pre_open_handle is not None and self._pre_open_camera_id != camera_id:
            try:
                sdk.close(self._pre_open_handle)
            except QhyError:
                pass
            self._pre_open_handle = None

        if self._pre_open_handle is None:
            self._pre_open_handle = sdk.open(camera_id)
            self._pre_open_camera_id = camera_id

        _, _, iw, ih, pw, ph, bpp = sdk.get_chip_info(self._pre_open_handle)
        model = camera_id.split("-")[0] if "-" in camera_id else camera_id
        is_color = sdk.is_control_available(self._pre_open_handle, ControlId.CAM_IS_COLOR)
        self._pre_open_info = CameraInfo(
            camera_id=camera_id,
            model=model,
            sensor_width=iw,
            sensor_height=ih,
            pixel_width_um=pw,
            pixel_height_um=ph,
            # Not bpp: that is the transfer depth last set, 8 after an 8-bit session.
            max_bit_depth=16 if sdk.is_control_available(
                self._pre_open_handle, ControlId.CAM_16BITS) else 8,
            is_color=is_color,
            bayer_pattern="RGGB" if is_color else "",
            has_hdr=self._hdr_read_mode(sdk, self._pre_open_handle) is not None,
        )

    def get_pre_open_info(self) -> CameraInfo | None:
        return self._pre_open_info

    def set_connect_bit_depth(self, bits: int) -> None:
        """Set bit depth to use on next connect. Must be called before connect()."""
        self._pending_bit_depth = bits

    def set_connect_roi(self, roi: ROI | None) -> None:
        """Set ROI to use on next connect. None = full sensor. Must be called before connect()."""
        self._pending_roi = roi

    def set_connect_hdr(self, enabled: bool) -> None:
        """Use the camera's HDR read mode on the next connect, if it has one
        and the connect is 16-bit. Must be called before connect()."""
        self._pending_hdr = enabled

    def connect(self, camera_id: str) -> None:
        if self._connected:
            self.disconnect()

        sdk = self._ensure_init(self._lib_path)

        # Reuse pre-opened handle if available for the same camera
        if self._pre_open_handle is not None and self._pre_open_camera_id == camera_id:
            self._handle = self._pre_open_handle
            self._pre_open_handle = None
            self._pre_open_camera_id = None
        else:
            self._handle = sdk.open(camera_id)

        try:
            self._configure_opened(sdk, camera_id)
        except Exception:
            # Keep the open handle for the next attempt. disconnect() does
            # nothing while not connected, so dropping it here would leak it
            # and a retry would open the camera a second time; closing it is
            # the close-then-reopen sequence that corrupts the SDK's USB state.
            self._pre_open_handle, self._handle = self._handle, None
            self._pre_open_camera_id = camera_id
            self._frame_buf = None
            raise

    def _configure_opened(self, sdk: QhySdk, camera_id: str) -> None:
        # Must set stream mode BEFORE InitQHYCCD
        sdk.set_stream_mode(self._handle, StreamMode.LIVE)
        # The read mode can only be chosen here, before InitQHYCCD, and it is
        # what turns native HDR on or off. A camera with no HDR read mode is
        # left alone: AstroDMx never sets a read mode and those cameras work.
        hdr_mode = self._hdr_read_mode(sdk, self._handle, explain=True)
        self._hdr_active = False
        if hdr_mode is not None:
            self._hdr_active = self._pending_hdr and self._pending_bit_depth == 16
            sdk.set_read_mode(self._handle, hdr_mode if self._hdr_active else 0)
            log.info("Read mode %d (native HDR %s)", hdr_mode if self._hdr_active else 0,
                     "on" if self._hdr_active else "off")
        sdk.init_camera(self._handle)

        # Query chip info
        _, _, iw, ih, pw, ph, bpp = sdk.get_chip_info(self._handle)
        self._effective_area = sdk.get_effective_area(self._handle)
        ex, ey, ew, eh = self._effective_area

        is_color = sdk.is_control_available(self._handle, ControlId.CAM_IS_COLOR)
        self._info = CameraInfo(
            camera_id=camera_id,
            model=camera_id.split("-")[0] if "-" in camera_id else camera_id,
            sensor_width=ew,
            sensor_height=eh,
            pixel_width_um=pw,
            pixel_height_um=ph,
            max_bit_depth=16 if sdk.is_control_available(self._handle, ControlId.CAM_16BITS) else 8,
            is_color=is_color,
            bayer_pattern="RGGB" if is_color else "",
            has_hdr=hdr_mode is not None,
        )

        # Allocate frame buffer
        # The SDK writes frames into this without being told its size, and the
        # length is queried before the bit depth is set: never go below a
        # full-sensor 16-bit frame.
        mem_len = max(sdk.get_mem_length(self._handle), iw * ih * 2, ew * eh * 2)
        self._frame_buf = (ctypes.c_uint8 * mem_len)()

        # Apply pre-connect settings in the required order:
        # 1. Bit depth
        self._bit_depth = self._pending_bit_depth
        sdk.set_bits_mode(self._handle, self._bit_depth)
        log.info("Set bit depth: %d", self._bit_depth)

        # 2. Binning
        self._bin_mode = 1
        sdk.set_bin_mode(self._handle, 1, 1)

        # 3. Resolution (ROI)
        if self._pending_roi is not None:
            self._roi = self._pending_roi
        else:
            self._roi = ROI(ex, ey, ew, eh)
        self._unbinned_roi = self._roi
        sdk.set_resolution(self._handle, self._roi.x, self._roi.y,
                           self._roi.width, self._roi.height)
        log.info("Set resolution: %d,%d %dx%d", self._roi.x, self._roi.y,
                 self._roi.width, self._roi.height)

        # 4. Set default params so camera can produce frames
        # USB traffic adds blanking to every frame. Measured on a QHY5III585M
        # at full frame, 8-bit: 0 -> 41 fps, 10 -> 15, 30 -> 6, 60 -> 3.5.
        for ctrl, val, name in [
            (ControlId.USBTRAFFIC, 0.0, "usbtraffic"),
            (ControlId.EXPOSURE, 20000.0, "exposure"),
            (ControlId.GAIN, 30.0, "gain"),
        ]:
            if sdk.is_control_available(self._handle, ctrl):
                sdk.set_param(self._handle, ctrl, val)
                log.info("Set default %s: %.0f", name, val)
        if self._hdr_active:
            sdk.set_param(self._handle, ControlId.CONTROL_HDR, float(HdrMode.SPLICE))

        self._connected = True
        self._pending_traffic = None
        self._frame_seq = 0
        log.info("Connected to %s (%dx%d %dbit)", camera_id, ew, eh, self._bit_depth)

    def disconnect(self) -> None:
        if not self._connected:
            return
        if self._live:
            self.stop_live()
        sdk = self._get_sdk()
        try:
            sdk.close(self._handle)
        except QhyError:
            pass
        self._handle = None
        self._connected = False
        self._hdr_active = False
        self._info = None
        self._frame_buf = None

    def is_connected(self) -> bool:
        return self._connected

    def get_info(self) -> CameraInfo:
        self._require_connected()
        return self._info  # type: ignore[return-value]

    def get_effective_area(self) -> ROI:
        """Return the full sensor effective area as an ROI."""
        self._require_connected()
        ex, ey, ew, eh = self._effective_area  # type: ignore[misc]
        return ROI(ex, ey, ew, eh)

    def get_param_range(self, param: Param) -> ParamRange | None:
        self._require_connected()
        sdk = self._get_sdk()
        ctrl = _PARAM_MAP.get(param)
        if ctrl is None:
            return None
        if not sdk.is_control_available(self._handle, ctrl):
            return None
        result = sdk.get_param_min_max_step(self._handle, ctrl)
        if result is None:
            return None
        return ParamRange(*result)

    def get_supported_bin_modes(self) -> list[int]:
        """Return bin modes that actually work (validated by trying SetBinMode).

        The SDK's IsControlAvailable can report modes that fail in practice,
        so we try each one and keep only those that succeed.  We restore the
        current bin mode afterwards.
        """
        self._require_connected()
        if self._hdr_active:
            # Linearity HDR requires 1x1. Probing other modes would change
            # the readout after the camera has already enabled splicing.
            return [1]
        sdk = self._get_sdk()
        modes = [1]  # 1x1 always works even if not reported by SDK
        for factor, ctrl in _BIN_CONTROL_MAP.items():
            if factor == 1:
                continue
            if not sdk.is_control_available(self._handle, ctrl):
                continue
            try:
                sdk.set_bin_mode(self._handle, factor, factor)
                modes.append(factor)
            except QhyError:
                log.debug("Bin %dx%d reported available but SetBinMode failed", factor, factor)
        # Restore current bin mode, and the resolution that goes with it
        sdk.set_bin_mode(self._handle, self._bin_mode, self._bin_mode)
        if self._roi is not None:
            sdk.set_resolution(self._handle, self._roi.x, self._roi.y,
                               self._roi.width, self._roi.height)
        return sorted(modes)

    def get_supported_bit_depths(self) -> list[int]:
        self._require_connected()
        sdk = self._get_sdk()
        depths = []
        if sdk.is_control_available(self._handle, ControlId.CAM_8BITS):
            depths.append(8)
        if sdk.is_control_available(self._handle, ControlId.CAM_16BITS):
            depths.append(16)
        return depths

    def set_exposure(self, microseconds: float) -> None:
        self._set_ctrl(ControlId.EXPOSURE, microseconds)

    def get_exposure(self) -> float:
        return self._get_ctrl(ControlId.EXPOSURE)

    def set_gain(self, value: float) -> None:
        self._set_ctrl(ControlId.GAIN, value)

    def get_gain(self) -> float:
        return self._get_ctrl(ControlId.GAIN)

    # --- Auto-exposure ---
    # QHY SDK manual §50: 8-bit only. CONTROL_AUTOEXPOSURE selects
    # 0 off, 1 gain, 2 exposure, 3 both. The UI links the two checkboxes.

    def supports_auto_exposure(self) -> bool:
        self._require_connected()
        # The QHY5III585M advertises 88 and echoes all three modes, but
        # rejects 89-92. Neither gain nor exposure moved on dark frames,
        # even at 8 bits with the target set via SetAutoEXPmessureValue.
        if self._bit_depth != 8 or self.get_info().model.upper() == "QHY5III585M":
            return False
        sdk = self._get_sdk()
        return sdk.is_control_available(self._handle, ControlId.CAM_AUTOEXPOSURE)

    def supports_auto_gain(self) -> bool:
        # QHY auto-exposure controls gain too — expose as supported
        return self.supports_auto_exposure()

    def auto_exposure_gain_coupled(self) -> bool:
        return True

    def set_auto_exposure(self, enabled: bool) -> None:
        self._require_connected()
        if enabled and not self.supports_auto_exposure():
            raise NotImplementedError("QHY automatic exposure and gain unavailable in this mode")
        sdk = self._get_sdk()
        sdk.set_param(self._handle, ControlId.CAM_AUTOEXPOSURE,
                      3.0 if enabled else 0.0)
        log.info("Auto-exposure %s", "enabled" if enabled else "disabled")

    def set_auto_gain(self, enabled: bool) -> None:
        # QHY auto-exposure manages gain too — same toggle
        self.set_auto_exposure(enabled)

    def get_auto_exposure(self) -> bool:
        if not self._connected:
            return False
        sdk = self._get_sdk()
        try:
            status = sdk.get_param(self._handle, ControlId.CAM_AUTOEXPOSURE)
        except QhyError:
            return False
        return status != 0.0

    def get_auto_gain(self) -> bool:
        return self.get_auto_exposure()

    # --- Native HDR ---
    # Only IMX585-based bodies (QHY5III585, MiniCam8) report CONTROL_HDR.

    @staticmethod
    def _hdr_read_mode(sdk: QhySdk, handle, explain: bool = False) -> int | None:
        """The camera's HDR read mode, or None if it has none.

        IsQHYCCDControlAvailable(CONTROL_HDR) is true on every IMX585 body, and
        SetQHYCCDParam accepts the control and reports success, but the SDK
        only acts on it in the camera's "Linearity HDR" read mode (in "Full
        Resolution" QHY5III585::SetHDRStatus returns at once). That read mode
        exists only with FPGA firmware 24.12.5 or later.
        """
        if not sdk.is_control_available(handle, ControlId.CONTROL_HDR):
            return None
        try:
            names = sdk.get_read_mode_names(handle)
        except QhyError as e:
            log.debug("Could not query read modes: %s", e)
            return None
        for mode, name in enumerate(names):
            if "HDR" in name.upper():
                return mode
        if explain:
            log.info("Native HDR unavailable: this camera's firmware offers no "
                     "HDR read mode (read modes: %s)", names)
        return None

    def supports_hdr(self) -> bool:
        """The camera has an HDR read mode. Whether it is in use: get_hdr()."""
        self._require_connected()
        return self._info.has_hdr  # type: ignore[union-attr]

    def hdr_needs_reconnect(self) -> bool:
        """Native HDR is a read mode, fixed at connect: set_connect_hdr(), then reconnect."""
        return True

    def set_hdr(self, enabled: bool) -> None:
        """Confirm the HDR state chosen at connect; it cannot be changed here.

        Seen on a QHY5III585M (FPGA 24-12-6) in the Linearity HDR read mode:
        SPLICE merges the two gain channels and re-fits k/b about twice a
        second from the scene; OFF still merges, with k/b frozen; CALIBRATE
        returns the low-gain channel alone and stays there. So "on" is SPLICE,
        and "off" is the other read mode, which needs a reconnect.
        """
        self._require_connected()
        if enabled != self._hdr_active:
            raise RuntimeError("Native HDR is chosen at connect on this camera: "
                               "set_connect_hdr() and reconnect")
        # _configure_opened already wrote SPLICE before marking us connected.
        # Confirming the active read mode must be idempotent.

    def get_hdr(self) -> bool:
        return self._connected and self._hdr_active

    def get_sensor_temperature(self) -> float | None:
        if not self._connected:
            return None
        sdk = self._get_sdk()
        if not sdk.is_control_available(self._handle, ControlId.CURTEMP):
            return None
        try:
            return sdk.get_param(self._handle, ControlId.CURTEMP)
        except Exception:
            return None

    def set_bin_mode(self, bin_factor: int) -> None:
        """Set binning mode. Caller must stop live streaming first.

        Keeps the region selected at connect: SetQHYCCDResolution takes
        binned pixels, so the 1x1 region is divided by the bin factor.
        """
        self._require_connected()
        sdk = self._get_sdk()
        sdk.set_bin_mode(self._handle, bin_factor, bin_factor)
        self._bin_mode = bin_factor
        base = self._unbinned_roi
        if base is not None:
            roi = ROI(base.x // bin_factor, base.y // bin_factor,
                      base.width // bin_factor, base.height // bin_factor)
            sdk.set_resolution(self._handle, roi.x, roi.y, roi.width, roi.height)
            self._roi = roi
            log.info("Bin %dx%d: resolution %d,%d %dx%d", bin_factor, bin_factor,
                     roi.x, roi.y, roi.width, roi.height)

    def get_bin_mode(self) -> int:
        return self._bin_mode

    def set_roi(self, roi: ROI) -> None:
        self._require_connected()
        sdk = self._get_sdk()
        sdk.set_resolution(self._handle, roi.x, roi.y, roi.width, roi.height)
        self._roi = roi
        b = self._bin_mode
        self._unbinned_roi = ROI(roi.x * b, roi.y * b, roi.width * b, roi.height * b)

    def get_roi(self) -> ROI:
        self._require_connected()
        return self._roi  # type: ignore[return-value]

    def set_bit_depth(self, bits: int) -> None:
        if bits not in (8, 16):
            raise ValueError(f"Unsupported bit depth: {bits}")
        self._require_connected()
        sdk = self._get_sdk()
        sdk.set_bits_mode(self._handle, bits)
        self._bit_depth = bits

    def get_bit_depth(self) -> int:
        return self._bit_depth

    def set_param(self, param: Param, value: float) -> None:
        ctrl = _PARAM_MAP.get(param)
        if ctrl is None:
            raise ValueError(f"Unsupported parameter: {param}")
        if ctrl == ControlId.USBTRAFFIC and not self._live:
            # Changed with the stream stopped, between two live sessions, it
            # made the SDK return stale and all-zero frames and corrupt its
            # heap (QHY5III585M). Changed while streaming it is safe, so it
            # waits for the stream.
            self._require_connected()
            self._pending_traffic = value
            return
        self._set_ctrl(ctrl, value)

    def get_param(self, param: Param) -> float:
        ctrl = _PARAM_MAP.get(param)
        if ctrl is None:
            raise ValueError(f"Unsupported parameter: {param}")
        if ctrl == ControlId.USBTRAFFIC and self._pending_traffic is not None:
            self._require_connected()
            return self._pending_traffic
        return self._get_ctrl(ctrl)

    def usb_traffic_label(self) -> tuple[str, str]:
        return ("USB traffic",
                "Pause added to every frame: 0 is fastest. Raise it if the picture "
                "runs behind or frames are lost")

    def capture_single(self) -> Frame:
        self._require_connected()
        if self._live:
            raise RuntimeError("Cannot capture single frame while live streaming")
        sdk = self._get_sdk()
        sdk.begin_live(self._handle)
        try:
            for _ in range(100):  # timeout ~5s at 20fps
                result = sdk.get_live_frame(self._handle, self._frame_buf)
                if result is not None:
                    w, h, bpp, channels = result
                    return self._make_frame(w, h, bpp)
                time.sleep(0.05)
            raise TimeoutError("Timed out waiting for single frame")
        finally:
            sdk.stop_live(self._handle)

    def start_live(self) -> None:
        self._require_connected()
        if self._live:
            return
        sdk = self._get_sdk()
        sdk.begin_live(self._handle)
        self._live = True
        log.info("Live streaming started")
        if self._pending_traffic is not None:
            value, self._pending_traffic = self._pending_traffic, None
            try:
                self._set_ctrl(ControlId.USBTRAFFIC, value)
            except QhyError as e:
                log.warning("USB traffic %g not applied: %s", value, e)

    def stop_live(self) -> None:
        if not self._live:
            return
        sdk = self._get_sdk()
        try:
            sdk.stop_live(self._handle)
        except QhyError:
            pass
        self._live = False
        log.info("Live streaming stopped")

    def get_live_frame(self, timeout_ms: int = 1000) -> Frame | None:
        if not self._live:
            return None
        sdk = self._get_sdk()
        result = sdk.get_live_frame(self._handle, self._frame_buf)
        if result is None:
            # GetQHYCCDLiveFrame returns at once when nothing is ready; the
            # harness pauses between empty polls (outside the camera lock).
            return None
        w, h, bpp, channels = result
        return self._make_frame(w, h, bpp)

    def is_live(self) -> bool:
        return self._live

    # --- Internal helpers ---

    def _require_connected(self) -> None:
        if not self._connected:
            raise RuntimeError("Camera not connected")

    def _set_ctrl(self, ctrl: ControlId, value: float) -> None:
        self._require_connected()
        sdk = self._get_sdk()
        sdk.set_param(self._handle, ctrl, value)

    def _get_ctrl(self, ctrl: ControlId) -> float:
        self._require_connected()
        sdk = self._get_sdk()
        return sdk.get_param(self._handle, ctrl)

    def _make_frame(self, w: int, h: int, bpp: int) -> Frame:
        mono_ns, utc_ns = stamp_now()
        self._frame_seq += 1
        if bpp == 16:
            nbytes = h * w * 2
            arr = np.frombuffer(self._frame_buf, dtype=np.uint8, count=nbytes)
            arr = arr.view(np.uint16).reshape(h, w).copy()
        else:
            nbytes = h * w
            arr = np.frombuffer(self._frame_buf, dtype=np.uint8, count=nbytes)
            arr = arr.reshape(h, w).copy()
        return Frame(
            data=arr,
            width=w,
            height=h,
            bit_depth=bpp,
            capture_mono_ns=mono_ns,
            capture_utc_ns=utc_ns,
            sequence=self._frame_seq,
            hardware_hdr=self._hdr_active,
        )
