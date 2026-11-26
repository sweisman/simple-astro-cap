"""A seeded storm of ordinary user actions against the simulator.

Only things a user can do: keys, enabled buttons, enabled fields. Nothing may
raise, hang, pop an error dialog, or leave a worker thread behind.
Set MONKEY_SEEDS=50 for a longer storm (the default is 3 seeds).
"""

from __future__ import annotations

import faulthandler
import os
import random
import threading
import time

import pytest

pytest.importorskip("PySide6")
from PySide6.QtCore import Qt
from PySide6.QtGui import QKeyEvent

from .conftest import wait_for

KEYS = [Qt.Key.Key_X, Qt.Key.Key_G, Qt.Key.Key_Z, Qt.Key.Key_B, Qt.Key.Key_C,
        Qt.Key.Key_Space, Qt.Key.Key_R, Qt.Key.Key_Left, Qt.Key.Key_Right,
        Qt.Key.Key_Up, Qt.Key.Key_Down]
MODIFIERS = [Qt.KeyboardModifier.NoModifier, Qt.KeyboardModifier.ControlModifier]
WORKERS = ("frame-capture", "frame-writer", "recording-finish")


def _actions(app, win, rng):
    cam, rec = win._camera_panel, win._recording_panel

    def key():
        win.keyPressEvent(QKeyEvent(QKeyEvent.Type.KeyPress, rng.choice(KEYS),
                                    rng.choice(MODIFIERS)))

    def click(button):
        return lambda: button.click() if button.isEnabled() else None

    def pick(combo):
        return lambda: (combo.setCurrentIndex(rng.randrange(combo.count()))
                        if combo.isEnabled() and combo.count() else None)

    def spin(box, top):
        return lambda: (box.setValue(rng.uniform(box.minimum(), min(box.maximum(), top)))
                        if box.isEnabled() else None)

    def toggle(check):
        return lambda: check.setChecked(not check.isChecked()) if check.isEnabled() else None

    def run_a_while():
        deadline = time.monotonic() + 0.03
        while time.monotonic() < deadline:
            app.processEvents()

    return [
        key, key, key, key,
        click(rec.record_btn), click(rec.record_btn), click(cam.connect_btn),
        pick(cam.bin_combo), pick(cam.zoom_combo), pick(cam.exposure_unit_combo),
        pick(rec.format_combo), pick(rec.snap_format_combo),
        spin(cam.exposure_spin, 500), spin(cam.gain_spin, 500), spin(cam.offset_spin, 500),
        spin(rec.frame_count_spin, 20), spin(rec.time_spin, 2),
        toggle(cam.soft_auto_exposure_check), toggle(cam.auto_exposure_check),
        toggle(cam.auto_gain_check), toggle(cam.hdr_check), toggle(win._histogram_check),
        cam.focus_next, cam.focus_prev, cam.adjust_left, cam.adjust_right,
        win._update_fps, run_a_while, run_a_while,
    ]


@pytest.mark.parametrize("seed", range(1, int(os.environ.get("MONKEY_SEEDS", "3")) + 1))
def test_random_user_actions_never_break_the_window(window, seed):
    app, win, dialogs = window
    rng = random.Random(seed)
    actions = _actions(app, win, rng)
    faulthandler.dump_traceback_later(120, exit=True)  # a hang must not hang the suite
    try:
        trail = []
        for _ in range(200):
            action = rng.choice(actions)
            trail.append(getattr(action, "__name__", "?"))
            action()
            app.processEvents()
            assert not dialogs, f"seed {seed}: error dialog after {trail[-8:]}: {dialogs}"
        if win._recorder is not None:
            win._finish_recording()
            wait_for(app, lambda: win._recorder is None, timeout=30)
        assert not dialogs, dialogs
        if win._camera.is_connected():
            win._on_disconnect()
        app.processEvents()
        left = [t.name for t in threading.enumerate() if t.name in WORKERS]
        assert not left, f"seed {seed}: worker threads still alive: {left}"
    finally:
        faulthandler.cancel_dump_traceback_later()
