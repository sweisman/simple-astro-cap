"""Recorder abstract base class with FPS gating, frame counting, and duration limit."""

from __future__ import annotations

import logging
import shutil
import threading
import time
from abc import abstractmethod
from datetime import datetime, timezone
from pathlib import Path

from simple_astro_cap.camera.abc import Frame
from simple_astro_cap.pipeline.abc import FrameConsumer

log = logging.getLogger(__name__)

# Refuse to start, and stop cleanly while recording, below this much free
# space — a recorder that runs the disk dry produces a truncated file and
# can take the OS down with it on small field machines.
MIN_FREE_BYTES = 512 * 1024 * 1024
_SPACE_CHECK_INTERVAL = 2.0  # seconds


def utc_iso(unix_ns: int) -> str:
    """Format a Unix-epoch nanosecond stamp as ISO 8601 UTC with microseconds."""
    return datetime.fromtimestamp(unix_ns / 1e9, tz=timezone.utc).isoformat(timespec="microseconds")


def check_free_space(path: Path) -> None:
    """Raise OSError if the filesystem holding ``path`` is below MIN_FREE_BYTES."""
    free = shutil.disk_usage(path).free
    if free < MIN_FREE_BYTES:
        raise OSError(f"Only {free // (1024 * 1024)} MB free on {path}; "
                      f"need at least {MIN_FREE_BYTES // (1024 * 1024)} MB to record")


class RecorderBase(FrameConsumer):
    """Base class for frame recorders (PNG sequence, SER file, etc.).

    Provides:
    - FPS-gated frame acceptance (skip frames to approximate target FPS)
    - Max-frames auto-stop
    - Max-duration auto-stop
    - Actual FPS tracking
    - Low-disk auto-stop and an error state: a failed write finalises the
      file and stops the recorder instead of silently failing every frame

    Subclasses implement ``_write_frame()`` for format-specific I/O and
    call ``_begin()`` from their ``start()`` method to initialise common state.
    """

    def __init__(self) -> None:
        # Held across on_frame and background finalization so a
        # frame write can never interleave with finalising the file. RLock
        # because on_frame calls stop() for auto-stop.
        self._lock = threading.RLock()
        self._recording = False
        self._count = 0
        self.hdr_frames_merged = 0
        self.hdr_gain_ratio: float | None = None
        self._capture_from_ns = 0
        self._max_frames: int | None = None
        self._max_duration: float = 0.0
        self._target_fps: float = 0.0
        self._min_interval_ns = 0
        self._last_accept_ns: int | None = None
        self._capture_deadline_ns: int | None = None
        self._stop_capture_ns: int | None = None
        self._cancel_io = threading.Event()
        self._rec_start_time: float = 0.0
        self._frames_offered: int = 0
        self._first_sequence: int = -1
        self._last_sequence: int = -1
        self._stop_reason: str = ""
        self._error: BaseException | None = None
        self._space_path: Path | None = None
        self._last_space_check: float = 0.0
        self._bytes_since_space_check = 0
        self._first_written_ns = 0  # capture time of the first/last written frame
        self._last_written_ns = 0
        self._first_written_utc_ns = 0
        self._last_written_utc_ns = 0
        # (width, height, bit_depth) for formats whose file fixes the frame
        # geometry up front (SER header, ffmpeg rawvideo). Set before _begin().
        self._frame_geometry: tuple[int, int, int] | None = None

    @abstractmethod
    def start(self, path: Path, **kwargs: object) -> None:
        """Begin recording to the given path."""

    @abstractmethod
    def stop(self) -> None:
        """Finish recording and flush/close files."""

    @abstractmethod
    def _write_frame(self, frame: Frame) -> None:
        """Write a single accepted frame (called after FPS gating)."""

    def _frame_counted(self) -> None:
        """Hook: a frame was written and ``frames_written()`` now includes it."""

    @property
    def first_frame_utc_ns(self) -> int:
        """Capture time (Unix ns) of the first frame in the file; 0 if none."""
        return self._first_written_utc_ns if self._count else 0

    @property
    def last_frame_utc_ns(self) -> int:
        """Capture time (Unix ns) of the last frame in the file; 0 if none."""
        return self._last_written_utc_ns if self._count else 0

    def is_recording(self) -> bool:
        return self._recording

    def frames_written(self) -> int:
        return self._count

    @property
    def actual_fps(self) -> float:
        """The live write rate while recording; once stopped, the mean capture
        rate of the frames in the file.

        The stopped figure comes from the frames' own capture stamps, so the
        time spent flushing the queue or remuxing afterwards cannot dilute it.
        """
        if self._count == 0:
            return 0.0
        if not self._recording:
            span_ns = self._last_written_ns - self._first_written_ns
            return (self._count - 1) * 1e9 / span_ns if span_ns > 0 else 0.0
        elapsed = time.monotonic() - self._rec_start_time
        return self._count / elapsed if elapsed > 0 else 0.0

    @property
    def target_fps(self) -> float:
        return self._target_fps

    @property
    def elapsed(self) -> float:
        """Seconds since recording started."""
        if self._rec_start_time == 0.0:
            return 0.0
        return time.monotonic() - self._rec_start_time

    def duration_expired(self) -> bool:
        """The GUI also checks this so a camera producing no frames can stop."""
        return (self._capture_deadline_ns is not None
                and time.monotonic_ns() >= self._capture_deadline_ns)

    def request_stop(self, reason: str = "") -> None:
        """Freeze the capture window without waiting for a writer lock."""
        if self._stop_capture_ns is None:
            self._stop_capture_ns = time.monotonic_ns()
        if reason and not self._stop_reason:
            self._stop_reason = reason

    def cancel_pending_io(self) -> None:
        """Ask cancellable I/O to exit; never acquire the writer lock here."""
        self._cancel_io.set()

    def report_error(self, exc: BaseException) -> None:
        self._error = exc
        self._stop_reason = "error"

    def _begin(self, *, max_frames: int | None = None,
               capture_from_ns: int = 0,
               max_duration: float = 0.0,
               target_fps: float = 0.0,
               space_path: Path | None = None) -> None:
        """Set up common recording state. Call from subclass ``start()``.

        ``space_path`` is any path on the destination filesystem; when given,
        free space is re-checked periodically and recording stops cleanly
        with reason ``'disk_low'`` before the disk fills.
        """
        self._count = 0
        self.hdr_frames_merged = 0
        self.hdr_gain_ratio = None
        self._capture_from_ns = capture_from_ns
        self._max_frames = max_frames
        self._max_duration = max_duration
        self._target_fps = target_fps
        self._min_interval_ns = round(1e9 / target_fps) if target_fps > 0 else 0
        self._last_accept_ns = None
        start_ns = time.monotonic_ns()
        self._rec_start_time = start_ns / 1e9
        self._capture_deadline_ns = (start_ns + round(max_duration * 1e9)
                                     if max_duration > 0 else None)
        self._stop_capture_ns = None
        self._cancel_io.clear()
        self._frames_offered = 0
        self._first_sequence = -1
        self._last_sequence = -1
        self._stop_reason = ""
        self._error = None
        self._space_path = space_path
        self._last_space_check = self._rec_start_time
        self._bytes_since_space_check = 0
        self._first_written_ns = 0
        self._last_written_ns = 0
        self._recording = True

    @property
    def stop_reason(self) -> str:
        """Why recording stopped: 'frame_limit', 'time_limit', 'disk_low',
        'error' (see ``error``), or '' (manual)."""
        return self._stop_reason

    @property
    def error(self) -> BaseException | None:
        """The write failure that stopped this recording, if any."""
        return self._error

    @property
    def sequence_span(self) -> tuple[int, int] | None:
        """Sequence numbers of the first and last frame delivered, if any."""
        if self._first_sequence < 0 or self._last_sequence < 0:
            return None
        return self._first_sequence, self._last_sequence

    @property
    def frames_offered(self) -> int:
        """Total frames delivered to this recorder (before FPS gating)."""
        return self._frames_offered

    @property
    def frames_dropped(self) -> int:
        """Frames received from the SDK that never reached this recorder.

        Computed from gaps in the host-side frame sequence. This does NOT
        include frames the SDK/camera dropped before handing them over —
        see ``CameraBase.sdk_dropped_frames()`` and the harness queue
        overflow counter for those.
        """
        if self._first_sequence < 0 or self._last_sequence < 0:
            return 0
        expected = self._last_sequence - self._first_sequence + 1
        return max(0, expected - self._frames_offered)

    def on_frame(self, frame: Frame) -> None:
        with self._lock:
            if not self._recording:
                return
            try:
                self._accept_frame(frame)
            except Exception as exc:
                self._fail(exc)

    def _accept_frame(self, frame: Frame) -> None:
        if self._cancel_io.is_set():
            return
        # Manual stop excludes later captures but still flushes the earlier
        # queue. Duration/FPS decisions must not depend on disk speed.
        captured = frame.capture_mono_ns
        if captured < self._capture_from_ns:
            return  # the first half of a software HDR pair predates Record
        if self._stop_capture_ns is not None and captured >= self._stop_capture_ns:
            return
        if self._max_frames is not None and self._count >= self._max_frames:
            self._stop_reason = self._stop_reason or "frame_limit"
            self.stop()
            return
        if self._capture_deadline_ns is not None and captured >= self._capture_deadline_ns:
            self._stop_reason = self._stop_reason or "time_limit"
            self.stop()
            return
        self._frames_offered += 1
        if self._first_sequence < 0:
            self._first_sequence = frame.sequence
        self._last_sequence = frame.sequence
        if self._min_interval_ns > 0:
            # Keep to a fixed schedule. Measuring from the last accepted frame
            # instead turns every frame that lands a hair early into a whole
            # skipped camera period: 10 fps asked of a 30 fps camera recorded
            # ~8, and of a 10 fps camera ~5.
            interval = self._min_interval_ns
            if self._last_accept_ns is None:
                self._last_accept_ns = captured  # holds the next due time
            if captured < self._last_accept_ns - interval // 10:
                return
            self._last_accept_ns += interval
            if self._last_accept_ns <= captured:
                # A whole interval late (camera slower than the limit):
                # re-anchor rather than burst to catch up.
                self._last_accept_ns = captured + interval
        if self._space_path is not None and self._space_low(frame.data.nbytes):
            log.error("Free space below %d MB; stopping recording",
                      MIN_FREE_BYTES // (1024 * 1024))
            self._stop_reason = "disk_low"
            self.stop()
            return
        self._check_geometry(frame)
        self._write_frame(frame)
        # Count only completed writes, after queue loss and FPS filtering.
        if frame.software_hdr is not None and frame.software_hdr.gain_ratio is not None:
            self.hdr_frames_merged += 1
            self.hdr_gain_ratio = frame.software_hdr.gain_ratio
        if self._count == 0:
            self._first_written_ns = captured
            self._first_written_utc_ns = frame.capture_utc_ns
        self._last_written_ns = captured
        self._last_written_utc_ns = frame.capture_utc_ns
        self._count += 1
        self._frame_counted()
        if self._max_frames is not None and self._count >= self._max_frames:
            self._stop_reason = self._stop_reason or "frame_limit"
            self.stop()

    def _check_geometry(self, frame: Frame) -> None:
        """Refuse a frame that would silently misalign a fixed-geometry file."""
        if self._frame_geometry is None:
            return
        width, height, bit_depth = self._frame_geometry
        itemsize = 2 if bit_depth > 8 else 1
        if frame.data.shape != (height, width) or frame.data.dtype.itemsize != itemsize:
            raise ValueError(
                f"Camera delivered a frame of shape {frame.data.shape} ({frame.data.dtype}) "
                f"but the file was opened as {width}x{height} {bit_depth}-bit")

    def _space_low(self, incoming_bytes: int) -> bool:
        # Checked on a timer for slow recordings and by volume for fast ones:
        # 4K 16-bit at 40 fps writes over 1 GB in one timer interval, more
        # than the whole safety margin.
        self._bytes_since_space_check += incoming_bytes
        now = time.monotonic()
        if (now - self._last_space_check < _SPACE_CHECK_INTERVAL
                and self._bytes_since_space_check < MIN_FREE_BYTES // 4):
            return False
        self._last_space_check = now
        self._bytes_since_space_check = 0
        try:
            return shutil.disk_usage(self._space_path).free < MIN_FREE_BYTES  # type: ignore[arg-type]
        except OSError:
            return False

    def _fail(self, exc: BaseException) -> None:
        """Enter the error state: remember why, finalise what was written."""
        log.error("Recording write failed after %d frames: %s", self._count, exc)
        self.report_error(exc)
        try:
            self.stop()
        except Exception:
            log.exception("Finalising recording after write failure also failed")
            self._recording = False
