"""Software HDR against a camera model built from what the hardware does.

Measured on a QHY5III585M (scripts/hw_check.py gainlat): after a gain change
one to three more frames arrive at the old gain, then one frame at neither
gain, then the new gain; and when the camera outruns the computer the change
shows up dozens of frames late. ``Sensor`` reproduces that and records the
gain every frame was really read at, so the tests can check which frames
were used.
"""

from __future__ import annotations

import numpy as np
import pytest

from simple_astro_cap.camera.abc import Frame
from simple_astro_cap.pipeline.soft_hdr import SoftHdr, fit_gain_ratio, merge

from .conftest import BASE_UTC_NS

OFFSET = 1900.0
PLANET, STAR = 0.0, 50.0


def dn_per_electron(gain: float) -> float:
    return 2.0 * 2 ** (gain / 10)


def read_noise_dn(gain: float) -> float:
    # As on the sensor: far less read noise (in electrons) at high gain.
    return (8.0 if gain < 30 else 1.0) * dn_per_electron(gain)


def planet_and_stars(shape=(120, 160)) -> np.ndarray:
    """Electrons per pixel: a bright disc, its glow, and faint stars."""
    h, w = shape
    yy, xx = np.mgrid[:h, :w]
    r = np.hypot(yy - h // 2, xx - w // 2)
    scene = 3000.0 * np.exp(-r / 8)
    scene[r <= 6] = 10_000.0
    rng = np.random.default_rng(585)
    scene[rng.integers(0, h, 30), rng.integers(0, w, 30)] += rng.uniform(100, 800, 30)
    return scene


class Sensor:
    def __init__(self, *, gain: float = PLANET, lag=(1, 3), between: int = 1,
                 scene: np.ndarray | None = None, seed: int = 1, period_ms: int = 25):
        self.scene = planet_and_stars() if scene is None else scene
        self.exposure = 1.0
        self.commanded = gain
        self.calls: list[float] = []
        self.truth: dict[int, float | None] = {}  # sequence -> gain; None between gains
        self.fail = False
        self._rng = np.random.default_rng(seed)
        self._gain = gain
        self._lag, self._between = lag, between
        self._pending: list[tuple[int, float]] = []  # (first frame it can show in, gain)
        self._changing: list | None = None
        self._seq = 0
        self._period_ns = period_ms * 1_000_000

    def set_gain(self, value: float) -> None:
        if self.fail:
            raise RuntimeError("gain refused")
        self.commanded = value
        self.calls.append(value)
        lag = self._lag if isinstance(self._lag, int) else int(self._rng.integers(
            self._lag[0], self._lag[1] + 1))
        self._pending.append((self._seq + lag + 1, value))

    def _render(self, dn_per_e: float, noise_dn: float) -> np.ndarray:
        dn = OFFSET + self.scene * self.exposure * dn_per_e
        dn = dn + self._rng.normal(0, noise_dn, dn.shape)
        return np.clip(np.rint(dn), 0, 65535).astype(np.uint16)

    def frame(self) -> Frame:
        self._seq += 1
        while self._changing is None and self._pending and self._pending[0][0] <= self._seq:
            _, gain = self._pending.pop(0)
            if gain != self._gain:
                self._changing = [self._between, gain]
        truth: float | None = self._gain
        if self._changing is not None and self._changing[0] > 0:
            # One part of the gain has switched and the other has not.
            self._changing[0] -= 1
            up = self._changing[1] > self._gain
            data = self._render(dn_per_electron(self._gain) * (1.6 if up else 0.6),
                                read_noise_dn(self._gain) * (1.33 if up else 0.77))
            truth = None
        else:
            if self._changing is not None:
                self._gain, self._changing = self._changing[1], None
                truth = self._gain
            data = self._render(dn_per_electron(self._gain), read_noise_dn(self._gain))
        self.truth[self._seq] = truth
        t = self._seq * self._period_ns
        return Frame(data=data, width=data.shape[1], height=data.shape[0], bit_depth=16,
                     capture_mono_ns=t, capture_utc_ns=BASE_UTC_NS + t, sequence=self._seq)


def run(hdr: SoftHdr, sensor: Sensor, frames: int) -> list[tuple[Frame, tuple[int, int]]]:
    out = []
    for _ in range(frames):
        made = hdr.process(sensor.frame())
        if made is not None:
            out.append((made, hdr.last_pair))
    return out


def assert_pairs_are_clean(sensor: Sensor, out, star: float = STAR) -> None:
    for _, (planet_seq, star_seq) in out:
        assert sensor.truth[planet_seq] == PLANET
        assert sensor.truth[star_seq] == star


@pytest.mark.parametrize("between", [0, 1])
def test_each_hdr_frame_is_built_from_one_clean_frame_at_each_gain(between):
    sensor = Sensor(between=between)
    out = run(SoftHdr(sensor, PLANET, STAR), sensor, 600)
    assert len(out) > 20
    assert_pairs_are_clean(sensor, out)


def test_an_hdr_frame_keeps_the_planet_and_lifts_the_faint_parts_out_of_the_noise():
    sensor = Sensor()
    hdr = SoftHdr(sensor, PLANET, STAR)
    out = run(hdr, sensor, 600)
    merged = out[-1][0].data.astype(np.float64)
    ideal = OFFSET + sensor.scene * dn_per_electron(PLANET)
    yy, xx = np.mgrid[:120, :160]
    r = np.hypot(yy - 60, xx - 80)
    # The disc clips at star gain, so it comes from the planet frame.
    assert np.abs(merged[r <= 5] - ideal[r <= 5]).max() < 6 * read_noise_dn(PLANET)
    # Far from it the star frame is used: 2 DN of noise, not the planet gain's 16.
    far = r > 45
    assert np.std(merged[far] - ideal[far]) < 5
    assert abs(np.mean(merged[far] - ideal[far])) < 2
    assert hdr.status().gain_ratio == pytest.approx(32.0, rel=0.01)
    assert out[-1][0].data.dtype == np.uint16


def test_a_deep_backlog_delays_hdr_but_never_mislabels_a_frame():
    sensor = Sensor(lag=50)
    hdr = SoftHdr(sensor, PLANET, STAR)
    out = run(hdr, sensor, 3000)
    assert len(out) >= 5
    assert_pairs_are_clean(sensor, out)
    assert hdr.status().lag_frames == 50


def test_a_gain_change_already_on_its_way_cannot_swap_the_two_gains():
    # The camera is at star gain and 1.25 s behind: the first change this
    # asks for arrives after it has already asked for the second.
    sensor = Sensor(gain=STAR, lag=50)
    out = run(SoftHdr(sensor, PLANET, STAR), sensor, 3000)
    assert len(out) >= 3
    assert_pairs_are_clean(sensor, out)


def test_an_unannounced_change_of_exposure_is_noticed_and_matched_again():
    sensor = Sensor()
    hdr = SoftHdr(sensor, PLANET, STAR)
    before = run(hdr, sensor, 300)
    sensor.exposure = 0.4
    after = run(hdr, sensor, 600)
    assert_pairs_are_clean(sensor, before + after)
    ideal = OFFSET + sensor.scene * 0.4 * dn_per_electron(PLANET)
    assert abs(np.mean(after[-1][0].data[:20] - ideal[:20])) < 3


def test_a_new_star_gain_is_used_after_it_is_set():
    sensor = Sensor()
    hdr = SoftHdr(sensor, PLANET, STAR)
    run(hdr, sensor, 200)
    hdr.set_gains(PLANET, 40.0)
    out = run(hdr, sensor, 400)
    assert len(out) > 10
    assert_pairs_are_clean(sensor, out, star=40.0)
    assert hdr.status().gain_ratio == pytest.approx(16.0, rel=0.01)


def test_two_gains_that_cannot_be_told_apart_are_reported_and_nothing_is_merged():
    sensor = Sensor()
    hdr = SoftHdr(sensor, PLANET, PLANET)
    out = run(hdr, sensor, 600)
    status = hdr.status()
    assert status.state == "same"
    assert status.merged == 0
    # Live view keeps running on the frames as they come.
    assert len(out) > 100


def test_with_nothing_bright_to_match_the_gains_the_planet_frame_is_passed_on_unmerged():
    sensor = Sensor(scene=np.zeros((120, 160)))
    hdr = SoftHdr(sensor, PLANET, STAR)
    frames = {}
    out = []
    for _ in range(600):
        raw = sensor.frame()
        frames[raw.sequence] = raw
        made = hdr.process(raw)
        if made is not None:
            out.append((made, hdr.last_pair))
    assert len(out) > 20
    assert_pairs_are_clean(sensor, out)
    status = hdr.status()
    assert status.gain_ratio is None and status.merged == 0
    made, (planet_seq, _) = out[-1]
    assert np.array_equal(made.data, frames[planet_seq].data)


def test_hdr_frames_are_numbered_without_gaps_and_timed_in_order():
    sensor = Sensor()
    out = run(SoftHdr(sensor, PLANET, STAR), sensor, 600)
    frames = [f for f, _ in out]
    assert [f.sequence for f in frames] == list(range(1, len(frames) + 1))
    stamps = [f.capture_mono_ns for f in frames]
    assert stamps == sorted(set(stamps))
    assert all(f.bit_depth == 16 and f.data.shape == (120, 160) for f in frames)
    # Stamped with the planet frame's time.
    planet_seq = out[-1][1][0]
    assert frames[-1].capture_mono_ns == planet_seq * 25_000_000


def test_turning_hdr_off_puts_the_planet_gain_back_and_passes_frames_through():
    sensor = Sensor()
    hdr = SoftHdr(sensor, PLANET, STAR)
    run(hdr, sensor, 300)
    hdr.close()
    assert sensor.commanded == PLANET
    raw = sensor.frame()
    assert hdr.process(raw) is raw


def test_a_camera_that_refuses_gain_changes_is_reported_without_stopping_capture():
    sensor = Sensor()
    hdr = SoftHdr(sensor, PLANET, STAR)
    run(hdr, sensor, 300)
    sensor.fail = True
    out = run(hdr, sensor, 300)
    assert hdr.status().state == "error"
    assert "gain refused" in hdr.status().text
    sensor.fail = False
    out = run(hdr, sensor, 600)
    assert hdr.status().state == "running"
    assert_pairs_are_clean(sensor, out[-5:])


def test_eight_bit_frames_are_left_alone():
    sensor = Sensor()
    hdr = SoftHdr(sensor, PLANET, STAR)
    raw = Frame(data=np.zeros((4, 8), np.uint8), width=8, height=4, bit_depth=8,
                capture_mono_ns=1, capture_utc_ns=1, sequence=1)
    assert hdr.process(raw) is raw
    assert sensor.calls == []


# --- gain transitions and fallback ---

def test_slow_gain_switch_does_not_leak_transition_and_star_frames_to_ser(tmp_path):
    from simple_astro_cap.recording.ser_recorder import SerRecorder

    sensor = Sensor(period_ms=2000, lag=3)
    hdr = SoftHdr(sensor, PLANET, STAR)
    recorder = SerRecorder()
    path = tmp_path / "lag.ser"
    recorder.start(path, width=160, height=120, bit_depth=16, max_frames=6)
    gains = []
    try:
        for _ in range(240):
            raw = sensor.frame()
            frame = hdr.process(raw)
            if frame is not None:
                gains.append(sensor.truth[round(frame.capture_mono_ns / 2e9)])
                recorder.on_frame(frame)
                if not recorder.is_recording():
                    break
    finally:
        recorder.stop()
    assert recorder.frames_written() == 6
    pixels = np.fromfile(path, offset=178, count=6 * 160 * 120,
                         dtype="<u2").reshape(6, 120, 160)
    assert gains == [PLANET] * 6
    assert hdr.status().merged == 6
    assert np.all(pixels[:, 60, 80] < 65535)


def test_reversed_gains_keep_the_planet_frame_and_report_the_problem():
    sensor = Sensor(gain=50)
    hdr = SoftHdr(sensor, 50, 40)
    output = run(hdr, sensor, 200)
    assert output and not hdr.status().merged and hdr.status().gain_ratio is None
    assert "Star gain" in hdr.status().text
    assert all(value == 50 for value in sensor.calls)


def test_gain_backlog_longer_than_five_seconds():
    sensor = Sensor(lag=52, period_ms=100)
    hdr = SoftHdr(sensor, PLANET, STAR)
    output = run(hdr, sensor, 1100)
    assert hdr.status().merged >= 3
    assert_pairs_are_clean(sensor, output)


@pytest.mark.parametrize("lag,restore_lag", [(3, 3), (52, 52), (2, 52)])
def test_disabling_hdr_waits_for_low_gain_before_the_next_snapshot(lag, restore_lag):
    sensor = Sensor(lag=lag, period_ms=50)
    hdr = SoftHdr(sensor, PLANET, STAR)
    for _ in range(1200):
        raw = sensor.frame()
        hdr.process(raw)
        if hdr.status().merged and sensor.truth[raw.sequence] == STAR and sensor.commanded == STAR:
            break
    assert sensor.commanded == STAR
    sensor._lag = restore_lag  # the backlog can grow even after a successful fit
    settling = hdr.close()
    accepted = []
    for _ in range(2 * restore_lag + 25):
        raw = sensor.frame()
        if settling.process(raw) is not None:
            accepted.append(sensor.truth[raw.sequence])
    assert accepted and set(accepted) == {PLANET}


def test_gain_fit_rejects_inconsistent_bins_and_clipped_low_channel():
    high = np.repeat(np.arange(1, 11, dtype=np.uint16) * 4000, 100).reshape(20, 50)
    low = high // 4
    low[10:] += 3000
    assert fit_gain_ratio(low, high, high) is None
    low = high // 4
    low[4:] = 65535
    assert fit_gain_ratio(low, high, high) is None


def test_disable_while_first_star_command_is_still_in_flight():
    sensor = Sensor(lag=52, period_ms=50)
    hdr = SoftHdr(sensor, PLANET, STAR)
    run(hdr, sensor, 25)  # star gain requested, before the first change arrives
    assert sensor.commanded == STAR
    recovery = hdr.close()
    accepted = []
    for _ in range(100):
        raw = sensor.frame()
        if recovery.process(raw) is not None:
            accepted.append(sensor.truth[raw.sequence])
    assert accepted and set(accepted) == {PLANET}
    assert recovery.done


# --- matching the two gains ---


def pair(scene: np.ndarray, star: float = STAR, seed: int = 0):
    rng = np.random.default_rng(seed)

    def shot(gain):
        dn = OFFSET + scene * dn_per_electron(gain) + rng.normal(0, read_noise_dn(gain), scene.shape)
        return np.clip(np.rint(dn), 0, 65535).astype(np.uint16)
    return shot(PLANET), shot(star), shot(star)


def test_the_gain_ratio_is_found_within_a_percent_from_noisy_frames():
    fit = fit_gain_ratio(*pair(planet_and_stars()))
    assert fit is not None
    assert fit.ratio == pytest.approx(32.0, rel=0.01)


def noisy_highlights():
    # Two broad brightness levels, like the lit QHY585 scene at gains 160
    # and 200. Only the bright region clips, and only on positive noise.
    rng = np.random.default_rng(585)
    shape = (480, 640)
    signal = np.where(rng.random(shape) < 0.2, 16000, 46000)
    electrons = np.maximum(signal + rng.normal(0, 3600, shape), 0) / 1250

    def shot(gain):
        counts = 1920 + gain * rng.poisson(electrons) * 1250
        return np.clip(np.rint(counts), 0, 65520).astype(np.uint16)

    return shot(0.25), shot(1), shot(1)


def test_shot_noise_near_saturation_does_not_lower_the_gain_ratio():
    low, first, high = noisy_highlights()
    assert 0.01 < np.mean(high == 65520) < 0.04
    fit = fit_gain_ratio(low, first, high)
    assert fit is not None
    assert fit.ratio == pytest.approx(4.0, rel=0.01)


def test_blend_does_not_darken_noisy_highlights():
    low, _, high = noisy_highlights()
    # Use the true coefficients to isolate blending from the fit.
    result = merge(low, high, slope=0.25, intercept=1440)
    assert result.mean() == pytest.approx(low.mean(), rel=0.005)
    clipped = high >= 0.85 * 65535
    assert np.array_equal(result[clipped], low[clipped])


def test_the_ratio_is_not_dragged_down_by_a_noisy_star_gain_over_a_mostly_dark_sky():
    # 99.7% dark sky, and a star gain whose read noise (512 counts) is a third
    # of a brightness bin. Sorting pixels by the frame they are measured in
    # is fooled by this: noise alone lifts dark pixels into the next bin,
    # where they sit far below the line. Done that way this came out 4-7%
    # high over four noise seeds; sorted by the other star frame, within 1.4%.
    scene = np.zeros((300, 400))
    rng = np.random.default_rng(3)
    scene[rng.integers(0, 300, 400), rng.integers(0, 400, 400)] = rng.uniform(5, 90, 400)
    fit = fit_gain_ratio(*pair(scene, star=80.0))
    assert fit is not None
    assert fit.ratio == pytest.approx(256.0, rel=0.03)


def test_no_ratio_is_claimed_from_frames_with_nothing_in_them():
    assert fit_gain_ratio(*pair(np.zeros((120, 160)))) is None


def test_merging_uses_the_star_frame_only_where_it_has_not_clipped():
    low = np.full((2, 3), 2000, np.uint16)
    high = np.array([[5000, 30000, 44000], [50000, 56000, 65535]], np.uint16)
    out = merge(low, high, slope=0.1, intercept=100.0)
    # Below 70% of full scale: the star frame, scaled. Above 85%: the planet frame.
    assert out[0].tolist() == [600, 3100, 4500]
    assert out[1, 2] == 2000 and out[1, 1] == 2000
    # In between, a blend of the two.
    assert 2000 < out[1, 0] < 5100
