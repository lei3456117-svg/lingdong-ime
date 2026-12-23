#!/usr/bin/env python3
"""macOS 14 最低系统：声明、编译目标、minos 扫描。"""
from __future__ import annotations

import os
import plistlib
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_plist_minimum_is_macos_14():
    with open(ROOT / "source-swift/Info.plist", "rb") as fh:
        pl = plistlib.load(fh)
    assert pl.get("LSMinimumSystemVersion") == "14.0", pl.get("LSMinimumSystemVersion")


def test_arm64_build_targets_macos_14_and_vendor_frameworks():
    text = (ROOT / "source-swift/build.sh").read_text(encoding="utf-8")
    assert "arm64-apple-macosx14.0" in text
    assert "arm64-apple-macosx12.0" not in text
    assert "vendor/macos14/arm64/Frameworks" in text
    assert "cp /opt/homebrew/opt/librime/lib/librime.1.dylib" not in text


def test_packaging_scans_minos():
    dmg = (ROOT / "tools/package_dmg.sh").read_text(encoding="utf-8")
    pkg = (ROOT / "tools/package_pkg.sh").read_text(encoding="utf-8")
    assert "scan_minos.py" in dmg
    assert 'MINOS_MAX="14.0"' in dmg
    assert 'MINOS_MAX="13.0"' in dmg
    assert '--max "$MINOS_MAX"' in dmg
    assert "scan_minos.py" in pkg
    assert 'MINOS_MAX="14.0"' in pkg
    assert 'MINOS_MAX="13.0"' in pkg
    assert '--max "$MINOS_MAX"' in pkg
    assert "vendor/macos11/x86_64/Frameworks" in dmg
    x86 = (ROOT / "source-swift/build-x86.sh").read_text(encoding="utf-8")
    daemon = (ROOT / "tools/rebuild_daemon.sh").read_text(encoding="utf-8")
    assert "x86_64-apple-macosx13.0" in x86
    assert "x86_64-apple-macosx13.0" in daemon


def _compile_probe(path: Path, minos: str) -> None:
    src = path.with_suffix(".c")
    src.write_text("int lingdong_minos_probe(void){return 0;}\n", encoding="utf-8")
    subprocess.check_call(
        [
            "clang",
            "-dynamiclib",
            f"-mmacosx-version-min={minos}",
            "-o",
            str(path),
            str(src),
        ]
    )


def test_scan_minos_rejects_higher_than_14():
    scanner = ROOT / "tools/scan_minos.py"
    with tempfile.TemporaryDirectory(prefix="ld-minos-") as td:
        app = Path(td) / "Probe.app"
        macos = app / "Contents/MacOS"
        macos.mkdir(parents=True)
        low = macos / "LingdongInputMethod"
        high = macos / "too_new.dylib"
        _compile_probe(low, "14.0")
        _compile_probe(high, "15.0")
        bad = subprocess.run(
            [sys.executable, str(scanner), str(app), "--arch", "arm64", "--max", "14.0"],
            text=True,
            capture_output=True,
        )
        assert bad.returncode != 0, bad.stdout + bad.stderr
        assert "MINOS_TOO_HIGH" in (bad.stdout + bad.stderr)
        high.unlink()
        ok = subprocess.run(
            [sys.executable, str(scanner), str(app), "--arch", "arm64", "--max", "14.0"],
            text=True,
            capture_output=True,
        )
        assert ok.returncode == 0, ok.stdout + ok.stderr
        assert "MINOS_OK" in ok.stdout


if __name__ == "__main__":
    test_plist_minimum_is_macos_14()
    test_arm64_build_targets_macos_14_and_vendor_frameworks()
    test_packaging_scans_minos()
    test_scan_minos_rejects_higher_than_14()
    print("MACOS14_COMPAT_OK 4")
