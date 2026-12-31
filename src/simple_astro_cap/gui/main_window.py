"""Main application window."""

from __future__ import annotations

import logging
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
from PIL import Image
from PIL.PngImagePlugin import PngInfo

from PySide6.QtCore import QTimer, Qt
from PySide6.QtGui import QFont, QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QDoubleSpinBox,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QSplitter,
    QStatusBar,
    QVBoxLayout,
    QWidget,
)

from simple_astro_cap.camera.abc import CameraBase, Frame, Param, ROI, centered_roi
from simple_astro_cap.camera.multi import CameraBusyError
from simple_astro_cap.gui import shortcuts as sc
from simple_astro_cap.gui.camera_panel import CameraPanel
from simple_astro_cap.gui.display_bridge import DisplayBridge
from simple_astro_cap.gui.hdr_stretch import HdrStretch
from simple_astro_cap.gui.histogram import HistogramWidget
from simple_astro_cap.gui.live_view import LiveViewWidget, compute_zoom_steps
from simple_astro_cap.gui.recording_panel import RecordingPanel
from simple_astro_cap.settings import AppSettings, load_settings, save_settings
from simple_astro_cap.pipeline.auto_exposure import SoftwareAutoExposure
from simple_astro_cap.pipeline.simple import SimpleHarness
from simple_astro_cap.pipeline.soft_hdr import SoftHdr
from simple_astro_cap.recording.abc import RecorderBase, utc_iso
from simple_astro_cap.recording.mkv_recorder import MkvRecorder
from simple_astro_cap.recording.png_recorder import PngRecorder
from simple_astro_cap.recording.ser_recorder import SerRecorder

log = logging.getLogger(__name__)

# Longest the writer may go without finishing a frame while a stopped
# recording is flushed; a backlog that keeps moving is waited for.
_RECORD_DRAIN_TIMEOUT_S = 10.0
# A running camera silent for this long (or three exposures, if longer) is
# called out in the status bar.
_STALL_WARN_S = 5.0
# Shortest time between two redraws of the live view (30 a second).
_DISPLAY_INTERVAL_S = 1 / 30

# Measured on this mono model only. The SDK dropped raw frames at full
# bandwidth in 8-bit live view and while merging software HDR pairs.
_ASI678MM = "ZWO ASI678MM"
_ASI678MM_BANDWIDTH = {"8-bit": 60, "16-bit": 100, "HDR": 40}


class MainWindow(QMainWindow):
    def __init__(self, camera: CameraBase):
        super().__init__()
        self._camera = camera
        self._harness: SimpleHarness | None = None
        self._display_bridge = DisplayBridge()
        self._recorder: RecorderBase | None = None
        self._finish_thread: threading.Thread | None = None
        self._connecting = False
        self._sensor_size: tuple[int, int] | None = None  # selected camera, across reconnects
        self._finish_losses: dict[str, int | None] = {}
        self._finish_started = 0.0
        self._disconnect_pending = False
        self._close_pending = False
        # Closed with a thread still stuck in the SDK or in a write: the
        # process must exit without waiting for it (see app.run).
        self.force_quit = False
        self._stalled = False  # camera running but silent; status bar says so
        self._status_before_stall = ""
        self._rec_meta: dict | None = None  # metadata captured at recording start
        self._latest_seq = 0  # sequence of the newest frame seen, for fps
        self._fps_prev_seq = 0
        self._fps_display = 0.0
        self._portrait = False
        self._display_focus: str | None = None  # "brightness" or "contrast"
        self._histogram_counter = 0
        self._histogram_interval = 4  # update histogram every Nth frame
        self._hdr_stretch: HdrStretch | None = None
        self._snap_pending = False  # Space pressed; waiting for the next frame
        self._rec_baseline: dict[str, int] = {}  # loss counters at recording start
        self._rec_events: list[str] = []  # parameter changes made while recording
        self._soft_auto: SoftwareAutoExposure | None = None
        self._soft_hdr: SoftHdr | None = None  # software HDR, while its checkbox is on
        self._camera_model = ""  # of the connected camera; USB traffic is saved under it
        self._fps_resync = False  # frame numbering just changed (software HDR on/off)
        self._last_display_time = 0.0  # monotonic seconds, for battery saver

        self.setWindowTitle("Simple Astro Cap")
        self.setMinimumSize(1024, 600)
        self.showMaximized()

        self._settings = load_settings()
        self._build_ui()
        self._setup_shortcuts()
        self._connect_signals()
        self._setup_fps_timer()
        self._auto_poll_timer = QTimer(self)
        self._auto_poll_timer.timeout.connect(self._poll_auto_values)
        self._finish_timer = QTimer(self)
        self._finish_timer.setInterval(50)
        self._finish_timer.timeout.connect(self._poll_recording_finish)

        # Apply saved settings to UI
        self._apply_settings(self._settings)

        # Populate camera list and set default ROI
        self._refresh_cameras()

    def _build_ui(self) -> None:
        central = QWidget()
        self.setCentralWidget(central)
        main_layout = QHBoxLayout(central)
        main_layout.setContentsMargins(4, 4, 4, 4)

        # Splitter: live view | sidebar
        self._splitter = QSplitter(Qt.Orientation.Horizontal)
        main_layout.addWidget(self._splitter)

        # Live view
        self._live_view = LiveViewWidget()
        self._splitter.addWidget(self._live_view)

        # Sidebar (scrollable)
        sidebar_scroll = QScrollArea()
        sidebar_scroll.setWidgetResizable(True)
        sidebar_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        sidebar_widget = QWidget()
        sidebar_layout = QVBoxLayout(sidebar_widget)
        sidebar_layout.setContentsMargins(2, 2, 2, 2)
        sidebar_layout.setSpacing(2)

        self._camera_panel = CameraPanel()
        sidebar_layout.addWidget(self._camera_panel)

        self._recording_panel = RecordingPanel()
        sidebar_layout.addSpacing(6)
        sidebar_layout.addWidget(self._recording_panel)

        # Lens/Telescope
        sidebar_layout.addSpacing(6)
        self._lens_group = QGroupBox("Lens/Telescope")
        lens_layout = QFormLayout(self._lens_group)
        lens_layout.setContentsMargins(4, 4, 4, 4)
        lens_layout.setSpacing(2)
        self._lens_edit = QLineEdit()
        self._lens_edit.setPlaceholderText("Optional description")
        self._lens_edit.setToolTip("Saved in SER file metadata")
        lens_layout.addRow("Description:", self._lens_edit)
        sidebar_layout.addWidget(self._lens_group)

        # Display options
        sidebar_layout.addSpacing(6)
        self._display_group = QGroupBox("Display")
        display_form = QFormLayout(self._display_group)
        display_form.setContentsMargins(4, 4, 4, 4)
        display_form.setSpacing(2)

        bc_widget = QWidget()
        bc_layout = QHBoxLayout(bc_widget)
        bc_layout.setContentsMargins(0, 0, 0, 0)
        bc_layout.setSpacing(2)
        self._brightness_label = QLabel("Brightness:")
        self._brightness_spin = QDoubleSpinBox()
        self._brightness_spin.setDecimals(0)
        self._brightness_spin.setRange(-100, 100)
        self._brightness_spin.setValue(0)
        self._brightness_spin.setSingleStep(5)
        self._brightness_spin.setMaximumWidth(60)
        self._brightness_spin.setToolTip("Display brightness offset [B]")
        self._contrast_label = QLabel("Contrast:")
        self._contrast_spin = QDoubleSpinBox()
        self._contrast_spin.setDecimals(0)
        self._contrast_spin.setRange(0, 100)
        self._contrast_spin.setValue(50)
        self._contrast_spin.setSingleStep(5)
        self._contrast_spin.setMaximumWidth(60)
        self._contrast_spin.setToolTip("Display contrast (50 = normal) [C]")
        self._display_reset_btn = QPushButton("Reset")
        self._display_reset_btn.setEnabled(False)
        self._display_reset_btn.setToolTip("Reset brightness and contrast to defaults")
        self._display_reset_btn.clicked.connect(self._reset_display_adjustments)
        self._brightness_spin.valueChanged.connect(self._update_display_reset_btn)
        self._contrast_spin.valueChanged.connect(self._update_display_reset_btn)
        bc_layout.addWidget(self._brightness_label)
        bc_layout.addWidget(self._brightness_spin)
        bc_layout.addSpacing(10)
        bc_layout.addWidget(self._contrast_label)
        bc_layout.addWidget(self._contrast_spin)
        bc_layout.addStretch()
        display_form.addRow(bc_widget)
        display_form.addRow(self._display_reset_btn)

        self._hdr_stretch_check = QCheckBox("Stretch HDR preview")
        self._hdr_stretch_check.setChecked(True)
        self._hdr_stretch_check.setToolTip(
            "Show shadow and highlight detail in live view. Uncheck for a linear preview. "
            "The histogram, snapshots and recordings always use the original pixels.")
        self._hdr_stretch_check.hide()
        display_form.addRow(self._hdr_stretch_check)

        self._histogram_check = QCheckBox("Show histogram")
        self._histogram_check.setToolTip("Frame brightness before display adjustments")
        display_form.addRow(self._histogram_check)
        self._histogram = HistogramWidget()
        self._histogram.setVisible(False)
        display_form.addRow(self._histogram)
        sidebar_layout.addWidget(self._display_group)

        # Disable panels until camera is connected
        self._recording_panel.setEnabled(False)
        self._lens_group.setEnabled(False)
        self._display_group.setEnabled(False)

        sidebar_layout.addStretch()
        sidebar_scroll.setWidget(sidebar_widget)
        self._splitter.addWidget(sidebar_scroll)

        # Live view stretches, sidebar stays fixed width when resizing
        self._splitter.setStretchFactor(0, 1)
        self._splitter.setStretchFactor(1, 0)

        # Status bar
        self._status_bar = QStatusBar()
        self.setStatusBar(self._status_bar)
        self._status_fps = QLabel("-- fps")
        self._status_res = QLabel("")
        self._status_hdr = QLabel("")  # "HDR" while it is on; software HDR says how it is doing
        self._status_hdr.setStyleSheet("font-weight: bold;")
        self._status_cam = QLabel("Disconnected")
        self._status_rec = QLabel("")
        self._status_temp = QLabel("")
        self._status_bar.addWidget(self._status_cam)
        self._status_bar.addWidget(self._status_res)
        self._status_bar.addWidget(self._status_hdr)
        self._status_bar.addPermanentWidget(self._status_rec)
        self._status_bar.addPermanentWidget(self._status_temp)
        self._status_bar.addPermanentWidget(self._status_fps)

    def _setup_shortcuts(self) -> None:
        def _sc(key: str, slot: object) -> None:
            shortcut = QShortcut(QKeySequence(key), self)
            shortcut.activated.connect(slot)

        _sc(sc.QUIT.key, self.close)

    def keyPressEvent(self, event) -> None:
        """Global keyboard handling for navigation and control."""
        key = event.key()
        mod = event.modifiers()
        ctrl = bool(mod & Qt.KeyboardModifier.ControlModifier)

        # Letter keys (only when no text widget has focus)
        focused = QApplication.focusWidget()
        in_text = isinstance(focused, (QLineEdit, QDoubleSpinBox))

        if not ctrl and not in_text:
            if key == Qt.Key.Key_X:
                self._clear_display_focus()
                self._camera_panel.focus_field("exposure")
                return
            if key == Qt.Key.Key_G:
                self._clear_display_focus()
                self._camera_panel.focus_field("gain")
                return
            if key == Qt.Key.Key_Z:
                self._clear_display_focus()
                self._camera_panel.focus_field("zoom")
                return
            if key == Qt.Key.Key_B:
                self._set_display_focus("brightness")
                return
            if key == Qt.Key.Key_C:
                self._set_display_focus("contrast")
                return
            if key == Qt.Key.Key_Space:
                self._on_capture_single()
                return
            if key == Qt.Key.Key_R:
                self._on_toggle_recording()
                return

        # Ctrl combos
        if ctrl:
            if key == Qt.Key.Key_X:
                if self._camera_panel.auto_exposure_check.isEnabled():
                    self._camera_panel.auto_exposure_check.toggle()
                elif self._camera_panel.soft_auto_exposure_check.isEnabled():
                    self._camera_panel.soft_auto_exposure_check.toggle()
                return
            if key == Qt.Key.Key_G:
                if self._camera_panel.auto_gain_check.isEnabled():
                    self._camera_panel.auto_gain_check.toggle()
                return

        # Arrow keys (always active)
        if key == Qt.Key.Key_Left:
            if self._display_focus:
                self._adjust_display_focus(-1)
            else:
                self._camera_panel.adjust_left()
            return
        if key == Qt.Key.Key_Right:
            if self._display_focus:
                self._adjust_display_focus(1)
            else:
                self._camera_panel.adjust_right()
            return
        if key == Qt.Key.Key_Up:
            self._clear_display_focus()
            self._camera_panel.focus_prev()
            return
        if key == Qt.Key.Key_Down:
            self._clear_display_focus()
            self._camera_panel.focus_next()
            return

        super().keyPressEvent(event)

    def _connect_signals(self) -> None:
        # Display bridge -> live view
        self._display_bridge.frame_ready.connect(self._on_display_frame)
        self._display_bridge.snapshot_ready.connect(self._save_snapshot)

        # Camera panel
        self._camera_panel.camera_selected.connect(self._on_camera_selected)
        self._camera_panel.refresh_requested.connect(self._refresh_cameras)
        self._camera_panel.connect_requested.connect(self._on_connect)
        self._camera_panel.disconnect_requested.connect(self._on_disconnect)
        self._camera_panel.zoom_changed.connect(self._on_zoom_changed)
        self._camera_panel.bin_changed.connect(self._on_bin_changed)
        self._camera_panel.orientation_changed.connect(self._on_orientation_changed)
        self._camera_panel.exposure_changed.connect(self._on_exposure_changed)
        self._camera_panel.gain_changed.connect(self._on_gain_changed)
        self._camera_panel.offset_changed.connect(self._on_offset_changed)
        self._camera_panel.auto_exposure_toggled.connect(self._on_auto_exposure_toggled)
        self._camera_panel.soft_auto_exposure_toggled.connect(self._on_soft_auto_exposure_toggled)
        self._camera_panel.auto_gain_toggled.connect(self._on_auto_gain_toggled)
        self._camera_panel.hdr_toggled.connect(self._on_hdr_toggled)
        self._camera_panel.star_gain_changed.connect(self._on_star_gain_changed)
        self._camera_panel.usb_traffic_changed.connect(self._on_usb_traffic_changed)

        # Recording panel
        self._recording_panel.capture_single_requested.connect(self._on_capture_single)
        self._recording_panel.record_start_requested.connect(self._on_start_recording)
        self._recording_panel.record_stop_requested.connect(self._on_stop_recording)

        # Display
        self._histogram_check.toggled.connect(self._histogram.setVisible)

    def _setup_fps_timer(self) -> None:
        self._fps_timer = QTimer(self)
        self._fps_timer.timeout.connect(self._update_fps)
        self._fps_timer.start(1000)

    # --- Camera lifecycle ---

    def _refresh_cameras(self) -> None:
        self._status_cam.setText("Scanning...")
        QApplication.processEvents()
        cameras = self._camera.enumerate()
        self._camera_panel.set_camera_list(cameras)
        self._status_cam.setText("Disconnected")

    def _on_camera_selected(self, camera_id: str) -> None:
        """Pre-open camera to get sensor info and populate resolution.

        The handle is kept open (closing corrupts QHY USB state).
        connect() will reuse it.
        """
        self._status_cam.setText("Loading camera info...")
        self._sensor_size = None
        QApplication.processEvents()
        has_hdr = False
        try:
            if hasattr(self._camera, 'pre_open'):
                self._camera.pre_open(camera_id)
                info = self._camera.get_pre_open_info()
                if info:
                    self._sensor_size = (info.sensor_width, info.sensor_height)
                    self._camera_panel.set_sensor_size(*self._sensor_size)
                    has_hdr = info.has_hdr
                    log.info("Camera %s: %dx%d", camera_id, info.sensor_width, info.sensor_height)
        except Exception as e:
            log.warning("Could not query camera info: %s", e)
        self._camera_panel.set_hdr_capability(has_hdr)
        self._status_cam.setText("Disconnected")

    def _on_connect(self) -> None:
        # Connecting pumps the event loop (to paint "Connecting..."), which can
        # deliver a second, queued click on Connect in the middle of this one.
        if self._connecting:
            return
        self._connecting = True
        try:
            self._connect_selected()
        finally:
            self._connecting = False

    def _connect_selected(self) -> None:
        cam_id = self._camera_panel.selected_camera_id
        if not cam_id:
            return

        bit_depth = self._camera_panel.selected_bit_depth
        resolution = self._camera_panel.selected_resolution

        self._status_cam.setText("Connecting...")
        QApplication.processEvents()

        try:
            # Set pre-connect parameters if the backend supports it
            if hasattr(self._camera, 'set_connect_bit_depth'):
                self._camera.set_connect_bit_depth(bit_depth)
            # A camera whose HDR is a read mode (QHY) takes it at connect.
            if hasattr(self._camera, 'set_connect_hdr'):
                self._camera.set_connect_hdr(bit_depth == 16 and self._settings.hdr)
            if hasattr(self._camera, 'set_connect_roi') and resolution:
                roi_w, roi_h = resolution
                # A smaller resolution is the middle of the sensor, on the
                # optical axis, not its top-left corner.
                # MultiCamera releases its backend on disconnect. Retain the
                # geometry used to populate the resolution choices.
                if self._sensor_size is not None:
                    roi = centered_roi(*self._sensor_size, roi_w, roi_h)
                else:
                    roi = ROI(0, 0, roi_w, roi_h)
                self._camera.set_connect_roi(roi)

            self._camera.connect(cam_id)
        except Exception as e:
            log.error("Failed to connect: %s", e)
            self._status_cam.setText("Connection failed")
            QMessageBox.critical(self, "Connection Failed", str(e))
            return

        try:
            self._finish_connect(bit_depth)
        except Exception as e:
            # The camera opened and then failed (a query errored, the stream
            # would not start). Back out fully: a half-connected window with
            # a dead live view and no message is worse than a clean failure.
            log.error("Camera failed during connect: %s", e)
            self._on_disconnect()
            self._status_cam.setText("Connection failed")
            QMessageBox.critical(self, "Connection Failed", str(e))

    def _finish_connect(self, bit_depth: int) -> None:
        """Set the UI up for the camera that just connected and start live view."""
        info = self._camera.get_info()
        roi = self._camera.get_roi()
        self._camera_panel.set_connected(True)
        self._camera_panel.set_bin_modes(
            self._camera.get_supported_bin_modes(),
            roi.width, roi.height,
        )

        # Populate resolution options if not already set by pre_open
        if self._camera_panel.resolution_combo.count() <= 1:
            self._sensor_size = (info.sensor_width, info.sensor_height)
            self._camera_panel.set_sensor_size(*self._sensor_size)

        # Set param ranges
        for param in (Param.EXPOSURE, Param.GAIN, Param.OFFSET):
            prange = self._camera.get_param_range(param)
            if prange:
                self._camera_panel.set_param_range(param, prange)

        # Push the panel's exposure/gain to the camera: backends connect with
        # their own defaults, and the panel restored saved values silently.
        native_hdr = self._camera.supports_hdr()
        fixed_hdr = native_hdr and self._camera.hdr_needs_reconnect()
        in_hdr = fixed_hdr and self._camera.get_hdr()
        try:
            self._camera.set_exposure(self._camera_panel.get_exposure_us())
            if not in_hdr:
                self._camera.set_gain(self._camera_panel.gain_spin.value())
        except Exception as e:
            log.warning("Failed to apply saved exposure/gain: %s", e)

        # Apply saved offset to camera
        offset_range = self._camera.get_param_range(Param.OFFSET)
        if offset_range is not None and not in_hdr:
            offset_val = self._camera_panel.offset_spin.value()
            try:
                self._camera.set_param(Param.OFFSET, offset_val)
            except Exception:
                pass

        # Enable auto checkboxes based on camera capabilities
        self._camera_panel.set_auto_capabilities(
            auto_exposure=self._camera.supports_auto_exposure(),
            auto_gain=self._camera.supports_auto_gain(),
        )
        # HDR: the sensor's mode where the camera has one, software HDR where
        # it does not; usable in 16-bit. Re-apply the saved state (the checkbox
        # is cleared on disconnect).
        self._camera_panel.set_hdr_capability(native_hdr)
        if fixed_hdr:
            # The backend has already selected the read mode and enabled
            # splicing. Replaying the checkbox would issue a second SDK write.
            self._display_native_hdr(in_hdr)
        elif bit_depth == 16 and self._settings.hdr:
            self._camera_panel.hdr_check.setChecked(True)  # emits hdr_toggled
        elif native_hdr:
            try:
                self._camera.set_hdr(False)  # don't inherit a stale sensor state
            except Exception as e:
                log.warning("Failed to clear HDR on connect: %s", e)
        # A restored software HDR session must start in its own USB mode.
        self._setup_usb_traffic(info.model)
        self._status_cam.setText(f"{info.model}")
        self._status_res.setText(f"{roi.width}x{roi.height} {bit_depth}bit")

        # Compute zoom levels for this resolution (account for portrait)
        zw, zh = (roi.height, roi.width) if self._portrait else (roi.width, roi.height)
        self._update_zoom_levels(zw, zh)

        # Start live view
        self._harness = SimpleHarness(
            self._camera, queue_bytes=self._settings.record_queue_mb * 1024 * 1024)
        self._harness.add_consumer(self._display_bridge)
        self._harness.set_stage(self._soft_hdr)  # software HDR restored just above
        self._harness.start()

        # Enable panels now that camera is live
        self._recording_panel.setEnabled(True)
        self._lens_group.setEnabled(True)
        self._display_group.setEnabled(True)

    def _setup_usb_traffic(self, model: str) -> None:
        """Set up the rate on connect and when the ASI678MM switches HDR mode."""
        self._camera_model = model
        panel = self._camera_panel
        try:
            prange = self._camera.get_param_range(Param.USB_TRAFFIC)
            if prange is None:
                panel.set_usb_traffic(None)
                return
            label, tip = self._camera.usb_traffic_label()
            preset = None
            if model == _ASI678MM:
                mode = "HDR" if self._soft_hdr is not None else f"{self._camera.get_bit_depth()}-bit"
                preset = _ASI678MM_BANDWIDTH[mode]
                if mode != self._settings.asi678mm_usb_mode:
                    self._settings.asi678mm_usb_mode = mode
                    self._settings.usb_traffic.pop(model, None)
                tip += (f"\nThe {mode} preset is {preset}%. Manual changes last until "
                        "you switch bit depth or toggle HDR.")
            target = self._settings.usb_traffic.get(model, preset)
            if target is not None:
                target = min(max(target, prange.min_val), prange.max_val)
                if preset is None:
                    self._camera.set_param(Param.USB_TRAFFIC, target)
                elif self._camera.get_param(Param.USB_TRAFFIC) != target:
                    # On refusal leave the field editable at the actual rate.
                    self._apply_param(label, self._camera.set_param, Param.USB_TRAFFIC, target)
            value = self._camera.get_param(Param.USB_TRAFFIC)
        except Exception as e:
            log.warning("USB traffic control not usable: %s", e)
            panel.set_usb_traffic(None)
            return
        panel.set_usb_traffic(prange, label, tip, value)

    def _on_usb_traffic_changed(self, value: float) -> None:
        if (self._camera.is_connected()
                and self._apply_param(self._camera.usb_traffic_label()[0],
                                      self._camera.set_param, Param.USB_TRAFFIC, value)):
            self._settings.usb_traffic[self._camera_model] = value
            self._log_rec_event(f"usb_traffic={value:.0f}")

    def _on_disconnect(self) -> None:
        if self._auto_poll_timer.isActive():
            self._auto_poll_timer.stop()
        self._remove_soft_auto()
        if self._recorder is not None:
            self._disconnect_pending = True
            self._finish_recording()
            return
        self._disconnect_pending = False
        if self._harness:
            if not self._harness.stop():
                self._status_rec.setText("Capture is still stopping; disconnect deferred")
                return
            self._harness = None
        self._close_soft_hdr()  # the setting itself is kept for the next connect
        self._display_bridge.cancel_snapshot()
        self._snap_pending = False
        self._display_bridge.take()  # never show a frame from a previous session
        try:
            self._camera.disconnect()
        except Exception as e:
            # Usually the device is already gone; the window must still reset.
            log.error("Camera disconnect failed: %s", e)
        self._camera_panel.set_connected(False)
        self._set_hdr_preview(False)
        self._recording_panel.setEnabled(False)
        self._lens_group.setEnabled(False)
        self._display_group.setEnabled(False)
        self._status_cam.setText("Disconnected")
        self._status_res.setText("")
        self._status_hdr.setText("")
        self._status_temp.setText("")

    # --- Display ---

    def _set_hdr_preview(self, enabled: bool) -> None:
        self._hdr_stretch_check.setVisible(enabled)
        self._hdr_stretch = HdrStretch() if enabled else None

    def _set_display_focus(self, name: str) -> None:
        """Focus a display control (brightness or contrast)."""
        self._clear_display_focus()
        self._display_focus = name
        if name == "brightness":
            self._brightness_label.setFont(self._bold_font())
            self._brightness_spin.setFocus()
        elif name == "contrast":
            self._contrast_label.setFont(self._bold_font())
            self._contrast_spin.setFocus()

    def _clear_display_focus(self) -> None:
        """Remove focus from display controls."""
        if self._display_focus:
            self._brightness_label.setFont(self._normal_font())
            self._contrast_label.setFont(self._normal_font())
            self._display_focus = None

    def _adjust_display_focus(self, direction: int) -> None:
        """Adjust the focused display control by one step."""
        if self._display_focus == "brightness":
            s = self._brightness_spin
            s.setValue(s.value() + direction * s.singleStep())
        elif self._display_focus == "contrast":
            s = self._contrast_spin
            s.setValue(s.value() + direction * s.singleStep())

    @staticmethod
    def _bold_font() -> QFont:
        f = QFont()
        f.setBold(True)
        return f

    @staticmethod
    def _normal_font() -> QFont:
        return QFont()

    def _update_display_reset_btn(self) -> None:
        changed = self._brightness_spin.value() != 0 or self._contrast_spin.value() != 50
        self._display_reset_btn.setEnabled(changed)

    def _reset_display_adjustments(self) -> None:
        """Reset brightness and contrast to defaults."""
        self._brightness_spin.setValue(0)
        self._contrast_spin.setValue(50)

    def _apply_display_adjustments(self, data: np.ndarray) -> np.ndarray:
        """Apply brightness/contrast to frame data for display only."""
        brightness = self._brightness_spin.value()
        contrast_val = self._contrast_spin.value()
        if brightness == 0 and contrast_val == 50:
            return data
        # Map 0-100 scale to multiplier: 0→0.0, 50→1.0, 100→2.0
        contrast = contrast_val / 50.0
        max_val = 65535.0 if data.dtype == np.uint16 else 255.0
        mid = max_val / 2.0
        adjusted = contrast * (data.astype(np.float32) - mid) + mid + brightness * (max_val / 255.0)
        return np.clip(adjusted, 0, max_val).astype(data.dtype)

    def _on_display_frame(self) -> None:
        frame = self._display_bridge.take()
        if frame is None:
            return
        # A frame left by a previous session's capture thread can arrive
        # after a reconnect; drop anything that doesn't match the camera.
        if not self._camera.is_connected() or frame.bit_depth != self._camera.get_bit_depth():
            return
        if frame.sequence == 1:
            log.info("First frame displayed: %dx%d %dbit min=%d max=%d",
                     frame.width, frame.height, frame.bit_depth,
                     frame.data.min(), frame.data.max())
        # The mailbox skips frames when the GUI is slower than the camera,
        # so count acquisition rate from the sequence, not from paints.
        self._latest_seq = frame.sequence

        # Redraw no faster than a screen can show. Drawing every frame of a
        # fast camera takes CPU that capture needs: with an ASI678MM at 85 fps
        # (16-bit 1080p) the GUI thread spent about 60% of its time redrawing,
        # and 30-40% at 30 redraws a second. Battery saver: ~1 fps while
        # recording.
        interval = _DISPLAY_INTERVAL_S
        if (self._recorder is not None
                and self._recording_panel.battery_saver_check.isChecked()):
            interval = 1.0
        now = time.monotonic()
        if now - self._last_display_time < interval:
            return
        self._last_display_time = now

        # Histogram on full-res data, every Nth frame
        if self._histogram_check.isChecked():
            self._histogram_counter += 1
            if self._histogram_counter >= self._histogram_interval:
                self._histogram.update_histogram(frame.data)
                self._histogram_counter = 0

        # Keep sensor dimensions through tone mapping. LiveView applies the
        # selected zoom once, with filtering so small stars survive reduction.
        display_data = frame.data
        if self._portrait:
            # Display-only: recordings and snaps keep native sensor
            # orientation so the Bayer pattern tag stays valid.
            display_data = np.rot90(display_data)
        display_bits = frame.bit_depth
        if self._hdr_stretch is not None and self._hdr_stretch_check.isChecked():
            # Apply the manual controls after stretching, on the lookup table.
            shades = self._hdr_stretch.lookup(frame.data)
            display_data = self._apply_display_adjustments(shades)[display_data]
            display_bits = 8
        elif self._brightness_spin.value() != 0 or self._contrast_spin.value() != 50:
            # Avoid full-resolution floating-point temporaries for manual controls.
            levels = np.arange(1 << display_bits, dtype=display_data.dtype)
            display_data = self._apply_display_adjustments(levels)[display_data]
        dh, dw = display_data.shape
        display_frame = Frame(
            data=display_data,
            width=dw,
            height=dh,
            bit_depth=display_bits,
            capture_mono_ns=frame.capture_mono_ns,
            capture_utc_ns=frame.capture_utc_ns,
            sequence=frame.sequence,
        )
        self._live_view.update_frame(display_frame)

    def _update_fps(self) -> None:
        if self._fps_resync:
            # Software HDR numbers the frames it makes from 1; the tick that
            # spans the switch would show the jump as a frame rate.
            self._fps_resync = False
            self._fps_prev_seq = self._latest_seq
        else:
            delta = self._latest_seq - self._fps_prev_seq
            if delta < 0:  # sequence restarted with live view
                delta = self._latest_seq
            self._fps_prev_seq = self._latest_seq
            self._fps_display = delta
            self._status_fps.setText(f"{self._fps_display:.0f} fps")
        if self._soft_hdr is not None:
            self._status_hdr.setText(self._soft_hdr.status().text)
        if self._finish_thread is not None:
            return
        if self._harness is not None and self._harness.error is not None:
            self._on_harness_error()
            return
        self._check_for_stall()
        # Update sensor temperature. A failed read must not abort this tick:
        # the recording time limit and auto-stop checks below depend on it.
        temp = None
        busy = False
        if self._camera.is_connected():
            try:
                temp = self._camera.get_sensor_temperature()
            except CameraBusyError:
                busy = True  # mid-transfer: keep showing the last reading
            except Exception:
                log.debug("Sensor temperature read failed", exc_info=True)
        if not busy:
            self._status_temp.setText(f"{temp:.1f}°C" if temp is not None else "")
        if self._recorder is not None:
            if self._recorder.is_recording() and self._recorder.duration_expired():
                self._finish_recording(reason="time_limit")
                return
            if self._recorder.is_recording():
                n = self._recorder.frames_written()
                fps = self._recorder.actual_fps
                lost = self._recording_losses()
                lost_txt = f" | LOST {lost}" if lost else ""
                self._status_rec.setText(f"REC: {n} frames | {fps:.1f} fps{lost_txt}")
            else:
                # Recorder auto-stopped (frame/time limit, low disk, or error)
                self._finish_recording()

    def _check_for_stall(self) -> None:
        """Say so when a running camera stops delivering frames.

        Most SDKs report nothing when a camera is unplugged or wedges
        mid-stream: the polls just come back empty, and the window shows a
        frozen image with a recording that quietly stopped growing. This
        only warns. The camera may come back, and a recording in progress
        is good up to the gap, so ending it is left to the user.
        """
        gap = self._harness.seconds_since_frame() if self._harness is not None else None
        exposure_s = self._camera_panel.get_exposure_us() / 1e6
        stalled = gap is not None and gap > max(_STALL_WARN_S, 3 * exposure_s + 2)
        if stalled:
            if not self._stalled:
                self._status_before_stall = self._status_cam.text()
                log.warning("No frames from the camera for %.0f s", gap)
                self._log_rec_event(f"no frames for {gap:.0f} s (camera stalled or unplugged?)")
            self._status_cam.setText(f"NO FRAMES for {gap:.0f} s — camera stalled or unplugged?")
        elif self._stalled:
            log.info("Frames are arriving again")
            self._log_rec_event("frames resumed")
            if self._status_cam.text().startswith("NO FRAMES"):
                self._status_cam.setText(self._status_before_stall)
        self._stalled = stalled

    # --- Camera settings ---

    def _on_bin_changed(self, bin_factor: int) -> None:
        if not self._camera.is_connected():
            return
        # Must stop harness (which stops live) before changing bin mode
        was_running = self._harness and self._harness.is_running()
        if was_running:
            if not self._harness.stop():
                self._status_rec.setText("Capture is still stopping; binning unchanged")
                return
        try:
            self._camera.set_bin_mode(bin_factor)
        except Exception as e:
            log.error("Failed to set bin mode %d: %s", bin_factor, e)
            QMessageBox.warning(self, "Binning Error",
                                f"Failed to set {bin_factor}x{bin_factor} binning:\n{e}")
            if was_running:
                self._restart_live()
            return
        # Update status bar and zoom levels for new resolution
        roi = self._camera.get_roi()
        bit_depth = self._camera.get_bit_depth()
        self._status_res.setText(f"{roi.width}x{roi.height} {bit_depth}bit")
        w, h = (roi.height, roi.width) if self._portrait else (roi.width, roi.height)
        self._update_zoom_levels(w, h)
        # Restart harness
        if was_running:
            self._restart_live()

    def _restart_live(self) -> None:
        """Restart streaming after a stop/reconfigure cycle; report a failure."""
        try:
            self._harness.start()
        except Exception as e:
            log.error("Failed to restart live view: %s", e)
            self._status_rec.setText(f"CAPTURE FAILED: {e}")
            QMessageBox.critical(self, "Capture Failed",
                                 f"Live view could not be restarted:\n{e}\n\n"
                                 "Disconnect and reconnect the camera.")

    def _apply_param(self, label: str, setter, *args) -> bool:
        """Push one manual setting to the camera; report a refusal, don't raise."""
        try:
            setter(*args)
        except Exception as e:
            log.error("%s rejected by camera: %s", label, e)
            self._status_rec.setText(f"{label} error: {e}")
            return False
        return True

    def _on_exposure_changed(self, us: float) -> None:
        if (self._camera.is_connected()
                and self._apply_param("Exposure", self._camera.set_exposure, us)):
            self._log_rec_event(f"exposure_us={us:.0f}")
            if self._soft_hdr is not None:
                self._soft_hdr.restart(us)  # both gains look different now

    def _on_gain_changed(self, value: float) -> None:
        if not self._camera.is_connected():
            return
        if self._soft_hdr is not None:
            # Software HDR sets the camera's gain itself; this is its planet gain.
            self._soft_hdr.set_gains(value, self._camera_panel.star_gain_spin.value())
            self._log_rec_event(f"gain={value:.0f}")
        elif self._apply_param("Gain", self._camera.set_gain, value):
            if self._harness is not None:
                # A new manual target supersedes recovery from the old pair.
                # It may even be the previous star gain.
                self._harness.set_stage(None)
            self._log_rec_event(f"gain={value:.0f}")

    def _on_star_gain_changed(self, value: float) -> None:
        if self._soft_hdr is not None:
            self._soft_hdr.set_gains(self._camera_panel.gain_spin.value(), value)
            self._log_rec_event(f"hdr_star_gain={value:.0f}")

    def _on_offset_changed(self, value: float) -> None:
        if (self._camera.is_connected()
                and self._apply_param("Offset", self._camera.set_param, Param.OFFSET, value)):
            self._log_rec_event(f"offset={value:.0f}")

    def _log_rec_event(self, change: str) -> None:
        """Record a manual parameter change made mid-recording (session .txt).

        SER/MKV carry no per-frame exposure/gain, so this is the record of
        when the data's acquisition settings changed.
        """
        if self._recorder is not None and self._recorder.is_recording():
            stamp = datetime.now(timezone.utc).isoformat(timespec="milliseconds")
            self._rec_events.append(f"{stamp} {change}")

    def _on_auto_exposure_toggled(self, enabled: bool) -> None:
        self._set_hardware_auto(enabled, gain=False)

    def _on_auto_gain_toggled(self, enabled: bool) -> None:
        self._set_hardware_auto(enabled, gain=True)

    def _set_hardware_auto(self, enabled: bool, *, gain: bool) -> None:
        """One command for either entry point on cameras with coupled controls."""
        cam, panel = self._camera, self._camera_panel
        if not cam.is_connected():
            return
        coupled = cam.auto_exposure_gain_coupled()
        exposure = panel.auto_exposure_check.isChecked()
        auto_gain = panel.auto_gain_check.isChecked()
        try:
            if gain:
                cam.set_auto_gain(enabled)
            else:
                cam.set_auto_exposure(enabled)
        except Exception as e:
            label = "Auto-gain" if gain else "Auto-exposure"
            log.warning("%s error: %s", label, e)
            self._status_rec.setText(f"{label} error: {e}")
            enabled = not enabled  # undo the user's toggle
        if coupled or gain:
            auto_gain = enabled
        if coupled or not gain:
            exposure = enabled
        if exposure:
            self._remove_soft_auto()
        panel.display_auto(exposure=exposure, gain=auto_gain, software=self._soft_auto is not None)
        self._update_auto_poll_timer()

    def _on_soft_auto_exposure_toggled(self, enabled: bool) -> None:
        if not self._camera.is_connected() or not self._harness:
            return
        panel = self._camera_panel
        if enabled:
            if panel.auto_exposure_check.isChecked():
                self._set_hardware_auto(False, gain=False)
                if panel.auto_exposure_check.isChecked():
                    return  # the camera refused to release exposure
            self._soft_auto = SoftwareAutoExposure(self._camera)
            self._harness.add_consumer(self._soft_auto)
            log.info("Software auto-exposure enabled")
        else:
            # The camera can be one step ahead of the 500 ms display poll.
            self._poll_auto_values()
            self._remove_soft_auto()
        panel.display_auto(exposure=panel.auto_exposure_check.isChecked(),
                           gain=panel.auto_gain_check.isChecked(), software=enabled)
        self._update_auto_poll_timer()

    def _remove_soft_auto(self) -> None:
        """Remove software auto-exposure controller from the pipeline."""
        if self._soft_auto is not None:
            if self._harness:
                self._harness.remove_consumer(self._soft_auto)
            self._soft_auto = None
            self._camera_panel.display_soft_auto_status("")
            log.info("Software auto-exposure disabled")

    def _update_auto_poll_timer(self) -> None:
        """Start or stop the auto-value polling timer based on checkbox state."""
        need_poll = (
            self._camera.is_connected()
            and (self._camera_panel.auto_exposure_check.isChecked()
                 or self._camera_panel.auto_gain_check.isChecked()
                 or self._soft_auto is not None)
        )
        if need_poll and not self._auto_poll_timer.isActive():
            self._auto_poll_timer.start(500)
        elif not need_poll and self._auto_poll_timer.isActive():
            self._auto_poll_timer.stop()

    def _poll_auto_values(self) -> None:
        """Read current exposure/gain from camera and update display."""
        if not self._camera.is_connected():
            return
        if self._soft_auto is not None:
            self._camera_panel.display_soft_auto_status(self._soft_auto.status)
        try:
            if (self._camera_panel.auto_exposure_check.isChecked()
                    or self._soft_auto is not None):
                us = self._camera.get_exposure()
                self._camera_panel.display_exposure_us(us)
            if self._camera_panel.auto_gain_check.isChecked():
                gain = self._camera.get_gain()
                self._camera_panel.display_gain(gain)
        except Exception:
            pass  # camera may be busy during live streaming

    # --- HDR ---

    def _set_soft_hdr(self, enabled: bool) -> None:
        """Software HDR, for a camera without a sensor HDR mode: a stage on the
        capture thread alternates the gain between Gain and Star gain and
        merges the frames (pipeline/soft_hdr.py)."""
        if enabled and self._camera.get_bit_depth() != 16:
            raise ValueError("Software HDR requires 16-bit capture")
        self._close_soft_hdr()
        if enabled:
            panel = self._camera_panel
            self._soft_hdr = SoftHdr(self._camera, panel.gain_spin.value(),
                                     panel.star_gain_spin.value(), panel.get_exposure_us())
            if self._harness:
                self._harness.set_stage(self._soft_hdr)
            self._fps_resync = True
            log.info("Software HDR on: gains %.0f and %.0f",
                     panel.gain_spin.value(), panel.star_gain_spin.value())
        self._settings.hdr = enabled
        if self._harness and self._camera_model == _ASI678MM:
            self._setup_usb_traffic(self._camera_model)
        self._set_hdr_preview(enabled)
        self._status_hdr.setText(self._soft_hdr.status().text if self._soft_hdr else "")

    def _close_soft_hdr(self) -> None:
        """Take software HDR out of the capture thread; the camera goes back to Gain."""
        if self._soft_hdr is None:
            return
        try:
            recovery = self._soft_hdr.close()
        except Exception as e:
            if self._harness:
                raise
            log.warning("Could not restore gain on disconnect: %s", e)
        else:
            if self._harness:
                self._harness.set_stage(recovery)
        self._soft_hdr = None
        self._fps_resync = True
        log.info("Software HDR off")

    def _on_hdr_toggled(self, enabled: bool) -> None:
        """The sensor's HDR mode (set with live stopped, like a bin change), or
        software HDR on a camera without one."""
        if not self._camera.is_connected():
            return
        if not self._camera.supports_hdr():
            try:
                self._set_soft_hdr(enabled)
            except Exception as e:
                self._camera_panel.display_hdr(self._soft_hdr is not None)
                self._status_rec.setText(f"HDR error: {e}")
            return
        if self._camera.hdr_needs_reconnect():
            if self._camera.get_hdr() != enabled:
                self._reconnect_for_hdr(enabled)
            else:
                self._display_native_hdr(enabled)
            return
        was_running = self._harness and self._harness.is_running()
        if was_running:
            if not self._harness.stop():
                self._camera_panel.display_hdr(self._settings.hdr)
                self._status_rec.setText("Capture is still stopping; HDR unchanged")
                return
        try:
            self._camera.set_hdr(enabled)
        except Exception as e:
            log.warning("Failed to set HDR: %s", e)
            self._status_rec.setText(f"HDR error: {e}")
        self._display_native_hdr(self._camera.get_hdr())
        if was_running:
            self._restart_live()

    def _display_native_hdr(self, enabled: bool) -> None:
        # An 8-bit connection cannot use HDR. Keep the 16-bit preference.
        if self._camera.get_bit_depth() == 16:
            self._settings.hdr = enabled
        self._camera_panel.display_hdr(enabled)
        self._set_hdr_preview(enabled)
        self._status_hdr.setText("HDR" if enabled else "")

    def _reconnect_for_hdr(self, enabled: bool) -> None:
        """A camera whose HDR is fixed at connect (a QHY read mode): reconnect
        with the other choice. The connect path re-applies everything else."""
        previous = self._settings.hdr
        if not self._connecting:
            restore_auto = self._soft_auto is not None
            if restore_auto:
                self._poll_auto_values()
            self._settings.hdr = enabled
            self._on_disconnect()
            if not self._camera.is_connected():
                self._on_connect()
                if not self._camera.is_connected():
                    self._settings.hdr = previous
                elif restore_auto and self._camera_panel.soft_auto_exposure_check.isEnabled():
                    self._camera_panel.soft_auto_exposure_check.setChecked(True)
                return
        # Asked for during a connect that did not give it, or the disconnect
        # was put off (capture still stopping): leave the camera as it is.
        self._settings.hdr = previous
        self._camera_panel.display_hdr(previous)
        self._status_rec.setText("HDR unchanged: the camera could not be reconnected just now")

    def _on_orientation_changed(self, portrait: bool) -> None:
        self._portrait = portrait
        # Recalculate zoom for new display dimensions
        if self._camera.is_connected():
            roi = self._camera.get_roi()
            w, h = (roi.height, roi.width) if portrait else (roi.width, roi.height)
            self._update_zoom_levels(w, h)

    def _on_zoom_changed(self, scale: float | None) -> None:
        self._live_view.zoom_scale = scale

    def _update_zoom_levels(self, image_w: int, image_h: int) -> None:
        """Recompute zoom steps for the current image and viewport size."""
        vp = self._live_view.viewport().size()
        levels = compute_zoom_steps(image_w, image_h, vp.width(), vp.height())
        self._camera_panel.set_zoom_levels(levels)
        # Default to 100% if image fits in viewport, otherwise Fit
        fits = (image_w <= vp.width() and image_h <= vp.height())
        if fits and len(levels) > 1:
            self._camera_panel.zoom_combo.setCurrentIndex(len(levels) - 1)
            self._live_view.zoom_scale = levels[-1][1]
        else:
            self._live_view.zoom_scale = None

    # --- Recording ---

    def _on_capture_single(self) -> None:
        """Arm a snapshot of the next frame acquired after this request."""
        if not self._camera.is_connected() or not self._harness or not self._harness.is_running():
            return
        if self._recorder is not None:
            return  # the Snap button is disabled while recording; so is its key
        self._snap_pending = True
        self._display_bridge.request_snapshot(time.monotonic_ns())
        self._status_rec.setText("Snap: waiting for next frame...")

    def _next_snap_stem(self, frame: Frame) -> str:
        """Allocate the next snapshot sequence number; stem uses capture time."""
        seq = self._settings.snap_sequence
        # No colons: exFAT and NTFS capture drives cannot store them.
        timestamp = datetime.fromtimestamp(frame.capture_utc_ns / 1e9).strftime("%Y-%m-%d-%H%M%S")
        self._settings.snap_sequence = seq + 1
        save_settings(self._settings)
        return f"{timestamp}-{seq:06d}"

    def _save_snapshot(self, frame: Frame) -> None:
        """Slot for DisplayBridge.snapshot_ready: write the frame to snapshots/."""
        if not self._snap_pending or not self._camera.is_connected():
            return
        self._snap_pending = False
        try:
            # A queued snapshot may outlive its HDR controller or its settings.
            hdr = frame.software_hdr
            exposure = (hdr.exposure_us if hdr is not None and hdr.exposure_us is not None
                        else self._camera.get_exposure())
            extra = {"ExposureUs": f"{exposure:.0f}"}
            if hdr is not None:
                ratio = hdr.gain_ratio
                extra["Gain"] = f"{hdr.planet_gain:.0f}"
                extra["HdrStarGain"] = f"{hdr.star_gain:.0f}"
                extra["Hdr"] = (f"software, gain ratio {ratio:.2f}" if ratio
                                else "software, not merged (planet gain only)")
                if hdr.star_utc_ns is not None:
                    extra["HdrStarCaptureUnixNs"] = str(hdr.star_utc_ns)
            elif frame.hardware_hdr:
                extra["Hdr"] = "hardware"
                extra["Gain"] = "camera-controlled"
            else:
                extra["Gain"] = f"{self._camera.get_gain():.0f}"
            filename = self._write_snapshot(frame, self._next_snap_stem(frame), extra)
        except Exception as e:
            log.error("Snapshot failed: %s", e)
            QMessageBox.warning(self, "Snapshot Error", f"Failed to save snapshot:\n{e}")
            return
        self._status_rec.setText(f"Snap saved: {filename}")

    def _write_snapshot(self, frame: Frame, stem: str, extra_meta: dict[str, str]) -> str:
        """Write one frame to snapshots/ as PNG or TIFF; returns the filename."""
        info = self._camera.get_info()
        snap_dir = self._recording_panel.output_dir / "snapshots"
        snap_dir.mkdir(parents=True, exist_ok=True)
        snap_fmt = self._recording_panel.snap_format

        # No mode= argument: Pillow infers L from uint8 and I;16 from uint16,
        # and Pillow 13 rejects an explicit mode="I;16" outright.
        if frame.bit_depth <= 8:
            img = Image.fromarray(frame.data)
        else:
            img = Image.fromarray(frame.data.astype(np.uint16))

        capture_utc = utc_iso(frame.capture_utc_ns)
        if snap_fmt == "TIFF":
            filename = f"{stem}.tiff"
            # TIFF tag 270 = ImageDescription
            desc_parts = ["Software=Simple Astro Cap", f"BitDepth={frame.bit_depth}",
                          f"CaptureUTC={capture_utc}"]
            if info.bayer_pattern:
                desc_parts.append(f"BayerPattern={info.bayer_pattern}")
            desc_parts += [f"{k}={v}" for k, v in extra_meta.items()]
            from PIL.TiffImagePlugin import ImageFileDirectory_v2
            ifd = ImageFileDirectory_v2()
            ifd[270] = "; ".join(desc_parts)
            img.save(snap_dir / filename, format="TIFF", tiffinfo=ifd)
        else:
            filename = f"{stem}.png"
            meta = PngInfo()
            meta.add_text("Software", "Simple Astro Cap")
            meta.add_text("BitDepth", str(frame.bit_depth))
            if info.bayer_pattern:
                meta.add_text("BayerPattern", info.bayer_pattern)
            meta.add_text("CaptureUTC", capture_utc)
            meta.add_text("CaptureUnixNs", str(frame.capture_utc_ns))
            for k, v in extra_meta.items():
                meta.add_text(k, v)
            img.save(snap_dir / filename, pnginfo=meta)
        return filename

    def _on_toggle_recording(self) -> None:
        if self._recorder is not None:
            self._on_stop_recording()
        else:
            self._on_start_recording()

    def _on_start_recording(self) -> None:
        if (self._recorder is not None or not self._camera.is_connected()
                or not self._harness or not self._harness.is_running()):
            return

        capture_from_ns = time.monotonic_ns()
        fmt = self._recording_panel.format_name
        output_dir = self._recording_panel.output_dir
        max_frames = self._recording_panel.max_frames
        max_time = self._recording_panel.max_time
        info = self._camera.get_info()

        # Derive target FPS: when both frames and time are set, throttle to fit
        target_fps = 0.0
        if max_frames is not None and max_time > 0:
            target_fps = max_frames / max_time

        now = datetime.now()
        date_str = now.strftime("%Y-%m-%d")
        # No colons: exFAT and NTFS capture drives cannot store them.
        timestamp = now.strftime("%Y-%m-%d-%H%M%S")
        seq = self._settings.session_sequence
        stem = f"{timestamp}-{seq:06d}"

        # Recordings are always in native sensor orientation (portrait is a
        # display-only rotation). get_roi() is already the binned output
        # size on every backend.
        roi = self._camera.get_roi()
        frame_w, frame_h = roi.width, roi.height
        bit_depth = self._camera.get_bit_depth()
        common_kw = dict(
            capture_from_ns=capture_from_ns,
            width=frame_w,
            height=frame_h,
            bit_depth=bit_depth,
            camera=info.model,
            telescope=self._lens_edit.text(),
            bayer_pattern=info.bayer_pattern,
            max_frames=max_frames,
            max_duration=max_time,
            target_fps=target_fps,
        )

        sessions_dir = output_dir / "sessions" / date_str

        try:
            if fmt == "SER":
                recorder = SerRecorder()
                path = sessions_dir / f"{stem}.ser"
                path.parent.mkdir(parents=True, exist_ok=True)
                recorder.start(path, **common_kw)
                txt_path = sessions_dir / f"{stem}.txt"
            elif fmt == "MKV":
                recorder = MkvRecorder()
                path = sessions_dir / f"{stem}.mkv"
                path.parent.mkdir(parents=True, exist_ok=True)
                recorder.start(path, **common_kw)
                txt_path = sessions_dir / f"{stem}.txt"
            else:
                recorder = PngRecorder()
                session_dir = sessions_dir / stem
                recorder.start(session_dir, start_sequence=seq, **common_kw)
                txt_path = session_dir / "session.txt"
        except Exception as e:
            log.error("Failed to start recording: %s", e)
            QMessageBox.warning(self, "Recording Error",
                                f"Failed to start {fmt} recording:\n{e}")
            return

        self._recorder = recorder
        self._rec_meta = dict(
            format=fmt,
            txt_path=txt_path,
            start_time=now,
            sequence=seq,
            start_exposure_us=self._camera_panel.get_exposure_us(),
            start_gain=self._camera_panel.gain_spin.value(),
            hdr=self._camera_panel.hdr_check.isChecked(),
            hdr_software=self._soft_hdr is not None,
            star_gain=self._camera_panel.star_gain_spin.value(),
            usb_traffic=(None if self._camera_panel.usb_traffic_spin.isHidden()
                         else self._camera_panel.usb_traffic_spin.value()),
            bit_depth=bit_depth,
            width=frame_w,
            height=frame_h,
            camera=info.model,
            telescope=self._lens_edit.text(),
            bayer_pattern=info.bayer_pattern,
            target_fps=target_fps,
            max_time=max_time,
            max_frames=max_frames,
        )
        self._rec_baseline = dict(
            queue_overflows=self._harness.queue_overflows,
            sdk_dropped=self._camera.sdk_dropped_frames() or 0,
        )
        self._harness.queue_peak_bytes = 0
        self._rec_events = []
        self._harness.add_consumer(recorder, queued=True)
        self._recording_panel.set_recording(True)
        self._camera_panel.set_recording(True)
        self._status_rec.setText("REC")
        log.info("Recording started: %s %s (frames=%s time=%s fps=%.1f)",
                 fmt, stem, max_frames or "unlimited",
                 f"{max_time:.0f}s" if max_time > 0 else "unlimited", target_fps)

    def _on_stop_recording(self) -> None:
        self._finish_recording()

    def _finish_recording(self, reason: str = "") -> None:
        """Drain/finalize in the background; never wait for disk I/O in Qt."""
        if self._recorder is None or self._finish_thread is not None:
            return
        # Snapshot losses at the stop request: overflow while flushing the
        # queue below belongs to frames after the recording ended.
        self._finish_losses = self._loss_counters()
        recorder, harness = self._recorder, self._harness
        recorder.request_stop(reason)
        if harness:
            harness.remove_consumer(recorder)
        self._finish_started = time.monotonic()
        self._status_rec.setText("Stopping recording…")
        self._recording_panel.record_btn.setEnabled(False)

        def finish() -> None:
            try:
                if harness and recorder.is_recording():
                    undelivered = harness.drain(timeout=_RECORD_DRAIN_TIMEOUT_S)
                    if undelivered:
                        self._finish_losses["queue_overflows"] += undelivered
                        recorder.cancel_pending_io()
                        recorder.report_error(TimeoutError(
                            f"Recording flush timed out: nothing written for "
                            f"{_RECORD_DRAIN_TIMEOUT_S:.0f} s with {undelivered} frames pending"))
                # Always take the recorder's lock, including when auto-stop
                # set is_recording=False but is still finalizing the file.
                recorder.stop()
            except Exception as exc:
                recorder.report_error(exc)

        self._finish_thread = threading.Thread(target=finish, name="recording-finish", daemon=True)
        self._finish_thread.start()
        self._finish_timer.start()

    def _poll_recording_finish(self) -> None:
        if self._finish_thread is None:
            return
        if self._finish_thread.is_alive():
            pending = self._harness.pending_frames() if self._harness else 0
            if pending:
                self._status_rec.setText(f"Stopping recording: {pending} frames still to write…")
            elif time.monotonic() - self._finish_started >= 10:
                self._status_rec.setText("Still stopping recording; waiting for disk/encoder…")
            return
        self._finish_timer.stop()
        self._finish_thread.join()
        self._finish_thread = None
        losses = self._finish_losses
        written = self._recorder.frames_written()
        fps = self._recorder.actual_fps
        offered = self._recorder.frames_offered
        dropped = self._recorder.frames_dropped
        stop_reason = self._recorder.stop_reason
        rec_error = self._recorder.error

        # Advance session sequence: PNG uses one per frame, SER/MKV use one per session
        is_png = isinstance(self._recorder, PngRecorder)
        if is_png:
            self._settings.session_sequence = self._recorder.end_sequence
        else:
            self._settings.session_sequence += 1
        save_settings(self._settings)

        # Write session summary txt
        self._write_session_txt(written, fps, is_png, offered, dropped, losses, rec_error)

        self._rec_meta = None
        self._recorder = None
        self._recording_panel.set_recording(False)
        self._recording_panel.record_btn.setEnabled(True)
        self._camera_panel.set_recording(False)
        # Queue overflows also show up as sequence gaps at the recorder.
        lost = max(dropped, losses["queue_overflows"]) + (losses["sdk_dropped"] or 0)
        drop_msg = f", {lost} LOST" if lost > 0 else ""
        reason_msg = {
            "frame_limit": "Frame limit reached. ",
            "time_limit": "Time limit reached. ",
            "disk_low": "STOPPED: disk nearly full. ",
            "error": "STOPPED ON ERROR. ",
        }.get(stop_reason, "")
        outcome = "Processed" if rec_error else "Saved"
        self._status_rec.setText(f"{reason_msg}{outcome} {written} frames ({fps:.1f} fps{drop_msg})")
        log.info("Recording finished: %d frames, %.1f fps, %d lost, reason=%s",
                 written, fps, lost, stop_reason or "manual")
        if stop_reason in ("error", "disk_low"):
            detail = (f"Recording failed: {rec_error}" if rec_error
                      else "Free disk space fell below the safety margin.")
            QMessageBox.critical(
                self, "Recording Stopped",
                f"Recording stopped after {written} frames.\n\n{detail}")
        if self._close_pending:
            self.close()
        elif self._disconnect_pending:
            self._on_disconnect()

    def _loss_counters(self) -> dict[str, int | None]:
        """Frame losses since recording started, by where they happened."""
        base = self._rec_baseline
        try:
            sdk = self._camera.sdk_dropped_frames() if self._camera.is_connected() else None
        except Exception:
            # Stopping a recording starts here; a camera that has just failed
            # must not be able to make the recording unstoppable.
            log.debug("SDK drop counter read failed", exc_info=True)
            sdk = None
        overflows = self._harness.queue_overflows if self._harness else base.get("queue_overflows", 0)
        return dict(
            sdk_dropped=None if sdk is None else max(0, sdk - base.get("sdk_dropped", 0)),
            queue_overflows=overflows - base.get("queue_overflows", 0),
        )

    def _recording_losses(self) -> int:
        """Total frames lost so far in the current recording (status bar)."""
        c = self._loss_counters()
        # Queue overflows also show up as sequence gaps at the recorder.
        return (c["sdk_dropped"] or 0) + max(c["queue_overflows"], self._recorder.frames_dropped)

    def _on_harness_error(self) -> None:
        """Capture thread died or would not stop: surface it, end recording."""
        err = self._harness.error
        log.error("Capture pipeline failed: %s", err)
        if self._recorder is not None:
            if err is not None:
                # Cut short by the failure: must not end up as "Saved N frames".
                self._recorder.report_error(err)
            self._finish_recording()
        self._status_rec.setText(f"CAPTURE FAILED: {err}")
        self._harness.error = None  # report once
        QMessageBox.critical(self, "Capture Failed",
                             f"The camera capture thread stopped:\n{err}\n\n"
                             "Disconnect and reconnect the camera.")

    def _write_session_txt(self, frames: int, actual_fps: float,
                           is_png: bool, offered: int, dropped: int,
                           losses: dict[str, int | None],
                           error: BaseException | None) -> None:
        """Write a session summary text file."""
        meta = self._rec_meta
        if meta is None:
            return
        txt_path: Path = meta["txt_path"]
        end_time = datetime.now()
        end_exposure_us = self._camera_panel.get_exposure_us()
        native_hdr = meta["hdr"] and not meta["hdr_software"]
        start_gain = "camera-controlled" if native_hdr else f"{meta['start_gain']:.0f}"
        end_gain = ("camera-controlled" if native_hdr
                    else f"{self._camera_panel.gain_spin.value():.0f}")
        seq = meta["sequence"]

        lines = [
            f"format: {meta['format']}",
            f"start_time: {meta['start_time'].strftime('%Y-%m-%d %H:%M:%S')}",
            f"end_time: {end_time.strftime('%Y-%m-%d %H:%M:%S')}",
        ]
        recorder = self._recorder
        if recorder is not None:
            lines.append(f"stop_reason: {recorder.stop_reason or 'manual'}")
            if recorder.first_frame_utc_ns:
                # start_time/end_time are when Record and Stop were handled;
                # these are the capture times of the frames actually in the file.
                lines += [f"first_frame_utc: {utc_iso(recorder.first_frame_utc_ns)}",
                          f"last_frame_utc: {utc_iso(recorder.last_frame_utc_ns)}"]
        if is_png:
            end_seq = seq + frames
            lines.append(f"sequence_range: {seq:06d}-{end_seq - 1:06d}")
        else:
            lines.append(f"sequence: {seq:06d}")
        elapsed = (end_time - meta["start_time"]).total_seconds()
        skipped = offered - frames
        lines += [
            f"frames_written: {frames}",
            f"frames_offered: {offered}",
            # Where frames were lost: inside the SDK/camera (only if the SDK
            # reports it — invisible to the sequence check), and on the host
            # between SDK and file (sequence gaps; includes queue overflows,
            # i.e. the disk not keeping up).
            "frames_lost_sdk: " + ("n/a" if losses["sdk_dropped"] is None else str(losses["sdk_dropped"])),
            f"frames_lost_host: {dropped}",
            f"frames_lost_queue_overflow: {losses['queue_overflows']}",
            f"frames_skipped: {skipped}",
            f"duration_s: {elapsed:.1f}",
            f"actual_fps: {actual_fps:.2f}",
        ]
        if meta["target_fps"] > 0:
            lines.append(f"target_fps: {meta['target_fps']:.2f}")
        if meta["max_frames"] is not None:
            lines.append(f"max_frames: {meta['max_frames']}")
        if meta["max_time"] > 0:
            lines.append(f"max_time_s: {meta['max_time']:.0f}")
        lines += [
            f"start_exposure_us: {meta['start_exposure_us']:.0f}",
            f"end_exposure_us: {end_exposure_us:.0f}",
            f"start_gain: {start_gain}",
            f"end_gain: {end_gain}",
            *([f"usb_traffic: {meta['usb_traffic']:.0f}"] if meta.get("usb_traffic") is not None else []),
            f"bit_depth: {meta['bit_depth']}",
            f"resolution: {meta['width']}x{meta['height']}",
            f"camera: {meta['camera']}",
            f"telescope: {meta['telescope']}",
        ]
        if meta.get("bayer_pattern"):
            lines.append(f"bayer_pattern: {meta['bayer_pattern']}")
        if meta.get("hdr_software"):
            lines += self._soft_hdr_session_lines()
        elif meta.get("hdr"):
            lines.append("hdr: hardware")
        if meta["format"] == "MKV" and isinstance(self._recorder, MkvRecorder):
            lines.append(f"frame_timestamps: {self._recorder.timestamps_path.name}")
        lines.append("timestamps: host time when the SDK returned each frame "
                     "(readout complete, not exposure midpoint)")
        if self._camera_panel.auto_exposure_check.isChecked() or self._soft_auto is not None:
            lines.append("auto_exposure: on (per-frame exposure not recorded)")
        if self._camera_panel.auto_gain_check.isChecked():
            lines.append("auto_gain: on (per-frame gain not recorded)")
        if error is not None:
            lines.append(f"error: {error}")
        lines += [f"change: {e}" for e in self._rec_events]
        try:
            txt_path.write_text("\n".join(lines) + "\n")
        except Exception as e:
            log.warning("Failed to write session txt: %s", e)

    def _soft_hdr_session_lines(self) -> list[str]:
        """What a software HDR recording is made of, for its session file."""
        recorder = self._recorder
        assert recorder is not None and self._rec_meta is not None
        ratio = recorder.hdr_gain_ratio
        return [
            "hdr: software (timestamps and units follow the planet frame, "
            "unmerged frames use planet gain alone)",
            f"hdr_star_gain: {self._rec_meta['star_gain']:.0f}",
            "hdr_gain_ratio: " + (f"{ratio:.2f}" if ratio else "not measured"),
            f"hdr_frames_merged: {recorder.hdr_frames_merged} of {recorder.frames_written()}",
        ]

    # --- Settings ---

    def _apply_settings(self, s: AppSettings) -> None:
        """Apply saved settings to UI widgets (before any camera connection)."""
        self._camera_panel.display_exposure_us(s.exposure_us)

        self._camera_panel.gain_spin.blockSignals(True)
        self._camera_panel.gain_spin.setValue(s.gain)
        self._camera_panel.gain_spin.blockSignals(False)

        self._camera_panel.star_gain_spin.blockSignals(True)
        self._camera_panel.star_gain_spin.setValue(s.star_gain)
        self._camera_panel.star_gain_spin.blockSignals(False)

        self._camera_panel.offset_spin.blockSignals(True)
        self._camera_panel.offset_spin.setValue(s.offset)
        self._camera_panel.offset_spin.blockSignals(False)

        # Bit depth
        idx = self._camera_panel.bit_depth_combo.findText(str(s.bit_depth))
        if idx >= 0:
            self._camera_panel.bit_depth_combo.setCurrentIndex(idx)

        # Recording panel
        self._recording_panel.output_dir_edit.setText(s.output_dir)
        idx = self._recording_panel.format_combo.findText(s.format_name)
        if idx >= 0:
            self._recording_panel.format_combo.setCurrentIndex(idx)
        idx = self._recording_panel.snap_format_combo.findText(s.snap_format)
        if idx >= 0:
            self._recording_panel.snap_format_combo.setCurrentIndex(idx)

        # Battery saver
        self._recording_panel.battery_saver_check.setChecked(s.battery_saver)

        # Lens
        self._lens_edit.setText(s.lens_description)

        # Sidebar width
        total = self.width() or 1024
        sidebar_w = max(150, min(s.sidebar_width, total - 400))
        self._splitter.setSizes([total - sidebar_w, sidebar_w])

    def _gather_settings(self) -> AppSettings:
        """Collect current UI state into an AppSettings."""
        return AppSettings(
            exposure_us=self._camera_panel.get_exposure_us(),
            gain=self._camera_panel.gain_spin.value(),
            offset=self._camera_panel.offset_spin.value(),
            bit_depth=self._camera_panel.selected_bit_depth,
            output_dir=self._recording_panel.output_dir_edit.text(),
            format_name=self._recording_panel.format_name,
            snap_format=self._recording_panel.snap_format,
            battery_saver=self._recording_panel.battery_saver_check.isChecked(),
            lens_description=self._lens_edit.text(),
            sidebar_width=self._splitter.sizes()[1] if len(self._splitter.sizes()) > 1 else 250,
            snap_sequence=self._settings.snap_sequence,
            record_queue_mb=self._settings.record_queue_mb,
            session_sequence=self._settings.session_sequence,
            hdr=self._settings.hdr,
            star_gain=self._camera_panel.star_gain_spin.value(),
            usb_traffic=dict(self._settings.usb_traffic),
            asi678mm_usb_mode=self._settings.asi678mm_usb_mode,
        )

    # --- Cleanup ---

    def _confirm_force_quit(self, problem: str) -> bool:
        """Ask before closing with a thread that cannot be stopped cleanly."""
        answer = QMessageBox.question(
            self, "Quit Anyway?", f"{problem}\n\nQuit anyway?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No)
        return answer == QMessageBox.StandardButton.Yes

    def closeEvent(self, event: object) -> None:
        if self._recorder is not None:
            # First request: finish the file, then close. A second one while
            # that is still going means the user has stopped waiting; a disk
            # or encoder that never answers must not keep the window open.
            if (self._close_pending and self._finish_thread is not None
                    and self._confirm_force_quit(
                        "The recording is still being written and has not finished. "
                        "Quitting now leaves the file incomplete.")):
                self._recorder.cancel_pending_io()
                self.force_quit = True
                save_settings(self._gather_settings())
                super().closeEvent(event)
                return
            self._close_pending = True
            self._finish_recording()
            event.ignore()
            return
        save_settings(self._gather_settings())
        if self._harness and not self._harness.stop():
            # The capture thread is inside an SDK call that is not returning
            # (typically a camera unplugged mid-transfer). It cannot be
            # stopped, and the camera cannot be closed underneath it.
            if not self._confirm_force_quit(
                    "The camera is not responding, so capture could not be stopped."):
                self._status_rec.setText("Capture is still stopping; close deferred")
                event.ignore()
                return
            self.force_quit = True
            super().closeEvent(event)
            return
        if self._camera.is_connected():
            try:
                self._camera.disconnect()
            except Exception as e:
                log.error("Camera disconnect failed on close: %s", e)
        super().closeEvent(event)
