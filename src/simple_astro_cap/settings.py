"""JSON-based settings persistence."""

from __future__ import annotations

import json
import logging
import math
import os
from collections.abc import Callable
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path

log = logging.getLogger(__name__)

_SETTINGS_DIR = Path.home() / ".config" / "simple-astro-cap"
_SETTINGS_FILE = _SETTINGS_DIR / "settings.json"


@dataclass
class AppSettings:
    exposure_us: float = 5000.0
    gain: float = 50.0
    # Not 0: on a QHY5III585M that put the dark level on the floor (8-bit mean
    # 0.0), cutting off half the noise. 30 gives about 120 ADU of 4095.
    offset: float = 30.0
    bit_depth: int = 8
    output_dir: str = "~/astro-captures"
    format_name: str = "SER"
    snap_format: str = "PNG"
    lens_description: str = ""
    sidebar_width: int = 250
    snap_sequence: int = 0
    session_sequence: int = 0
    battery_saver: bool = False
    # Applied on connect in 16-bit mode: the sensor's HDR mode if the camera
    # has one, software HDR (alternating gain and star_gain) if not.
    hdr: bool = False
    star_gain: float = 0.0  # 0: not chosen yet; the window suggests one on connect
    # The camera's USB rate control, by camera model: the vendors' controls
    # run in opposite directions (QHY 0 is fastest, ASI 100), so one camera's
    # value means something else on another. Models without an override
    # use their mode preset or the value their backend connects with.
    usb_traffic: dict[str, float] = field(default_factory=dict)
    # An ASI678MM manual bandwidth override lasts until the capture mode changes.
    asi678mm_usb_mode: str = ""
    # RAM budget for frames waiting to be written while recording; absorbs
    # disk stalls. Overflowing it drops frames (counted, never silent).
    record_queue_mb: int = 1024


# Extra per-field limits, applied after the type check in _coerce().
_VALID: dict[str, Callable[..., bool]] = {
    "exposure_us": lambda v: v > 0,
    "bit_depth": lambda v: v in (8, 16),
    "format_name": lambda v: v in ("SER", "PNG", "MKV"),
    "snap_format": lambda v: v in ("PNG", "TIFF"),
    "sidebar_width": lambda v: v > 0,
    "snap_sequence": lambda v: v >= 0,
    "session_sequence": lambda v: v >= 0,
    "record_queue_mb": lambda v: v >= 1,
}


def _coerce(name: str, default: object, value: object) -> object:
    """Return ``value`` as the field's type, or raise ValueError if it is unusable."""
    if isinstance(default, bool):
        ok = isinstance(value, bool)
    elif isinstance(default, int):
        ok = isinstance(value, int) and not isinstance(value, bool)
    elif isinstance(default, float):
        ok = (isinstance(value, (int, float)) and not isinstance(value, bool)
              and math.isfinite(value))
        if ok:
            value = float(value)
    elif isinstance(default, dict):  # name -> number
        ok = isinstance(value, dict) and all(
            isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)
            for v in value.values())
        if ok:
            value = {str(k): float(v) for k, v in value.items()}
    else:
        ok = isinstance(value, str)
    if not ok or not _VALID.get(name, lambda v: True)(value):
        raise ValueError(f"unusable value {value!r}")
    return value


def load_settings() -> AppSettings:
    """Load settings from disk.

    The file is hand-editable, so every value is checked on its own: one bad
    entry falls back to its default without discarding the rest (the sequence
    counters in particular must survive a typo elsewhere).
    """
    settings = AppSettings()
    if not _SETTINGS_FILE.exists():
        return settings
    try:
        data = json.loads(_SETTINGS_FILE.read_text())
        if not isinstance(data, dict):
            raise ValueError("settings file is not a JSON object")
    except Exception as e:
        log.warning("Failed to load settings: %s", e)
        return settings
    for field in fields(AppSettings):
        if field.name not in data:
            continue
        try:
            setattr(settings, field.name,
                    _coerce(field.name, getattr(settings, field.name), data[field.name]))
        except Exception as e:
            log.warning("Ignoring setting %s: %s", field.name, e)
    return settings


def save_settings(settings: AppSettings) -> None:
    """Save settings to disk, replacing the old file only once the new one is complete."""
    tmp = _SETTINGS_FILE.with_name(_SETTINGS_FILE.name + ".tmp")
    try:
        _SETTINGS_DIR.mkdir(parents=True, exist_ok=True)
        tmp.write_text(json.dumps(asdict(settings), indent=2) + "\n")
        os.replace(tmp, _SETTINGS_FILE)
    except Exception as e:
        log.warning("Failed to save settings: %s", e)
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
