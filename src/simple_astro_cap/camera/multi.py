"""Multi-backend camera that aggregates cameras from all available backends."""

from __future__ import annotations

import contextlib
import logging
import threading

from .abc import CameraBase, CameraInfo, Frame, Param, ParamRange, ROI

log = logging.getLogger(__name__)

# How long a camera call waits for an SDK call already in progress on another
# thread. Far longer than any healthy call: past it, the SDK is taken as hung.
_CALL_TIMEOUT_S = 5.0
# The same, for a once-a-second display poll: not worth any visible wait.
_POLL_WAIT_S = 0.02


class CameraBusyError(RuntimeError):
    """The SDK is still inside an earlier call, so this one was not made."""


class MultiCamera(CameraBase):
    """Discovers cameras from multiple backends, delegates to the active one.

    enumerate() scans all backends and returns a combined list.
    connect() delegates to whichever backend owns the selected camera.
    """

    def __init__(self):
        self._backends: list[CameraBase] = []
        self._camera_map: dict[str, CameraBase] = {}  # camera_id -> backend
        self._active: CameraBase | None = None
        self._connect_settings: dict[str, object] = {}  # backend setter -> value
        # Vendor SDKs are called from both the GUI thread (params) and the
        # harness worker (frames); ctypes releases the GIL, so serialize them.
        self._lock = threading.RLock()
        # Pure-state getters (is_connected, get_roi, ...) stay unlocked so the
        # GUI never blocks behind the worker's frame wait.
        self._stuck = False  # a caller waited out _CALL_TIMEOUT_S; cleared on release

        # Try to load each backend; skip unavailable ones
        self._try_add_backend("QHY", self._make_qhy)
        self._try_add_backend("ASI", self._make_asi)
        self._try_add_backend("PlayerOne", self._make_playerone)
        self._try_add_backend("Touptek", self._make_touptek)

        if not self._backends:
            log.warning("No camera backends available")

    @staticmethod
    def _make_qhy() -> CameraBase:
        from .qhy.backend import QhyCamera
        return QhyCamera()

    @staticmethod
    def _make_asi() -> CameraBase:
        from .asi.backend import AsiCamera
        return AsiCamera()

    @staticmethod
    def _make_playerone() -> CameraBase:
        from .playerone.backend import PlayerOneCamera
        return PlayerOneCamera()

    @staticmethod
    def _make_touptek() -> CameraBase:
        from .touptek.backend import ToupcamCamera
        return ToupcamCamera()

    def _try_add_backend(self, name: str, factory) -> None:
        try:
            backend = factory()
            self._backends.append(backend)
            log.info("Loaded %s backend", name)
        except Exception as e:
            log.debug("Skipping %s backend: %s", name, e)

    @contextlib.contextmanager
    def _sdk(self, wait: float | None = None):
        """Serialise one SDK call, without waiting forever behind a hung one.

        A vendor call that never returns (a camera unplugged mid-transfer)
        holds the lock for good. Waiting for it unconditionally froze the
        window, including its close button. Once one caller has waited out
        the full timeout, later ones fail at once until the lock is released.
        """
        if wait is None:
            wait = 0.0 if self._stuck else _CALL_TIMEOUT_S
        acquired = (self._lock.acquire(timeout=wait) if wait > 0
                    else self._lock.acquire(blocking=False))
        if not acquired:
            if wait >= _CALL_TIMEOUT_S and not self._stuck:
                self._stuck = True
                log.error("Camera SDK did not answer within %.0f s; treating it as hung",
                          _CALL_TIMEOUT_S)
            raise CameraBusyError("Camera is busy or not responding")
        try:
            yield
        finally:
            self._stuck = False
            self._lock.release()

    # --- Discovery ---

    def enumerate(self) -> list[CameraInfo]:
        self._camera_map.clear()
        all_cameras = []
        for backend in self._backends:
            try:
                cameras = backend.enumerate()
                for cam in cameras:
                    self._camera_map[cam.camera_id] = backend
                all_cameras.extend(cameras)
            except Exception as e:
                log.debug("Backend enumerate failed: %s", e)
        return all_cameras

    def _get_backend(self, camera_id: str) -> CameraBase:
        backend = self._camera_map.get(camera_id)
        if backend is None:
            raise RuntimeError(f"Unknown camera: {camera_id}")
        return backend

    # --- Pre-open ---

    def pre_open(self, camera_id: str) -> None:
        backend = self._get_backend(camera_id)
        # Release a handle pre-opened on a different backend so the device
        # isn't left claimed. (Same-backend switches are handled inside the
        # backend's own pre_open; QHY deliberately keeps its handle.)
        old = self._active
        if old is not None and old is not backend and not old.is_connected():
            try:
                old.disconnect()
            except Exception:
                log.debug("Releasing previous pre-open handle failed", exc_info=True)
        if hasattr(backend, 'pre_open'):
            backend.pre_open(camera_id)
        self._active = backend

    def get_pre_open_info(self) -> CameraInfo | None:
        if self._active and hasattr(self._active, 'get_pre_open_info'):
            return self._active.get_pre_open_info()
        return None

    # --- Delegated to active backend ---

    # Held here and handed over in connect(): after a disconnect there is no
    # active backend, so passing them on at once dropped them and the camera
    # reconnected with the previous session's bit depth and region.

    def set_connect_bit_depth(self, bit_depth: int) -> None:
        self._connect_settings["set_connect_bit_depth"] = bit_depth

    def set_connect_roi(self, roi: ROI) -> None:
        self._connect_settings["set_connect_roi"] = roi

    def set_connect_hdr(self, enabled: bool) -> None:
        self._connect_settings["set_connect_hdr"] = enabled

    def connect(self, camera_id: str) -> None:
        backend = self._get_backend(camera_id)
        for setter, value in self._connect_settings.items():
            if hasattr(backend, setter):
                getattr(backend, setter)(value)
        backend.connect(camera_id)
        self._active = backend

    def disconnect(self) -> None:
        with self._sdk():
            if self._active:
                try:
                    self._active.disconnect()
                finally:
                    # Never keep routing calls to a backend we tried to close.
                    self._active = None

    def is_connected(self) -> bool:
        return self._active is not None and self._active.is_connected()

    def get_info(self) -> CameraInfo:
        return self._active.get_info()

    def get_param_range(self, param: Param) -> ParamRange | None:
        with self._sdk():
            return self._active.get_param_range(param)

    def get_supported_bin_modes(self) -> list[int]:
        with self._sdk():
            return self._active.get_supported_bin_modes()

    def get_supported_bit_depths(self) -> list[int]:
        with self._sdk():
            return self._active.get_supported_bit_depths()

    def supports_auto_exposure(self) -> bool:
        return self._active.supports_auto_exposure() if self._active else False

    def supports_auto_gain(self) -> bool:
        return self._active.supports_auto_gain() if self._active else False

    def auto_exposure_gain_coupled(self) -> bool:
        return self._active.auto_exposure_gain_coupled() if self._active else False

    def set_auto_exposure(self, enabled: bool) -> None:
        with self._sdk():
            self._active.set_auto_exposure(enabled)

    def set_auto_gain(self, enabled: bool) -> None:
        with self._sdk():
            self._active.set_auto_gain(enabled)

    def get_auto_exposure(self) -> bool:
        with self._sdk():
            return self._active.get_auto_exposure() if self._active else False

    def get_auto_gain(self) -> bool:
        with self._sdk():
            return self._active.get_auto_gain() if self._active else False

    def get_sensor_temperature(self) -> float | None:
        # Only ever a status-bar poll: raise CameraBusyError rather than make
        # the GUI wait behind a frame transfer for a number it shows anyway.
        with self._sdk(wait=_POLL_WAIT_S):
            return self._active.get_sensor_temperature() if self._active else None

    def supports_hdr(self) -> bool:
        return self._active.supports_hdr() if self._active else False

    def hdr_needs_reconnect(self) -> bool:
        return self._active.hdr_needs_reconnect() if self._active else False

    def set_hdr(self, enabled: bool) -> None:
        with self._sdk():
            self._active.set_hdr(enabled)

    def get_hdr(self) -> bool:
        with self._sdk():
            return self._active.get_hdr() if self._active else False

    def set_exposure(self, microseconds: float) -> None:
        with self._sdk():
            self._active.set_exposure(microseconds)

    def get_exposure(self) -> float:
        with self._sdk():
            return self._active.get_exposure()

    def set_gain(self, value: float) -> None:
        with self._sdk():
            self._active.set_gain(value)

    def get_gain(self) -> float:
        with self._sdk():
            return self._active.get_gain()

    def set_bin_mode(self, bin_factor: int) -> None:
        with self._sdk():
            self._active.set_bin_mode(bin_factor)

    def get_bin_mode(self) -> int:
        return self._active.get_bin_mode()

    def set_roi(self, roi: ROI) -> None:
        with self._sdk():
            self._active.set_roi(roi)

    def get_roi(self) -> ROI:
        return self._active.get_roi()

    def set_bit_depth(self, bit_depth: int) -> None:
        with self._sdk():
            self._active.set_bit_depth(bit_depth)

    def get_bit_depth(self) -> int:
        return self._active.get_bit_depth()

    def set_param(self, param: Param, value: float) -> None:
        with self._sdk():
            self._active.set_param(param, value)

    def get_param(self, param: Param) -> float:
        with self._sdk():
            return self._active.get_param(param)

    def usb_traffic_label(self) -> tuple[str, str]:
        return self._active.usb_traffic_label() if self._active else super().usb_traffic_label()

    def capture_single(self) -> Frame:
        with self._sdk():
            return self._active.capture_single()

    def start_live(self) -> None:
        with self._sdk():
            self._active.start_live()

    def stop_live(self) -> None:
        with self._sdk():
            self._active.stop_live()

    def get_live_frame(self, timeout_ms: int = 1000) -> Frame | None:
        # The capture thread waits its turn however long that takes: it has
        # nothing else to do, and giving up would end live view.
        with self._lock:
            try:
                return self._active.get_live_frame(timeout_ms=timeout_ms)
            finally:
                self._stuck = False

    def is_live(self) -> bool:
        return self._active is not None and self._active.is_live()

    def sdk_dropped_frames(self) -> int | None:
        # No self._lock: the capture thread holds it across get_live_frame()
        # for up to its timeout, and this is polled from the GUI thread.
        active = self._active
        return active.sdk_dropped_frames() if active is not None else None
