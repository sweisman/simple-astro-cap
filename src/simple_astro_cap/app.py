"""Application entry point."""

from __future__ import annotations

import logging
import os
import signal
import sys
import traceback

from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QApplication

from simple_astro_cap.gui.main_window import MainWindow

log = logging.getLogger(__name__)


def install_signal_handlers(window) -> None:
    """Ctrl+C, kill and a closed terminal all close the window cleanly.

    closeEvent finalises any recording and saves settings, instead of the
    process dying mid-write with a zero frame count in the file header.

    The handler runs on the GUI thread in the middle of whatever Python it was
    executing, possibly a camera call that holds the SDK lock, so it only
    schedules the close; the event loop performs it once that call returned.
    """
    def request_close(*_: object) -> None:
        QTimer.singleShot(0, window.close)

    for name in ("SIGINT", "SIGTERM", "SIGHUP"):
        signum = getattr(signal, name, None)  # no SIGHUP on Windows
        if signum is not None:
            signal.signal(signum, request_close)


def run(argv: list[str] | None = None) -> int:
    if argv is None:
        argv = sys.argv

    debug = "--debug" in argv or "-d" in argv
    # --sim-no-hdr: a simulated camera without a sensor HDR mode, to try software HDR.
    sim_no_hdr = "--sim-no-hdr" in argv
    use_sim = "--sim" in argv or sim_no_hdr

    logging.basicConfig(
        level=logging.DEBUG if debug else logging.INFO,
        format="%(asctime)s %(name)s %(levelname)s: %(message)s",
    )

    app = QApplication(argv)
    app.setApplicationName("Simple Astro Cap")
    app.setQuitOnLastWindowClosed(True)

    if use_sim:
        from simple_astro_cap.camera.sim.backend import SimCamera
        camera = SimCamera(native_hdr=not sim_no_hdr)
    else:
        from simple_astro_cap.camera.multi import MultiCamera
        camera = MultiCamera()

    try:
        window = MainWindow(camera)
    except Exception:
        log.exception("Failed to create main window")
        return 1

    window.show()

    # Python signal handlers only run while the interpreter executes Python
    # code, so a no-op timer gives Qt's event loop a chance to service them.
    install_signal_handlers(window)
    tick = QTimer()
    tick.timeout.connect(lambda: None)
    tick.start(200)

    log.info("Window shown, entering event loop")
    ret = app.exec()
    log.info("Event loop exited with code %d", ret)
    if window.force_quit:
        # The user chose to quit with a thread still inside a vendor SDK call
        # or a write that is not returning. Normal interpreter shutdown would
        # unload the SDK underneath that thread, or hang on it; skip it.
        log.warning("Forced quit: leaving without a clean shutdown")
        logging.shutdown()
        os._exit(ret)
    return ret
