"""Tone mapping for the live view of a linear 16-bit HDR frame."""

from __future__ import annotations

import numpy as np


class HdrStretch:
    """Estimate a display curve from the scene, smoothing small frame-to-frame changes."""

    def __init__(self) -> None:
        self._levels: np.ndarray | None = None

    def lookup(self, data: np.ndarray) -> np.ndarray:
        """Return an 8-bit shade for each possible 16-bit count."""
        # Sample the sensor independently of display zoom. Use an odd stride
        # to visit all Bayer phases. Ignore isolated hot pixels, but include
        # highlights as small as a planet against a dark sky.
        step = int(np.sqrt(data.size / 100_000)) | 1
        sample = data[::step, ::step]
        levels = np.percentile(sample, [0.1, 50, 99.99], method="lower").astype(float)
        if self._levels is not None:
            # Follow a large change of exposure immediately.
            previous = self._levels
            if abs(levels[2] - previous[2]) < 0.5 * (previous[2] - previous[0]):
                levels = previous + 0.25 * (levels - previous)
        self._levels = levels

        # Leave headroom above the high percentile. A minimum span keeps
        # read noise on a dark frame from filling the screen with grain.
        black, median, high = map(float, levels)
        if high == black:  # no measurable contrast to stretch
            return (np.arange(65536, dtype=np.uint16) >> 8).astype(np.uint8)
        span = min(65535 - black, max(1024, 1.15 * (high - black)))
        knee = max(24, median - black)
        x = np.maximum(np.arange(65536, dtype=np.float32) - black, 0)
        # Asinh lifts faint features. Keep linear contrast on the bright
        # object, and reserve 10% of the range for detail all the way to
        # sensor saturation, even if the sample missed a small highlight.
        limited = np.minimum(x, span)
        lifted = np.arcsinh(limited / knee) / float(np.arcsinh(span / knee))
        shades = 0.65 * lifted + 0.25 * limited / span + 0.10 * x / (65535 - black)
        return np.rint(255 * shades).astype(np.uint8)
