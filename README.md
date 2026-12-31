# Simple Astro Cap

A simple, keyboard-centric camera capture application for QHY, ZWO, Player One, and Touptek astronomy cameras, built with Python and PySide6. **Linux only** — see [Adding Windows support](#adding-windows-support) for porting notes.

## Why

Most astronomy camera applications are designed for full astrophotography setups — filter wheels, automated tracking mounts, camera cooling, and complex session planning. For simple terrestrial infrared photography, all that gets in the way. Simple Astro Cap strips things down to the essentials: connect a camera, see the live feed, adjust exposure and gain, and record frames to PNG, SER, or lossless MKV files. It's designed for use with a QHY5III585M and ASI678MM, though the architecture supports other QHY, ZWO, Player One, and Touptek cameras.

## Features

- **Multi-camera support** — QHY, ZWO ASI, Player One, and Touptek cameras via native SDK bindings
- **Live camera view** with dynamic zoom from fit-to-viewport through 100%, with scroll bars at higher zoom levels; redrawn at most 30 times a second however fast the camera is, so redrawing does not take CPU from capture
- **Keyboard-centric controls** — field navigation, exposure/gain/zoom adjustment, capture, and recording all driven by keyboard
- **Greyed controls say why** — a control that cannot be used shows the reason on a small line under it (`Needs 16-bit: choose it above before connecting` under HDR, `Set by the camera in HDR` under Gain, `Not supported by this camera`). Not when the only cause is that no camera is connected or that a recording is running
- **Smart exposure stepping** — automatic unit switching (µs ±10, ms ±0.25/±1, s ±0.25) with seamless transitions at boundaries; finer 0.25ms steps in the 1–10ms range
- **Portrait/landscape orientation** — rotates the live view only; recordings and snapshots always keep native sensor orientation (so Bayer metadata stays valid)
- **PNG/TIFF, SER, and MKV recording** — single-frame snapshots (PNG or TIFF), multi-frame sequences, or lossless video
- **SER file format** — standard free-astro.org format with per-frame capture timestamps and metadata, compatible with stacking software like AutoStakkert and RegiStax. The header's frame count is brought up to date every 2 s while recording, so a crash or power cut still leaves a readable file; its timestamps are then in a `.timestamps.partial` sidecar (deleted once a recording finishes normally)
- **MKV video** — lossless FFV1 encoding via ffmpeg (8/16-bit mono, metadata embedded); `mkvmerge` applies each frame's real capture time (to the microsecond), and the timestamps are also written frame by frame to a `.timestamps.txt` sidecar, so they survive a crash
- **Capture timestamps** — every frame is stamped (monotonic + UTC) the moment the SDK hands it over, before any disk I/O; SER trailers, PNG `CaptureUTC` and MKV timestamps all use that stamp. It marks readout completion as seen by the host, not exposure midpoint
- **Recording limits** — set time (seconds), frame count, or both; when both are set, FPS is derived automatically to fit frames into the time window
- **Session metadata** — each recording session writes a `.txt` summary (start/end time, why it stopped, first/last frame UTC, frames, FPS, exposure, gain, etc.)
- **8-bit and 16-bit capture** — selectable before connecting
- **Smaller resolutions** — selectable before connecting; taken from the middle of the sensor
- **Binning support** — 1x1 (default), 2x2 depending on camera capabilities, with safe stop/restart cycle; done on the sensor where the camera can (ZWO), and a smaller resolution keeps its region when binned
- **Offset (black level) control** — ADC offset persisted across sessions; range set per camera
- **USB traffic control** — the camera's own rate control, shown once connected under the camera's name for it, with its range: `USB traffic` on a QHY (0 is fastest), `USB bandwidth` on ZWO ASI and Player One (percent, 100 is fastest). The tooltip says which way is faster. Raise the QHY's (or lower the others') when the picture runs behind or frames are lost. Remembered per camera model, since one camera's value means something else on another, and put back on connect; a model never adjusted keeps the value its backend connects with (QHY 0, ASI 100, Player One 40). Can be changed while recording (logged in the session `.txt`, which also records `usb_traffic`)
- **Sensor temperature** — live readout in the status bar (when supported by camera)
- **Hardware auto-exposure/gain** — enabled when the camera supports it; greyed out otherwise
- **Software auto-exposure** — aims for a median of 40% of full scale in the original frame. At 38–42% it holds the exposure steady. The line under Exposure shows the measured brightness and whether the controller is adjusting, holding or at a limit. It changes exposure by at most one stop per step, up to 2 s, and leaves gain alone. Available in 8-bit and 16-bit, including sensor HDR. Software HDR requires a fixed exposure.
- **HDR (software)** — for cameras without a sensor HDR mode, including the ASI678MM and QHY IMX585 bodies with FPGA firmware older than 24.12.5. The `HDR (software)` checkbox is available in 16-bit mode with hardware auto-exposure and auto-gain off. The exposure stays fixed and the camera alternates between **Gain** for bright objects and **Star gain** for faint ones. Each pair produces a linear 16-bit frame in Gain's units for the live view, recordings and snapshots.
  - The app compares both readings on the same brightness scale. If both are below 70% of the Star gain range it uses the Star gain pixel. If either reaches 85% it uses the Gain pixel. In between it blends them. Checking both readings avoids darkening noisy highlights.
  - Set **Star gain** higher than **Gain**. If they are equal or reversed, the status bar prompts you to correct them and the camera stays at Gain alone.
  - The gain ratio is measured from unclipped features visible at both gains, such as the glow around a planet. Until the fit is reliable, the app passes through the settled planet frames and indicates this in the status bar.
  - The camera may apply a gain change several frames late. A long wait triggers a warning while the app continues looking for the change. If the warning persists, check that the two gains produce visibly different frames. Turning HDR off can briefly pause the view while queued high-gain frames clear.
  - Expect one HDR frame per 8–12 camera frames (about 2 a second from a QHY5III585M delivering 15–20), its two halves taken a few camera frames apart: right for a tracked planet-plus-stars field, not for anything that moves quickly
  - While on, binning, offset and auto-exposure are locked. Gain, Star gain and exposure can still be changed; the gains are then matched again, which takes a second or two
  - Snap and Record start with a fresh pair. The planet frame supplies the capture time. Merged snapshots also store the star frame time in `HdrStarCaptureUnixNs`, with both gains and the fitted ratio.
  - The status bar shows `HDR x<ratio>`. In the session file, `hdr_star_gain` is the starting setting, `hdr_gain_ratio` is the last ratio saved and `hdr_frames_merged` counts successful merges among the frames actually written, after FPS filtering.
  - Tested on the QHY5III585M in normal readout mode and through the app on the [ZWO ASI678MM](#software-hdr-on-the-asi678mm). For full-resolution HDR on the ASI678MM, try **USB bandwidth 40** if the SDK reports dropped frames. For a software-only check use `python run.py --sim-no-hdr`.
- **HDR (sensor)** — used instead of software HDR whenever the camera has it: QHY IMX585 bodies (QHY5III585, MiniCam8) with FPGA firmware 24.12.5 or later, which adds the "Linearity HDR" read mode (see the QHY notes below). Checkbox `HDR`, enabled when connected in 16-bit mode with 1x1 binning and hardware auto-exposure/gain off; while it is on, binning, gain, offset and the hardware auto controls are locked (the camera sets gain and offset itself). The read mode can only be chosen when the camera is initialised, so ticking or unticking the checkbox reconnects the camera (about 4 seconds); exposure and region are kept. Applies to view, recordings and snaps; shown as an `HDR` badge in the status bar, `hdr: hardware` in the session `.txt`, and `Hdr=hardware` in snapshot metadata. About 5 fps at full frame on a QHY5III585M. Checked on that camera (FPGA 24-12-6) with `python scripts/hw_check.py hdr`, `hdrpath` and `hdrnative`. Intended for planet-plus-stars fields (e.g. Mars parallax plate solving)
- **Stretch HDR preview** — on by default under **Display** while either HDR mode is active. The preview automatically lifts shadows while keeping detail in bright objects. Brightness and contrast apply after the stretch. Uncheck it to judge exposure on the linear scale without reconnecting. The histogram, snapshots and recordings always use the original pixels. To see the same faint detail in a saved file, use a stretch in your viewer.
- **Brightness/contrast controls** — display-only adjustments (keyboard B/C to focus, left/right to adjust)
- **Histogram** — toggleable live histogram in sidebar
- **Battery saver mode** — throttles display to 1 fps during recording to reduce CPU/GPU load on small field devices; checkbox enabled only while recording, state persisted
- **Recording locks** — only zoom, orientation (display-only), exposure, and gain are adjustable during recording; all other settings locked. Exposure/gain/offset changes made while recording are logged with UTC timestamps in the session `.txt`
- **Frame loss accounting** — losses are counted where they happen and reported in the status bar (`LOST n`) and session `.txt`: inside the SDK/camera (ASI `ASIGetDroppedFrames`, Touptek SDK frame-sequence gaps, Player One `POAGetDroppedImagesCount`; `n/a` for QHY, whose SDK exposes no counter), record-queue overflow (disk not keeping up), and host-side sequence gaps
- **Record queue** — recorders run on their own writer thread behind a bounded RAM queue (`record_queue_mb` in settings, default 1024), so disk stalls never stop camera polling; on stop, queued frames are flushed before the file is closed
- **Recording failure handling** — free space is checked before and during recording (stops cleanly below 512 MB); a write error (e.g. disk full) stops the recording, finalises the file with the frames already written, and shows an error dialog
- **Unresponsive camera handling** — a running camera that stops delivering frames (unplugged, wedged) is called out in the status bar (`NO FRAMES for n s`) and noted in the session `.txt`, without ending the recording; if the SDK itself hangs, camera controls fail instead of freezing the window, and closing offers "quit anyway"
- **Raw Bayer metadata** — color cameras record raw (un-debayered) data with correct Bayer pattern metadata in SER headers, PNG/TIFF tags, MKV metadata, and session summaries; stacking software can debayer after the fact
- **Viewport downsampling** — automatic decimation at all sub-100% zoom levels for efficient display
- **Simulator backend** — test the GUI without a physical camera (`--sim` flag; `--sim-no-hdr` for a simulated camera without a sensor HDR mode, to try software HDR)

## How to run

See [INSTALL.md](INSTALL.md) for full setup including udev rules, firmware, and dependencies.

### Quick start

```bash
cd simple-astro-cap
pip install -e .

# One-time: fetch vendor SDK libraries + QHY firmware, install udev rules
./scripts/fetch-deps.sh --qhy
sudo ./scripts/install-udev-rules.sh

# With a camera
python run.py

# Simulator (no camera needed)
python run.py --sim
```

### Requirements

- Python 3.11+
- Camera SDK libraries in `lib/` and firmware in `firmware/` (fetched from the vendors by `./scripts/fetch-deps.sh`)
- USB access to the camera (udev rules required)
- Optional: ffmpeg and mkvmerge (mkvtoolnix) for MKV recording

### Keyboard shortcuts

| Key | Action |
|-----|--------|
| `X` | Focus exposure field |
| `G` | Focus gain field |
| `Z` | Focus zoom field |
| `B` | Focus brightness control |
| `C` | Focus contrast control |
| `Up` / `Down` | Navigate to previous / next field |
| `Left` / `Right` | Decrease / increase focused value |
| `Space` | Snapshot the next frame acquired after the keypress (PNG/TIFF); not while recording |
| `R` | Start / stop recording |
| `Ctrl+X` | Toggle hardware auto-exposure if available, otherwise software auto-exposure |
| `Ctrl+G` | Toggle auto-gain |
| `Ctrl+Q` | Quit |

The focused field's label is bolded for visibility. Exposure stepping is smart: ±10 µs in microsecond range, ±0.25 ms from 1–10 ms then ±1 ms above 10 ms, ±0.25 s in second range, with automatic unit switching at boundaries.

## Architecture

```
MultiCamera (aggregates QHY + ZWO + Player One + Touptek backends)
  |
  v
Camera (QHY / ZWO ASI / Player One / Touptek SDK via ctypes, or Simulator)
  |
  v
SimpleHarness
  |  capture thread: get frame (backend copies + stamps it), nothing else
  |
  +---> inline consumers (must be cheap)
  |       DisplayBridge: one-frame mailbox -> Qt signal -> LiveViewWidget
  |                      (portrait rotation, zoom, brightness applied here)
  |       SoftwareAutoExposure (throttled)
  |
  +---> bounded record queue (byte budget; overflow counted)
          |
          v  writer thread
        Recorder (PngRecorder, SerRecorder, or MkvRecorder)
```

The camera layer is abstracted behind `CameraBase` (ABC). A `MultiCamera` aggregator discovers cameras from all available backends and delegates to the appropriate one. The capture thread polls the camera and hands each `Frame` to inline consumers and to the record queue; a separate writer thread feeds recorders, so disk I/O never blocks acquisition. The `DisplayBridge` is a latest-frame mailbox: at most one GUI update is pending at a time, so a slow GUI drops display frames instead of queueing them.

### Module layout

```
src/simple_astro_cap/
├── camera/
│   ├── abc.py              # CameraBase, Frame, Param, ROI, CameraInfo
│   ├── multi.py            # MultiCamera aggregator
│   ├── qhy/                # QHY backend (ctypes to libqhyccd.so)
│   ├── asi/                # ZWO ASI backend (ctypes to libASICamera2.so)
│   ├── playerone/          # Player One backend (ctypes to libPlayerOneCamera.so)
│   ├── touptek/            # Touptek backend (ctypes to libtoupcam.so)
│   └── sim/                # SimCamera (test patterns)
├── pipeline/
│   ├── abc.py              # FrameConsumer, FrameProducer protocols
│   ├── simple.py           # SimpleHarness (worker thread + frame transform)
│   └── soft_hdr.py         # SoftHdr (software HDR: alternate the gain, merge pairs)
├── recording/
│   ├── abc.py              # RecorderBase (FPS gating, frame/time limits)
│   ├── png_recorder.py     # PNG sequence recorder (tEXt metadata)
│   ├── ser_recorder.py     # SER video recorder (per-frame timestamps)
│   └── mkv_recorder.py     # MKV lossless video (FFV1 via ffmpeg)
├── gui/
│   ├── main_window.py      # MainWindow (orchestrates everything)
│   ├── display_bridge.py   # Worker thread -> Qt signal bridge
│   ├── live_view.py        # LiveViewWidget (QScrollArea + dynamic zoom)
│   ├── hdr_stretch.py      # Display curve for 16-bit HDR previews
│   ├── camera_panel.py     # Camera settings sidebar + keyboard navigation
│   ├── recording_panel.py  # Recording settings sidebar
│   ├── histogram.py        # Live histogram widget
│   └── shortcuts.py        # Keyboard shortcut definitions
├── util/
│   └── units.py            # Exposure unit conversion (us/ms/s)
└── app.py                  # Application entry point
```

### Recording file layout

```
{output_dir}/
  snapshots/
    YYYY-MM-DD-HHMMSS-NNNNNN.png
  sessions/
    YYYY-MM-DD/
      YYYY-MM-DD-HHMMSS-NNNNNN.ser   (+ .txt)
      YYYY-MM-DD-HHMMSS-NNNNNN.mkv   (+ .txt)
      YYYY-MM-DD-HHMMSS-NNNNNN/      (PNG session dir)
        YYYY-MM-DD-HHMMSS-MMMMMM-NNNNNN.png  (MMMMMM=start seq)
        session.txt
```

### Settings

JSON at `~/.config/simple-astro-cap/settings.json`. Camera is never persisted — always starts disconnected.

## Code conventions

- Python 3.11+, PySide6 for GUI, no OpenCV dependency
- `from __future__ import annotations` in every module
- Exposure values always in microseconds internally; display conversion in `util/units.py`
- Camera backends use ctypes to native SDK shared libraries in `lib/` (fetched by `scripts/fetch-deps.sh`)
- `scripts/hw_check.py` runs staged checks against a real camera: controls and read modes, frame rates, ROI and binning position (from hot pixels), reconnects, and the real window with each recorder. See its `--help`.
- `scripts/ui_shot.py --out DIR` saves pictures of the sidebar in a few states on the simulator, offscreen, for checking a layout change without a camera or a screen.
- `scripts/check_sdk_libs.py` loads each vendor library and lists cameras (no camera needed), for after `fetch-deps.sh`; `scripts/check_udev_rules.py` lints the rules `install-udev-rules.sh` would install, without installing them.
- Tests: `python -m pytest tests/` (no hardware needed; MKV tests skip without ffmpeg/mkvmerge)
- Run `python -m pytest tests/test_stress.py -m stress -s` to check recording throughput with simulated 4K 16-bit frames. Check the queue overflow counts even when every test passes. At 50 fps on the test machine, SER kept up while PNG and MKV dropped incoming frames. The full-resolution QHY HDR recordings below had no host or queue drops at the camera's slower rate.

### Key patterns

- **Camera lifecycle**: Never open+close a QHY camera handle during enumeration — it corrupts USB state. The `pre_open` pattern keeps the handle alive for reuse on `connect()`.
- **Signal blocking**: Always use `blockSignals(True/False)` when programmatically setting Qt widget values to prevent recursive signal chains.
- **Thread safety**: Camera polling runs on the capture thread (`SimpleHarness`); recorders run on the writer thread (`add_consumer(..., queued=True)`). GUI updates must go through `DisplayBridge`. Anything added as an inline consumer runs on the capture thread and must not block.
- **Frame time**: use `Frame.capture_mono_ns` for intervals and `Frame.capture_utc_ns` for provenance; never take "now" at write time.
- **Recording gating**: `RecorderBase.on_frame()` handles FPS throttling, max-frames, and max-duration auto-stop. Subclasses only implement `_write_frame()`.
- **Sequence numbers**: `snap_sequence` and `session_sequence` in settings are monotonically increasing and never reset.

## QHY SDK notes

The QHY SDK has several quirks that required workarounds:

- **Bundled dependencies**: If `lib/` contains the SDK's own `libusb`, `libstdc++`, and `libgcc_s`, they are pre-loaded with `RTLD_GLOBAL` before `libqhyccd.so`; older SDK builds were incompatible with the system versions. Current SDK builds link cleanly against system libraries, so the preload silently no-ops when the files are absent.
- **USB state corruption**: Opening and then closing a camera handle corrupts the SDK's internal USB state. All subsequent calls fail until the camera is physically re-plugged. The app works around this by keeping the handle open after the initial probe (`pre_open`) and reusing it on `connect()`.
- **Init sequence**: `InitResource` -> `Scan` -> `GetId` -> `Open` -> `SetStreamMode(LIVE)` -> `InitQHYCCD` -> `SetBitsMode` -> `SetBinMode` -> `SetResolution` -> `SetParams` -> `BeginLive`. Deviating from this order causes failures.
- **Default parameters required**: The camera won't produce frames until exposure, gain, and USB traffic are explicitly set after `InitQHYCCD`.
- **SetQHYCCDReadMode** is called before `InitQHYCCD` on cameras offering an HDR read mode. The backend selects that mode for native HDR and mode 0 for normal capture.
- **Auto-exposure and auto-gain** are greyed out on the QHY5III585M. The Linux SDK advertised control 88 and echoed the selected mode, but neither exposure nor gain changed in a dark scene in 8-bit or 16-bit. Controls 89–92 rejected writes. Setting a target of 102 through `QHYCCD_SetAutoEXPmessureValue` succeeded but still produced no adjustment. Use **Auto-exposure (software)** and set gain manually. At gain 200 on the test scene it moved from 12.5 ms to about 93 ms in both bit depths.
  - [QHY SDK manual, section 50](https://www.qhyccd.com/file/repository/latestSoftAndDirver/Demo/QHYCCD%20SDK%20API%20MENU_EN.pdf#page=98) documents the SDK auto modes for 8-bit capture only. On other QHY models that offer control 88 in 8-bit mode, the app requests mode 3 for the linked exposure and gain controls. Mode 1 adjusts gain alone.
- **USB traffic**: Set to 0 (fastest) at connect, then to the value saved for the camera model, if any; the SDK gives its range as 0–60. Measured on a QHY5III585M at full frame, 8-bit: 0 gives 41 fps, 10 gives 15, 30 gives 6, 60 gives 3.5. It can be changed safely while live view runs. Changing it between two live sessions made the SDK return stale and all-zero frames and, twice, corrupt its heap, so the backend holds a change made with the stream stopped until the stream has started (`python scripts/hw_check.py traffic` checks this through the real window across reconnects).
  - At 0 the camera can outrun a busy computer. With the CPU loaded, 1920x1080 16-bit came in at 23–45 fps and everything, live view included, ran up to 2 s (7–65 frames) behind. At 10 it delivered 28 fps with no backlog.
- **Gain changes while streaming** (QHY5III585M, 1920x1080, 16-bit): a new gain shows in the frames 1–3 frames after `SetQHYCCDParam` returns (it varies from one change to the next), with exactly one frame in between at neither gain (the same across the whole frame). With the backlog above it arrives dozens of frames late. Software HDR therefore recognises each gain from the frames.
- **Software HDR check** (normal readout, full frame, 16-bit, 18 ms, gains 160 and 200). The software merger measured a gain ratio of 3.969× against 3.970× from separate reference frames. Across six merged pairs the sampled mean was within 0.04% of the low-gain mean. Every pixel at or above 85% of full scale in the high-gain input matched the low-gain input exactly in the output. This check ran the software processor directly because the app normally uses sensor HDR on this camera.
- **Gain**: 0–230. Dark noise in 16-bit counts at offset 30: 8 at gain 0, 40 at 58, 24 at 77 (the high-conversion-gain mode switches on in between), 96 at 134, 312 at 172, 1256 at 211, 1960 at 230; about double per 19 steps above 134.
- **Binning is done in software by the SDK**: 2x2 sums four pixels (the offset too, and 16-bit sums clip at 65535) and is slower than 1x1 (16 fps against 41 at full frame). An ROI keeps its region when binned.
- **Native HDR**: Control ID 1029 (`CONTROL_HDR` in `qhyccdstruct.h`) via `SetQHYCCDParam`; only the QHY5III585 and MiniCam8 classes in the bundled SDK implement it. The SDK fits `high = k*low + b` between its two 12-bit gain channels and re-aligns them into one 16-bit frame, so 16-bit mode must be selected — QHY document HDR as 16-bit only, not available for 8-bit. Only the *low* channel's k/b are exposed (1030/1031); the `_H_k`/`_H_b` entries are commented out in the header.
  - Take these IDs from a compiler, not from the `/*NNNN*/` comments in `qhyccdstruct.h` — five entries above HDR are commented out, so the annotations run five high (`CONTROL_HDR` is annotated 1034, compiles to 1029). They sit in the `//TEST id name list` block, which QHY call "custom controls provided by the QHY SDK"; the main enum ends at `CONTROL_MAX_ID = 94`.
  - `CONTROL_HDR` is tri-state, not boolean. The header says `0` as-is output, `1` splice using the loaded k/b, `2` calculate k/b once. What a QHY5III585M (FPGA 24-12-6) did in the Linearity HDR read mode with a lit scene: `1` merges and re-fits k/b about twice a second (k near 16.5, b near -6200; 17.8 and -7150 until there is light to fit); `0` also merges, with k/b frozen; `2` returns the low-gain channel alone and stays there. The merged frame has single-count steps up to 3500 and steps of about k above. The backend writes `1`.
  - Gain and offset are driven by the camera in HDR mode. The UI greys them out and the session file and snapshot report gain as `camera-controlled`. Switching sensor HDR on or off keeps the centered crop and restores software auto-exposure if it was active.
  - **A read mode is required.** `IsQHYCCDControlAvailable(CONTROL_HDR)` is true and `SetQHYCCDParam` reports success in any read mode, but `QHY5III585::SetHDRStatus` returns without doing anything unless the camera is in read mode 1, "Linearity HDR". The SDK offers that mode only when the camera's FPGA firmware is 24.12.5 or later; a QHY5III585M listed only "Full Resolution" with FPGA 23.11.11 and both modes with 24-12-6. Read modes are chosen with `SetQHYCCDReadMode` before `InitQHYCCD`, so the backend takes HDR as a connect-time setting (`set_connect_hdr`) and the window reconnects to change it. A camera without the mode is offered software HDR. QHY do not publish the FPGA update for the QHY5III585M; their support sent it on request. `python scripts/hw_check.py info` prints the FPGA version and the read modes.
  - Checked full-resolution hardware HDR recordings at 100 ms, 250 ms, 500 ms and 1.25 s. All twelve 3856×2180 16-bit frames read back from SER matched the camera frames pixel for pixel. At 1.25 s about 74% of the scene was above the switch between channels.

## ZWO ASI SDK notes

Measured on an ASI678MM (3840×2160, 12-bit) with SDK 1.41. The follow-up capture and software HDR tests used SDK 1.42.

- **USB bandwidth** defaults to 100% unless a value is saved for the camera model. It can be changed during live view. With SDK 1.41, full-frame 8-bit capture reached 47, 34 and 19 fps at settings of 100, 70 and 40 respectively. Full-frame 16-bit capture reached 24 fps at 100 and 10 fps at 40. A 1920×1080 crop reached 85 fps at 100.
- **Live capture with SDK 1.42** reached 22 fps at full resolution and 75 fps at 1920×1080 in 16-bit mode. Changing bandwidth from 100 to 40 and back during full-frame capture changed the rate from 22 to 9.4 and back to 22 fps without drops. In 8-bit live view the SDK reported drops at 100. At 60 the app delivered about 28 fps with no new drops during the repeat check. Reconnecting, centered cropping and 2×2 binning also passed.
- **Hardware binning** (`HardwareBin`) is switched on at connect where the camera has it. 2x2 is done on the sensor and averages: 75 fps at full frame, against 18 fps for the SDK's software 2x2, which also dropped as many frames again. 4x4 is hardware 2x2 followed by software 2x2 (71–75 fps); 3x3 is all software (23–27 fps, with SDK drops in 8-bit). Software stages sum in 8-bit and average in 16-bit. An ROI keeps its region when binned; the start position is in binned pixels, and a hardware-binned frame sits one binned row (2 sensor rows) lower than asked for.
- **Dark level at high gain**: at gain 300 the 16-bit dark level settles at one of two values about 40 ADU (12-bit) apart after a settings change made while the stream is stopped, and stays there until the next one. Take dark frames in the same run as the frames they calibrate.
- **Gain**: 0–600. The sensor's high-conversion-gain mode switches on at 182 (`ASIGetLMHGainOffset`): dark noise at 182 is about half that at 181. Out-of-range gain and offset are clamped by the SDK.
- **Offset**: 0–350, about 4 ADU (12-bit) per step. At 0 or 1 the dark level is clipped at zero.
- **16-bit output** carries the 12-bit samples in the top bits (steps of 16). `HighSpeedMode` changed neither the frame rate nor the sample depth.
- **Auto exposure and auto gain** are run by the SDK up to `AutoExpMaxExpMS` and `AutoExpMaxGain`, which this app does not set. The SDK remembers control values between sessions (this camera came up with a 30 s exposure limit), so auto exposure on a dark scene can settle on very long exposures.
  - Both hardware controls responded independently in 8-bit and 16-bit mode. In a 16-bit crop, hardware auto-exposure raised exposure from 8 to 79.5 ms at gain 100. Auto-gain raised gain from 30 to 222 at 20 ms. Software auto-exposure held at 33.38 ms with a median of 38.3% against the 40% target.
- **A pulled cable raises no error**: `ASIGetVideoData` only times out, so the app's "NO FRAMES" warning (after 5 s) is what reports it. Control writes then fail with `ERROR_GENERAL_ERROR`. After replugging, refresh, connect and record work without restarting the app.

### Software HDR on the ASI678MM

The ASI678MM has no sensor HDR mode. Select **16-bit** before connecting, turn off hardware auto-exposure and auto-gain, then enable **HDR (software)**. The tests used room light through the 1.25-inch nosepiece with no lens. The brightness gradient across the sensor was enough to check gain matching and highlight clipping.

For full-resolution HDR, start with **USB bandwidth 40** if avoiding drops is the priority. These two runs used the same 5 ms exposure, Gain 30 and Star gain 360. Each recorded seven merged frames to SER in RAM.

| USB bandwidth | Merged frames/s | Raw frames lost by SDK | Host or recording queue losses |
| --- | ---: | ---: | ---: |
| 100 (default) | 2.05 | 5 | 0 |
| 40 | 1.05 | 0 | 0 |

- **Gain matching** gave 44.62× in both runs. An independent estimate from the change in signal between 1 and 5 ms gave 44.19×. The app observed 2–4 frames at the previous gain after a change. It resumed merging after exposure and gain edits, passed through the base frame when the gains were equal and restored manual gain when HDR was switched off.
- **Highlight preservation** was checked across nine full-resolution pairs at 7.2 ms. Wherever the high-gain input reached 85% of full scale or more, the merged pixel matched the low-gain input exactly.
- **Recording** preserved all 32 merged frames checked across five SER recordings, pixel for pixel. The HDR PNG also matched the merged frame and included both capture timestamps. Ordinary 8-bit and 16-bit SER and PNG checks passed. Full-resolution 16-bit PNG snapshots took about 8–12 seconds to save on the test machine.

## Testing needed

- Software HDR on a focused, tracked planet and star field, including the ASI678MM. Check faint stars and bright surface detail in the same frame.
- Player One camera — backend written, awaiting hardware test (including `POA_HARDWARE_BIN`, switched on at connect)
- Touptek camera — backend written, awaiting hardware test
- SER file compatibility with stacking software

## TODO

- [ ] ROI display overlay on live view
- [ ] Crosshair overlay for focusing
- [ ] Confirm SDK drop counters on real hardware (Player One/Touptek untested; ASI678MM's `ASIGetDroppedFrames` works and is reported as `frames_lost_sdk`)
- [ ] SER `LittleEndian=0` interop check: open 16-bit test files in Siril, SER Player and AutoStakkert (0 follows the de-facto convention, opposite to the spec text)
- [ ] Color camera display support (debayering) — raw Bayer recording already works

### Adding color camera support

Color cameras already work — they record raw Bayer data with correct metadata. What's missing is debayered display and color-aware recording. Two approaches:

**Hardware debayer (SDK-side)**: Request RGB24 format from the SDK instead of RAW8/RAW16. The SDK debayers internally and returns 3-channel data. Changes needed:
- Backends: request RGB24 image format for color cameras
- `Frame.data`: allow 3D arrays `(h, w, 3)` in addition to 2D
- `live_view.py`: use `QImage.Format_RGB888` instead of `Format_Grayscale8`
- Recorders: PNG mode `"RGB"`, SER ColorID `100` (RGB), MKV pix_fmt `"rgb24"`
- Histogram: compute per-channel or luminance
- Decimation/rotation: slice `data[::step, ::step, :]` and `np.rot90(data, axes=(0,1))`
- Software auto-exposure: compute brightness from luminance

**Software debayer (raw Bayer kept internally)**: Keep requesting RAW8/RAW16 and debayer in Python for display only. Recording stays raw Bayer (smaller files, no quality loss). Changes needed:
- All of the above for display path only
- Add a debayer step in `DisplayBridge` or `_on_new_frame` using scipy/numpy Bayer interpolation
- Recording path stays unchanged (already handles raw Bayer with correct metadata)
- New dependency: `scipy.ndimage` or a small Bayer interpolation routine

The software debayer approach is better for recording quality (no SDK color processing baked in), while hardware debayer is simpler and faster for display. A hybrid — raw Bayer for recording, SDK RGB for display — would require the SDK to deliver both formats simultaneously, which most SDKs don't support. The practical choice is software debayer for display with raw Bayer recording.

### Adding Windows support

The codebase is pure Python + PySide6 + ctypes, all cross-platform. The Linux-specific parts are:

- **SDK library loading**: Backends look for `.so` files. On Windows, use `.dll` equivalents (all four vendors provide Windows SDKs). Add `sys.platform` checks to select the right library name/extension.
- **QHY dependency pre-loading**: The `RTLD_GLOBAL` trick for pre-loading bundled libusb/libstdc++/libgcc_s is Linux-specific. On Windows, the QHY SDK bundles its own DLLs and handles dependencies internally — skip this step entirely.
- **Settings path**: Uses `~/.config/simple-astro-cap/`. On Windows, use `%APPDATA%` (e.g., via the `platformdirs` package or a `sys.platform` check).
- **udev rules**: Not applicable on Windows. USB cameras are accessible without special permissions. QHY firmware loading is handled by the vendor's Windows driver installer.

Everything else works unchanged: GUI, recording, pipeline, frame processing, keyboard shortcuts, ffmpeg for MKV.

## License

PySide6 is used under the LGPL. No other restrictive licenses apply.
