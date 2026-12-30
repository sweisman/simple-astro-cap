"""PNG sequence recorder — writes each frame as an individual PNG file."""

from __future__ import annotations

import logging
from datetime import datetime
from pathlib import Path

import numpy as np
from PIL import Image
from PIL.PngImagePlugin import PngInfo

from simple_astro_cap.camera.abc import Frame

from .abc import RecorderBase, check_free_space, utc_iso

log = logging.getLogger(__name__)


class PngRecorder(RecorderBase):
    """Saves frames as sequentially numbered PNG files.

    File naming: {YYYY-MM-DD-HH:MM:SS}-{start_sequence:06d}-{sequence:06d}.png
    Sequence is globally monotonic (passed in via start_sequence kwarg).
    Supports 8-bit (mode L) and 16-bit (mode I;16) mono.
    Embeds PNG tEXt metadata per frame.
    """

    def __init__(self) -> None:
        super().__init__()
        self._output_dir: Path | None = None
        self._camera_name: str = ""
        self._telescope: str = ""
        self._start_sequence: int = 0

    def start(self, path: Path, **kwargs: object) -> None:
        max_frames = kwargs.get("max_frames")
        max_duration = kwargs.get("max_duration", 0.0)
        target_fps = kwargs.get("target_fps", 0.0)
        self._camera_name = str(kwargs.get("camera", ""))
        self._telescope = str(kwargs.get("telescope", ""))
        self._start_sequence = int(kwargs.get("start_sequence", 0))
        self._bayer_pattern = str(kwargs.get("bayer_pattern", ""))

        path.mkdir(parents=True, exist_ok=True)
        check_free_space(path)
        self._output_dir = path
        self._begin(
            capture_from_ns=int(kwargs.get("capture_from_ns", 0)),
            max_frames=int(max_frames) if max_frames is not None else None,
            max_duration=float(max_duration) if max_duration else 0.0,
            target_fps=float(target_fps) if target_fps else 0.0,
            space_path=path,
        )
        log.info("PNG recording started: %s", path)

    def stop(self) -> None:
        with self._lock:
            if self._recording:
                log.info("PNG recording stopped: %d frames written", self._count)
            self._recording = False

    @property
    def end_sequence(self) -> int:
        """Sequence value after all written frames."""
        return self._start_sequence + self._count

    def _write_frame(self, frame: Frame) -> None:
        seq = self._start_sequence + self._count
        timestamp = datetime.fromtimestamp(frame.capture_utc_ns / 1e9).strftime("%Y-%m-%d-%H%M%S")
        filename = f"{timestamp}-{self._start_sequence:06d}-{seq:06d}.png"
        filepath = self._output_dir / filename  # type: ignore[operator]

        # No mode= argument: Pillow infers L from uint8 and I;16 from uint16,
        # and Pillow 13 rejects an explicit mode="I;16" outright.
        img = Image.fromarray(frame.data)

        meta = PngInfo()
        meta.add_text("Software", "Simple Astro Cap")
        meta.add_text("Sequence", str(seq))
        meta.add_text("BitDepth", str(frame.bit_depth))
        if self._bayer_pattern:
            meta.add_text("BayerPattern", self._bayer_pattern)
        meta.add_text("CaptureUTC", utc_iso(frame.capture_utc_ns))
        meta.add_text("CaptureUnixNs", str(frame.capture_utc_ns))
        if self._target_fps > 0:
            meta.add_text("TargetFPS", f"{self._target_fps:.1f}")
        if self._camera_name:
            meta.add_text("Camera", self._camera_name)
        if self._telescope:
            meta.add_text("Telescope", self._telescope)

        try:
            img.save(filepath, pnginfo=meta, compress_level=0)
        except OSError:
            filepath.unlink(missing_ok=True)  # no truncated PNG left behind
            raise

