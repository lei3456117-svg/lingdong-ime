#!/usr/bin/env python3
"""从 rime/librime 官方 1.17.0 universal 发布包提取 x86_64 librime（minos 10.15）。

产物目录: vendor/macos11/x86_64/Frameworks/
"""
from __future__ import annotations

import hashlib
import os
import re
import subprocess
import sys
import tarfile
import tempfile
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "vendor/macos11/x86_64/Frameworks"
CACHE = Path.home() / ".hermes/cache/scratch/ld-macos11-src"
TAR_NAME = "rime-33e7814-macOS-universal.tar.bz2"
TAR_URL = f"https://github.com/rime/librime/releases/download/1.17.0/{TAR_NAME}"
EXPECTED_SHA256 = "11d8dc663c6ec06d5ccb6111ba664a9e7b631b703ac6acd07cffbac664021850"
TARGET_MIN = "11.0"


def minos_of(path: Path) -> str:
    out = subprocess.check_output(["otool", "-l", "-arch", "x86_64", str(path)], text=True)
    m = re.search(r"cmd LC_BUILD_VERSION.*?\n\s*minos ([0-9.]+)", out, re.S)
    if m:
        return m.group(1)
    m = re.search(r"cmd LC_VERSION_MIN_MACOSX.*?\n\s*version ([0-9.]+)", out, re.S)
    if m:
        return m.group(1)
    raise SystemExit(f"读不到 minos: {path}")


def parse_ver(text: str) -> tuple[int, ...]:
    return tuple(int(p) for p in text.split("."))


def main() -> int:
    CACHE.mkdir(parents=True, exist_ok=True)
    tar_path = CACHE / TAR_NAME
    if not tar_path.exists():
        req = urllib.request.Request(TAR_URL, headers={"User-Agent": "LingdongIME-macos11"})
        with urllib.request.urlopen(req, timeout=180) as resp:
            tar_path.write_bytes(resp.read())
    actual = hashlib.sha256(tar_path.read_bytes()).hexdigest()
    if actual != EXPECTED_SHA256:
        raise SystemExit(f"SHA-256 不匹配: {actual} != {EXPECTED_SHA256}")

    OUT.mkdir(parents=True, exist_ok=True)
    for old in OUT.glob("*.dylib"):
        old.unlink()
    with tempfile.TemporaryDirectory(prefix="ld-rime11-") as td:
        with tarfile.open(tar_path, "r:bz2") as tf:
            tf.extractall(td)
        src = Path(td) / "dist/lib/librime.1.17.0.dylib"
        if not src.is_file():
            raise SystemExit(f"发布包缺少 {src.name}")
        dest = OUT / "librime.1.dylib"
        subprocess.check_call(["lipo", "-thin", "x86_64", str(src), "-output", str(dest)])
        subprocess.check_call(["install_name_tool", "-id", "@rpath/librime.1.dylib", str(dest)])
        os.chmod(dest, 0o755)
        subprocess.check_call(["codesign", "--force", "--sign", "-", str(dest)])
        link = OUT / "librime.dylib"
        link.symlink_to("librime.1.dylib")

        arch = subprocess.check_output(["lipo", "-archs", str(dest)], text=True).strip()
        if arch != "x86_64":
            raise SystemExit(f"架构不是 x86_64: {arch}")
        minos = minos_of(dest)
        if parse_ver(minos) > parse_ver(TARGET_MIN):
            raise SystemExit(f"minos 过高: {minos} > {TARGET_MIN}")
        linked = subprocess.check_output(["otool", "-L", str(dest)], text=True)
        if "HOMEBREW" in linked or "/opt/homebrew" in linked:
            raise SystemExit(f"仍指向 Homebrew:\n{linked}")
        print(f"MACOS11_X86_FRAMEWORKS_OK minos={minos} arch={arch} out={OUT}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
