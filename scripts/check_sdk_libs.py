#!/usr/bin/env python3
"""Load the vendor SDK libraries and list cameras: a check for after fetch-deps.sh.

    python scripts/check_sdk_libs.py

Needs no camera; it lists whatever is plugged in. Each backend is loaded and
asked for its cameras twice, since a rescan must be as harmless as the first
scan, then MultiCamera is asked which backends it took. A backend whose
library is not installed shows as FAILED with the loader's message.

Vendor SDK chatter goes to <tmp>/simple-astro-cap-hw/sdk_libs.log; only the
summary is printed. Do not run it while the app has a camera open.
"""

from __future__ import annotations

import importlib
import os
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
BACKENDS = [("QHY", "qhy", "QhyCamera"), ("ZWO ASI", "asi", "AsiCamera"),
            ("Player One", "playerone", "PlayerOneCamera"), ("Touptek", "touptek", "ToupcamCamera")]


def main() -> None:
    sys.path.insert(0, str(REPO / "src"))
    os.chdir(REPO)
    log_path = Path(tempfile.gettempdir()) / "simple-astro-cap-hw" / "sdk_libs.log"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    terminal = os.dup(1)
    log_fd = os.open(log_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o644)
    os.dup2(log_fd, 1)  # the vendor libraries print to fd 1 and 2
    os.dup2(log_fd, 2)
    results = []

    def attempt(name: str, fn) -> None:
        try:
            results.append(f"{name}: OK -> {fn()!r}")
        except BaseException as exc:  # noqa: BLE001 - a library can fail in any way
            results.append(f"{name}: FAILED {type(exc).__name__}: {exc}")

    def scan_twice(package: str, cls_name: str):
        module = importlib.import_module(f"simple_astro_cap.camera.{package}.backend")
        cam = getattr(module, cls_name)()
        return [c.camera_id for c in cam.enumerate()], [c.camera_id for c in cam.enumerate()]

    def multi():
        from simple_astro_cap.camera.multi import MultiCamera
        m = MultiCamera()
        return [type(b).__name__ for b in m._backends], [c.camera_id for c in m.enumerate()]

    for label, package, cls_name in BACKENDS:
        attempt(f"{label}: load, list cameras twice", lambda p=package, c=cls_name: scan_twice(p, c))
    attempt("MultiCamera: backends, cameras", multi)
    os.dup2(terminal, 1)
    os.write(1, ("\n".join(results)
                 + f"\nSDK output: {log_path} ({log_path.stat().st_size} bytes)\n").encode())


if __name__ == "__main__":
    main()
