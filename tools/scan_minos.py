#!/usr/bin/env python3
"""扫描 app 内所有 Mach-O 的最低系统版本。不把 SDK 当 minos。

用法:
  tools/scan_minos.py <app> [--arch arm64|x86_64] [--max 14.0] [--json out.json]

未指定 --arch 时，按主程序架构扫描。任一文件 minos 高于 --max 则退出 1。
"""
from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

MAGIC = {
    bytes.fromhex(s)
    for s in "feedface feedfacf cefaedfe cffaedfe cafebabe bebafeca cafebabf bfbafeca".split()
}


def parse_ver(text: str) -> tuple[int, ...]:
    return tuple(int(part) for part in text.split("."))


def macho_arches(path: Path) -> list[str]:
    out = subprocess.check_output(["lipo", "-archs", str(path)], text=True)
    return out.split()


def minos_for_arch(path: Path, arch: str) -> tuple[str, str]:
    out = subprocess.check_output(["otool", "-arch", arch, "-l", str(path)], text=True)
    vals: list[tuple[str, str]] = []
    for block in re.split(r"(?m)^Load command \d+\s*$", out)[1:]:
        if "cmd LC_BUILD_VERSION" in block:
            if not re.search(r"(?m)^\s*platform (?:1|MACOS|macos)\s*$", block):
                raise ValueError(f"{path}: 非 macOS 平台\n{block}")
            match = re.search(r"\bminos ([0-9.]+)", block)
            if not match:
                raise ValueError(f"{path}: LC_BUILD_VERSION 缺 minos")
            vals.append(("LC_BUILD_VERSION", match.group(1)))
        elif "cmd LC_VERSION_MIN_MACOSX" in block:
            match = re.search(r"\bversion ([0-9.]+)", block)
            if not match:
                raise ValueError(f"{path}: LC_VERSION_MIN_MACOSX 缺 version")
            vals.append(("LC_VERSION_MIN_MACOSX", match.group(1)))
    if len(vals) != 1:
        raise ValueError(f"{path}: 无法唯一确定 minos: {vals}")
    return vals[0]


def scan_file(path: Path, app: Path, want_arch: str) -> dict | None:
    with path.open("rb") as fh:
        magic = fh.read(4)
    if magic not in MAGIC:
        return None
    arches = macho_arches(path)
    if want_arch not in arches:
        raise ValueError(f"缺 {want_arch}: {path}")
    cmd, minos = minos_for_arch(path, want_arch)
    return {
        "file": str(path.relative_to(app)),
        "arch": sorted(arches),
        "cmd": cmd,
        "minos": minos,
    }


def detect_arch(app: Path) -> str:
    main = app / "Contents/MacOS/LingdongInputMethod"
    arches = macho_arches(main)
    if arches == ["arm64"]:
        return "arm64"
    if arches == ["x86_64"]:
        return "x86_64"
    raise SystemExit(f"无法从主程序判断架构: {arches}")


def scan_app(app: Path, arch: str) -> list[dict]:
    files = sorted(p for p in app.rglob("*") if p.is_file() and not p.is_symlink())
    rows: list[dict] = []
    with ThreadPoolExecutor(6) as pool:
        for row in pool.map(lambda p: scan_file(p, app, arch), files):
            if row:
                rows.append(row)
    return rows


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("app")
    parser.add_argument("--arch", choices=("arm64", "x86_64"))
    parser.add_argument("--max", dest="max_minos")
    parser.add_argument("--json")
    args = parser.parse_args()

    app = Path(args.app).resolve()
    if not app.is_dir():
        print(f"app 不存在: {app}", file=sys.stderr)
        return 2
    arch = args.arch or detect_arch(app)
    rows = scan_app(app, arch)
    if not rows:
        print("未找到 Mach-O", file=sys.stderr)
        return 2
    maximum = max((row["minos"] for row in rows), key=parse_ver)
    highest = [row["file"] for row in rows if row["minos"] == maximum]
    summary = {
        "total": len(rows),
        "arch": arch,
        "architectures": dict(Counter("+ ".join(row["arch"]) for row in rows)),
        "commands": dict(Counter(row["cmd"] for row in rows)),
        "maximum": maximum,
        "highest": highest,
        "max_allowed": args.max_minos,
    }
    payload = {"summary": summary, "files": rows}
    if args.json:
        Path(args.json).write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(summary)
    if args.max_minos and parse_ver(maximum) > parse_ver(args.max_minos):
        print(
            f"MINOS_TOO_HIGH maximum={maximum} allowed={args.max_minos} files={highest[:12]}",
            file=sys.stderr,
        )
        return 1
    if args.max_minos:
        print(f"MINOS_OK maximum={maximum} allowed={args.max_minos}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
