#!/usr/bin/env python3
"""Lint the udev rules install-udev-rules.sh would install, without installing them.

    python scripts/check_udev_rules.py

Runs the installer with --dry-run (no sudo, nothing written under /etc),
splits its output into the rule files, and passes each to `udevadm verify`
where udevadm is available. Prints, per file: the line count, how many
firmware-loading (fxload) rules it has with the first two shown, and the
verifier's verdict. The rule files are left in
<tmp>/simple-astro-cap-hw/udev-rules/ for reading.
"""

from __future__ import annotations

import re
import shutil
import subprocess
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]


def main() -> None:
    out = Path(tempfile.gettempdir()) / "simple-astro-cap-hw" / "udev-rules"
    out.mkdir(parents=True, exist_ok=True)
    r = subprocess.run(["bash", str(REPO / "scripts/install-udev-rules.sh"), "--dry-run"],
                       capture_output=True, text=True)
    ansi = re.compile(r"\x1b\[[0-9;]*m")
    print("installer --dry-run exit code", r.returncode)
    print("stderr:", ansi.sub("", r.stderr).strip())

    current = None
    files: dict[str, list[str]] = {}
    for line in ansi.sub("", r.stdout).splitlines():
        m = re.fullmatch(r"----- (\S+\.rules) -----", line)
        if m:
            current = m.group(1)
            files[current] = []
        elif current:
            files[current].append(line)
    if not files:
        print("no rule files in the installer's output")

    for name, lines in files.items():
        path = out / name
        path.write_text("\n".join(lines).rstrip() + "\n")
        fx = [ln for ln in lines if "fxload" in ln]
        print(f"{name}: {len(lines)} lines, {len(fx)} fxload rules")
        for ln in fx[:2]:
            print("   ", ln[:230])
        if shutil.which("udevadm"):
            v = subprocess.run(["udevadm", "verify", "--no-style", str(path)],
                               capture_output=True, text=True)
            tail = (v.stdout + v.stderr).strip().splitlines()
            print("    udevadm verify exit code", v.returncode, "|", " / ".join(tail[-4:])[:400])
        else:
            print("    udevadm not found: not verified")
    print("rule files written to", out)


if __name__ == "__main__":
    main()
