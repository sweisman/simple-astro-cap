from __future__ import annotations

import os
import sys
import time
from pathlib import Path

import numpy as np
import pytest

# GUI tests build a real MainWindow; never put it on the developer's screen.
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from simple_astro_cap.camera.abc import Frame  # noqa: E402

# Fixed, deliberately irregular capture times (ns): 0, 25, 60, 61, 140 ms.
BASE_UTC_NS = 1_760_000_000_000_000_000
OFFSETS_MS = [0, 25, 60, 61, 140]


def pytest_configure(config):
    config.addinivalue_line(
        "markers", "stress: long soak runs, selected only with `-m stress`")


def pytest_collection_modifyitems(config, items):
    if "stress" in (config.getoption("-m") or ""):
        return
    skip = pytest.mark.skip(reason="soak test: run with -m stress")
    for item in items:
        if "stress" in item.keywords:
            item.add_marker(skip)


def make_frame(seq: int, *, w: int = 8, h: int = 4, bits: int = 16,
               mono_ns: int = 0, utc_ns: int = BASE_UTC_NS) -> Frame:
    """A frame whose pixels encode its sequence number unmistakably."""
    dtype = np.uint16 if bits > 8 else np.uint8
    data = (np.arange(w * h, dtype=np.uint32).reshape(h, w) + seq * 1000)
    data = (data % (65536 if bits > 8 else 256)).astype(dtype)
    return Frame(data=data, width=w, height=h, bit_depth=bits,
                 capture_mono_ns=mono_ns, capture_utc_ns=utc_ns, sequence=seq)


def wait_for(app, predicate, timeout: float = 3.0) -> None:
    """Pump the Qt event loop until ``predicate()`` holds; fail if it never does."""
    deadline = time.monotonic() + timeout
    while not predicate() and time.monotonic() < deadline:
        app.processEvents()
        time.sleep(0.005)
    assert predicate()


def close_window(app, win) -> None:
    """Close a MainWindow and destroy its widget tree here, on the GUI thread.

    Left to the garbage collector, the tree is torn down on whichever thread
    happens to trigger a collection (in practice the next test's frame-writer
    thread) and Qt segfaults. The application itself has one window for the
    life of the process, so only a test suite can get into this.
    """
    import shiboken6

    win.close()
    app.processEvents()
    bridge = win._display_bridge
    shiboken6.delete(win)
    shiboken6.delete(bridge)  # parentless, so not covered by the window


def open_window(tmp_path, monkeypatch, *, native_hdr: bool = True, bits: int = 8,
                size: tuple[int, int] = (32, 24), connect: bool = True,
                hdr_at_connect: bool = False):
    """A MainWindow on the simulator, connected; see the ``window`` fixture."""
    pytest.importorskip("PySide6")
    from PySide6.QtWidgets import QApplication, QMessageBox

    from simple_astro_cap import settings
    from simple_astro_cap.camera.sim.backend import SimCamera
    from simple_astro_cap.gui.main_window import MainWindow

    app = QApplication.instance() or QApplication([])
    monkeypatch.setattr(settings, "_SETTINGS_DIR", tmp_path)
    monkeypatch.setattr(settings, "_SETTINGS_FILE", tmp_path / "settings.json")
    dialogs = []
    monkeypatch.setattr(QMessageBox, "critical", lambda *args: dialogs.append(args[2]))
    monkeypatch.setattr(QMessageBox, "warning", lambda *args: dialogs.append(args[2]))
    # "Quit anyway?" is declined unless a test answers it; a real modal box
    # would block the test run for good.
    monkeypatch.setattr(QMessageBox, "question",
                        lambda *args, **kwargs: QMessageBox.StandardButton.No)
    win = MainWindow(SimCamera(native_hdr=native_hdr, hdr_at_connect=hdr_at_connect))
    win._recording_panel.output_dir_edit.setText(str(tmp_path / "captures"))
    win._recording_panel.format_combo.setCurrentText("PNG")
    panel = win._camera_panel
    panel.camera_combo.setCurrentIndex(1)
    panel.bit_depth_combo.setCurrentText(str(bits))
    panel.resolution_combo.addItem("test size", size)
    panel.resolution_combo.setCurrentIndex(panel.resolution_combo.count() - 1)
    if connect:
        win._on_connect()
    return app, win, dialogs


def shut_window(app, win) -> None:
    if win._recorder is not None:
        win._finish_recording()
        wait_for(app, lambda: win._recorder is None)
    close_window(app, win)


@pytest.fixture
def window(tmp_path, monkeypatch):
    """``(app, MainWindow, dialogs)``: simulator connected at 32x24, PNG output
    under tmp_path, settings redirected, message boxes collected in ``dialogs``."""
    app, win, dialogs = open_window(tmp_path, monkeypatch)
    yield app, win, dialogs
    shut_window(app, win)


@pytest.fixture
def irregular_frames():
    def _make(bits: int = 16):
        return [make_frame(i + 1, bits=bits,
                           mono_ns=ms * 1_000_000,
                           utc_ns=BASE_UTC_NS + ms * 1_000_000)
                for i, ms in enumerate(OFFSETS_MS)]
    return _make
