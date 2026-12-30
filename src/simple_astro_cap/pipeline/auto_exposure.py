"""Software auto-exposure controller.

Analyzes frame brightness and adjusts camera exposure to reach a target.
Exposure-only — gain remains under manual control.
"""

from __future__ import annotations

import logging
import time

import numpy as np

from simple_astro_cap.camera.abc import CameraBase, Frame, Param
from simple_astro_cap.pipeline.abc import FrameConsumer

log = logging.getLogger(__name__)

# Target brightness as a fraction of the maximum pixel value.
_TARGET_FRACTION = 0.40  # 40% of max (102 for 8-bit, ~26214 for 16-bit)

# Minimum interval between adjustments (seconds).
_EVAL_INTERVAL = 0.5

# Damping factor: 0.0 = no change, 1.0 = full correction each step.
_DAMPING = 0.5

# Dead zone: skip adjustment if measured is within this fraction of target.
_DEAD_ZONE = 0.05

# Largest change in one step: a stop either way. One black frame (a cloud, a
# slewing mount, a cap left on) otherwise asks for thousands of times the
# exposure in a single step.
_MAX_STEP = 2.0

# Never lengthen the exposure past this. The loop only sees one frame per
# exposure, so beyond it neither the loop nor live view comes back on its own.
MAX_EXPOSURE_US = 2_000_000.0


class SoftwareAutoExposure(FrameConsumer):
    """Adjusts camera exposure based on frame brightness.

    Added to the pipeline harness as a FrameConsumer.  Periodically
    samples the frame, computes median brightness, and calls
    ``camera.set_exposure()`` to converge on the target brightness.
    """

    def __init__(self, camera: CameraBase) -> None:
        self._camera = camera
        self._last_eval: float = 0.0
        self._stride = 8  # sample every 8th pixel in each dimension
        self.status = "Waiting for a frame"  # read by the GUI's auto-value timer

    def on_frame(self, frame: Frame) -> None:
        now = time.monotonic()
        if (now - self._last_eval) < _EVAL_INTERVAL:
            return
        self._last_eval = now

        # Sample brightness via strided median
        sampled = frame.data[:: self._stride, :: self._stride]
        measured = float(np.median(sampled))

        max_val = 65535.0 if frame.bit_depth > 8 else 255.0
        target = _TARGET_FRACTION * max_val
        brightness = f"{measured / max_val:.1%} (target {_TARGET_FRACTION:.0%})"

        # Dead zone check
        if target > 0 and abs(measured - target) / target <= _DEAD_ZONE:
            self.status = f"Holding at {brightness}"
            return

        # Avoid division by zero
        if measured < 1.0:
            measured = 1.0

        ratio = target / measured
        adjustment = 1.0 + _DAMPING * (ratio - 1.0)
        adjustment = max(1.0 / _MAX_STEP, min(adjustment, _MAX_STEP))

        # Every camera call can fail (SDK error, camera busy or gone); this
        # runs on the capture thread, where a failure must cost one step only.
        try:
            current_us = self._camera.get_exposure()
            new_us = min(current_us * adjustment, MAX_EXPOSURE_US)

            # Clamp to camera's exposure range
            exp_range = self._camera.get_param_range(Param.EXPOSURE)
            if exp_range is not None:
                new_us = max(exp_range.min_val, min(new_us, exp_range.max_val))

            if new_us != current_us:
                self._camera.set_exposure(new_us)
            if new_us == MAX_EXPOSURE_US and adjustment > 1:
                self.status = f"{MAX_EXPOSURE_US / 1e6:g} s limit · {brightness}"
            elif new_us == current_us:
                self.status = f"Camera limit · {brightness}"
            else:
                self.status = f"Adjusting · {brightness}"
        except Exception:
            self.status = "Exposure update failed. Retrying…"
            log.debug("Software auto-exposure: step failed", exc_info=True)
