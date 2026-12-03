#!/usr/bin/env python3
"""Save pictures of the window's sidebar in a few states, on the simulator.

    python scripts/ui_shot.py --out DIR [--software-hdr]

For looking at a layout change without a camera or a screen: it runs
offscreen and leaves the saved settings alone. Writes numbered PNGs into DIR
(before connecting at 8-bit, connected, HDR on, auto-exposure on).
"""

from __future__ import annotations

import argparse
import os
import sys
import tempfile
import time
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--out", type=Path, required=True, help="directory for the PNGs")
    ap.add_argument("--software-hdr", action="store_true",
                    help="simulate a camera without a sensor HDR mode")
    args = ap.parse_args()

    from PySide6.QtWidgets import QApplication, QMessageBox

    from simple_astro_cap import settings
    from simple_astro_cap.camera.sim.backend import SimCamera
    from simple_astro_cap.gui.main_window import MainWindow
    from simple_astro_cap.gui.reason import ReasonLabel

    args.out.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="ui_shot_") as tmp:
        settings._SETTINGS_DIR, settings._SETTINGS_FILE = Path(tmp), Path(tmp) / "settings.json"
        QMessageBox.critical = QMessageBox.warning = lambda *a, **k: print("DIALOG:", a[2])
        app = QApplication.instance() or QApplication([])
        win = MainWindow(SimCamera(native_hdr=not args.software_hdr))
        win.resize(1400, 1000)
        win.show()
        panel = win._camera_panel
        sidebar = panel.parentWidget()

        def shot(name: str) -> None:
            end = time.monotonic() + 0.3
            while time.monotonic() < end:
                app.processEvents()
                time.sleep(0.005)
            path = args.out / f"{name}.png"
            sidebar.grab().save(str(path))
            print(path)
            for line in sidebar.findChildren(ReasonLabel):
                if line.isVisible():  # its size against what its text needs at that width
                    print(f"    {line.width()}x{line.height()} (text needs "
                          f"{line.heightForWidth(line.width())} high, one line is "
                          f"{line.fontMetrics().lineSpacing()}): {line.text()}")

        panel.camera_combo.setCurrentIndex(1)
        panel.bit_depth_combo.setCurrentText("8")
        shot("1-before-connect-8bit")
        panel.bit_depth_combo.setCurrentText("16")
        win._on_connect()
        shot("2-connected")
        panel.hdr_check.setChecked(True)
        shot("3-hdr-on")
        panel.hdr_check.setChecked(False)
        panel.soft_auto_exposure_check.setChecked(True)
        shot("4-auto-exposure")
        win._on_disconnect()
        win.close()
        app.processEvents()


if __name__ == "__main__":
    main()
