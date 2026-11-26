"""The setup scripts, run for real against a throwaway copy of the checkout.

Nothing here downloads anything or needs root: fetch-deps.sh is only driven
down its manual drop-in path, install-udev-rules.sh only with --dry-run.
"""

from __future__ import annotations

import io
import platform
import shutil
import subprocess
import tarfile
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
HOST_ARCH_DIR = {"x86_64": "x64", "aarch64": "arm64"}.get(platform.machine())

pytestmark = pytest.mark.skipif(
    any(shutil.which(tool) is None for tool in ("bash", "curl", "tar")),
    reason="needs bash, curl and tar")

# Help text of the ezusb fxload, the variant install-udev-rules.sh prefers.
FAKE_FXLOAD = """#!/bin/sh
echo 'usage: fxload [-vV] [-t type] [-D devpath] [-I firmware] [-s loader]'
echo '    type: an21 | fx | fx2 | fx2lp | fx3'
"""


def make_checkout(root: Path, *, fxload: bool = False) -> Path:
    (root / "scripts").mkdir(parents=True)
    for name in ("fetch-deps.sh", "install-udev-rules.sh", "deps.conf"):
        shutil.copy(SCRIPTS / name, root / "scripts" / name)
    if fxload:
        (root / "bin").mkdir()
        (root / "bin" / "fxload").write_text(FAKE_FXLOAD)
        (root / "bin" / "fxload").chmod(0o755)
    return root


def run(checkout: Path, script: str, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["bash", str(checkout / "scripts" / script), *args],
                          capture_output=True, text=True, timeout=60)


def write_sdk_archive(path: Path, soname: str, arch_dirs: tuple[str, ...]) -> None:
    """A vendor-style SDK tarball: one library per architecture directory."""
    with tarfile.open(path, "w:gz") as tar:
        for arch in arch_dirs:
            payload = arch.encode()
            member = tarfile.TarInfo(f"sdk/lib/{arch}/{soname}")
            member.size = len(payload)
            tar.addfile(member, io.BytesIO(payload))


@pytest.mark.parametrize("script", ["fetch-deps.sh", "install-udev-rules.sh"])
def test_help_prints_the_usage_comment_and_no_code(tmp_path, script):
    result = run(make_checkout(tmp_path / "repo"), script, "--help")
    assert result.returncode == 0
    assert "Usage:" in result.stdout
    assert "set -euo pipefail" not in result.stdout
    assert "REPO_ROOT" not in result.stdout


def test_udev_dry_run_without_a_vendor_cache_still_emits_the_other_vendors(tmp_path):
    checkout = make_checkout(tmp_path / "repo", fxload=True)
    result = run(checkout, "install-udev-rules.sh", "--dry-run")
    assert result.returncode == 0, result.stderr
    assert "70-asi.rules" in result.stdout
    assert "QHY SDK rules not found" in result.stderr


@pytest.mark.parametrize("dirname", ["100%astro", "cash$money"])
def test_udev_refuses_a_checkout_path_udev_would_expand(tmp_path, dirname):
    checkout = make_checkout(tmp_path / dirname / "repo", fxload=True)
    result = run(checkout, "install-udev-rules.sh", "--dry-run")
    assert result.returncode != 0
    assert "udev cannot express" in result.stderr


@pytest.mark.parametrize("leftover_first", [True, False])
def test_manual_sdk_archive_is_found_despite_a_leftover_unpack_dir(tmp_path, leftover_first):
    checkout = make_checkout(tmp_path / "repo")
    cache = checkout / "vendor-cache"
    cache.mkdir()
    if leftover_first:
        (cache / "playerone").mkdir()
    write_sdk_archive(cache / "PlayerOne_Camera_SDK_Linux_V9.9.9.tar.gz",
                      "libPlayerOneCamera.so.9.9.9", ("x64", "arm64"))
    if not leftover_first:
        (cache / "playerone").mkdir()
    result = run(checkout, "fetch-deps.sh", "--playerone")
    assert result.returncode == 0, result.stderr
    assert (checkout / "lib" / "libPlayerOneCamera.so").is_file()


@pytest.mark.skipif(HOST_ARCH_DIR is None, reason="no vendor directory name known for this CPU")
@pytest.mark.parametrize("arch_dirs", [("arm32", "arm64", "x64", "x86"),
                                       ("x86", "x64", "arm64", "arm32")])
def test_manual_sdk_install_takes_the_host_architecture(tmp_path, arch_dirs):
    checkout = make_checkout(tmp_path / "repo")
    (checkout / "vendor-cache").mkdir()
    write_sdk_archive(checkout / "vendor-cache" / "toupcamsdk.20991231.tar.gz",
                      "libtoupcam.so", arch_dirs)
    result = run(checkout, "fetch-deps.sh", "--touptek")
    assert result.returncode == 0, result.stderr
    assert (checkout / "lib" / "libtoupcam.so").read_text() == HOST_ARCH_DIR
