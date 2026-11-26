from __future__ import annotations

import json
from pathlib import Path

import pytest

from simple_astro_cap import settings
from simple_astro_cap.settings import AppSettings, load_settings, save_settings


@pytest.fixture
def settings_file(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "_SETTINGS_DIR", tmp_path)
    monkeypatch.setattr(settings, "_SETTINGS_FILE", tmp_path / "settings.json")
    return tmp_path / "settings.json"


def test_a_fresh_install_does_not_clip_the_black_level():
    """Offset 0 put a QHY5III585M's dark level on the floor (8-bit mean 0.0)."""
    assert AppSettings().offset == 30.0


def test_settings_round_trip(settings_file):
    saved = AppSettings(exposure_us=250.0, gain=12.0, bit_depth=16, session_sequence=41,
                        battery_saver=True, record_queue_mb=2048, output_dir="/data/x")
    save_settings(saved)
    assert load_settings() == saved


def test_one_bad_value_falls_back_alone_and_keeps_the_rest(settings_file):
    settings_file.write_text(json.dumps({
        "exposure_us": "fast",       # hand-edit typos: wrong types
        "gain": None,
        "record_queue_mb": "2048",
        "battery_saver": "yes",
        "sidebar_width": 300.5,
        "output_dir": 5,
        "session_sequence": 41,      # and one good value that must survive
        "snap_sequence": 7,
        "bit_depth": 16,
        "no_such_setting": 1,
    }))
    loaded = load_settings()
    defaults = AppSettings()
    assert loaded.exposure_us == defaults.exposure_us
    assert loaded.gain == defaults.gain
    assert loaded.record_queue_mb == defaults.record_queue_mb
    assert loaded.battery_saver is defaults.battery_saver
    assert loaded.sidebar_width == defaults.sidebar_width
    assert loaded.output_dir == defaults.output_dir
    assert (loaded.session_sequence, loaded.snap_sequence, loaded.bit_depth) == (41, 7, 16)


@pytest.mark.parametrize("field,value", [
    ("exposure_us", float("nan")), ("exposure_us", float("inf")), ("exposure_us", -5.0),
    ("gain", float("nan")), ("record_queue_mb", 0), ("record_queue_mb", -1),
    ("session_sequence", -3), ("snap_sequence", True), ("bit_depth", 12),
    ("format_name", "AVI"), ("snap_format", "JPEG"),
])
def test_out_of_range_values_fall_back_to_the_default(settings_file, field, value):
    settings_file.write_text(json.dumps({field: value, "session_sequence": 41}
                                        | {field: value}))
    assert getattr(load_settings(), field) == getattr(AppSettings(), field)


def test_an_integer_is_accepted_where_a_float_is_expected(settings_file):
    settings_file.write_text(json.dumps({"exposure_us": 2000, "gain": 30}))
    loaded = load_settings()
    assert (loaded.exposure_us, loaded.gain) == (2000.0, 30.0)
    assert isinstance(loaded.exposure_us, float)


@pytest.mark.parametrize("content", ["", "{", "[]", '"text"', "null", '{"gain": 1'])
def test_an_unreadable_file_gives_defaults(settings_file, content):
    settings_file.write_text(content)
    assert load_settings() == AppSettings()


def test_an_interrupted_save_leaves_the_previous_settings_intact(settings_file, monkeypatch):
    save_settings(AppSettings(session_sequence=41))

    def torn_write(self, text, *args, **kwargs):
        with open(self, "w") as handle:  # half the data reaches the disk, then power is lost
            handle.write(text[: len(text) // 2])
        raise OSError("power lost")

    with monkeypatch.context() as patch:
        patch.setattr(Path, "write_text", torn_write)
        save_settings(AppSettings(session_sequence=42))
    assert load_settings().session_sequence == 41
    assert [p.name for p in settings_file.parent.iterdir()] == ["settings.json"]
