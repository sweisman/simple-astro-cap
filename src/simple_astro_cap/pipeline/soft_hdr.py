"""Software HDR: alternate the camera's gain and merge pairs of frames.

For cameras without a sensor HDR mode. The exposure stays fixed; the gain
alternates between a low "planet" gain (the bright object unclipped) and a
high "star" gain (faint objects above the read noise). One frame at each
gain is merged into a single linear 16-bit frame in planet-gain units, using
the star frame wherever it has not clipped.

Which gain a frame was read at cannot be had by counting. Measured on a
QHY5III585M: after ``set_gain`` one to three more frames arrive at the old
gain, then one at neither gain, then the new gain; and when the camera
outruns the computer, frames queue and the change shows up dozens of frames
(over a second) late. So the frames themselves are watched: a gain change is
a jump in how noisy and how bright a frame is, and a frame is used only when
it and the frame before it agree, after such a jump.
"""

from __future__ import annotations

import dataclasses
import logging
import threading
from dataclasses import dataclass

import numpy as np

from simple_astro_cap.camera.abc import CameraBase, Frame, SoftwareHdrInfo

log = logging.getLogger(__name__)

_FULL_SCALE = 65535.0

# Two frames are "at the same gain" when their noise and their brightest
# pixels agree this closely. Measured, frame to frame at one gain: noise
# within 1%. The frame between two gains differed from its neighbours by 23%
# and 33% in noise.
_NOISE_TOL = 0.10
_TAIL_TOL = 0.35
# Looser: against the same gain a cycle earlier (seeing, drift, thin cloud).
_REF_NOISE_TOL = 0.25
_REF_TAIL_TOL = 0.50
# Differences below these (in 16-bit counts) are not differences.
_NOISE_FLOOR = 2.0
_TAIL_FLOOR = 16.0

# Before the first change is asked for, the picture must hold still this long
# (or four times the delay last measured), so that nothing asked for earlier
# is still on its way.
_QUIET_S = 1.0
_QUIET_FRAMES = 4
# Warn about a late change, but keep watching for it. A timeout cannot
# establish which gain was applied to any particular frame.
_CHANGE_TIMEOUT_S = 5.0
# Frames allowed between leaving one gain and two frames agreeing at the next.
_SETTLE_FRAMES = 40
_RETRY_S = 2.0

# Merge: the star frame is used below the first, the planet frame above the
# second, and a blend in between so a small error in the fit cannot show as
# an edge.
_BLEND_FROM = 0.70 * _FULL_SCALE
_BLEND_TO = 0.85 * _FULL_SCALE

# Fit: pixels are sorted into this many bins of star-frame brightness.
_FIT_BINS = 32
_FIT_TOP = 0.80 * _FULL_SCALE
_FIT_MIN_PER_BIN = 8
_FIT_NEAR_CLIP = 0.97 * _FULL_SCALE
_FIT_MAX_CLIP_FRACTION = 0.01
_FIT_MAX_ERROR = 0.01  # accept a ratio known to 1%
_FIT_MEMORY = 0.9  # weight of earlier pairs when a new one is added


@dataclass(frozen=True)
class HdrStatus:
    state: str               # "matching", "running", "same" or "error"
    text: str                # for the status bar
    frames: int              # frames passed on since HDR was turned on
    merged: int              # of those, merged from two gains
    gain_ratio: float | None  # star gain / planet gain as fitted, once known
    lag_frames: int          # frames at the old gain after the last change


@dataclass(frozen=True)
class GainFit:
    slope: float      # planet = slope * star + intercept
    intercept: float
    error: float      # relative standard error of the slope

    @property
    def ratio(self) -> float:
        return 1.0 / self.slope


def _features(data: np.ndarray) -> tuple[float, float]:
    """(noise, tail) of a frame from a thin sample of it.

    noise: mean distance from the median, ignoring the brightest 2% (stars,
    the planet, hot pixels). On a dark sky that is the read noise, which
    follows the gain. tail: how far the brightest 0.1% stand above the
    median, which follows the gain wherever there is light.
    """
    h, w = data.shape
    s = np.sort(data[::max(1, h // 150), ::max(1, w // 250)], axis=None)
    n = s.size
    median = float(s[n // 2])
    body = s[:max(1, n - n // 50)].astype(np.float32)
    noise = float(np.abs(body - median).mean())
    tail = float(s[-max(8, n // 1000):].mean()) - median
    return noise, tail


def _close(a: float, b: float, tol: float, floor: float) -> bool:
    return abs(a - b) <= tol * max(a, b, floor)


def _agree(a: tuple[float, float], b: tuple[float, float], loose: bool = False) -> bool:
    return (_close(a[0], b[0], _REF_NOISE_TOL if loose else _NOISE_TOL, _NOISE_FLOOR)
            and _close(a[1], b[1], _REF_TAIL_TOL if loose else _TAIL_TOL, _TAIL_FLOOR))


def _bin_sums(low: np.ndarray, high_first: np.ndarray, high: np.ndarray) -> np.ndarray:
    """Per-bin [count, sum high, sum low, sum low^2, high near clipping].

    The pixels are sorted by one star frame and measured in the other. Sorted
    and measured in the same frame, noise alone lifts dark pixels into the
    next bin, and with little of the frame lit the fitted ratio came out 4-7%
    out (see the test); this way the noise that sorts a pixel is not in its
    measurement.
    """
    h, w = low.shape
    step = (slice(None, None, max(1, h // 500)), slice(None, None, max(1, w // 500)))
    key = high_first[step].ravel()
    x = high[step].ravel().astype(np.float64)
    y = low[step].ravel().astype(np.float64)
    # Cutting individual high readings near saturation preferentially
    # removes positive shot noise. That lowered a 3.98x ratio to 3.88x
    # on the QHY585. Reject affected brightness bins as a whole instead.
    keep = (key < _FIT_TOP) & (y < _FIT_NEAR_CLIP)
    index = (key[keep].astype(np.float64) * (_FIT_BINS / _FIT_TOP)).astype(np.intp)
    x, y = x[keep], y[keep]
    return np.stack([np.bincount(index, weights=v, minlength=_FIT_BINS)
                     for v in (np.ones_like(x), x, y, y * y, x >= _FIT_NEAR_CLIP)], axis=1)


def _fit_from_sums(sums: np.ndarray) -> GainFit | None:
    used = sums[(sums[:, 0] >= _FIT_MIN_PER_BIN)
                & (sums[:, 4] <= _FIT_MAX_CLIP_FRACTION * sums[:, 0])]
    if len(used) < 3:
        return None
    n = used[:, 0]
    x, y = used[:, 1] / n, used[:, 2] / n
    variance = np.maximum(used[:, 3] / n - y * y, 1.0)
    weight = n / variance
    xm = np.average(x, weights=weight)
    ym = np.average(y, weights=weight)
    spread = float(np.sum(weight * (x - xm) ** 2))
    if spread <= 0:
        return None
    slope = float(np.sum(weight * (x - xm) * (y - ym)) / spread)
    if not 0 < slope < 1:
        return None
    # Within-bin scatter alone misses a nonlinear or clipped response.
    # Inflate the slope uncertainty when the line misses the bin means.
    residual = (y - ym) - slope * (x - xm)
    reduced_chi2 = float(np.sum(weight * residual ** 2)) / (len(used) - 2)
    error = (max(1.0, reduced_chi2) / spread) ** 0.5 / slope
    if error > _FIT_MAX_ERROR:
        return None
    return GainFit(slope, float(ym - slope * xm), float(error))


def fit_gain_ratio(low: np.ndarray, high_first: np.ndarray, high: np.ndarray) -> GainFit | None:
    """Fit ``low = slope * high + intercept`` from one planet frame and two
    consecutive star frames; None when the frames cannot give it to 1%."""
    return _fit_from_sums(_bin_sums(low, high_first, high))


def merge(low: np.ndarray, high: np.ndarray, slope: float, intercept: float) -> np.ndarray:
    """One linear 16-bit frame in the units of ``low``."""
    out = low.astype(np.float32)
    star = high.astype(np.float32)
    star *= slope
    star += intercept
    # Gating on the star reading alone favours its negative fluctuations
    # in the blend region. Use the brighter reading on a common scale so
    # either frame can flag a highlight and a clipped star never contributes.
    weight = np.maximum(star, out)
    np.subtract(_BLEND_TO * slope + intercept, weight, out=weight)
    weight /= (_BLEND_TO - _BLEND_FROM) * slope
    np.clip(weight, 0.0, 1.0, out=weight)
    star -= out
    star *= weight
    out += star
    np.rint(out, out=out)
    np.clip(out, 0.0, _FULL_SCALE, out=out)
    return out.astype(np.uint16)


class GainRecovery:
    """Keep queued star and transitional frames out of manual capture."""

    def __init__(self, lag: int, planet: tuple[float, float] | None,
                 star: tuple[float, float] | None, pending_star: bool) -> None:
        self._remaining = max(_QUIET_FRAMES, lag + 2)
        self._match_budget = self._remaining
        self._planet = planet
        self._star = star
        self._pending_star = pending_star
        self._prev: tuple[float, float] | None = None
        self.done = False

    def process(self, frame: Frame) -> Frame | None:
        if self.done:
            return frame
        # When the first command is still in flight there is no measured lag
        # yet. The queued low frames are usable, but keep looking for the
        # excursion even after seeing a long run of those frames.
        if self._pending_star and self._planet is not None:
            if _agree(_features(frame.data), self._planet):
                return frame
            self._pending_star = False
        if self._remaining:
            self._remaining -= 1
            return None
        feat = _features(frame.data)
        prev, self._prev = self._prev, feat
        if prev is None or not _agree(feat, prev):
            return None
        # A disk or USB backlog may have grown since the last pair. Never
        # promote a known star plateau just because it has lasted a long time.
        if self._star is not None and _agree(feat, self._star):
            return None
        # A slew or manual adjustment can invalidate the old reference.
        # Give it a second backlog to match, then accept a stable new scene.
        self._match_budget -= 1
        if (self._match_budget > 0 and self._planet is not None
                and not _agree(feat, self._planet, loose=True)):
            return None
        self.done = True
        return frame


class SoftHdr:
    """Turns the camera's frames into HDR frames. One instance per HDR session.

    ``process`` runs on the capture thread for every frame the camera delivers
    and returns the frame to pass on, or None. The other methods are for the
    GUI thread.
    """

    def __init__(self, camera: CameraBase, planet_gain: float, star_gain: float,
                 exposure_us: float | None = None) -> None:
        self._camera = camera
        self._exposure_us = exposure_us
        self._gains = {"planet": planet_gain, "star": star_gain}
        self._lock = threading.Lock()
        self._closed = False
        self._state = "new"
        self._message = ""
        self._retry_at = 0.0
        self._lag_s = 0.0
        self._lag_frames = 0
        self._max_lag_frames = 0
        self._frames = 0
        self._merged = 0
        self._fit: GainFit | None = None
        self._sums: np.ndarray | None = None
        self.last_pair: tuple[int, int] = (0, 0)  # sequences of the frames last merged
        self._reset()

    # --- GUI thread ---

    def set_gains(self, planet_gain: float, star_gain: float) -> None:
        with self._lock:
            self._gains = {"planet": planet_gain, "star": star_gain}
            self._state = "new"

    def restart(self, exposure_us: float | None = None) -> None:
        """Match the two gains afresh: exposure or another setting changed."""
        with self._lock:
            if exposure_us is not None:
                self._exposure_us = exposure_us
            self._state = "new"

    def close(self) -> GainRecovery:
        """Restore planet gain. A continuing stream must drain pending changes."""
        with self._lock:
            self._camera.set_gain(self._gains["planet"])
            self._closed = True
            pending = self._state == "wait" and self._target == "star"
            return GainRecovery(max(self._max_lag_frames, self._wait_frames),
                                self._refs.get("planet"), self._refs.get("star"), pending)

    def status(self) -> HdrStatus:
        with self._lock:
            ratio = self._fit.ratio if self._fit is not None else None
            if self._state == "error":
                state, text = "error", f"HDR: {self._message}"
            elif self._state == "same":
                state, text = "same", "HDR: set Star gain above Gain (planet gain only)"
            elif self._late:
                state, text = "matching", "HDR: waiting for gain change (check Star gain)"
            elif not self._confirmed:
                state, text = "matching", "HDR: matching the two gains"
            elif ratio is None:
                state, text = "running", "HDR: planet gain only (nothing bright enough to match)"
            else:
                state, text = "running", f"HDR x{ratio:.3g}"
            return HdrStatus(state, text, self._frames, self._merged, ratio, self._lag_frames)

    # --- capture thread ---

    def process(self, frame: Frame) -> Frame | None:
        with self._lock:
            if self._closed or frame.bit_depth != 16:
                return frame
            now = frame.capture_mono_ns / 1e9
            if self._state == "new":
                self._sums = self._fit = None
                self._begin()
            feat = _features(frame.data)
            if self._state == "quiet":
                return self._on_quiet(frame, feat, now)
            if self._state == "wait":
                return self._on_wait(frame, feat, now)
            if self._state == "settle":
                return self._on_settle(frame, feat, now)
            if self._state == "error" and now >= self._retry_at:
                self._begin()
                return None
            if self._state == "same":
                return self._pass_on(frame)
            return None

    def _reset(self) -> None:
        self._confirmed = False
        self._late = False
        self._changes_seen = 0
        self._planet: Frame | None = None
        self._plateau: tuple[float, float] | None = None
        self._refs: dict[str, tuple[float, float]] = {}
        self._prev: tuple[Frame, tuple[float, float]] | None = None
        self._target = "planet"
        self._quiet_ref: tuple[float, float] | None = None
        self._quiet_since = 0.0
        self._quiet_frames = 0
        self._quiet_strays = 0
        self._changed_at = 0.0
        self._departed_at = 0.0
        self._wait_frames = 0
        self._settle_frames = 0

    def _begin(self) -> None:
        """Go to the planet gain and wait for the picture to hold still."""
        self._reset()
        self._quiet_s = max(_QUIET_S, 4 * self._lag_s)
        self._state = "quiet"
        self._command("planet", None)

    def _command(self, which: str, now: float | None) -> bool:
        try:
            self._camera.set_gain(self._gains[which])
        except Exception as e:
            if self._state != "error":
                log.warning("Software HDR: gain change failed: %s", e)
            self._state, self._message = "error", f"gain change failed ({e})"
            self._retry_at = (now if now is not None else 0.0) + _RETRY_S
            return False
        return True

    def _on_quiet(self, frame: Frame, feat: tuple[float, float], now: float) -> None:
        if self._quiet_ref is not None and _agree(feat, self._quiet_ref):
            self._quiet_frames += 1
            self._quiet_strays = 0
        else:
            # One odd frame is a blip; two running is a change arriving.
            self._quiet_strays += 1
            if self._quiet_ref is None or self._quiet_strays >= 2:
                self._quiet_ref, self._quiet_since = feat, now
                self._quiet_frames = self._quiet_strays = 0
            return None
        if self._quiet_frames >= _QUIET_FRAMES and now - self._quiet_since >= self._quiet_s:
            if self._gains["star"] <= self._gains["planet"]:
                # A saved setting or an edit while recording can reverse
                # the gains. Stay at the requested base gain until corrected.
                self._state = "same"
                return None
            self._take("planet", frame, feat, now)
        return None

    def _on_wait(self, frame: Frame, feat: tuple[float, float], now: float) -> Frame | None:
        if _agree(feat, self._plateau):
            self._wait_frames += 1
            self._late = (self._wait_frames >= _QUIET_FRAMES
                          and now - self._changed_at > max(_CHANGE_TIMEOUT_S, 2 * self._quiet_s))
            return None
        self._departed_at = now
        self._prev = (frame, feat)
        self._settle_frames = 0
        self._state = "settle"
        return None

    def _on_settle(self, frame: Frame, feat: tuple[float, float], now: float) -> Frame | None:
        first, first_feat = self._prev
        self._prev = (frame, feat)
        if not _agree(feat, first_feat):
            self._settle_frames += 1
            if self._settle_frames > _SETTLE_FRAMES:
                log.info("Software HDR: the picture is not steady; matching again")
                self._begin()
            return None
        if _agree(feat, self._plateau):
            self._state = "wait"  # a blip: back where it was, the change is still to come
            return None
        lag = self._departed_at - self._changed_at
        self._max_lag_frames = max(self._max_lag_frames, self._wait_frames)
        if lag > self._quiet_s / 2:
            # So late that the wait before the first change was too short to
            # be sure nothing older was still on its way; which gain is which
            # is not certain. Start over, waiting long enough this time.
            log.info("Software HDR: gain changes are arriving %.2f s late; matching again", lag)
            self._lag_s = lag
            self._begin()
            return None
        ref = self._refs.get(self._target)
        if ref is not None and not _agree(feat, ref, loose=True):
            log.info("Software HDR: the %s frames changed; matching again", self._target)
            self._begin()
            return None
        self._lag_s, self._lag_frames = lag, self._wait_frames
        self._changes_seen += 1
        if self._changes_seen >= 2:
            self._confirmed = True
        return self._take(self._target, frame, feat, now, first)

    def _take(self, which: str, frame: Frame, feat: tuple[float, float], now: float,
              first: Frame | None = None) -> Frame | None:
        """``frame`` is a settled frame at gain ``which``; ask for the other gain."""
        out = None
        if which == "planet":
            self._planet = frame
        elif self._planet is not None and self._confirmed:
            out = self._merge_pair(self._planet, first, frame)
            self._planet = None
        self._refs[which] = self._plateau = feat
        self._target = "star" if which == "planet" else "planet"
        self._changed_at = now
        self._late = False
        self._wait_frames = 0
        if self._command(self._target, now):
            self._state = "wait"
        return out

    def _merge_pair(self, planet: Frame, star_first: Frame, star: Frame) -> Frame:
        sums = _bin_sums(planet.data, star_first.data, star.data)
        self._sums = sums if self._sums is None else self._sums * _FIT_MEMORY + sums
        fit = _fit_from_sums(self._sums)
        if fit is not None:
            if self._fit is None:
                log.info("Software HDR: star gain is %.4g x planet gain (+-%.2f%%)",
                         fit.ratio, 100 * fit.error)
            self._fit = fit
        self.last_pair = (planet.sequence, star.sequence)
        if self._fit is None:
            return self._pass_on(planet)
        self._merged += 1
        data = merge(planet.data, star.data, self._fit.slope, self._fit.intercept)
        return self._pass_on(planet, data, star.capture_utc_ns)

    def _pass_on(self, frame: Frame, data: np.ndarray | None = None,
                 star_utc_ns: int | None = None) -> Frame:
        self._frames += 1
        info = SoftwareHdrInfo(
            planet_gain=self._gains["planet"], star_gain=self._gains["star"],
            gain_ratio=self._fit.ratio if data is not None and self._fit is not None else None,
            star_utc_ns=star_utc_ns, exposure_us=self._exposure_us,
        )
        return dataclasses.replace(frame, data=frame.data if data is None else data,
                                   sequence=self._frames, sdk_frame_id=None, software_hdr=info)
