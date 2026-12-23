#!/usr/bin/env python3
"""下载 Homebrew arm64_sonoma 瓶子，装出最低系统为 macOS 14 的 Rime 动态库。

snappy 1.3.1 没有 sonoma 瓶子，改用源码按 macOS 14 编译。
产物目录: vendor/macos14/arm64/Frameworks
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "vendor/macos14/arm64/Frameworks"
CACHE = Path.home() / ".hermes/cache/scratch/ld-macos14-bottles"
TARGET_MIN = "14.0"

BOTTLES = [
    ("gflags", "2.3.1", "libgflags.2.3.0.dylib", "libgflags.2.3.dylib"),
    ("glog", "0.7.1", "libglog.0.7.1.dylib", "libglog.2.dylib"),
    ("yaml-cpp", "0.9.0", "libyaml-cpp.0.9.0.dylib", "libyaml-cpp.0.9.dylib"),
    ("leveldb", "1.23_2", "libleveldb.1.23.0.dylib", "libleveldb.1.dylib"),
    ("marisa", "0.3.1", "libmarisa.0.3.1.dylib", "libmarisa.0.dylib"),
    ("opencc", "1.4.2", "libopencc.1.4.2.dylib", "libopencc.1.4.dylib"),
    ("librime", "1.17.0_2", "librime.1.17.0.dylib", "librime.1.dylib"),
]
PACKAGED_NAMES = {src: dest for _repo, _ver, src, dest in BOTTLES}
PACKAGED_NAMES.update(
    {
        "libgflags.2.3.dylib": "libgflags.2.3.dylib",
        "libglog.2.dylib": "libglog.2.dylib",
        "libyaml-cpp.0.9.dylib": "libyaml-cpp.0.9.dylib",
        "libleveldb.1.dylib": "libleveldb.1.dylib",
        "libmarisa.0.dylib": "libmarisa.0.dylib",
        "libopencc.1.4.dylib": "libopencc.1.4.dylib",
        "librime.1.dylib": "librime.1.dylib",
        "librime.dylib": "librime.1.dylib",
        "libsnappy.1.dylib": "libsnappy.1.dylib",
        "libsnappy.1.3.1.dylib": "libsnappy.1.dylib",
    }
)

SNAPPY_URL = "https://github.com/google/snappy/archive/refs/tags/1.3.1.tar.gz"


def http_json(url: str, headers: dict[str, str] | None = None) -> dict:
    req = urllib.request.Request(url, headers=headers or {"User-Agent": "LingdongIME-macos14"})
    with urllib.request.urlopen(req, timeout=60) as resp:
        return json.loads(resp.read())


def http_bytes(url: str, headers: dict[str, str] | None = None) -> bytes:
    req = urllib.request.Request(url, headers=headers or {"User-Agent": "LingdongIME-macos14"})
    with urllib.request.urlopen(req, timeout=120) as resp:
        return resp.read()


def ghcr_token(repo: str) -> str:
    data = http_json(
        f"https://ghcr.io/token?service=ghcr.io&scope=repository:homebrew/core/{repo}:pull"
    )
    return data["token"]


def bottle_blob(repo: str, version: str) -> bytes:
    token = ghcr_token(repo)
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.oci.image.index.v1+json",
        "User-Agent": "LingdongIME-macos14",
    }
    index = http_json(f"https://ghcr.io/v2/homebrew/core/{repo}/manifests/{version}", headers)
    digest = None
    for item in index.get("manifests", []):
        name = (item.get("annotations") or {}).get("org.opencontainers.image.ref.name", "")
        if name.endswith(".arm64_sonoma"):
            digest = item["digest"]
            break
    if not digest:
        raise SystemExit(f"{repo} {version} 没有 arm64_sonoma 瓶子")
    man_headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.oci.image.manifest.v1+json",
        "User-Agent": "LingdongIME-macos14",
    }
    manifest = http_json(
        f"https://ghcr.io/v2/homebrew/core/{repo}/manifests/{digest}", man_headers
    )
    layer = None
    for item in manifest.get("layers", []):
        media = item.get("mediaType", "")
        if "tar" in media or media.endswith("gzip"):
            layer = item["digest"]
            break
    if not layer:
        raise SystemExit(f"{repo} {version} sonoma 瓶子没有 tar 层")
    blob_headers = {
        "Authorization": f"Bearer {token}",
        "User-Agent": "LingdongIME-macos14",
    }
    return http_bytes(f"https://ghcr.io/v2/homebrew/core/{repo}/blobs/{layer}", blob_headers)


def extract_dylib(blob: bytes, dylib_name: str, dest: Path) -> None:
    CACHE.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="ld-bottle-") as td:
        tar_path = Path(td) / "bottle.tar.gz"
        tar_path.write_bytes(blob)
        with tarfile.open(tar_path, "r:gz") as tf:
            member = None
            for item in tf.getmembers():
                if item.isfile() and Path(item.name).name == dylib_name:
                    member = item
                    break
            if member is None:
                names = [Path(m.name).name for m in tf.getmembers() if m.isfile()]
                raise SystemExit(f"瓶子里没有 {dylib_name}: {names[:20]}")
            src = tf.extractfile(member)
            if src is None:
                raise SystemExit(f"无法读取 {dylib_name}")
            dest.write_bytes(src.read())


def minos_of(path: Path) -> str:
    out = subprocess.check_output(["otool", "-l", str(path)], text=True)
    for line in out.splitlines():
        line = line.strip()
        if line.startswith("minos "):
            return line.split()[1]
        if line.startswith("version ") and "LC_VERSION_MIN" in out:
            # fallback handled below
            pass
    # LC_VERSION_MIN_MACOSX uses "version X"
    import re

    match = re.search(r"cmd LC_BUILD_VERSION.*?\n\s*minos ([0-9.]+)", out, re.S)
    if match:
        return match.group(1)
    match = re.search(r"cmd LC_VERSION_MIN_MACOSX.*?\n\s*version ([0-9.]+)", out, re.S)
    if match:
        return match.group(1)
    raise SystemExit(f"读不到 minos: {path}")


def parse_ver(text: str) -> tuple[int, ...]:
    return tuple(int(p) for p in text.split("."))


def build_snappy(dest: Path) -> None:
    CACHE.mkdir(parents=True, exist_ok=True)
    src_tar = CACHE / "snappy-1.3.1.tar.gz"
    if not src_tar.exists():
        src_tar.write_bytes(http_bytes(SNAPPY_URL))
    with tempfile.TemporaryDirectory(prefix="ld-snappy-") as td:
        with tarfile.open(src_tar, "r:gz") as tf:
            tf.extractall(td)
        src_dir = next(Path(td).glob("snappy-*"))
        (src_dir / "snappy-stubs-public.h").write_text(
            "#ifndef THIRD_PARTY_SNAPPY_OPENSOURCE_SNAPPY_STUBS_PUBLIC_H_\n"
            "#define THIRD_PARTY_SNAPPY_OPENSOURCE_SNAPPY_STUBS_PUBLIC_H_\n"
            "#include <cstddef>\n"
            "#include <sys/uio.h>\n"
            "#define SNAPPY_MAJOR 1\n"
            "#define SNAPPY_MINOR 3\n"
            "#define SNAPPY_PATCHLEVEL 1\n"
            "#define SNAPPY_VERSION ((SNAPPY_MAJOR << 16) | (SNAPPY_MINOR << 8) | SNAPPY_PATCHLEVEL)\n"
            "namespace snappy {}\n"
            "#endif\n",
            encoding="utf-8",
        )
        (src_dir / "config.h").write_text(
            "#define HAVE_ATTRIBUTE_ALWAYS_INLINE 1\n"
            "#define HAVE_BUILTIN_CTZ 1\n"
            "#define HAVE_BUILTIN_EXPECT 1\n"
            "#define HAVE_BUILTIN_PREFETCH 1\n"
            "#define HAVE_FUNC_MMAP 1\n"
            "#define HAVE_FUNC_SYSCONF 1\n"
            "#define HAVE_SYS_MMAN_H 1\n"
            "#define HAVE_SYS_TIME_H 1\n"
            "#define HAVE_SYS_UIO_H 1\n"
            "#define HAVE_UNISTD_H 1\n"
            "#define SNAPPY_HAVE_NEON 1\n"
            "#define SNAPPY_IS_BIG_ENDIAN 0\n",
            encoding="utf-8",
        )
        sources = [
            src_dir / "snappy.cc",
            src_dir / "snappy-sinksource.cc",
            src_dir / "snappy-stubs-internal.cc",
        ]
        for src in sources:
            if not src.exists():
                raise SystemExit(f"snappy 源码缺文件: {src}")
        cmd = [
            "clang++",
            "-std=c++17",
            "-O2",
            "-dynamiclib",
            "-arch",
            "arm64",
            "-DHAVE_CONFIG_H",
            f"-mmacosx-version-min={TARGET_MIN}",
            f"-I{src_dir}",
            "-install_name",
            "@rpath/libsnappy.1.dylib",
            "-compatibility_version",
            "1.0.0",
            "-current_version",
            "1.3.1",
            "-o",
            str(dest),
            *[str(s) for s in sources],
        ]
        subprocess.check_call(cmd)


def relocate(frameworks: Path) -> None:
    mapping = {
        "librime.1.dylib": [
            ("/opt/homebrew/opt/glog/lib/libglog.2.dylib", "@rpath/libglog.2.dylib"),
            ("/opt/homebrew/opt/yaml-cpp/lib/libyaml-cpp.0.9.dylib", "@rpath/libyaml-cpp.0.9.dylib"),
            ("/opt/homebrew/opt/gflags/lib/libgflags.2.3.dylib", "@rpath/libgflags.2.3.dylib"),
            ("/opt/homebrew/opt/leveldb/lib/libleveldb.1.dylib", "@rpath/libleveldb.1.dylib"),
            ("/opt/homebrew/opt/marisa/lib/libmarisa.0.dylib", "@rpath/libmarisa.0.dylib"),
            ("/opt/homebrew/opt/opencc/lib/libopencc.1.4.dylib", "@rpath/libopencc.1.4.dylib"),
        ],
        "libglog.2.dylib": [
            ("/opt/homebrew/opt/gflags/lib/libgflags.2.3.dylib", "@rpath/libgflags.2.3.dylib"),
        ],
        "libleveldb.1.dylib": [
            ("/opt/homebrew/opt/snappy/lib/libsnappy.1.dylib", "@rpath/libsnappy.1.dylib"),
        ],
        "libopencc.1.4.dylib": [
            ("/opt/homebrew/opt/marisa/lib/libmarisa.0.dylib", "@rpath/libmarisa.0.dylib"),
        ],
    }
    for dylib in sorted(p for p in frameworks.glob("*.dylib") if p.is_file() and not p.is_symlink()):
        subprocess.check_call(["install_name_tool", "-id", f"@rpath/{dylib.name}", str(dylib)])
        for old, new in mapping.get(dylib.name, []):
            subprocess.run(
                ["install_name_tool", "-change", old, new, str(dylib)],
                check=False,
            )
        # Homebrew bottles often already use @@HOMEBREW_PREFIX@@ or absolute Cellar paths.
        linked = subprocess.check_output(["otool", "-L", str(dylib)], text=True)
        for line in linked.splitlines()[1:]:
            dep = line.strip().split(" (", 1)[0]
            base = Path(dep).name
            packaged = PACKAGED_NAMES.get(base)
            if packaged and dep != f"@rpath/{packaged}" and (
                dep.startswith("@rpath/") or dep.startswith("@@HOMEBREW_PREFIX@@")
            ):
                subprocess.check_call(
                    ["install_name_tool", "-change", dep, f"@rpath/{packaged}", str(dylib)]
                )
                continue
            if dep.startswith("@") or dep.startswith("/usr/lib") or dep.startswith("/System"):
                continue
            if packaged:
                subprocess.check_call(
                    ["install_name_tool", "-change", dep, f"@rpath/{packaged}", str(dylib)]
                )


def main() -> int:
    OUT.mkdir(parents=True, exist_ok=True)
    for repo, version, bottle_name, dest_name in BOTTLES:
        dest = OUT / dest_name
        print(f"=== fetch {repo} {version} -> {dest_name}")
        blob = bottle_blob(repo, version)
        sha = hashlib.sha256(blob).hexdigest()
        print(f"bottle_sha256 {sha}")
        extract_dylib(blob, bottle_name, dest)
        os.chmod(dest, 0o755)
    snappy = OUT / "libsnappy.1.dylib"
    print("=== build snappy 1.3.1 for macOS 14 ===")
    build_snappy(snappy)
    os.chmod(snappy, 0o755)
    rime_link = OUT / "librime.dylib"
    if rime_link.exists() or rime_link.is_symlink():
        rime_link.unlink()
    rime_link.symlink_to("librime.1.dylib")
    relocate(OUT)
    bad = []
    for dylib in sorted(p for p in OUT.glob("*.dylib") if p.is_file() and not p.is_symlink()):
        minos = minos_of(dylib)
        print(f"minos {minos} {dylib.name}")
        if parse_ver(minos) > parse_ver(TARGET_MIN):
            bad.append((dylib.name, minos))
        arch = subprocess.check_output(["lipo", "-archs", str(dylib)], text=True).strip()
        if arch != "arm64":
            raise SystemExit(f"{dylib.name} 架构不是 arm64: {arch}")
        linked = subprocess.check_output(["otool", "-L", str(dylib)], text=True)
        if "HOMEBREW" in linked or "/opt/homebrew" in linked:
            raise SystemExit(f"{dylib.name} 仍指向 Homebrew:\n{linked}")
    if bad:
        raise SystemExit(f"仍有高于 macOS 14 的库: {bad}")
    print(f"MACOS14_FRAMEWORKS_OK {OUT}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
