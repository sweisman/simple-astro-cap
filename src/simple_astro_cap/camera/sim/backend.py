"""Simulated camera that generates test patterns."""

from __future__ import annotations

import dataclasses
import time

import numpy as np

from ..abc import CameraBase, CameraInfo, Frame, Param, ParamRange, ROI, stamp_now

_SIM_INFO = CameraInfo(
    camera_id="SIM-001",
    model="Simulator",
    sensor_width=3840,
    sensor_height=2160,
    pixel_width_um=2.9,
    pixel_height_um=2.9,
    max_bit_depth=16,
    is_color=False,
    has_hdr=True,
)


def _generate_test_card(w: int, h: int, max_val: int, dtype: np.dtype) -> np.ndarray:
    """Generate a SMPTE-style test card (grayscale)."""
    img = np.zeros((h, w), dtype=np.float32)

    # Top 2/3: 7 vertical bars (white, yellow, cyan, green, magenta, red, blue)
    # In grayscale luminance: 100%, 89%, 70%, 59%, 41%, 30%, 11%
    bar_h = h * 2 // 3
    bar_levels = [1.0, 0.89, 0.70, 0.59, 0.41, 0.30, 0.11]
    bar_w = w // 7
    for i, level in enumerate(bar_levels):
        x0 = i * bar_w
        x1 = (i + 1) * bar_w if i < 6 else w
        img[:bar_h, x0:x1] = level * max_val

    # Middle strip (1/12 height): reverse bars
    strip_h = h // 12
    strip_top = bar_h
    strip_bot = bar_h + strip_h
    rev_levels = list(reversed(bar_levels))
    for i, level in enumerate(rev_levels):
        x0 = i * bar_w
        x1 = (i + 1) * bar_w if i < 6 else w
        img[strip_top:strip_bot, x0:x1] = level * max_val

    # Bottom section: ramp + black/white patches
    bot_top = strip_bot
    # Left third: grayscale ramp
    ramp_w = w // 3
    ramp = np.linspace(0, max_val, ramp_w, dtype=np.float32)
    img[bot_top:, :ramp_w] = ramp[None, :]

    # Middle third: 50% gray
    mid_x0 = ramp_w
    mid_x1 = 2 * ramp_w
    img[bot_top:, mid_x0:mid_x1] = 0.5 * max_val

    # Right third: alternating black/white checkerboard
    check_w = (w - mid_x1)
    check_size = max(4, check_w // 8)
    for y in range(bot_top, h):
        for x in range(mid_x1, w):
            ry = (y - bot_top) // check_size
            rx = (x - mid_x1) // check_size
            if (ry + rx) % 2 == 0:
                img[y, x] = max_val

    return np.clip(img, 0, max_val).astype(dtype)


# Latent scene dynamic range (relative to the brightest object, the planet).
_CARD_LEVEL = 0.02   # test card scaled down to faint background
_STAR_LEVEL = 0.03   # faint point sources
_PLANET_LEVEL = 1.0  # bright disc
_GLOW_LEVEL = 0.3    # scattered light at the planet's edge, fading outward
# Native-HDR compression: scene is divided by this so the planet no longer
# clips at gains where the stars are visible.
_NATIVE_HDR_COMPRESSION = 16.0


def _generate_scene(w: int, h: int, max_val: int) -> np.ndarray:
    """Build a float32 high-dynamic-range scene: faint card + stars + planet.

    Values are in output units (0..max_val) at "unity" brightness, but the
    planet is `1/_STAR_LEVEL` times brighter than the stars so that no single
    gain shows both without clipping.
    """
    card = _generate_test_card(w, h, max_val, np.float32).astype(np.float32)
    scene = card * _CARD_LEVEL

    # Sparse deterministic star field
    rng = np.random.default_rng(585)
    n_stars = max(20, (w * h) // 40_000)
    ys = rng.integers(0, h, n_stars)
    xs = rng.integers(0, w, n_stars)
    scene[ys, xs] = _STAR_LEVEL * max_val

    # Planet: filled disc, radius ~1/40 of the shorter side
    r = max(4, min(w, h) // 40)
    cy, cx = h // 3, w // 2
    yy, xx = np.ogrid[-r:r + 1, -r:r + 1]
    disc = (yy * yy + xx * xx) <= r * r
    y0, y1 = max(0, cy - r), min(h, cy + r + 1)
    x0, x1 = max(0, cx - r), min(w, cx + r + 1)
    sub = disc[(y0 - (cy - r)):(y1 - (cy - r)), (x0 - (cx - r)):(x1 - (cx - r))]
    # Glow around the planet, as a real lens gives: it fills the range between
    # the stars and the disc, which software HDR needs to match its two gains.
    gy, gx = np.ogrid[:h, :w]
    scene += (_GLOW_LEVEL * max_val) * np.exp(-np.hypot(gy - cy, gx - cx) / (3.0 * r)).astype(np.float32)
    region = scene[y0:y1, x0:x1]
    region[sub] = _PLANET_LEVEL * max_val
    return scene


class SimCamera(CameraBase):
    """Test-pattern camera for GUI development without hardware.

    ``native_hdr=False`` gives a camera with no sensor HDR mode, which is what
    software HDR is for (``--sim-no-hdr``). ``hdr_at_connect=True`` gives one
    whose HDR is fixed at connect, as on a QHY, where it is a read mode.
    """

    def __init__(self, native_hdr: bool = True, hdr_at_connect: bool = False) -> None:
        self._info = _SIM_INFO if native_hdr else dataclasses.replace(_SIM_INFO, has_hdr=False)
        self._hdr_at_connect = hdr_at_connect
        self._pending_hdr = False
        self.connects = 0  # how many times connect() ran
        self._connected = False
        self._live = False
        self._exposure_us = 10000.0
        self._gain = 50.0
        self._usb_traffic = 0.0
        self._bin = 1
        self._bit_depth = 8
        self._roi = ROI(0, 0, _SIM_INFO.sensor_width, _SIM_INFO.sensor_height)
        self._seq = 0
        self._pending_roi: ROI | None = None
        self._test_card: np.ndarray | None = None
        self._test_card_max: int = 0
        self._display_card: np.ndarray | None = None
        self._card_brightness: float = -1.0
        self._hdr = False

    @staticmethod
    def enumerate() -> list[CameraInfo]:
        return [_SIM_INFO]

    def pre_open(self, camera_id: str) -> None:
        pass

    def get_pre_open_info(self) -> CameraInfo:
        return self._info

    def set_connect_roi(self, roi: ROI) -> None:
        self._pending_roi = roi

    def set_connect_bit_depth(self, bits: int) -> None:
        self._bit_depth = bits

    def set_connect_hdr(self, enabled: bool) -> None:
        self._pending_hdr = enabled

    def connect(self, camera_id: str) -> None:
        if self._pending_roi is not None:
            self._roi = self._pending_roi
            self._pending_roi = None
        if self._hdr_at_connect:
            self._hdr = self._pending_hdr and self._info.has_hdr and self._bit_depth == 16
            self._card_brightness = -1.0  # force re-render
        self.connects += 1
        self._connected = True
        self._usb_traffic = 0.0  # as the real backends: their default at every connect
        self._seq = 0

    def disconnect(self) -> None:
        self._live = False
        self._connected = False

    def is_connected(self) -> bool:
        return self._connected

    def get_info(self) -> CameraInfo:
        return self._info

    def get_param_range(self, param: Param) -> ParamRange | None:
        ranges = {
            Param.EXPOSURE: ParamRange(1.0, 60_000_000.0, 1.0),
            Param.GAIN: ParamRange(0.0, 100.0, 1.0),
            Param.OFFSET: ParamRange(0.0, 255.0, 1.0),
            Param.USB_TRAFFIC: ParamRange(0.0, 100.0, 1.0),
        }
        return ranges.get(param)

    def get_supported_bin_modes(self) -> list[int]:
        return [1, 2, 4]

    def get_supported_bit_depths(self) -> list[int]:
        return [8, 16]

    def set_exposure(self, microseconds: float) -> None:
        self._exposure_us = max(1.0, microseconds)

    def get_exposure(self) -> float:
        return self._exposure_us

    def set_gain(self, value: float) -> None:
        self._gain = max(0.0, min(100.0, value))

    def get_gain(self) -> float:
        return self._gain

    def supports_hdr(self) -> bool:
        return self._info.has_hdr

    def hdr_needs_reconnect(self) -> bool:
        return self._hdr_at_connect

    def set_hdr(self, enabled: bool) -> None:
        if self._hdr_at_connect and enabled != self._hdr:
            raise RuntimeError("Native HDR is chosen at connect on this camera")
        self._hdr = enabled
        self._card_brightness = -1.0  # force re-render

    def get_hdr(self) -> bool:
        return self._hdr

    def set_bin_mode(self, bin_factor: int) -> None:
        self._bin = bin_factor

    def get_bin_mode(self) -> int:
        return self._bin

    def set_roi(self, roi: ROI) -> None:
        self._roi = roi

    def get_roi(self) -> ROI:
        # Like the hardware backends, report the binned output size
        return ROI(self._roi.x, self._roi.y,
                   self._roi.width // self._bin, self._roi.height // self._bin)

    def set_bit_depth(self, bits: int) -> None:
        self._bit_depth = bits

    def get_bit_depth(self) -> int:
        return self._bit_depth

    def set_param(self, param: Param, value: float) -> None:
        if param == Param.EXPOSURE:
            self.set_exposure(value)
        elif param == Param.GAIN:
            self.set_gain(value)
        elif param == Param.USB_TRAFFIC:
            self._usb_traffic = max(0.0, min(100.0, value))
        else:
            pass  # silently ignore unsupported

    def get_param(self, param: Param) -> float:
        if param == Param.EXPOSURE:
            return self.get_exposure()
        elif param == Param.GAIN:
            return self.get_gain()
        elif param == Param.USB_TRAFFIC:
            return self._usb_traffic
        return 0.0

    def usb_traffic_label(self) -> tuple[str, str]:
        return "USB traffic", "Simulated: each step adds 1 ms to every frame. 0 is fastest"

    def capture_single(self) -> Frame:
        return self._generate_frame()

    def start_live(self) -> None:
        self._live = True

    def stop_live(self) -> None:
        self._live = False

    def get_live_frame(self, timeout_ms: int = 1000) -> Frame | None:
        if not self._live:
            return None
        # Simulate frame rate limited by exposure time
        delay = min(self._exposure_us / 1_000_000.0, 0.1) + self._usb_traffic / 1000.0
        time.sleep(delay)
        return self._generate_frame()

    def is_live(self) -> bool:
        return self._live

    def _generate_frame(self) -> Frame:
        mono_ns, utc_ns = stamp_now()
        self._seq += 1
        w = self._roi.width // self._bin
        h = self._roi.height // self._bin
        max_val = 255 if self._bit_depth == 8 else 65535
        dtype = np.uint8 if self._bit_depth == 8 else np.uint16

        # Cache latent HDR scene; regenerate if dimensions or depth change
        if (self._test_card is None
                or self._test_card.shape != (h, w)
                or self._test_card_max != max_val):
            self._test_card = _generate_scene(w, h, max_val)
            self._test_card_max = max_val
            self._card_brightness = -1.0  # force recalc

        # Cache brightness-adjusted scene; only recompute when exposure/gain/HDR change.
        # Not clamped to 1.0: the planet is meant to clip at star gain.
        brightness = (self._gain / 100.0) * (self._exposure_us / 5000.0)
        if self._hdr:
            brightness /= _NATIVE_HDR_COMPRESSION
        if brightness != self._card_brightness:
            self._display_card = (
                (self._test_card * brightness)
                .clip(0, max_val)
                .astype(dtype)
            )
            self._card_brightness = brightness

        frame_data = self._display_card

        return Frame(
            data=frame_data,
            width=w,
            height=h,
            bit_depth=self._bit_depth,
            capture_mono_ns=mono_ns,
            capture_utc_ns=utc_ns,
            sequence=self._seq,
            hardware_hdr=self._hdr,
        )
