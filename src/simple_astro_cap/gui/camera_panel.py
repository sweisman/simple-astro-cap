"""Camera options sidebar panel with keyboard navigation."""

from __future__ import annotations

from dataclasses import dataclass

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QFont
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDoubleSpinBox,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QRadioButton,
    QWidget,
)

from simple_astro_cap.camera.abc import CameraInfo, Param, ParamRange
from simple_astro_cap.gui.reason import ReasonLabel
from simple_astro_cap.util.units import ExposureUnit


_GAIN_UNKNOWN_MAX = 100000  # gain fields' upper limit before a camera gives its own


@dataclass
class _Field:
    """A navigable field in the panel."""

    name: str
    label: QLabel | None  # row label (None for checkbox-only rows)
    widget: QWidget  # the interactive widget
    pre_connect: bool = False  # only visible before connect


class CameraPanel(QGroupBox):
    """Camera settings panel for the sidebar."""

    # Signals
    camera_selected = Signal(str)  # camera_id
    refresh_requested = Signal()
    connect_requested = Signal()
    disconnect_requested = Signal()
    zoom_changed = Signal(object)  # float | None (None = fit)
    bin_changed = Signal(int)
    orientation_changed = Signal(bool)  # True = portrait
    exposure_changed = Signal(float)  # microseconds
    auto_exposure_toggled = Signal(bool)
    soft_auto_exposure_toggled = Signal(bool)
    gain_changed = Signal(float)
    auto_gain_toggled = Signal(bool)
    offset_changed = Signal(float)
    hdr_toggled = Signal(bool)  # the sensor's HDR mode, or software HDR without one
    star_gain_changed = Signal(float)  # software HDR's second gain
    usb_traffic_changed = Signal(float)

    def __init__(self, parent: QWidget | None = None):
        super().__init__("Camera", parent)
        self._fields: list[_Field] = []
        self._why: dict[str, ReasonLabel] = {}  # field name -> the line under it
        self._focus_idx: int = -1
        self._connected = False
        self._soft_auto_status = ""
        self._build_ui()
        self._connect_signals()

    def _build_ui(self) -> None:
        layout = QFormLayout(self)
        self._form = layout
        layout.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.ExpandingFieldsGrow)
        layout.setContentsMargins(4, 4, 4, 4)
        layout.setSpacing(2)

        # Helper to add a row and register it as a navigable field
        def add_field(name: str, label_text: str, widget: QWidget,
                      pre_connect: bool = False) -> QLabel | None:
            if label_text:
                lbl = QLabel(label_text)
                layout.addRow(lbl, widget)
            else:
                lbl = None
                layout.addRow("", widget)
            self._fields.append(_Field(name, lbl, widget, pre_connect))
            self._why[name] = ReasonLabel(layout)
            return lbl

        # --- Pre-connect settings ---

        cam_widget = QWidget()
        cam_layout = QHBoxLayout(cam_widget)
        cam_layout.setContentsMargins(0, 0, 0, 0)
        cam_layout.setSpacing(4)
        self.camera_combo = QComboBox()
        self.camera_combo.setToolTip("Select camera")
        self.refresh_btn = QPushButton("↻")
        self.refresh_btn.setFixedWidth(28)
        self.refresh_btn.setToolTip("Rescan for cameras")
        cam_layout.addWidget(self.camera_combo, 1)
        cam_layout.addWidget(self.refresh_btn)
        add_field("camera", "Camera:", cam_widget, pre_connect=True)
        self._camera_ids: list[str] = []
        self._has_placeholder: bool = False

        # Status + Connect button on one row
        status_widget = QWidget()
        status_layout = QHBoxLayout(status_widget)
        status_layout.setContentsMargins(0, 0, 0, 0)
        status_layout.setSpacing(4)
        self.status_label = QLabel("Disconnected")
        self.status_label.setStyleSheet("color: #cc4444; font-style: italic;")
        self.connect_btn = QPushButton("Connect")
        self.connect_btn.setEnabled(False)
        status_layout.addWidget(self.status_label)
        status_layout.addStretch()
        status_layout.addWidget(self.connect_btn)
        layout.addRow(status_widget)

        self.bit_depth_combo = QComboBox()
        self.bit_depth_combo.addItems(["8", "16"])
        self.bit_depth_combo.setCurrentIndex(0)
        self.bit_depth_combo.setEnabled(False)
        add_field("bit_depth", "Bit depth:", self.bit_depth_combo, pre_connect=True)

        self.resolution_combo = QComboBox()
        self.resolution_combo.setToolTip("Capture resolution (centered on sensor)")
        self.resolution_combo.addItem("Full (default)", None)
        self.resolution_combo.setEnabled(False)
        add_field("resolution", "Resolution:", self.resolution_combo, pre_connect=True)

        # --- Post-connect settings (disabled until connected) ---

        self.zoom_combo = QComboBox()
        self.zoom_combo.addItem("Fit", None)
        self.zoom_combo.setEnabled(False)
        self.zoom_combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToContents)
        add_field("zoom", "Zoom:", self.zoom_combo)

        self.bin_combo = QComboBox()
        self.bin_combo.setEnabled(False)
        self.bin_combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToContents)
        add_field("binning", "Binning:", self.bin_combo)

        orientation_widget = QWidget()
        orientation_layout = QHBoxLayout(orientation_widget)
        orientation_layout.setContentsMargins(0, 0, 0, 0)
        self.landscape_radio = QRadioButton("Landscape")
        self.portrait_radio = QRadioButton("Portrait")
        self.landscape_radio.setChecked(True)
        self.landscape_radio.setEnabled(False)
        self.portrait_radio.setEnabled(False)
        orientation_layout.addWidget(self.landscape_radio)
        orientation_layout.addWidget(self.portrait_radio)
        add_field("orientation", "Orientation:", orientation_widget)

        # Exposure
        self.exposure_spin = QDoubleSpinBox()
        self.exposure_spin.setDecimals(0)
        self.exposure_spin.setRange(0, 999)  # ms default range
        self.exposure_spin.setValue(5)
        self.exposure_spin.setKeyboardTracking(False)
        self.exposure_spin.setEnabled(False)

        self.exposure_unit_combo = QComboBox()
        for unit in ExposureUnit:
            self.exposure_unit_combo.addItem(unit.label, unit)
        self.exposure_unit_combo.setCurrentIndex(1)  # default ms
        self.exposure_unit_combo.setEnabled(False)

        exp_widget = QWidget()
        exp_layout = QFormLayout(exp_widget)
        exp_layout.setContentsMargins(0, 0, 0, 0)
        exp_layout.addRow(self.exposure_spin, self.exposure_unit_combo)
        add_field("exposure", "Exposure:", exp_widget)

        self.auto_exposure_check = QCheckBox("Auto-exposure (hardware)")
        self.auto_exposure_check.setEnabled(False)
        self.auto_exposure_check.setToolTip("Not supported by this camera")
        add_field("auto_exposure", "", self.auto_exposure_check)

        self.soft_auto_exposure_check = QCheckBox("Auto-exposure (software)")
        self.soft_auto_exposure_check.setEnabled(False)
        self.soft_auto_exposure_check.setToolTip("Software auto-exposure based on frame brightness")
        add_field("soft_auto_exposure", "", self.soft_auto_exposure_check)

        self.gain_spin = QDoubleSpinBox()
        self.gain_spin.setDecimals(0)
        # Wide until a camera gives its range on connect: a saved gain above
        # 100 (a QHY goes to 230) must survive being restored at startup.
        self.gain_spin.setRange(0, _GAIN_UNKNOWN_MAX)
        self.gain_spin.setValue(50)
        self.gain_spin.setKeyboardTracking(False)
        self.gain_spin.setEnabled(False)
        add_field("gain", "Gain:", self.gain_spin)

        self.auto_gain_check = QCheckBox("Auto-gain")
        self.auto_gain_check.setEnabled(False)
        self.auto_gain_check.setToolTip("Not supported by this camera")
        add_field("auto_gain", "", self.auto_gain_check)

        # HDR applies to the view, recordings and snaps alike. On a camera
        # with a sensor HDR mode it is that mode; on any other it is done in
        # software, alternating between Gain and Star gain and merging the
        # frames. The row is shown once a camera is chosen, and enabled only
        # when connected in 16-bit mode.
        self.hdr_check = QCheckBox("HDR")
        self.hdr_check.setEnabled(False)
        self.hdr_check.setVisible(False)
        self._hdr_available = False
        self._hdr_native = False
        self._recording = False
        self._auto_exposure_supported = False
        self._auto_gain_supported = False
        add_field("hdr", "", self.hdr_check)

        self.star_gain_spin = QDoubleSpinBox()
        self.star_gain_spin.setDecimals(0)
        self.star_gain_spin.setRange(0, _GAIN_UNKNOWN_MAX)
        self.star_gain_spin.setValue(0)
        self.star_gain_spin.setKeyboardTracking(False)
        self.star_gain_spin.setEnabled(False)
        self.star_gain_spin.setToolTip(
            "Software HDR: the gain for the faint half of each frame (Gain is the bright half)")
        add_field("star_gain", "Star gain:", self.star_gain_spin)
        layout.setRowVisible(self.star_gain_spin, False)

        self.offset_spin = QDoubleSpinBox()
        self.offset_spin.setDecimals(0)
        self.offset_spin.setRange(0, 255)
        self.offset_spin.setValue(10)
        self.offset_spin.setKeyboardTracking(False)
        self.offset_spin.setEnabled(False)
        self.offset_spin.setToolTip("ADC offset (black level)")
        add_field("offset", "Offset:", self.offset_spin)

        # The camera's USB rate control. Its name, range and direction are the
        # camera's own (set_usb_traffic), so the row shows only once connected.
        self.usb_traffic_spin = QDoubleSpinBox()
        self.usb_traffic_spin.setDecimals(0)
        self.usb_traffic_spin.setKeyboardTracking(False)
        self.usb_traffic_spin.setEnabled(False)
        add_field("usb_traffic", "USB traffic:", self.usb_traffic_spin)
        layout.setRowVisible(self.usb_traffic_spin, False)

        # Disable all labels except camera/status initially
        self._set_preconnect_labels_enabled(False)
        self._set_postconnect_labels_enabled(False)


    def _set_preconnect_labels_enabled(self, enabled: bool) -> None:
        """Enable/disable labels for pre-connect fields (bit depth, resolution, connect)."""
        for f in self._fields:
            if f.name in ("camera",):
                continue  # camera label always enabled
            if f.pre_connect or f.name == "connect":
                if f.label is not None:
                    f.label.setEnabled(enabled)

    def _set_postconnect_labels_enabled(self, enabled: bool) -> None:
        """Enable/disable labels for post-connect fields."""
        for f in self._fields:
            if f.name in ("camera",):
                continue
            if not f.pre_connect and f.name != "connect":
                if f.label is not None:
                    f.label.setEnabled(enabled)

    def _connect_signals(self) -> None:
        self.connect_btn.clicked.connect(self._on_connect_btn)
        self.refresh_btn.clicked.connect(self.refresh_requested.emit)
        self.camera_combo.currentIndexChanged.connect(self._on_camera_combo_changed)
        self.zoom_combo.currentIndexChanged.connect(
            lambda i: self.zoom_changed.emit(self.zoom_combo.currentData())
        )
        self.bin_combo.currentIndexChanged.connect(
            lambda i: self.bin_changed.emit(self.bin_combo.currentData()) if self.bin_combo.currentData() is not None else None
        )
        self.portrait_radio.toggled.connect(self.orientation_changed.emit)
        self.exposure_spin.valueChanged.connect(self._on_exposure_changed)
        self.exposure_unit_combo.currentIndexChanged.connect(self._on_exposure_changed)
        self.auto_exposure_check.toggled.connect(self._on_auto_exposure_toggled)
        self.soft_auto_exposure_check.toggled.connect(self._on_soft_auto_exposure_toggled)
        self.gain_spin.valueChanged.connect(lambda v: self.gain_changed.emit(v))
        self.auto_gain_check.toggled.connect(self._on_auto_gain_toggled)
        self.offset_spin.valueChanged.connect(lambda v: self.offset_changed.emit(v))
        self.hdr_check.toggled.connect(self._on_hdr_toggled)
        self.star_gain_spin.valueChanged.connect(lambda v: self.star_gain_changed.emit(v))
        self.usb_traffic_spin.valueChanged.connect(lambda v: self.usb_traffic_changed.emit(v))
        for sig in (self.bit_depth_combo.currentIndexChanged, self.bin_combo.currentIndexChanged,
                    self.auto_exposure_check.toggled, self.auto_gain_check.toggled):
            sig.connect(lambda _v: self._update_hdr_enabled())

    # --- Keyboard navigation ---

    def _is_field_navigable(self, field: _Field) -> bool:
        """Can this field be focused right now?"""
        if field.pre_connect and self._connected:
            return False
        if not field.widget.isEnabled() or field.widget.isHidden():
            return False
        return True

    def focus_field(self, name: str) -> None:
        """Jump focus to a named field."""
        for i, f in enumerate(self._fields):
            if f.name == name and self._is_field_navigable(f):
                self._set_focus(i)
                return

    def focus_next(self) -> None:
        """Move focus to next navigable field."""
        start = self._focus_idx + 1 if self._focus_idx >= 0 else 0
        for i in range(start, len(self._fields)):
            if self._is_field_navigable(self._fields[i]):
                self._set_focus(i)
                return

    def focus_prev(self) -> None:
        """Move focus to previous navigable field."""
        start = self._focus_idx - 1 if self._focus_idx >= 0 else len(self._fields) - 1
        for i in range(start, -1, -1):
            if self._is_field_navigable(self._fields[i]):
                self._set_focus(i)
                return

    def adjust_left(self) -> None:
        """Adjust current focused field to the left (decrease/previous)."""
        if self._focus_idx < 0:
            return
        field = self._fields[self._focus_idx]
        if not self._is_field_navigable(field):
            return  # locked since it was focused (e.g. binning while recording)
        w = field.widget

        if field.name == "exposure":
            if not self.auto_exposure_check.isChecked():
                self._adjust_exposure(-1)
        elif field.name == "gain":
            if not self.auto_gain_check.isChecked():
                self.gain_spin.setValue(self.gain_spin.value() - self.gain_spin.singleStep())
        elif field.name == "connect":
            self.connect_btn.click()
        elif isinstance(w, QComboBox):
            if w.currentIndex() > 0:
                w.setCurrentIndex(w.currentIndex() - 1)
        elif isinstance(w, QDoubleSpinBox):
            w.setValue(w.value() - w.singleStep())
        elif isinstance(w, QCheckBox):
            w.setChecked(not w.isChecked())

    def adjust_right(self) -> None:
        """Adjust current focused field to the right (increase/next)."""
        if self._focus_idx < 0:
            return
        field = self._fields[self._focus_idx]
        if not self._is_field_navigable(field):
            return  # locked since it was focused (e.g. binning while recording)
        w = field.widget

        if field.name == "exposure":
            if not self.auto_exposure_check.isChecked():
                self._adjust_exposure(1)
        elif field.name == "gain":
            if not self.auto_gain_check.isChecked():
                self.gain_spin.setValue(self.gain_spin.value() + self.gain_spin.singleStep())
        elif field.name == "connect":
            self.connect_btn.click()
        elif isinstance(w, QComboBox):
            if w.currentIndex() < w.count() - 1:
                w.setCurrentIndex(w.currentIndex() + 1)
        elif isinstance(w, QDoubleSpinBox):
            w.setValue(w.value() + w.singleStep())
        elif isinstance(w, QCheckBox):
            w.setChecked(not w.isChecked())

    def _adjust_exposure(self, direction: int) -> None:
        """Smart exposure stepping with automatic unit switching.

        us mode:  ±10us.  At >=1000us going up → switch to ms.
        ms mode:  ±0.25ms (1–10ms), ±1ms (10ms+).
                  At <1ms going down → switch to us at 990us.
                  At >=1000ms going up → switch to s.
        s mode:   ±0.25s. At <1s going down → switch to ms at 990ms.
        """
        unit: ExposureUnit = self.exposure_unit_combo.currentData()
        val = self.exposure_spin.value()

        if unit == ExposureUnit.MICROSECONDS:
            new_val = val + direction * 10
            if direction > 0 and new_val >= 1000:
                # Switch to ms
                self._set_exposure_unit(ExposureUnit.MILLISECONDS, 1.0)
                return
            if new_val < 10:
                new_val = 10
            self.exposure_spin.setValue(new_val)

        elif unit == ExposureUnit.MILLISECONDS:
            step = 0.25 if val < 10 else 1.0
            new_val = val + direction * step
            if direction < 0 and new_val < 1:
                # Switch to us
                self._set_exposure_unit(ExposureUnit.MICROSECONDS, 990.0)
                return
            if direction > 0 and new_val >= 1000:
                # Switch to s
                self._set_exposure_unit(ExposureUnit.SECONDS, 1.0)
                return
            self.exposure_spin.setValue(new_val)

        elif unit == ExposureUnit.SECONDS:
            new_val = val + direction * 0.25
            if direction < 0 and new_val < 1:
                # Switch to ms
                self._set_exposure_unit(ExposureUnit.MILLISECONDS, 990.0)
                return
            self.exposure_spin.setValue(new_val)

    def _set_exposure_unit(self, unit: ExposureUnit, display_val: float, *, emit: bool = True) -> None:
        """Switch exposure unit and set value, suppressing double-fire."""
        self.exposure_spin.blockSignals(True)
        self.exposure_unit_combo.blockSignals(True)

        # Find the combo index for this unit
        for i in range(self.exposure_unit_combo.count()):
            if self.exposure_unit_combo.itemData(i) == unit:
                self.exposure_unit_combo.setCurrentIndex(i)
                break

        self.format_exposure_spin(unit)
        self.exposure_spin.setValue(display_val)

        self.exposure_spin.blockSignals(False)
        self.exposure_unit_combo.blockSignals(False)

        if emit:
            self.exposure_changed.emit(unit.to_us(display_val))

    def format_exposure_spin(self, unit: ExposureUnit) -> None:
        """Decimals and range for a unit. The range reaches 0 at the bottom
        so _on_exposure_changed can detect it and switch unit."""
        if unit == ExposureUnit.MICROSECONDS:
            self.exposure_spin.setDecimals(0)
            self.exposure_spin.setRange(0, 1000)
        elif unit == ExposureUnit.MILLISECONDS:
            self.exposure_spin.setDecimals(2)
            self.exposure_spin.setRange(0, 1000)
        elif unit == ExposureUnit.SECONDS:
            self.exposure_spin.setDecimals(2)
            self.exposure_spin.setRange(0, 60000000)

    def _set_focus(self, idx: int) -> None:
        """Set focus to field at index, updating label styling."""
        # Unbold previous
        if 0 <= self._focus_idx < len(self._fields):
            old = self._fields[self._focus_idx]
            self._set_label_bold(old, False)

        self._focus_idx = idx
        field = self._fields[idx]

        # Bold current
        self._set_label_bold(field, True)

        # Scroll the field into view
        self.ensureWidgetVisible(field.widget)

        # Give Qt focus to the interactive widget
        if field.name == "exposure":
            self.exposure_spin.setFocus()
        elif isinstance(field.widget, (QComboBox, QDoubleSpinBox, QCheckBox)):
            field.widget.setFocus()
        elif isinstance(field.widget, QPushButton):
            field.widget.setFocus()

    @staticmethod
    def _set_label_bold(field: _Field, bold: bool) -> None:
        """Bold or unbold the field's label (or the checkbox text)."""
        if field.label is not None:
            font = field.label.font()
            font.setBold(bold)
            field.label.setFont(font)
        elif isinstance(field.widget, QCheckBox):
            font = field.widget.font()
            font.setBold(bold)
            field.widget.setFont(font)

    def ensureWidgetVisible(self, widget: QWidget) -> None:
        """Scroll parent scroll area to make widget visible."""
        # Walk up to find QScrollArea
        parent = self.parent()
        while parent is not None:
            from PySide6.QtWidgets import QScrollArea
            if isinstance(parent, QScrollArea):
                parent.ensureWidgetVisible(widget, 50, 50)
                return
            parent = parent.parent()

    # --- Signal handlers ---

    def _on_auto_exposure_toggled(self, checked: bool) -> None:
        if checked:
            # Mutual exclusion: disable software auto
            self.soft_auto_exposure_check.blockSignals(True)
            self.soft_auto_exposure_check.setChecked(False)
            self.soft_auto_exposure_check.blockSignals(False)
        self.exposure_spin.setEnabled(not checked and not self.soft_auto_exposure_check.isChecked())
        self.exposure_unit_combo.setEnabled(not checked and not self.soft_auto_exposure_check.isChecked())
        self._show_reasons()
        self.auto_exposure_toggled.emit(checked)

    def _on_soft_auto_exposure_toggled(self, checked: bool) -> None:
        if checked:
            # Let the hardware toggle reach the camera before the software
            # controller starts issuing manual exposure commands.
            self.auto_exposure_check.setChecked(False)
        self.exposure_spin.setEnabled(not checked and not self.auto_exposure_check.isChecked())
        self.exposure_unit_combo.setEnabled(not checked and not self.auto_exposure_check.isChecked())
        self._show_reasons()
        self.soft_auto_exposure_toggled.emit(checked)

    def _on_auto_gain_toggled(self, checked: bool) -> None:
        self.gain_spin.setEnabled(not checked)
        self._show_reasons()
        self.auto_gain_toggled.emit(checked)

    def _on_hdr_toggled(self, checked: bool) -> None:
        if checked:
            # HDR is a dual-gain readout: hardware auto gain/exposure would
            # fight it, and binning is a different readout mode.
            self.auto_exposure_check.setChecked(False)
            self.auto_gain_check.setChecked(False)
            if not self._hdr_native:
                # Software HDR tells its two gains apart by how the frames
                # look; an exposure that keeps moving would undo that.
                self.soft_auto_exposure_check.setChecked(False)
        self._apply_hdr_locks()
        self.hdr_toggled.emit(checked)

    @property
    def hdr_is_software(self) -> bool:
        """The HDR checkbox means software HDR (the camera has no HDR mode)."""
        return self._hdr_available and not self._hdr_native

    def _apply_hdr_locks(self) -> None:
        """Disable options that conflict with HDR while it is on."""
        hdr_on = self.hdr_check.isChecked()
        native_on = hdr_on and self._hdr_native
        software_on = hdr_on and not self._hdr_native
        usable = self._connected and not self._recording
        self.bin_combo.setEnabled(usable and not hdr_on)
        self.auto_exposure_check.setEnabled(usable and self._auto_exposure_supported and not hdr_on)
        self.auto_gain_check.setEnabled(usable and self._auto_gain_supported and not hdr_on)
        self.soft_auto_exposure_check.setEnabled(usable and not software_on)

        # QHY: "In Linearity HDR mode, the Gain and Offset values are set by
        # default and do not need to be adjusted. Any Gain and Offset settings
        # in the software will have no effect." Grey them out rather than let
        # them look live while the camera ignores them. In software HDR, Gain
        # stays live: it is the planet gain.
        # Auto-gain also owns gain_spin (_on_auto_gain_toggled), so honour it
        # here too or turning HDR off would re-enable gain under auto-gain.
        # Gain stays adjustable while recording (as exposure does); changes
        # are logged to the session .txt. Bin/offset stay locked.
        self.gain_spin.setEnabled(
            self._connected and not native_on and not self.auto_gain_check.isChecked())
        self.offset_spin.setEnabled(usable and not hdr_on)

        off = "Disabled while HDR is on"
        self.bin_combo.setToolTip(off if hdr_on else "")
        self.soft_auto_exposure_check.setToolTip(
            off if software_on else "Software auto-exposure based on frame brightness")
        if native_on:
            for w in (self.gain_spin, self.offset_spin):
                w.setToolTip("HDR sets gain and offset itself; changes here have no effect")
        else:
            self.gain_spin.setToolTip(
                "Software HDR: the gain for the bright half of each frame" if software_on else "")
            self.offset_spin.setToolTip(off if software_on else "ADC offset (black level)")
        if hdr_on:
            for w in (self.auto_exposure_check, self.auto_gain_check):
                w.setToolTip(off)
        else:
            self.auto_exposure_check.setToolTip(
                "" if self._auto_exposure_supported else "Not supported by this camera")
            self.auto_gain_check.setToolTip(
                "" if self._auto_gain_supported else "Not supported by this camera")
        self._show_reasons()

    # --- Why a control is greyed ---

    def _hdr_blocked_by(self) -> str:
        """What rules HDR out, apart from no connection and a recording:
        "bits", "binning", "auto", or "" for nothing."""
        if self.selected_bit_depth != 16:
            return "bits"
        if self._hdr_native and self.bin_combo.currentData() not in (None, 1):
            return "binning"
        if self.auto_exposure_check.isChecked() or self.auto_gain_check.isChecked():
            return "auto"
        return ""

    def _why_greyed(self) -> dict[str, str]:
        """Field name -> why its control is greyed, where that needs saying.

        It does not when the only cause is that no camera is connected or
        that a recording is running: the window shows both already.
        """
        why: dict[str, str] = {}
        blocked = self._hdr_blocked_by()
        if self._hdr_available and blocked == "bits":
            why["hdr"] = ("Needs 16-bit: disconnect and choose it above" if self._connected
                          else "Needs 16-bit: choose it above before connecting")
        if not self._connected:
            return why
        if blocked == "binning":
            why["hdr"] = "Needs 1x1 binning"
        elif blocked == "auto":
            why["hdr"] = "Needs hardware auto-exposure and auto-gain off"
        why["resolution"] = "Disconnect to change bit depth or resolution"

        hdr_on = self.hdr_check.isChecked()
        native_on = hdr_on and self._hdr_native
        locked = "Locked while HDR is on"
        by_camera = "Set by the camera in HDR"
        if hdr_on:
            why["binning"] = locked
            why["offset"] = by_camera if native_on else locked
            if not self._hdr_native:
                why["soft_auto_exposure"] = locked
        if self.auto_exposure_check.isChecked() or self.soft_auto_exposure_check.isChecked():
            why["exposure"] = "Set by auto-exposure"
            if self.soft_auto_exposure_check.isChecked() and self._soft_auto_status:
                why["exposure"] += "\n" + self._soft_auto_status
        if native_on:
            why["gain"] = by_camera
        elif self.auto_gain_check.isChecked():
            why["gain"] = "Set by auto-gain"
        for name, supported in (("auto_exposure", self._auto_exposure_supported),
                                ("auto_gain", self._auto_gain_supported)):
            if not supported:
                why[name] = "Not supported by this camera"
            elif hdr_on:
                why[name] = locked
        return why

    def _show_reasons(self) -> None:
        """Put each reason under its control, while that control is shown and greyed."""
        why = self._why_greyed()
        for f in self._fields:
            control = self.exposure_spin if f.name == "exposure" else f.widget
            greyed = not f.widget.isHidden() and not control.isEnabled()
            self._why[f.name].say(why.get(f.name, "") if greyed else "")

    def reason(self, name: str) -> str:
        """The reason shown under the named field's control ("" for none)."""
        return self._why[name].text()

    def _on_connect_btn(self) -> None:
        if self.connect_btn.text() == "Connect":
            self.connect_requested.emit()
        else:
            self.disconnect_requested.emit()

    def _on_exposure_changed(self, _: object = None) -> None:
        unit: ExposureUnit = self.exposure_unit_combo.currentData()
        if unit is None:
            return
        val = self.exposure_spin.value()

        # Boundary detection for unit switching (handles native spin arrows)
        if unit == ExposureUnit.MICROSECONDS:
            if val <= 0:
                self.exposure_spin.setValue(10)
                return
            if val >= 1000:
                self._set_exposure_unit(ExposureUnit.MILLISECONDS, 1)
                return
        elif unit == ExposureUnit.MILLISECONDS:
            if val <= 0:
                self._set_exposure_unit(ExposureUnit.MICROSECONDS, 990)
                return
            if val >= 1000:
                self._set_exposure_unit(ExposureUnit.SECONDS, 1.0)
                return
        elif unit == ExposureUnit.SECONDS:
            if val <= 0:
                self._set_exposure_unit(ExposureUnit.MILLISECONDS, 990)
                return

        us = unit.to_us(val)
        self.exposure_changed.emit(us)

    # --- Public API ---

    def set_camera_list(self, cameras: list[CameraInfo]) -> None:
        self.camera_combo.blockSignals(True)
        self.camera_combo.clear()
        self._camera_ids = []
        self._has_placeholder = True
        self.camera_combo.addItem("-- Select camera --")
        for cam in cameras:
            self.camera_combo.addItem(cam.model)
            self._camera_ids.append(cam.camera_id)
        self.camera_combo.setCurrentIndex(0)
        self.connect_btn.setEnabled(False)
        self.camera_combo.blockSignals(False)

    def _on_camera_combo_changed(self, idx: int) -> None:
        if self._has_placeholder:
            if idx == 0:
                self.connect_btn.setEnabled(False)
                self.bit_depth_combo.setEnabled(False)
                self.resolution_combo.setEnabled(False)
                self._set_preconnect_labels_enabled(False)
                return
            self.camera_combo.blockSignals(True)
            self.camera_combo.removeItem(0)
            self._has_placeholder = False
            self.camera_combo.blockSignals(False)
            idx -= 1
        self.connect_btn.setEnabled(True)
        self.bit_depth_combo.setEnabled(True)
        self.resolution_combo.setEnabled(True)
        self._set_preconnect_labels_enabled(True)
        if 0 <= idx < len(self._camera_ids):
            self.camera_selected.emit(self._camera_ids[idx])

    def set_sensor_size(self, width: int, height: int) -> None:
        if width <= 0 or height <= 0:
            return
        self.resolution_combo.clear()
        self.resolution_combo.addItem(f"{width}x{height} (Full)", (width, height))
        # Generate scaled-down options maintaining native aspect ratio
        aspect = width / height
        standard_widths = [3200, 2560, 1920, 1600, 1280, 1024, 800, 640]
        for sw in standard_widths:
            if sw >= width:
                continue
            sh = round(sw / aspect)
            # Round to nearest even number for codec compatibility
            sh = sh + (sh % 2)
            if sh < height:
                self.resolution_combo.addItem(f"{sw}x{sh}", (sw, sh))
        self.resolution_combo.setCurrentIndex(0)

    def set_auto_capabilities(
        self, auto_exposure: bool, auto_gain: bool,
    ) -> None:
        """Enable/disable auto checkboxes based on camera capabilities."""
        self._auto_exposure_supported = auto_exposure
        self._auto_gain_supported = auto_gain
        self.auto_exposure_check.setEnabled(auto_exposure)
        self.auto_gain_check.setEnabled(auto_gain)
        if not auto_exposure:
            self.auto_exposure_check.setChecked(False)
            self.auto_exposure_check.setToolTip("Not supported by this camera")
        else:
            self.auto_exposure_check.setToolTip("")
        if not auto_gain:
            self.auto_gain_check.setChecked(False)
            self.auto_gain_check.setToolTip("Not supported by this camera")
        else:
            self.auto_gain_check.setToolTip("")
        self._apply_hdr_locks()  # keep autos disabled if HDR is already on

    def set_hdr_capability(self, native_hdr: bool) -> None:
        """Offer HDR for the selected camera: its sensor mode, or software HDR."""
        self._hdr_available = True
        self._hdr_native = native_hdr
        self.hdr_check.setVisible(True)
        self.hdr_check.setText("HDR" if native_hdr else "HDR (software)")
        self._form.setRowVisible(self.star_gain_spin, not native_hdr)
        self._update_hdr_enabled()

    def _update_hdr_enabled(self) -> None:
        """HDR needs 16-bit, no hardware auto-exposure/gain, not recording; the
        sensor mode also needs 1x1 binning."""
        blocked = self._hdr_blocked_by()
        self.hdr_check.setEnabled(
            self._hdr_available and self._connected and not blocked and not self._recording
        )
        self.star_gain_spin.setEnabled(self._connected and self.hdr_is_software)
        if blocked == "bits":
            self.hdr_check.setToolTip("Requires 16-bit mode (select before connecting)")
        elif blocked == "binning":
            self.hdr_check.setToolTip("Requires 1x1 binning")
        elif blocked == "auto":
            self.hdr_check.setToolTip("Turn off hardware auto-exposure/auto-gain first")
        elif self._hdr_native:
            self.hdr_check.setToolTip(
                "Sensor dual-gain HDR: applies to live view, recordings and snaps. "
                "Some cameras reconnect to change it. "
                "Use Stretch HDR preview under Display to adjust the live view only."
            )
        else:
            self.hdr_check.setToolTip(
                "Alternates between Gain and Star gain and merges the two frames: "
                "applies to live view, recordings and snaps. "
                "Use Stretch HDR preview under Display to adjust the live view only."
            )
        self._show_reasons()

    def set_connected(self, connected: bool) -> None:
        self._connected = connected
        self.connect_btn.setText("Disconnect" if connected else "Connect")
        self.status_label.setText("Connected" if connected else "Disconnected")
        self.status_label.setStyleSheet(
            "color: green;" if connected else "color: #cc4444; font-style: italic;"
        )
        # Pre-connect controls
        self.camera_combo.setEnabled(not connected)
        self.refresh_btn.setEnabled(not connected)
        self.bit_depth_combo.setEnabled(not connected)
        self.resolution_combo.setEnabled(not connected)
        self._set_preconnect_labels_enabled(not connected)
        # Post-connect controls
        self.zoom_combo.setEnabled(connected)
        self.bin_combo.setEnabled(connected)
        self.landscape_radio.setEnabled(connected)
        self.portrait_radio.setEnabled(connected)
        self.exposure_spin.setEnabled(connected)
        self.exposure_unit_combo.setEnabled(connected)
        self.gain_spin.setEnabled(connected)
        self.offset_spin.setEnabled(connected)
        self.soft_auto_exposure_check.setEnabled(connected)
        self._set_postconnect_labels_enabled(connected)
        if not connected:
            # Reset auto checkboxes when disconnecting
            self.auto_exposure_check.setChecked(False)
            self.auto_exposure_check.setEnabled(False)
            self.auto_gain_check.setChecked(False)
            self.auto_gain_check.setEnabled(False)
            self._auto_exposure_supported = False
            self._auto_gain_supported = False
            self.soft_auto_exposure_check.setChecked(False)
            # HDR is cleared silently so the saved setting survives a
            # disconnect (MainWindow re-applies it on the next connect).
            self.hdr_check.blockSignals(True)
            self.hdr_check.setChecked(False)
            self.hdr_check.blockSignals(False)
            self.set_usb_traffic(None)
        self._update_hdr_enabled()

    def set_usb_traffic(self, prange: ParamRange | None, label: str = "", tip: str = "",
                        value: float = 0.0) -> None:
        """Show the connected camera's USB rate control, or hide the row (None)."""
        spin = self.usb_traffic_spin
        self._form.setRowVisible(spin, prange is not None)
        spin.setEnabled(prange is not None)
        if prange is None:
            return
        self._form.labelForField(spin).setText(f"{label}:")
        spin.setToolTip(tip)
        spin.blockSignals(True)
        spin.setRange(prange.min_val, prange.max_val)
        spin.setSingleStep(prange.step)
        spin.setValue(value)
        spin.blockSignals(False)

    def set_recording(self, recording: bool) -> None:
        self._recording = recording
        self.connect_btn.setEnabled(not recording)
        self._update_hdr_enabled()
        # Orientation stays live: portrait only rotates the display.
        self._apply_hdr_locks()

    def set_bin_modes(self, modes: list[int], sensor_w: int = 0, sensor_h: int = 0) -> None:
        self.bin_combo.blockSignals(True)
        self.bin_combo.clear()
        for m in sorted(modes):
            if sensor_w and sensor_h:
                label = f"{m}x{m} ({sensor_w // m}x{sensor_h // m})"
            else:
                label = f"{m}x{m}"
            self.bin_combo.addItem(label, m)
        self.bin_combo.setCurrentIndex(0)
        self.bin_combo.blockSignals(False)

    def set_zoom_levels(self, levels: list[tuple[str, float | None]]) -> None:
        self.zoom_combo.blockSignals(True)
        self.zoom_combo.clear()
        for label, scale in levels:
            self.zoom_combo.addItem(label, scale)
        self.zoom_combo.setCurrentIndex(0)
        self.zoom_combo.blockSignals(False)

    def set_param_range(self, param: Param, prange: ParamRange) -> None:
        if param == Param.GAIN:
            for spin in (self.gain_spin, self.star_gain_spin):
                spin.blockSignals(True)
                spin.setRange(prange.min_val, prange.max_val)
                spin.setSingleStep(prange.step)
                spin.blockSignals(False)
            if self.star_gain_spin.value() <= prange.min_val:
                # Never chosen: suggest one well above the planet gain.
                self.star_gain_spin.blockSignals(True)
                self.star_gain_spin.setValue(round(max(
                    0.6 * prange.max_val, (self.gain_spin.value() + prange.max_val) / 2)))
                self.star_gain_spin.blockSignals(False)
        elif param == Param.OFFSET:
            self.offset_spin.blockSignals(True)
            self.offset_spin.setRange(prange.min_val, prange.max_val)
            self.offset_spin.setSingleStep(prange.step)
            self.offset_spin.blockSignals(False)
        elif param == Param.EXPOSURE:
            # Range is managed by unit-switching logic in _set_exposure_unit.
            # Camera SDK enforces actual limits independently.
            pass

    @property
    def selected_bit_depth(self) -> int:
        t = self.bit_depth_combo.currentText()
        return int(t) if t else 8

    @property
    def selected_camera_id(self) -> str | None:
        idx = self.camera_combo.currentIndex()
        if 0 <= idx < len(self._camera_ids):
            return self._camera_ids[idx]
        return None

    @property
    def selected_resolution(self) -> tuple[int, int] | None:
        return self.resolution_combo.currentData()

    def get_exposure_us(self) -> float:
        unit: ExposureUnit = self.exposure_unit_combo.currentData()
        return unit.to_us(self.exposure_spin.value())

    def display_exposure_us(self, us: float) -> None:
        """Follow auto-exposure across unit boundaries without writing back."""
        if us >= 1_000_000:
            unit = ExposureUnit.SECONDS
        elif us >= 1000:
            unit = ExposureUnit.MILLISECONDS
        else:
            unit = ExposureUnit.MICROSECONDS
        self._set_exposure_unit(unit, unit.from_us(us), emit=False)

    def display_soft_auto_status(self, text: str) -> None:
        if self._soft_auto_status != text:
            self._soft_auto_status = text
            self._show_reasons()

    def display_gain(self, value: float) -> None:
        """Update the displayed gain value without emitting signals."""
        self.gain_spin.blockSignals(True)
        self.gain_spin.setValue(value)
        self.gain_spin.blockSignals(False)
