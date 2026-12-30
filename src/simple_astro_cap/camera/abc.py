"""Camera abstraction base class and shared data types."""

from __future__ import annotations

import time
from abc import ABC, abstractmethod
from dataclasses import dataclass
from enum import IntEnum
from typing import Self

import numpy as np


class Param(IntEnum):
    """Vendor-neutral camera parameter identifiers."""

    EXPOSURE = 0  # microseconds
    GAIN = 1
    OFFSET = 2
    USB_TRAFFIC = 3
    SPEED = 4  # readout speed
    BRIGHTNESS = 5
    CONTRAST = 6
    GAMMA = 7
    COOLER_TARGET = 8


@dataclass(frozen=True)
class CameraInfo:
    camera_id: str
    model: str
    sensor_width: int
    sensor_height: int
    pixel_width_um: float
    pixel_height_um: float
    max_bit_depth: int
    is_color: bool
    bayer_pattern: str = ""  # "" for mono; "RGGB", "BGGR", "GRBG", "GBRG" for color
    has_hdr: bool = False  # native sensor HDR mode available (16-bit only)


@dataclass(frozen=True)
class ROI:
    x: int
    y: int
    width: int
    height: int


def centered_roi(sensor_width: int, sensor_height: int, width: int, height: int) -> ROI:
    """A ``width`` x ``height`` region in the middle of the sensor.

    The corner is rounded down to a multiple of 4: an even offset keeps a
    colour sensor's Bayer pattern in phase, and multiples of 4 are what the
    QHY and ZWO cameras were checked with.
    """
    x = max(0, (sensor_width - width) // 2) // 4 * 4
    y = max(0, (sensor_height - height) // 2) // 4 * 4
    return ROI(x, y, width, height)


@dataclass(frozen=True)
class ParamRange:
    min_val: float
    max_val: float
    step: float


@dataclass(frozen=True)
class SoftwareHdrInfo:
    """Settings used for one output. The star stamp and ratio exist only for a merge."""
    planet_gain: float
    star_gain: float
    gain_ratio: float | None
    star_utc_ns: int | None
    exposure_us: float | None


@dataclass
class Frame:
    """One acquired frame.

    Both capture stamps are taken by the backend immediately after the SDK
    returns the frame (see ``stamp_now``) — i.e. readout-complete time as
    seen by the host, not exposure midpoint, which the polled SDK video
    modes do not report.
    """

    data: np.ndarray  # 2D uint8 or uint16
    width: int
    height: int
    bit_depth: int
    capture_mono_ns: int  # time.monotonic_ns() — use for intervals
    capture_utc_ns: int   # time.time_ns() (Unix epoch, UTC) — use for provenance
    sequence: int         # host-side count of frames received from the SDK
    sdk_frame_id: int | None = None  # SDK's own frame counter, if it exposes one
    hardware_hdr: bool = False
    software_hdr: SoftwareHdrInfo | None = None


def stamp_now() -> tuple[int, int]:
    """Return ``(monotonic_ns, utc_ns)`` for stamping a just-acquired frame."""
    return time.monotonic_ns(), time.time_ns()


class CameraBase(ABC):
    """Abstract base for all camera backends."""

    # --- Discovery ---

    @staticmethod
    @abstractmethod
    def enumerate() -> list[CameraInfo]:
        """Return list of detected cameras."""

    # --- Lifecycle ---

    @abstractmethod
    def connect(self, camera_id: str) -> None: ...

    @abstractmethod
    def disconnect(self) -> None: ...

    @abstractmethod
    def is_connected(self) -> bool: ...

    # --- Info & capabilities ---

    @abstractmethod
    def get_info(self) -> CameraInfo: ...

    @abstractmethod
    def get_param_range(self, param: Param) -> ParamRange | None:
        """Return range for param, or None if unsupported."""

    @abstractmethod
    def get_supported_bin_modes(self) -> list[int]: ...

    @abstractmethod
    def get_supported_bit_depths(self) -> list[int]: ...

    # --- Parameters ---

    @abstractmethod
    def set_exposure(self, microseconds: float) -> None: ...

    @abstractmethod
    def get_exposure(self) -> float: ...

    @abstractmethod
    def set_gain(self, value: float) -> None: ...

    @abstractmethod
    def get_gain(self) -> float: ...

    @abstractmethod
    def set_bin_mode(self, bin_factor: int) -> None: ...

    @abstractmethod
    def get_bin_mode(self) -> int: ...

    @abstractmethod
    def set_roi(self, roi: ROI) -> None: ...

    @abstractmethod
    def get_roi(self) -> ROI: ...

    @abstractmethod
    def set_bit_depth(self, bits: int) -> None: ...

    @abstractmethod
    def get_bit_depth(self) -> int: ...

    @abstractmethod
    def set_param(self, param: Param, value: float) -> None:
        """Set a generic parameter. Raises ValueError if unsupported."""

    @abstractmethod
    def get_param(self, param: Param) -> float:
        """Get a generic parameter. Raises ValueError if unsupported."""

    def usb_traffic_label(self) -> tuple[str, str]:
        """What ``Param.USB_TRAFFIC`` is called on this camera, and a line on
        which way is faster: the vendors' controls run in opposite directions."""
        return "USB traffic", ""

    # --- Auto exposure / auto gain ---

    def supports_auto_exposure(self) -> bool:
        """Return True if the camera supports hardware auto-exposure."""
        return False

    def supports_auto_gain(self) -> bool:
        """Return True if the camera supports hardware auto-gain."""
        return False

    def auto_exposure_gain_coupled(self) -> bool:
        """Return True if auto-exposure and auto-gain are controlled together."""
        return False

    def set_auto_exposure(self, enabled: bool) -> None:
        """Enable or disable hardware auto-exposure."""
        raise NotImplementedError("Auto-exposure not supported by this backend")

    def set_auto_gain(self, enabled: bool) -> None:
        """Enable or disable hardware auto-gain."""
        raise NotImplementedError("Auto-gain not supported by this backend")

    def get_auto_exposure(self) -> bool:
        """Return True if hardware auto-exposure is currently enabled."""
        return False

    def get_auto_gain(self) -> bool:
        """Return True if hardware auto-gain is currently enabled."""
        return False

    # --- Native HDR ---

    def supports_hdr(self) -> bool:
        """Return True if the camera has a native (sensor/SDK) HDR mode."""
        return False

    def hdr_needs_reconnect(self) -> bool:
        """True if native HDR is fixed at connect: the backend then has
        set_connect_hdr(), and changing HDR means reconnecting."""
        return False

    def set_hdr(self, enabled: bool) -> None:
        """Enable or disable native HDR. Call with live streaming stopped.

        Where hdr_needs_reconnect() is true this can only confirm the state
        chosen at connect; asking for the other one is an error.
        """
        raise NotImplementedError("Native HDR not supported by this backend")

    def get_hdr(self) -> bool:
        """Return True if native HDR is currently enabled."""
        return False

    # --- Sensor temperature ---

    def get_sensor_temperature(self) -> float | None:
        """Return sensor temperature in degrees Celsius, or None if unavailable."""
        return None

    # --- Single capture ---

    @abstractmethod
    def capture_single(self) -> Frame: ...

    # --- Live streaming ---

    @abstractmethod
    def start_live(self) -> None: ...

    @abstractmethod
    def stop_live(self) -> None: ...

    @abstractmethod
    def get_live_frame(self, timeout_ms: int = 1000) -> Frame | None: ...

    @abstractmethod
    def is_live(self) -> bool: ...

    def sdk_dropped_frames(self) -> int | None:
        """Frames the SDK/camera itself reports as dropped since start_live().

        These are losses the host-side ``Frame.sequence`` cannot see (the
        sequence is only assigned to frames that reach us). None means the
        SDK exposes no such counter.
        """
        return None
