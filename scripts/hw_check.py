#!/usr/bin/env python3
"""Hardware checks against a real camera, one stage per run.

    python scripts/hw_check.py info                 # controls, ranges, read modes, first frames
    python scripts/hw_check.py live --bits 16 --roi 1920x1080 --bin 2
    python scripts/hw_check.py params               # USB traffic, exposure, gain, offset sweeps
    python scripts/hw_check.py reconnect            # connect/disconnect cycles in one process
    python scripts/hw_check.py hdr --readmode 1 --exp 150000   # QHY native HDR: step the HDR control
    python scripts/hw_check.py hdrpath --exp 150000            # native HDR on, off, on, as the window does it

Pick the camera with --cam (substring of its id, default "QHY").

Vendor SDK chatter and Python logging go to hw_sdk.log in the output directory
(--out, default <tmp>/simple-astro-cap-hw); only the report reaches the
terminal. Preview PNGs are written there too, contrast-stretched.
"""

from __future__ import annotations

import argparse
import ctypes
import faulthandler
import logging
import os
import sys
import tempfile
import time
import traceback
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from simple_astro_cap.camera.abc import ROI, Param  # noqa: E402
from simple_astro_cap.camera.multi import MultiCamera  # noqa: E402

_out = sys.stdout
OUT = Path(tempfile.gettempdir()) / "simple-astro-cap-hw"


def say(*parts: object) -> None:
    print(*parts, file=_out, flush=True)


def redirect_sdk_output(out_dir: Path) -> None:
    """Send fd 1 and 2 (where the vendor libraries print) to a log file."""
    global _out, OUT
    OUT = out_dir
    OUT.mkdir(parents=True, exist_ok=True)
    _out = os.fdopen(os.dup(1), "w", buffering=1)
    fd = os.open(OUT / "hw_sdk.log", os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o644)
    os.dup2(fd, 1)
    os.dup2(fd, 2)
    faulthandler.enable(file=_out)
    logging.basicConfig(level=logging.INFO, stream=sys.stderr,
                        format="%(asctime)s %(name)s %(levelname)s: %(message)s")


# --- shared helpers ---

def find(cam: MultiCamera, want: str) -> str:
    cams = cam.enumerate()
    say("enumerate:", [c.camera_id for c in cams])
    for c in cams:
        if want.lower() in c.camera_id.lower():
            return c.camera_id
    raise SystemExit(f"no camera matching {want!r}")


def connect(cam: MultiCamera, cid: str, bits: int = 8, roi_wh=None) -> None:
    """The order the GUI uses: pre-open, pending bit depth and ROI, connect."""
    t0 = time.monotonic()
    cam.pre_open(cid)
    pre = cam.get_pre_open_info()
    cam.set_connect_bit_depth(bits)
    roi = None
    if roi_wh is not None and pre is not None:
        w, h = roi_wh
        x = ((pre.sensor_width - w) // 2) // 4 * 4
        y = ((pre.sensor_height - h) // 2) // 4 * 4
        roi = ROI(x, y, w, h)
    cam.set_connect_roi(roi)
    cam.connect(cid)
    say(f"connected in {time.monotonic() - t0:.2f}s (pre-open max_bit_depth="
        f"{pre.max_bit_depth if pre else None}) bits={cam.get_bit_depth()} roi={cam.get_roi()}")


def stats(f) -> str:
    d = f.data
    sub = d[::4, ::4]
    p = np.percentile(sub, [1, 50, 99, 99.9])
    s = (f"{f.width}x{f.height} bits={f.bit_depth} {d.dtype}{d.shape} "
         f"min={d.min()} max={d.max()} mean={d.mean():.1f} std={d.std():.1f} "
         f"p1/50/99/99.9={p[0]:.0f}/{p[1]:.0f}/{p[2]:.0f}/{p[3]:.0f}")
    if d.dtype == np.uint16:
        low = float((sub & 0xF).astype(bool).mean())
        sat = float((sub >= 65520).mean())
        levels = np.unique(sub)
        s += (f" low4_nonzero={low:.3f} sat={sat:.4f} distinct={len(levels)} "
              f"level_step={int(np.gcd.reduce(levels))}")
    else:
        s += f" sat={float((sub >= 255).mean()):.4f}"
    return s


def preview(f, name: str) -> None:
    from PIL import Image
    d = f.data
    step = max(1, f.width // 640)
    d = d[::step, ::step].astype(np.float64)
    lo, hi = np.percentile(d, [0.5, 99.9])
    d = np.clip((d - lo) / max(hi - lo, 1.0), 0, 1) * 255
    path = OUT / f"{name}.png"
    Image.fromarray(d.astype(np.uint8)).save(path)
    say(f"    preview {path} (stretched {lo:.0f}..{hi:.0f})")


def grab(cam, secs: float, label: str, tick=None, start: bool = True, stop: bool = True,
         brief: bool = False):
    """Poll frames for ``secs`` the way the capture thread does; report timing."""
    if start:
        cam.start_live()
    t0 = time.monotonic()
    stamps, seqs, last, t_first, slowest = [], [], None, None, 0.0
    shapes, zero_frames = set(), 0
    repeats, last_sample = 0, None  # frames whose sampled pixels equal the frame before: not a new exposure
    next_tick = 0.5
    while (now := time.monotonic()) - t0 < secs:
        f = cam.get_live_frame(timeout_ms=100)
        slowest = max(slowest, time.monotonic() - now)
        if tick is not None and now - t0 >= next_tick:
            next_tick += 0.5
            tick(now - t0)
        if f is None:
            time.sleep(0.001)
            continue
        if t_first is None:
            t_first = time.monotonic() - t0
        stamps.append(f.capture_mono_ns)
        seqs.append(f.sequence)
        shapes.add(f"{f.width}x{f.height}")
        zero_frames += not f.data.any()
        sample = f.data[::37, ::41].tobytes()
        repeats += sample == last_sample
        last_sample = sample
        last = f
    dropped = getattr(getattr(cam, "_active", None), "sdk_dropped_frames", lambda: None)()
    if stop:
        cam.stop_live()
    n = len(stamps)
    if brief and n >= 2:
        iv = np.diff(np.array(stamps)) / 1e6
        say(f"[{label}] frames={n} fps={1000 / iv.mean():.1f} first_after={t_first:.2f}s "
            f"first_interval={iv[0]:.0f}ms max_interval={iv.max():.0f}ms sizes={sorted(shapes)} "
            f"all-zero={zero_frames} sdk_dropped={dropped}")
        say("   ", stats(last))
        return last
    if n < 2:
        say(f"[{label}] frames={n} in {secs:.1f}s (first after {t_first})")
    else:
        iv = np.diff(np.array(stamps)) / 1e6
        gaps = int((np.diff(np.array(seqs)) != 1).sum())
        say(f"[{label}] frames={n} first_after={t_first:.2f}s fps={1000 / iv.mean():.2f} "
            f"interval_ms min/med/max={iv.min():.1f}/{np.median(iv):.1f}/{iv.max():.1f} "
            f"slowest_call={slowest * 1000:.0f}ms seq_gaps={gaps} repeated_frames={repeats}")
    if last is not None:
        say("   ", stats(last))
    return last


def timed(label: str, fn, *a):
    t0 = time.monotonic()
    try:
        r = fn(*a)
        say(f"    {label}: ok in {(time.monotonic() - t0) * 1000:.0f}ms" +
            (f" -> {r}" if r is not None and not hasattr(r, "data") else ""))
        return r
    except Exception as e:
        say(f"    {label}: {type(e).__name__}: {e} ({(time.monotonic() - t0) * 1000:.0f}ms)")
        return None


# --- QHY specifics (raw SDK access beyond what the backend exposes) ---

def qhy_raw(cam):
    q = cam._active
    return q, q._get_sdk(), q._handle


def qhy_read_modes(sdk, h) -> str:
    from simple_astro_cap.camera.qhy import sdk as qsdk
    lib, u32 = sdk._lib, ctypes.c_uint32
    lib.GetQHYCCDNumberOfReadModes.argtypes = [qsdk._Handle, ctypes.POINTER(u32)]
    lib.GetQHYCCDReadModeName.argtypes = [qsdk._Handle, u32, ctypes.c_char_p]
    lib.GetQHYCCDReadModeResolution.argtypes = [qsdk._Handle, u32,
                                                ctypes.POINTER(u32), ctypes.POINTER(u32)]
    lib.GetQHYCCDReadMode.argtypes = [qsdk._Handle, ctypes.POINTER(u32)]
    n, cur = u32(), u32()
    lib.GetQHYCCDNumberOfReadModes(h, ctypes.byref(n))
    lib.GetQHYCCDReadMode(h, ctypes.byref(cur))
    modes = []
    for i in range(n.value):
        name = ctypes.create_string_buffer(256)
        w, hh = u32(), u32()
        lib.GetQHYCCDReadModeName(h, i, name)
        lib.GetQHYCCDReadModeResolution(h, i, ctypes.byref(w), ctypes.byref(hh))
        modes.append(f"{i}:{name.value.decode(errors='replace')!r} {w.value}x{hh.value}")
    return f"current={cur.value} of {n.value}: " + "; ".join(modes)


def qhy_versions(sdk, h) -> str:
    from simple_astro_cap.camera.qhy import sdk as qsdk
    lib, u32 = sdk._lib, ctypes.c_uint32
    v = [u32() for _ in range(4)]
    lib.GetQHYCCDSDKVersion.argtypes = [ctypes.POINTER(u32)] * 4
    lib.GetQHYCCDSDKVersion(*[ctypes.byref(x) for x in v])
    fw = (ctypes.c_uint8 * 32)()
    lib.GetQHYCCDFWVersion.argtypes = [qsdk._Handle, ctypes.POINTER(ctypes.c_uint8)]
    lib.GetQHYCCDFWVersion(h, fw)
    fpga = (ctypes.c_uint8 * 32)()
    lib.GetQHYCCDFPGAVersion.argtypes = [qsdk._Handle, ctypes.c_uint8,
                                         ctypes.POINTER(ctypes.c_uint8)]
    ret = lib.GetQHYCCDFPGAVersion(h, 0, fpga)
    # The 585's "Linearity HDR" read mode needs FPGA 24.12.5 or later.
    return (f"SDK {'.'.join(str(x.value) for x in v)} "
            f"FW bytes {bytes(fw[:4]).hex()} "
            f"FPGA (yy.mm.dd.sub) {'.'.join(str(b) for b in fpga[:4])} (ret {ret})")


def splice_profile(data) -> str:
    """Where a native-HDR frame goes from the high-gain channel to the low-gain one.

    The merged frame has single-count steps while the high-gain channel is in
    range and steps of about k (the gain ratio) above it. A wrong k or b shows
    as a jump in value at the change, or as pixel counts that do not run on
    smoothly across it (use a blurred or otherwise smooth scene).
    """
    values, counts = np.unique(data, return_counts=True)
    steps = np.diff(values.astype(np.int64))
    coarse = steps > 4
    run = coarse[:-4] & coarse[1:-3] & coarse[2:-2] & coarse[3:-1] & coarse[4:] if len(steps) > 8 else coarse[:0]
    if not run.any():
        return "single-count steps throughout: no pixel above the high-gain channel's range"
    i = int(np.flatnonzero(run)[0])
    top = int(values[i])
    if counts[values > top].sum() < data.size / 2000:  # a thin tail of bright pixels is not a second channel
        return f"single-count steps up to {top}; under 0.05% of the frame is above (too few to judge the join)"
    below = int(counts[(values > top - 512) & (values <= top)].sum())
    above = int(counts[(values > top) & (values <= top + 512)].sum())
    return (f"single-count steps up to {top}, a step of {int(steps[i])} there, then steps of about "
            f"{float(np.median(steps[i:])):.1f}; pixels in the 512 counts below/above: {below}/{above}; "
            f"{float(counts[values > top].sum()) / data.size:.1%} of the frame is above")


def qhy_hdr_controls(sdk, h) -> str:
    from simple_astro_cap.camera.qhy.constants import ControlId
    out = []
    for c in (ControlId.CONTROL_HDR, ControlId.CONTROL_HDR_L_K, ControlId.CONTROL_HDR_L_B,
              ControlId.CONTROL_HDR_SHOWKB):
        try:
            out.append(f"{c.name[8:]}={sdk.get_param(h, c):g}")
        except Exception as e:
            out.append(f"{c.name[8:]}=ERR({e})")
    return " ".join(out)


# --- ZWO specifics ---

def asi_info(cam) -> None:
    """Everything the ZWO SDK reports about the connected camera."""
    a = cam._active
    sdk, cid = a._get_sdk(), a._camera_id
    lib, ci = sdk._lib, ctypes.c_int
    say("SDK", sdk.get_sdk_version(), "serial", timed("serial", sdk.get_serial_number, cid))
    p = a._find_prop_by_id(cid)
    say("property:", {n: getattr(p, n) for n, _ in p._fields_
                      if n not in ("Name", "Unused", "SupportedBins", "SupportedVideoFormat")})
    say("bins:", [b for b in p.SupportedBins if b], "formats:",
        [f for f in p.SupportedVideoFormat if f != -1][:4])
    say("roi format (w,h,bin,type):", sdk.get_roi_format(cid), "buffer:", len(a._frame_buf))
    x, y = ci(), ci()
    lib.ASIGetStartPos(cid, ctypes.byref(x), ctypes.byref(y))
    say("start pos:", (x.value, y.value))
    v = [ci() for _ in range(4)]
    for fn, names in (("ASIGetGainOffset", "offset_highestDR offset_unity gain_lowestRN offset_lowestRN"),
                      ("ASIGetLMHGainOffset", "gain_L gain_M gain_H offset_H")):
        f = getattr(lib, fn)
        f.argtypes, f.restype = [ci] + [ctypes.POINTER(ci)] * 4, ci
        ret = f(cid, *[ctypes.byref(i) for i in v])
        say(f"{fn}: ret={ret}", dict(zip(names.split(), [i.value for i in v])))
    for i in range(sdk.get_num_controls(cid)):
        c = sdk.get_control_caps(cid, i)
        try:
            val = sdk.get_control_value(cid, c.ControlType)
        except Exception as e:
            val = f"error {e}"
        say(f"    {c.Name.decode()}({c.ControlType}): {c.MinValue}..{c.MaxValue} "
            f"default={c.DefaultValue} auto={c.IsAutoSupported} writable={c.IsWritable} "
            f"value={val}")


# --- stages ---

def stage_info(args) -> None:
    from simple_astro_cap.camera.qhy.constants import ControlId
    cam = MultiCamera()
    cid = find(cam, args.cam)
    cam.pre_open(cid)
    say("pre-open:", cam.get_pre_open_info())
    connect(cam, cid, bits=args.bits)
    if type(cam._active).__name__ == "AsiCamera":
        asi_info(cam)
        say("bin modes:", cam.get_supported_bin_modes(), "bit depths:",
            cam.get_supported_bit_depths(), "temperature:", cam.get_sensor_temperature(),
            "AE:", cam.supports_auto_exposure(), "auto gain:", cam.supports_auto_gain(),
            "HDR:", cam.supports_hdr())
        f = grab(cam, args.secs, f"{args.bits}-bit full frame, defaults")
        if f is not None:
            preview(f, args.name)
        say("sdk dropped frames:", cam._active._get_sdk().get_dropped_frames(cam._active._camera_id)
            if cam._active._camera_id is not None else None)
        cam.disconnect()
        say("disconnected")
        return
    q, sdk, h = qhy_raw(cam)
    say(qhy_versions(sdk, h))
    say("read modes:", qhy_read_modes(sdk, h))
    say("chip info (mm w,h, px w,h, um w,h, bpp):", sdk.get_chip_info(h))
    say("effective area:", q._effective_area, "mem_length:", sdk.get_mem_length(h),
        "buffer:", len(q._frame_buf))
    avail = [c for c in ControlId if sdk.is_control_available(h, c)]
    say("available:", " ".join(c.name for c in avail))
    say("NOT available:", " ".join(c.name for c in ControlId if c not in avail))
    for c in avail:
        if c.name.startswith("CAM_") and c is not ControlId.CAM_AUTOEXPOSURE:
            continue
        try:
            rng = sdk.get_param_min_max_step(h, c)
        except Exception as e:
            rng = f"range error {e}"
        try:
            val = sdk.get_param(h, c)
        except Exception as e:
            val = f"error {e}"
        say(f"    {c.name}({int(c)}): range={rng} value={val}")
    say("bin modes:", cam.get_supported_bin_modes(), "bit depths:", cam.get_supported_bit_depths())
    say("roi after bin probe:", cam.get_roi())
    say("temperature:", cam.get_sensor_temperature(), "AE:", cam.supports_auto_exposure(),
        "HDR:", cam.supports_hdr(), "hdr state:", cam.get_hdr())
    f = grab(cam, args.secs, f"{args.bits}-bit full frame, defaults")
    if f is not None:
        preview(f, args.name)
    cam.disconnect()
    say("disconnected")


def stage_live(args) -> None:
    cam = MultiCamera()
    cid = find(cam, args.cam)
    connect(cam, cid, bits=args.bits, roi_wh=args.roi)
    if args.traffic is not None:
        cam.set_param(Param.USB_TRAFFIC, args.traffic)
    if args.bin > 1:
        cam.set_bin_mode(args.bin)
        say("bin", args.bin, "roi", cam.get_roi())
    if args.exp is not None:
        cam.set_exposure(args.exp)
    if args.gain is not None:
        cam.set_gain(args.gain)
    say("exposure:", cam.get_exposure(), "gain:", cam.get_gain())
    f = grab(cam, args.secs, f"{args.bits}-bit roi={args.roi} bin={args.bin}")
    if f is not None:
        preview(f, args.name)
    cam.disconnect()
    say("disconnected")


def stage_reconnect(args) -> None:
    cam = MultiCamera()
    cid = find(cam, args.cam)
    cycles = [(8, None), (16, None), (8, (1920, 1080)), (16, (1920, 1080)), (8, None)]
    for i, (bits, roi) in enumerate(cycles):
        try:
            if i:
                find(cam, args.cam)
            connect(cam, cid, bits=bits, roi_wh=roi)
            grab(cam, 1.5, f"cycle {i}: {bits}-bit roi={roi}")
            cam.disconnect()
        except Exception as e:
            say(f"cycle {i} FAILED: {type(e).__name__}: {e}")
            break
    say("reconnect done")


def stage_cycle(args) -> None:
    """Start and stop live view repeatedly on one connection."""
    cam = MultiCamera()
    cid = find(cam, args.cam)
    connect(cam, cid, bits=args.bits, roi_wh=args.roi)
    if args.traffic is not None:
        cam.set_param(Param.USB_TRAFFIC, args.traffic)
    if args.exp is not None:
        cam.set_exposure(args.exp)
    for i in range(args.count):
        if args.retraffic and args.traffic is not None:
            cam.set_param(Param.USB_TRAFFIC, args.traffic)
        if args.bin_toggle:
            cam.set_bin_mode(2 if i % 2 else 1)
        f = grab(cam, args.secs, f"cycle {i}", brief=True)
        time.sleep(args.delay)
    cam.disconnect()
    say("disconnected")


def stage_roi(args) -> None:
    """Check where an ROI and a binned ROI sit on the sensor, using hot pixels.

    Needs a dark frame (cap on): a hot pixel is a fixed sensor position.
    """
    exp = args.exp or 1_000_000.0
    gain = args.gain if args.gain is not None else 100.0
    images: list[np.ndarray] = []  # the dark frame behind each hot() call, full frame first

    def hot(cam, n: int) -> set[tuple[int, int]]:
        frames = []
        cam.start_live()
        t0 = time.monotonic()
        while len(frames) < 3 and time.monotonic() - t0 < 30:
            f = cam.get_live_frame(timeout_ms=100)
            if f is None:
                time.sleep(0.002)
            else:
                frames.append(f)
        cam.stop_live()
        # The first frame may predate the settings; a pixel must be hot in two.
        m = np.minimum(frames[-2].data, frames[-1].data)
        images.append(m)
        say(f"    frames arrived {np.diff([f.capture_mono_ns for f in frames]) / 1e6}"
            .replace("\n", " ") + " ms apart")
        idx = np.argpartition(m.ravel(), -n)[-n:]
        ys, xs = np.unravel_index(idx, m.shape)
        say(f"    {m.shape[1]}x{m.shape[0]}: median {np.median(m):.0f}, "
            f"hot threshold {m.ravel()[idx].min()}, max {m.max()}")
        return {(int(x), int(y)) for x, y in zip(xs, ys)}

    cam = MultiCamera()
    cid = find(cam, args.cam)
    connect(cam, cid, bits=16)
    cam.set_exposure(exp)
    cam.set_gain(gain)
    full = hot(cam, 3000)
    cam.disconnect()

    find(cam, args.cam)
    w, h = args.roi or (1920, 1080)
    connect(cam, cid, bits=16, roi_wh=(w, h))
    cam.set_exposure(exp)
    cam.set_gain(gain)
    x0, y0 = cam.get_roi().x, cam.get_roi().y

    def score(pixels, origin, scale: int) -> str:
        ox, oy = origin
        hits = sum(any((ox + scale * x + dx, oy + scale * y + dy) in full
                       for dx in range(scale) for dy in range(scale)) for x, y in pixels)
        return f"{hits}/{len(pixels)}"

    def locate(scale: int) -> str:
        """Where the last dark frame fits the full-frame one, by correlating
        their fixed pattern; z is the peak's height in standard deviations."""
        fh, fw = images[0].shape
        ref = images[0][:fh // scale * scale, :fw // scale * scale].astype(np.float64)
        ref = ref.reshape(fh // scale, scale, fw // scale, scale).mean(axis=(1, 3))
        ref = np.clip(ref - np.median(ref), -2000, 2000)
        img = images[-1].astype(np.float64)
        img = np.clip(img - np.median(img), -2000, 2000)
        out = []
        for name, im in (("as is", img), ("mirrored", img[:, ::-1]),
                         ("upside down", img[::-1]), ("rotated", img[::-1, ::-1])):
            pad = np.zeros_like(ref)
            pad[:im.shape[0], :im.shape[1]] = im
            c = np.fft.irfft2(np.fft.rfft2(ref) * np.conj(np.fft.rfft2(pad)), s=ref.shape)
            iy, ix = np.unravel_index(np.argmax(c), c.shape)
            out.append(f"{name} ({ix * scale},{iy * scale}) z={(c.max() - c.mean()) / c.std():.0f}")
        return "; ".join(out)

    roi_hot = hot(cam, 300)
    say(f"    best fit: {locate(1)}")
    say(f"[1x1 ROI at {x0},{y0}] hot pixels matching the full frame: "
        f"{score(roi_hot, (x0, y0), 1)} (origin 0,0 would give {score(roi_hot, (0, 0), 1)})")
    cam.set_bin_mode(2)
    r = cam.get_roi()
    binned = hot(cam, 150)
    say(f"    best fit: {locate(2)}")
    say(f"[2x2, roi {r}] matching with the region kept: {score(binned, (x0, y0), 2)}; "
        f"if the SDK took x,y as unbinned: {score(binned, (r.x, r.y), 2)}; "
        f"if it went to the sensor origin: {score(binned, (0, 0), 2)}")
    cam.set_bin_mode(1)
    back = hot(cam, 300)
    say(f"[back to 1x1, roi {cam.get_roi()}] matching: {score(back, (x0, y0), 1)}")
    cam.disconnect()
    say("disconnected")


def stage_explat(args) -> None:
    """Which frame first carries a new exposure? Needs a dark frame (cap on).

    Hot pixels brighten in proportion to exposure, so their mean level above
    the background says how long each delivered frame was exposed. Each entry
    printed is that level and the time since the previous frame.
    """
    short, long_ = args.pair
    cam = MultiCamera()
    cid = find(cam, args.cam)
    connect(cam, cid, bits=16, roi_wh=args.roi or (1920, 1080))
    cam.set_gain(args.gain if args.gain is not None else 300.0)
    cam.set_param(Param.OFFSET, 30.0)
    cam.set_exposure(1_000_000.0)
    cam.start_live()

    def nxt():
        end = time.monotonic() + 10.0
        while time.monotonic() < end:
            f = cam.get_live_frame(timeout_ms=100)
            if f is not None:
                return f
        raise SystemExit("no frame within 10 s")

    ref = [nxt() for _ in range(4)]
    m = np.minimum(ref[-2].data, ref[-1].data)
    idx = np.argpartition(m.ravel(), -300)[-300:]

    def level(f) -> float:
        return float(f.data.ravel()[idx].mean() - np.median(f.data[::8, ::8]))

    def follow(n: int) -> str:
        out, last = [], time.monotonic()
        for _ in range(n):
            f = nxt()
            now = time.monotonic()
            out.append(f"{level(f):.0f}@{(now - last) * 1000:.0f}ms")
            last = now
        return "  ".join(out)

    say(f"hot-pixel level at 1 s: {level(ref[-1]):.0f}")
    for exp in (long_, short):
        cam.set_exposure(exp)
        say(f"settling at {exp / 1000:g} ms: {follow(8)}")
    for _ in range(args.count):
        for target in (long_, short):
            t0 = time.monotonic()
            cam.set_exposure(target)
            say(f"  -> {target / 1000:g} ms (call {(time.monotonic() - t0) * 1000:.0f} ms): "
                f"{follow(5)}")
    say("alternating, one change per frame (long first):")
    out, last = [], time.monotonic()
    for i in range(16):
        cam.set_exposure(long_ if i % 2 == 0 else short)
        f = nxt()
        now = time.monotonic()
        out.append(f"{level(f):.0f}@{(now - last) * 1000:.0f}")
        last = now
    say("    " + "  ".join(out))
    say("sdk dropped:", getattr(cam._active, "sdk_dropped_frames", lambda: None)())
    cam.stop_live()
    cam.disconnect()
    say("disconnected")


def stage_gainlat(args) -> None:
    """Which frame first carries a new gain, and how many does a change spoil?

    Works with the cap on: dark noise grows with gain, so each frame's noise
    says which gain it was read with. Prints the frames that follow a change
    (noise in the top third / bottom third, and in eight bands down the frame
    for the first change each way), then gain changed after every frame, then
    gain changed in blocks of ``--block`` frames.
    """
    cam = MultiCamera()
    cid = find(cam, args.cam)
    connect(cam, cid, bits=args.bits, roi_wh=args.roi or (1920, 1080))
    cam.set_exposure(args.exp or 5000.0)
    cam.set_param(Param.OFFSET, 30.0)
    rng = cam.get_param_range(Param.GAIN)
    low, high = args.gains or (rng.min_val, float(round(rng.max_val * 0.85)))
    cam.set_gain(low)
    if args.traffic is not None:
        cam.set_param(Param.USB_TRAFFIC, args.traffic)
    cam.start_live()

    def nxt():
        end = time.monotonic() + 10.0
        while time.monotonic() < end:
            f = cam.get_live_frame(timeout_ms=100)
            if f is not None:
                return f
            time.sleep(0.001)  # as the capture thread does; a tight poll starves the QHY SDK
        raise SystemExit("no frame within 10 s")

    def spread(d) -> float:
        p = np.percentile(d, [16, 84])
        return float(p[1] - p[0]) / 2

    def thirds(d) -> str:
        n = d.shape[0] // 3
        return f"{spread(d[:n]):.0f}/{spread(d[-n:]):.0f}"

    def run(plan):
        """Set each gain in ``plan`` (None: leave it) and take the next frame.

        Frames are thinned and kept; nothing is measured until afterwards, so
        the loop keeps up with the camera.
        """
        out, last = [], time.monotonic()
        for g in plan:
            call = None
            if g is not None:
                c0 = time.monotonic()
                cam.set_gain(g)
                call = (time.monotonic() - c0) * 1000
            f = nxt()
            now = time.monotonic()
            out.append((f.data[::2, ::4].copy(), (now - last) * 1000, call))
            last = now
        return out

    if args.gains is None:
        row = []
        for g in np.linspace(rng.min_val, rng.max_val, 13):
            cam.set_gain(float(round(g)))
            d = run([None] * 8)[-1][0]
            row.append(f"{round(g)}: {spread(d):.0f} ({np.median(d):.0f})")
        say("noise against gain (median level in brackets): " + "  ".join(row))
        cam.set_gain(low)
    steady = run([None] * 48)[8:]
    ms = np.array([m for _, m, _ in steady])
    say(f"gain {low:g}: noise {thirds(steady[-1][0])}, {1000 / np.median(ms):.1f} fps "
        f"(interval {ms.min():.1f}-{ms.max():.1f} ms)")
    for i in range(args.count):
        for target in (high, low):
            got = run([target] + [None] * 7)
            say(f"  -> gain {target:g}: " + "  ".join(f"{thirds(d)}@{m:.0f}ms" for d, m, _ in got))
            if i == 0 and args.bands:
                for n, (d, _, _) in enumerate(got[:4], 1):
                    h = d.shape[0] // 8
                    say(f"       frame {n} in 8 bands: "
                        + " ".join(f"{spread(d[j * h:(j + 1) * h]):.0f}" for j in range(8)))
    cam.set_gain(high)
    hi_ref = spread(run([None] * 30)[-1][0])
    cam.set_gain(low)
    lo_ref = spread(run([None] * 30)[-1][0])

    def show(got) -> str:
        out = ""
        for d, _, call in got:
            s = spread(d)
            which = "L" if abs(s / lo_ref - 1) <= 0.15 else "H" if abs(s / hi_ref - 1) <= 0.08 else "x"
            out += ("^" if call is not None else "") + which
        return out

    say(f"L = noise {lo_ref:.0f} (gain {low:g}), H = noise {hi_ref:.0f} (gain {high:g}), "
        "x = neither, ^ = gain changed before this frame")
    say("changed after every frame: " + show(run([high if i % 2 == 0 else low for i in range(40)])))
    run([None] * 30)
    k = args.block
    cycles = max(2, 128 // k)
    t0 = time.monotonic()
    got = run(([high] + [None] * (k - 1) + [low] + [None] * (k - 1)) * cycles)
    secs = time.monotonic() - t0
    say(f"changed every {k} frames:")
    for c in range(cycles):
        say("    " + show(got[c * 2 * k:(c + 1) * 2 * k]))
    calls = np.array([c for _, _, c in got if c is not None])
    after = np.array([m for _, m, c in got if c is not None])
    rest = np.array([m for _, m, c in got if c is None])
    say(f"    {len(got) / secs:.1f} fps; gain call {np.median(calls):.1f} ms (max {calls.max():.1f}); "
        f"frame interval after a call {np.median(after):.0f} ms (max {after.max():.0f}), "
        f"otherwise {np.median(rest):.0f} ms (max {rest.max():.0f})")
    cam.stop_live()
    cam.disconnect()
    say("disconnected")


def stage_softhdr(args) -> None:
    """Run software HDR on the camera and check which frames it used.

    Works with the cap on. Each frame's dark noise says which gain it was
    read at (L, H, or x for neither), independently of what the HDR code
    concluded. Prints the frames in order: ^ after a frame means the gain
    was changed then, * means an HDR frame was made from it. With the cap on
    nothing is merged (no brightness range to match the gains on), so this
    tests the sequencing; the merge needs a lit scene.
    """
    from simple_astro_cap.pipeline.soft_hdr import SoftHdr

    cam = MultiCamera()
    cid = find(cam, args.cam)
    connect(cam, cid, bits=16, roi_wh=args.roi or (1920, 1080))
    cam.set_exposure(args.exp or 5000.0)
    cam.set_param(Param.OFFSET, 30.0)
    rng = cam.get_param_range(Param.GAIN)
    low, high = args.gains or (rng.min_val, float(round(rng.max_val * 0.85)))
    if args.traffic is not None:
        cam.set_param(Param.USB_TRAFFIC, args.traffic)
    cam.set_gain(low)
    cam.start_live()

    def nxt():
        end = time.monotonic() + 10.0
        while time.monotonic() < end:
            f = cam.get_live_frame(timeout_ms=100)
            if f is not None:
                return f
            time.sleep(0.001)
        raise SystemExit("no frame within 10 s")

    def spread(f) -> float:
        p = np.percentile(f.data[::4, ::8], [16, 84])
        return float(p[1] - p[0]) / 2

    def reference(gain: float) -> float:
        cam.set_gain(gain)
        end = time.monotonic() + 4.0
        while time.monotonic() < end:
            f = nxt()
        return spread(f)

    hi_ref, lo_ref = reference(high), reference(low)
    say(f"L = noise {lo_ref:.0f} (gain {low:g}), H = noise {hi_ref:.0f} (gain {high:g})")

    class Noting:
        """The camera as the HDR code sees it, noting each gain change."""
        changed = False

        def set_gain(self, value: float) -> None:
            cam.set_gain(value)
            self.changed = True

    proxy = Noting()
    hdr = SoftHdr(proxy, low, high)
    kinds, pairs, text = {}, [], ""
    raw = 0
    t0 = time.monotonic()
    while time.monotonic() - t0 < args.secs:
        f = nxt()
        raw += 1
        s = spread(f)
        kinds[f.sequence] = ("L" if abs(s / lo_ref - 1) <= 0.15
                             else "H" if abs(s / hi_ref - 1) <= 0.08 else "x")
        out = hdr.process(f)
        text += kinds[f.sequence]
        if out is not None:
            pairs.append(hdr.last_pair)
            text += "*"
        if proxy.changed:
            text += "^"
            proxy.changed = False
    secs = time.monotonic() - t0
    status = hdr.status()
    hdr.close()
    cam.stop_live()
    wrong = [(p, s) for p, s in pairs if kinds.get(p) != "L" or kinds.get(s) != "H"]
    say(f"{raw} camera frames in {secs:.1f} s ({raw / secs:.1f} fps); {len(pairs)} HDR frames "
        f"({len(pairs) / secs:.1f} per second); wrong pairs: {len(wrong)} {wrong[:5]}")
    say(f"status: {status}")
    for i in range(0, min(len(text), 480), 120):
        say("    " + text[i:i + 120])
    if len(text) > 600:
        say("    ... " + text[-120:])
    cam.disconnect()
    say("disconnected")


def stage_seq(args) -> None:
    """Run a comma-separated list of operations, for bisecting SDK misbehaviour.

    tN usb traffic, eN exposure (us), gN gain, oN offset, bN binning,
    rN live for N s (start, grab, stop), L start live, l stop live,
    wN grab for N s without starting or stopping, sN sleep N s.
    """
    cam = MultiCamera()
    cid = find(cam, args.cam)
    connect(cam, cid, bits=args.bits, roi_wh=args.roi)
    setters = {"t": lambda v: cam.set_param(Param.USB_TRAFFIC, v), "e": cam.set_exposure,
               "g": cam.set_gain, "o": lambda v: cam.set_param(Param.OFFSET, v),
               "b": lambda v: cam.set_bin_mode(int(v)), "s": time.sleep}
    for i, op in enumerate(args.ops.split(",")):
        if op[0] == "x":  # xTYPE:VALUE, a raw ZWO control (14 high speed, 13 hardware bin)
            ctrl, _, raw = op[1:].partition(":")
            a = cam._active
            a._get_sdk().set_control_value(a._camera_id, int(ctrl), int(raw))
            say(f"{i}: {op} ok")
            continue
        kind, val = op[0], float(op[1:] or 0)
        if kind in setters:
            setters[kind](val)
        elif kind == "r":
            grab(cam, val, f"{i}: {op}", brief=True)
        elif kind == "w":
            grab(cam, val, f"{i}: {op}", brief=True, start=False, stop=False)
        elif kind == "L":
            cam.start_live()
        elif kind == "l":
            cam.stop_live()
        else:
            raise SystemExit(f"unknown op {op!r}")
        if kind not in "rw":
            say(f"{i}: {op} ok")
    cam.disconnect()
    say("disconnected")


def stage_params(args) -> None:
    cam = MultiCamera()
    cid = find(cam, args.cam)
    connect(cam, cid, bits=args.bits, roi_wh=args.roi)
    cam.set_exposure(1000.0)
    traffic = cam.get_param_range(Param.USB_TRAFFIC)
    if traffic is not None:
        mid = (traffic.min_val + traffic.max_val) // 2
        for v in sorted({v for v in (traffic.max_val, mid, 30.0, 10.0, traffic.min_val)
                         if traffic.min_val <= v <= traffic.max_val}, reverse=True):
            cam.set_param(Param.USB_TRAFFIC, v)
            grab(cam, 1.5, f"usb traffic {v:g}, 1 ms")
    say("-- exposure changed while live --")
    cam.start_live()
    for exp in (100.0, 1000.0, 10_000.0, 100_000.0, 500_000.0, 1_500_000.0, 10_000.0):
        timed(f"set_exposure({exp:g})", cam.set_exposure, exp)
        say(f"    readback {cam.get_exposure():g}")
        grab(cam, max(2.0, 4.5 * exp / 1e6), f"exposure {exp / 1000:g} ms", start=False, stop=False)
    say("-- gain and offset while live --")
    for name, param in (("gain", Param.GAIN), ("offset", Param.OFFSET)):
        rng = cam.get_param_range(param)
        if rng is None:
            say(f"    {name}: not supported")
            continue
        before = cam.get_param(param)
        for v in (rng.min_val, (rng.min_val + rng.max_val) // 2, rng.max_val):
            timed(f"set {name} {v:g}", cam.set_param, param, v)
            f = grab(cam, 1.0, f"{name} {v:g}", start=False, stop=False)
        if name in args.abuse:
            timed(f"set {name} above max ({rng.max_val + 50:g})",
                  cam.set_param, param, rng.max_val + 50)
            say(f"    readback {cam.get_param(param):g}")
        cam.set_param(param, before)
    if "cooler" in args.abuse:
        timed("get unsupported COOLER_TARGET", cam.get_param, Param.COOLER_TARGET)
    timed("stop_live", cam.stop_live)
    say("-- single capture, then live again --")
    f = timed("capture_single", cam.capture_single)
    grab(cam, 1.0, "live after single capture")
    cam.disconnect()
    say("disconnected")


def stage_hdr(args) -> None:
    from simple_astro_cap.camera.qhy.constants import ControlId
    cam = MultiCamera()
    cid = find(cam, args.cam)
    if args.readmode is not None:
        cam.set_connect_hdr(args.readmode != 0)  # the backend picks the camera's HDR read mode
    connect(cam, cid, bits=args.bits, roi_wh=args.roi)
    q, sdk, h = qhy_raw(cam)
    say("read modes:", qhy_read_modes(sdk, h))
    say("at connect:", qhy_hdr_controls(sdk, h))
    if args.traffic is not None:
        cam.set_param(Param.USB_TRAFFIC, args.traffic)
    if args.exp is not None:
        cam.set_exposure(args.exp)
    if args.gain is not None:
        cam.set_gain(args.gain)
    say("exposure:", cam.get_exposure(), "gain:", cam.get_gain(),
        "offset:", cam.get_param(Param.OFFSET))
    for step, mode in enumerate(args.modes):
        timed(f"set CONTROL_HDR={mode}", sdk.set_param, h, ControlId.CONTROL_HDR, float(mode))
        trace = [qhy_hdr_controls(sdk, h)]

        def tick(t, trace=trace):
            now = qhy_hdr_controls(sdk, h)
            if now != trace[-1]:
                trace.append(f"@{t:.1f}s {now}")
                trace[-1:] = [trace[-1]]

        f = grab(cam, args.secs, f"HDR control {mode}", tick=tick)
        say("    controls:", " | ".join(trace))
        say(f"    gain {cam.get_gain():g} offset {cam.get_param(Param.OFFSET):g}")
        if f is not None:
            say("    splice:", splice_profile(f.data))
            preview(f, f"{args.name}_{step}_mode{mode}")
            np.save(OUT / f"{args.name}_{step}_mode{mode}.npy", f.data)
    cam.disconnect()
    say("disconnected")


def stage_hdrpath(args) -> None:
    """Native HDR the way the window uses it: the read mode chosen at connect,
    then a reconnect without it and one with it again (ticking the checkbox).
    Use a lit scene; --exp sets the exposure, --roi a smaller region."""
    cam = MultiCamera()
    cid = find(cam, args.cam)
    for want in [v.strip() == "1" for v in (args.ops or "1,0,1").split(",")]:  # --ops 0,1,0 for another order
        cam.set_connect_hdr(want)
        connect(cam, cid, bits=16, roi_wh=args.roi)
        q, sdk, h = qhy_raw(cam)
        say(f"asked for HDR {'on' if want else 'off'}: supports_hdr={cam.supports_hdr()} "
            f"get_hdr={cam.get_hdr()} | read modes: {qhy_read_modes(sdk, h)} | {qhy_hdr_controls(sdk, h)}")
        if cam.get_hdr():
            cam.set_hdr(True)  # as the window does after connecting
        if args.exp is not None:
            cam.set_exposure(args.exp)
        f = grab(cam, args.secs, f"HDR {'on' if want else 'off'}")
        if f is not None:
            say("    splice:", splice_profile(f.data))
            say("    controls:", qhy_hdr_controls(sdk, h), f"| gain {cam.get_gain():g}")
        if args.exp is not None and args.reexp:
            sent = []

            def again(t, sent=sent):
                if not sent:
                    sent.append(cam.set_exposure(args.exp))

            grab(cam, args.secs, "same, exposure sent again once streaming", tick=again)
        timed("disconnect", cam.disconnect)


def verify_ser(path: Path) -> None:
    import struct
    size = path.stat().st_size
    with open(path, "rb") as fh:
        header = fh.read(178)
    _color, _le, w, h, depth, count = struct.unpack_from("<6I", header, 18)
    frame_bytes = w * h * (2 if depth > 8 else 1)
    expect = 178 + count * (frame_bytes + 8)
    line = f"    SER {path.name}: {w}x{h} depth={depth} frames={count} size_ok={size == expect}"
    if count >= 2 and size == expect:
        ts = np.fromfile(path, dtype="<u8", count=count, offset=178 + count * frame_bytes)
        iv = np.diff(ts.astype(np.int64)) / 1e4  # 100 ns ticks -> ms
        first = np.fromfile(path, dtype="<u2" if depth > 8 else "u1", count=w * h, offset=178)
        line += (f" ts_increasing={bool((iv > 0).all())} interval_ms min/med/max="
                 f"{iv.min():.1f}/{np.median(iv):.1f}/{iv.max():.1f} "
                 f"({1000 / iv.mean():.1f} fps) frame0_mean={first.mean():.1f}")
    say(line)


def stage_gui(args) -> None:
    """Drive the real main window (offscreen) against the camera."""
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    import shutil
    import threading

    from PySide6.QtWidgets import QApplication, QLabel, QMessageBox

    from simple_astro_cap import settings
    from simple_astro_cap.gui.main_window import MainWindow

    work = OUT / "gui"
    shutil.rmtree(work, ignore_errors=True)
    work.mkdir(parents=True)
    settings._SETTINGS_DIR = work  # never touch the user's own settings
    settings._SETTINGS_FILE = work / "settings.json"
    dialogs: list[str] = []
    QMessageBox.critical = lambda *a, **k: dialogs.append(a[2])
    QMessageBox.warning = lambda *a, **k: dialogs.append(a[2])
    QMessageBox.question = lambda *a, **k: QMessageBox.StandardButton.No

    app = QApplication.instance() or QApplication([])
    win = MainWindow(MultiCamera())
    win.resize(1400, 900)
    win.show()
    panel, rec = win._camera_panel, win._recording_panel
    captures = work / "captures"
    rec.output_dir_edit.setText(str(captures))
    say(f"free space {shutil.disk_usage(work).free / 1e9:.1f} GB; formats "
        f"{[rec.format_combo.itemText(i) for i in range(rec.format_combo.count())]}")

    def pump(secs: float) -> None:
        end = time.monotonic() + secs
        while time.monotonic() < end:
            app.processEvents()
            time.sleep(0.005)

    def wait(pred, timeout: float, what: str) -> bool:
        end = time.monotonic() + timeout
        while not pred() and time.monotonic() < end:
            app.processEvents()
            time.sleep(0.005)
        if not pred():
            say(f"    TIMED OUT after {timeout:.0f}s waiting for {what}")
        return bool(pred())

    def status() -> str:
        return " | ".join(lb.text() for lb in win._status_bar.findChildren(QLabel) if lb.text())

    def pick(combo, want: str) -> bool:
        for i in range(combo.count()):
            if want.lower() in combo.itemText(i).lower():
                combo.setCurrentIndex(i)
                return True
        return False

    def connect_gui(bits: int, res) -> None:
        if not pick(panel.camera_combo, args.cam):
            win._refresh_cameras()
            pick(panel.camera_combo, args.cam)
        pump(0.2)
        if not pick(panel.bit_depth_combo, str(bits)):
            say("    no such bit depth in",
                [panel.bit_depth_combo.itemText(i) for i in range(panel.bit_depth_combo.count())])
        combo = panel.resolution_combo
        if res is None:
            combo.setCurrentIndex(0)
        else:
            for i in range(combo.count()):
                if combo.itemData(i) is not None and tuple(combo.itemData(i)) == res:
                    combo.setCurrentIndex(i)
                    break
            else:
                combo.addItem(f"{res[0]}x{res[1]} test", res)
                combo.setCurrentIndex(combo.count() - 1)
        say(f"    resolution list {[combo.itemText(i) for i in range(combo.count())][:3]}... "
            f"selected {combo.currentText()!r} = {combo.currentData()}")
        t0 = time.monotonic()
        win._on_connect()
        took = time.monotonic() - t0
        pump(2.5)
        say(f"[connect {bits}-bit {res or 'full'}] {took:.1f}s -> {status()}"
            f" | hdr box visible={panel.hdr_check.isVisible()} dialogs={dialogs}")

    def record(fmt: str, secs: float, show_txt: bool = False) -> None:
        if fmt not in args.formats:
            return
        pick(rec.format_combo, fmt)
        before = set(captures.rglob("*")) if captures.exists() else set()
        win._on_start_recording()
        if win._recorder is None:
            say(f"[{fmt}] recording did not start: {win._status_rec.text()} {dialogs}")
            return
        txt = win._rec_meta["txt_path"]
        pump(secs)
        peak = win._harness.queue_fill_bytes() / 1e6
        t0 = time.monotonic()
        win._on_stop_recording()
        wait(lambda: win._recorder is None, 90, "recording to finalise")
        say(f"[{fmt} {secs:g}s] queue at stop {peak:.0f} MB, finalise {time.monotonic() - t0:.1f}s"
            f" -> {win._status_rec.text()}")
        text = txt.read_text() if txt.exists() else "(no session file)"
        keys = ("frames", "drop", "stop_reason", "fps", "utc", "error", "overflow", "lost")
        for ln in text.splitlines():
            if show_txt or any(k in ln.lower() for k in keys):
                say("      " + ln)
        new = sorted(p for p in set(captures.rglob("*")) - before if p.is_file())
        pngs = [p for p in new if p.suffix == ".png"]
        for p in new:
            if p.suffix == ".ser":
                verify_ser(p)
            elif p.suffix != ".png":
                say(f"    {p.name}: {p.stat().st_size / 1e6:.1f} MB")
        if pngs:
            say(f"    {len(pngs)} PNG files, {sum(p.stat().st_size for p in pngs) / 1e6:.1f} MB,"
                f" first {pngs[0].name}")
        for p in new:
            if p.suffix in (".ser", ".mkv", ".png"):
                p.unlink()

    connect_gui(16, (1920, 1080))
    win.grab().save(str(OUT / "gui.png"))
    record("SER", 3.0, show_txt=True)
    record("MKV", 2.0)
    record("PNG", 1.0)
    win._on_capture_single()
    wait(lambda: win._status_rec.text().startswith("Snap saved"), 5, "snapshot")
    say("[snap]", win._status_rec.text())
    panel.gain_spin.setValue(100)
    panel.exposure_spin.setValue(panel.exposure_spin.value() / 2)
    pump(0.5)
    say(f"[params] panel gain 100 exposure {panel.get_exposure_us():g} us -> camera gain "
        f"{win._camera.get_gain():g} exposure {win._camera.get_exposure():g}")
    for box, name in ((panel.auto_exposure_check, "auto exposure"),
                      (panel.auto_gain_check, "auto gain")):
        if not (box.isEnabled() and box.isVisible()):
            say(f"[{name}] not offered")
            continue
        box.setChecked(True)
        pump(4.0)
        say(f"[{name} on 4s] camera exposure {win._camera.get_exposure():g} gain "
            f"{win._camera.get_gain():g}; panel exposure {panel.get_exposure_us():g} "
            f"gain {panel.gain_spin.value():g} -> {status()} {dialogs}")
        box.setChecked(False)
        # Back to a short exposure through the panel, as a user would.
        for _ in range(30):
            if panel.get_exposure_us() <= 5000:
                break
            panel.exposure_spin.setValue(panel.exposure_spin.value() / 2)
            pump(0.05)
        panel.gain_spin.setValue(100)
        pump(2.0)
        say(f"[{name} off] panel exposure {panel.get_exposure_us():g} -> camera exposure "
            f"{win._camera.get_exposure():g} gain {win._camera.get_gain():g} -> {status()}")
    panel.bin_combo.setCurrentIndex(1)
    pump(2.0)
    say(f"[bin {panel.bin_combo.currentText()}] {status()} roi={win._camera.get_roi()}")
    panel.bin_combo.setCurrentIndex(0)
    pump(1.5)
    say(f"[bin {panel.bin_combo.currentText()}] {status()}")
    win._on_disconnect()
    pump(0.3)
    connect_gui(16, None)
    record("SER", 2.0)
    win._on_disconnect()
    pump(0.3)
    connect_gui(8, None)
    record("MKV", 2.0)
    win.close()
    pump(0.5)
    say("[closed] visible:", win.isVisible(), "threads:",
        [t.name for t in threading.enumerate() if t is not threading.main_thread()],
        "dialogs:", dialogs)


class Sampler:
    """Poor man's profiler: which line of our code each thread is on, every few ms."""

    def __init__(self, interval: float = 0.003):
        import collections
        import threading
        self._interval = interval
        self._counts: dict[str, collections.Counter] = collections.defaultdict(collections.Counter)
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="sampler", daemon=True)
        self._thread.start()

    def _run(self) -> None:
        import threading
        me = threading.get_ident()
        while not self._stop.wait(self._interval):
            names = {t.ident: t.name for t in threading.enumerate()}
            for ident, frame in sys._current_frames().items():
                if ident == me:
                    continue
                where = "(outside the package)"
                while frame is not None:
                    path = frame.f_code.co_filename
                    if "simple_astro_cap" in path:
                        where = f"{Path(path).name}:{frame.f_lineno} {frame.f_code.co_name}"
                        break
                    frame = frame.f_back
                self._counts[names.get(ident, str(ident))][where] += 1

    def report(self, label: str, top: int = 5) -> None:
        self._stop.set()
        self._thread.join()
        say(f"-- profile: {label}")
        for thread, counter in sorted(self._counts.items()):
            total = sum(counter.values())
            parts = [f"{100 * n / total:.0f}% {where}" for where, n in counter.most_common(top)]
            say(f"    {thread} ({total} samples): " + "; ".join(parts))


def stage_prof(args) -> None:
    """Where the time goes in the real window: live view, then each recorder."""
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    import shutil

    from PySide6.QtWidgets import QApplication, QMessageBox

    from simple_astro_cap import settings
    from simple_astro_cap.gui.main_window import MainWindow

    work = OUT / "prof"
    shutil.rmtree(work, ignore_errors=True)
    work.mkdir(parents=True)
    settings._SETTINGS_DIR = work
    settings._SETTINGS_FILE = work / "settings.json"
    QMessageBox.critical = QMessageBox.warning = lambda *a, **k: say("DIALOG:", a[2])
    # Experiments: how much capture rate do these two buy?
    if args.switch_ms:
        sys.setswitchinterval(args.switch_ms / 1000)
    if args.display_fps:
        draw, last = MainWindow._on_display_frame, [0.0]

        def capped(self) -> None:
            now = time.monotonic()
            if now - last[0] >= 1 / args.display_fps:
                last[0] = now
                draw(self)
            elif (f := self._display_bridge.take()) is not None:
                self._latest_seq = f.sequence

        MainWindow._on_display_frame = capped
    say(f"switch interval {sys.getswitchinterval() * 1000:g} ms, display cap {args.display_fps}")
    app = QApplication.instance() or QApplication([])
    win = MainWindow(MultiCamera())
    win.resize(1400, 900)
    win.show()
    panel, rec = win._camera_panel, win._recording_panel
    rec.output_dir_edit.setText(str(work / "captures"))

    def pump(secs: float) -> None:
        end = time.monotonic() + secs
        while time.monotonic() < end:
            app.processEvents()
            time.sleep(0.002)

    def pick(combo, want: str) -> None:
        for i in range(combo.count()):
            if want.lower() in combo.itemText(i).lower():
                combo.setCurrentIndex(i)
                return

    pick(panel.camera_combo, args.cam)
    pump(0.2)
    pick(panel.bit_depth_combo, str(args.bits))
    combo = panel.resolution_combo
    say("resolutions:", [combo.itemText(i) for i in range(combo.count())])
    if args.roi is not None:
        combo.addItem("test", args.roi)
        combo.setCurrentIndex(combo.count() - 1)
    win._on_connect()
    pump(1.5)

    def frames_seen() -> int:
        return win._camera._active._frame_seq

    def measure(label: str, secs: float) -> None:
        n0, t0 = frames_seen(), time.monotonic()
        sampler = Sampler()
        pump(secs)
        fps = (frames_seen() - n0) / (time.monotonic() - t0)
        sampler.report(f"{label}: camera delivering {fps:.1f} fps")

    measure("live view only", 3.0)
    for fmt in args.formats:
        pick(rec.format_combo, fmt)
        win._on_start_recording()
        measure(f"recording {fmt}", 2.5)
        t0 = time.monotonic()
        win._on_stop_recording()
        sampler = Sampler()
        while win._recorder is not None and time.monotonic() - t0 < 90:
            app.processEvents()
            time.sleep(0.002)
        sampler.report(f"finalising {fmt} took {time.monotonic() - t0:.1f}s: "
                       f"{win._status_rec.text()}")
    win.close()
    pump(0.3)
    shutil.rmtree(work, ignore_errors=True)


def stage_hdrnative(args) -> None:
    """Native HDR in the real window: connect at 16-bit, tick HDR (the window
    reconnects in the camera's HDR read mode), untick (it reconnects back)."""
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication, QMessageBox

    from simple_astro_cap import settings
    from simple_astro_cap.gui.main_window import MainWindow

    work = OUT / "hdrnative"
    work.mkdir(parents=True, exist_ok=True)
    settings._SETTINGS_DIR, settings._SETTINGS_FILE = work, work / "settings.json"
    settings._SETTINGS_FILE.unlink(missing_ok=True)
    QMessageBox.critical = QMessageBox.warning = lambda *a, **k: say("DIALOG:", a[2])
    app = QApplication.instance() or QApplication([])
    win = MainWindow(MultiCamera())
    win.resize(1400, 900)
    win.show()
    panel = win._camera_panel

    def pump(secs: float) -> None:
        end = time.monotonic() + secs
        while time.monotonic() < end:
            app.processEvents()
            time.sleep(0.002)

    def pick(combo, want: str) -> None:
        for i in range(combo.count()):
            if want.lower() in combo.itemText(i).lower():
                combo.setCurrentIndex(i)
                return

    def report(label: str) -> None:
        cam = win._camera
        say(f"{label}: connected={cam.is_connected()} hdr={cam.get_hdr()} | checkbox '{panel.hdr_check.text()}' "
            f"ticked={panel.hdr_check.isChecked()} enabled={panel.hdr_check.isEnabled()} "
            f"star gain shown={not panel.star_gain_spin.isHidden()} gain enabled={panel.gain_spin.isEnabled()}")
        if cam.is_connected():
            say(f"    status bar: '{win._status_hdr.text()}' | {win._status_fps.text()} | {win._status_res.text()} "
                f"| exposure {cam.get_exposure():g} gain {cam.get_gain():g} roi {cam.get_roi()}")

    pick(panel.camera_combo, args.cam)
    pump(0.2)
    pick(panel.bit_depth_combo, "16")
    if args.roi:
        panel.resolution_combo.addItem("test", args.roi)
        panel.resolution_combo.setCurrentIndex(panel.resolution_combo.count() - 1)
    win._on_connect()
    if args.exp:
        panel.display_exposure_us(args.exp)
        win._on_exposure_changed(args.exp)
    pump(args.secs)
    report("connected")
    for tick in (True, False, True):
        timed(f"HDR checkbox -> {tick}", panel.hdr_check.setChecked, tick)
        pump(args.secs)
        report(f"HDR {'ticked' if tick else 'unticked'}")
    win._on_disconnect()
    pump(0.5)
    win.close()
    pump(0.5)
    say("closed")


def stage_hdrwin(args) -> None:
    """Software HDR in the real window: tick HDR, record a SER, untick.

    Works with the cap on (frames are made, nothing is merged). Prints the
    region the window connected at, the HDR status line as it changes, the
    session file's HDR lines, and whether the gain was put back.
    """
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    import shutil

    from PySide6.QtWidgets import QApplication, QMessageBox

    from simple_astro_cap import settings
    from simple_astro_cap.gui.main_window import MainWindow

    work = OUT / "hdrwin"
    shutil.rmtree(work, ignore_errors=True)
    work.mkdir(parents=True)
    settings._SETTINGS_DIR = work
    settings._SETTINGS_FILE = work / "settings.json"
    QMessageBox.critical = QMessageBox.warning = lambda *a, **k: say("DIALOG:", a[2])
    app = QApplication.instance() or QApplication([])
    win = MainWindow(MultiCamera())
    win.resize(1400, 900)
    win.show()
    panel, rec = win._camera_panel, win._recording_panel
    rec.output_dir_edit.setText(str(work / "captures"))
    shown = [""]

    def pump(secs: float, until=None) -> bool:
        end = time.monotonic() + secs
        while time.monotonic() < end:
            app.processEvents()
            time.sleep(0.002)
            text = f"{win._status_hdr.text()} | {win._status_fps.text()}"
            if win._status_hdr.text() != shown[0].split(" | ")[0]:
                shown[0] = text
                say(f"  status bar: {text}")
            if until is not None and until():
                return True
        return until is None

    def pick(combo, want: str) -> None:
        for i in range(combo.count()):
            if want.lower() in combo.itemText(i).lower():
                combo.setCurrentIndex(i)
                return

    pick(panel.camera_combo, args.cam)
    pump(0.2)
    pick(panel.bit_depth_combo, "16")
    panel.resolution_combo.addItem("test", args.roi or (1920, 1080))
    panel.resolution_combo.setCurrentIndex(panel.resolution_combo.count() - 1)
    win._on_connect()
    pump(1.5)
    low, high = args.gains or (40.0, 196.0)
    say(f"connected at {win._camera.get_roi()}; checkbox '{panel.hdr_check.text()}' "
        f"enabled={panel.hdr_check.isEnabled()}; suggested star gain {panel.star_gain_spin.value():g}")
    if args.exp:
        panel.display_exposure_us(args.exp)
        win._on_exposure_changed(args.exp)
    if args.traffic is not None:
        win._camera.set_param(Param.USB_TRAFFIC, args.traffic)
    panel.gain_spin.setValue(low)
    panel.star_gain_spin.setValue(high)
    pump(2.0)
    say(f"before HDR: {win._status_fps.text()}")
    panel.hdr_check.setChecked(True)
    made = pump(args.secs, lambda: win._soft_hdr.status().frames >= 3)
    say(f"HDR frames after ticking: {win._soft_hdr.status()}" + ("" if made else "  (fewer than 3)"))
    pick(rec.format_combo, "SER")
    win._on_start_recording()
    pump(args.secs)
    say(f"while recording: {win._status_rec.text()} | {win._status_fps.text()}")
    win._on_stop_recording()
    pump(60, lambda: win._recorder is None)
    say(f"recording: {win._status_rec.text()}")
    for txt in sorted((work / "captures").rglob("*.txt")):
        for line in txt.read_text().splitlines():
            if line.startswith(("hdr", "frames_", "start_gain", "end_gain", "actual_fps", "error")):
                say("    " + line[:110])
    for ser in sorted((work / "captures").rglob("*.ser")):
        verify_ser(ser)
    panel.hdr_check.setChecked(False)
    pump(2.5)
    say(f"after unticking: camera gain {win._camera.get_gain():g} (Gain field {panel.gain_spin.value():g}), "
        f"{win._status_fps.text()}, status '{win._status_hdr.text()}'")
    win.close()
    pump(0.3)
    shutil.rmtree(work, ignore_errors=True)


def stage_traffic(args) -> None:
    """The USB traffic field in the real window, across a reconnect.

    Sets the field while live, disconnects, connects again (the saved value
    is then applied by the window itself) and sets it back. After each step:
    the frame rate, and how many frames were all zero or a repeat of the one
    before, which is how a QHY showed a traffic change made at the wrong time.
    """
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    import shutil

    from PySide6.QtWidgets import QApplication, QMessageBox

    from simple_astro_cap import settings
    from simple_astro_cap.gui.main_window import MainWindow
    from simple_astro_cap.pipeline.abc import FrameConsumer

    work = OUT / "traffic"
    shutil.rmtree(work, ignore_errors=True)
    work.mkdir(parents=True)
    settings._SETTINGS_DIR = work
    settings._SETTINGS_FILE = work / "settings.json"
    QMessageBox.critical = QMessageBox.warning = lambda *a, **k: say("DIALOG:", a[2])
    app = QApplication.instance() or QApplication([])
    win = MainWindow(MultiCamera())
    win.resize(1400, 900)
    win.show()
    panel = win._camera_panel

    class Watch(FrameConsumer):
        def __init__(self):
            self.n = self.zero = self.repeat = 0
            self.prev = None

        def on_frame(self, frame):
            thin = frame.data[::8, ::8]
            self.n += 1
            self.zero += not thin.any()
            self.repeat += self.prev is not None and np.array_equal(thin, self.prev)
            self.prev = thin.copy()

    def pump(secs: float) -> None:
        end = time.monotonic() + secs
        while time.monotonic() < end:
            app.processEvents()
            time.sleep(0.002)

    def measure(label: str) -> None:
        watch = Watch()
        win._harness.add_consumer(watch)
        t0 = time.monotonic()
        pump(args.secs)
        win._harness.remove_consumer(watch)
        spin = panel.usb_traffic_spin
        say(f"{label}: field {spin.value():g}, camera {win._camera.get_param(Param.USB_TRAFFIC):g}, "
            f"{watch.n / (time.monotonic() - t0):.1f} fps, {watch.n} frames, "
            f"{watch.zero} all zero, {watch.repeat} repeated")

    def connect_window() -> None:
        win._on_connect()
        pump(1.5)

    for i in range(panel.camera_combo.count()):
        if args.cam.lower() in panel.camera_combo.itemText(i).lower():
            panel.camera_combo.setCurrentIndex(i)
    pump(0.2)
    panel.bit_depth_combo.setCurrentText(str(args.bits or 16))
    panel.resolution_combo.addItem("test", args.roi or (1920, 1080))
    panel.resolution_combo.setCurrentIndex(panel.resolution_combo.count() - 1)
    connect_window()
    spin = panel.usb_traffic_spin
    say(f"field '{panel._form.labelForField(spin).text()}' shown={not spin.isHidden()} "
        f"range {spin.minimum():g}..{spin.maximum():g}; tip: {spin.toolTip()}")
    start = spin.value()
    want = args.traffic if args.traffic is not None else 10.0
    measure("as connected")
    spin.setValue(want)
    measure("changed while live")
    for n in range(args.count):
        win._on_disconnect()
        pump(0.5)
        connect_window()
        measure(f"reconnect {n + 1} (value put back by the window)")
    spin.setValue(start)
    measure("set back while live")
    say(f"saved: {win._gather_settings().usb_traffic}")
    win.close()
    pump(0.3)
    shutil.rmtree(work, ignore_errors=True)


def stage_unplug(args) -> None:
    """Record in the real window and wait for the cable to be pulled.

    Reports how the loss shows up (status bar, harness error, recording),
    whether the window stays responsive, and whether stop, a parameter
    change, disconnect and close still work afterwards.
    """
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    import shutil
    import threading

    from PySide6.QtWidgets import QApplication, QMessageBox

    from simple_astro_cap import settings
    from simple_astro_cap.gui.main_window import MainWindow

    work = OUT / "unplug"
    shutil.rmtree(work, ignore_errors=True)
    work.mkdir(parents=True)
    settings._SETTINGS_DIR = work
    settings._SETTINGS_FILE = work / "settings.json"
    asked: list[str] = []
    QMessageBox.critical = QMessageBox.warning = lambda *a, **k: say("    DIALOG:", a[2])
    QMessageBox.question = lambda *a, **k: (asked.append(a[2]), QMessageBox.StandardButton.Yes)[1]
    multi = MultiCamera()
    deadline = time.monotonic() + args.wait
    while not any(args.cam.lower() in c.camera_id.lower() for c in multi.enumerate()):
        if time.monotonic() > deadline:
            say(f"no {args.cam} camera appeared within {args.wait:.0f}s")
            return
        time.sleep(2)
    say(f"camera present at {time.strftime('%H:%M:%S')}")
    app = QApplication.instance() or QApplication([])
    win = MainWindow(multi)
    win.resize(1400, 900)
    win.show()
    win._refresh_cameras()
    panel, rec = win._camera_panel, win._recording_panel
    rec.output_dir_edit.setText(str(work / "captures"))
    worst_gap = 0.0

    def pump(secs: float) -> None:
        nonlocal worst_gap
        end = time.monotonic() + secs
        while (t := time.monotonic()) < end:
            app.processEvents()
            worst_gap = max(worst_gap, time.monotonic() - t)
            time.sleep(0.005)

    def step(label: str, fn) -> None:
        t0 = time.monotonic()
        try:
            fn()
            outcome = "ok"
        except Exception as e:
            outcome = f"{type(e).__name__}: {e}"
        say(f"[{label}] {outcome} in {time.monotonic() - t0:.1f}s | cam: {win._status_cam.text()!r}"
            f" | rec: {win._status_rec.text()!r}")

    for i in range(panel.camera_combo.count()):
        if args.cam.lower() in panel.camera_combo.itemText(i).lower():
            panel.camera_combo.setCurrentIndex(i)
    pump(0.2)
    if args.roi is not None:
        panel.resolution_combo.addItem("test", args.roi)
        panel.resolution_combo.setCurrentIndex(panel.resolution_combo.count() - 1)
    win._on_connect()
    pump(2.0)
    if win._harness is None:
        say("could not connect (already unplugged?):", win._status_cam.text())
        return
    for i in range(rec.format_combo.count()):
        if rec.format_combo.itemText(i) == "SER":
            rec.format_combo.setCurrentIndex(i)
    if args.exp is not None:
        win._camera.set_exposure(args.exp)  # a slow frame rate keeps the file small
    win._on_start_recording()
    txt = win._rec_meta["txt_path"]
    say(f"RECORDING at {time.strftime('%H:%M:%S')} - pull the cable now ({win._status_cam.text()})")

    t0 = time.monotonic()
    stalled_at = None
    last_cam = win._status_cam.text()
    while time.monotonic() - t0 < args.secs:
        pump(0.1)
        now = time.monotonic() - t0
        since = win._harness.seconds_since_frame() if win._harness else None
        if stalled_at is None and since is not None and since > 1.0:
            stalled_at = now - since
            worst_gap = 0.0
            say(f"    frames stopped {stalled_at:.1f}s into the recording, after "
                f"{win._recorder.frames_written() if win._recorder else '?'} frames")
        if win._status_cam.text() != last_cam:
            last_cam = win._status_cam.text()
            say(f"    t+{now:.1f}s (no frame for {since if since is None else round(since, 1)}s) "
                f"status: {last_cam!r}")
        if win._harness is not None and win._harness.error is not None:
            say(f"    t+{now:.1f}s harness error: {win._harness.error!r}")
            pump(1.0)
            break
        if stalled_at is not None and now - stalled_at > 12:
            break
    if stalled_at is None and (win._harness is None or win._harness.error is None):
        say(f"no loss of frames within {args.secs:.0f}s")
    say(f"    recording still open: {win._recorder is not None}; rec status "
        f"{win._status_rec.text()!r}; longest GUI freeze since the loss {worst_gap * 1000:.0f} ms")

    if win._recorder is not None:
        step("stop recording", lambda: (win._on_stop_recording(), [
            pump(0.05) for _ in range(600) if win._recorder is not None]))
    for ln in txt.read_text().splitlines() if txt.exists() else ["(no session file)"]:
        if any(k in ln.lower() for k in ("frames", "stop_reason", "utc", "error", "event", "note")):
            say("      " + ln)
    for p in sorted(txt.parent.glob("*")):
        if p.suffix == ".ser":
            verify_ser(p)
        elif p.suffix != ".txt":
            say(f"    left behind: {p.name}")
    worst_gap = 0.0
    step("gain change", lambda: (panel.gain_spin.setValue(panel.gain_spin.value() + 7), pump(0.5)))
    step("disconnect", win._on_disconnect)
    if args.replug:
        say(f"waiting up to {args.wait:.0f}s for the camera to be plugged back in")
        deadline, found = time.monotonic() + args.wait, -1
        while found < 0 and time.monotonic() < deadline:
            pump(2.0)
            win._refresh_cameras()
            for i in range(panel.camera_combo.count()):
                if args.cam.lower() in panel.camera_combo.itemText(i).lower():
                    found = i
        if found < 0:
            say("    camera did not reappear in the list")
        else:
            say(f"    listed again at {time.strftime('%H:%M:%S')}")
            pump(1.0)
            panel.camera_combo.setCurrentIndex(found)
            pump(0.3)
            step("reconnect", lambda: (win._on_connect(), pump(3.0)))
            if win._harness is not None:
                say(f"    live again: last frame {win._harness.seconds_since_frame():.2f}s ago, "
                    f"{win._status_res.text()}")
                win._on_start_recording()
                again = win._rec_meta["txt_path"]
                pump(2.0)
                step("record 2 s after replug", lambda: (win._on_stop_recording(), [
                    pump(0.05) for _ in range(600) if win._recorder is not None]))
                for p in sorted(again.parent.glob("*.ser")):
                    if p.stat().st_mtime >= again.stat().st_mtime - 5:
                        verify_ser(p)
    step("close", lambda: (win.close(), pump(0.5)))
    say(f"    asked: {asked}; force_quit={win.force_quit}; visible={win.isVisible()}; "
        f"longest GUI freeze {worst_gap * 1000:.0f} ms; threads "
        f"{[t.name for t in threading.enumerate() if t is not threading.main_thread()]}")
    shutil.rmtree(work, ignore_errors=True)


STAGES = {"gui": stage_gui, "prof": stage_prof, "roi": stage_roi, "unplug": stage_unplug,
          "info": stage_info, "live": stage_live, "reconnect": stage_reconnect,
          "params": stage_params, "hdr": stage_hdr, "hdrpath": stage_hdrpath, "hdrnative": stage_hdrnative,
          "cycle": stage_cycle, "seq": stage_seq,
          "explat": stage_explat, "gainlat": stage_gainlat, "softhdr": stage_softhdr, "hdrwin": stage_hdrwin,
          "traffic": stage_traffic}


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("stage", choices=sorted(STAGES))
    ap.add_argument("--cam", default="QHY", help="substring of the camera id")
    ap.add_argument("--bits", type=int, default=None)
    ap.add_argument("--roi", type=lambda s: tuple(int(v) for v in s.split("x")), default=None,
                    help="WxH, centred")
    ap.add_argument("--bin", type=int, default=1)
    ap.add_argument("--exp", type=float, default=None, help="exposure in microseconds")
    ap.add_argument("--gain", type=float, default=None)
    ap.add_argument("--traffic", type=float, default=None, help="USB traffic value")
    ap.add_argument("--secs", type=float, default=3.0)
    ap.add_argument("--readmode", type=int, default=None, help="hdr: QHY read mode to select")
    ap.add_argument("--reexp", action="store_true",
                    help="hdrpath: grab a second time, sending the exposure again once streaming")
    ap.add_argument("--modes", type=lambda s: [int(v) for v in s.split(",")], default=[0, 1, 2, 0],
                    help="hdr: CONTROL_HDR values to step through")
    ap.add_argument("--ops", default="", help="seq: operations, e.g. e1000,t60,r1.5,t30,r1.5")
    ap.add_argument("--formats", type=lambda s: s.split(","), default=["SER", "MKV", "PNG"],
                    help="prof: recorders to profile")
    ap.add_argument("--replug", action="store_true",
                    help="unplug: afterwards wait for the camera to return and reconnect")
    ap.add_argument("--wait", type=float, default=0.0,
                    help="unplug: seconds to wait for the camera to be plugged in first")
    ap.add_argument("--count", type=int, default=8, help="cycle: live start/stop cycles")
    ap.add_argument("--pair", type=lambda s: tuple(float(v) for v in s.split(",")),
                    default=(10_000.0, 200_000.0), help="explat: short,long exposure in us")
    ap.add_argument("--gains", type=lambda s: tuple(float(v) for v in s.split(",")),
                    default=None, help="gainlat: low,high gain (default: min and 85%% of max)")
    ap.add_argument("--block", type=int, default=6, help="gainlat: frames per gain in the block test")
    ap.add_argument("--bands", action="store_true",
                    help="gainlat: also print the noise in eight bands down the first frames after a change")
    ap.add_argument("--delay", type=float, default=0.0, help="cycle: pause after each stop")
    ap.add_argument("--retraffic", action="store_true",
                    help="cycle: set USB traffic again before each start")
    ap.add_argument("--bin-toggle", action="store_true",
                    help="cycle: alternate 1x1 and 2x2 binning between cycles")
    ap.add_argument("--abuse", type=lambda s: s.split(","), default=[],
                    help="params: also try out-of-range values, from gain,offset,cooler")
    ap.add_argument("--name", default=None, help="preview file stem")
    ap.add_argument("--out", type=Path, default=OUT)
    ap.add_argument("--switch-ms", type=float, default=None,
                    help="prof: Python thread switch interval to try, ms")
    ap.add_argument("--display-fps", type=float, default=None,
                    help="prof: cap the live view's redraw rate")
    ap.add_argument("--watchdog", type=float, default=100.0,
                    help="dump stacks and exit after this many seconds")
    args = ap.parse_args()
    if args.bits is None:
        args.bits = 16 if args.stage == "hdr" else 8
    if args.name is None:
        args.name = args.stage
    redirect_sdk_output(args.out)
    faulthandler.dump_traceback_later(args.watchdog, exit=True, file=_out)
    say(f"== {args.stage} ==")
    try:
        STAGES[args.stage](args)
    except BaseException:
        say(traceback.format_exc())
    _out.flush()
    # Skip interpreter shutdown: unloading a vendor SDK can hang or crash.
    os._exit(0)


if __name__ == "__main__":
    main()
