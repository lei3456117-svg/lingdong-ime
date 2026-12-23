#!/usr/bin/env bash
# 按 macOS 14 重编 llama-cpp-python 0.3.36，供 arm64 包内润色使用。
# 产物: vendor/macos14/arm64/llama/
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
OUT="$ROOT/vendor/macos14/arm64/llama"
WORKDIR="${HOME}/.hermes/cache/scratch/ld-llama-macos14"
CMAKE_CACHE="${HOME}/.hermes/cache/scratch/ld-cmake-3.31.12"
CMAKE_TGZ="${CMAKE_CACHE}/cmake-3.31.12-macos-universal.tar.gz"
CMAKE_URL="https://github.com/Kitware/CMake/releases/download/v3.31.12/cmake-3.31.12-macos-universal.tar.gz"
PY312="${LD_PYTHON312:-}"
if [ -z "$PY312" ]; then
  if [ -x "$HOME/.local/bin/python3.12" ]; then
    PY312="$HOME/.local/bin/python3.12"
  elif command -v python3.12 >/dev/null 2>&1; then
    PY312="$(command -v python3.12)"
  else
    echo "找不到 python3.12" >&2
    exit 1
  fi
fi

ensure_cmake() {
  if command -v cmake >/dev/null 2>&1; then
    return 0
  fi
  local cmake_bin
  cmake_bin="$(find "$CMAKE_CACHE" -type f -name cmake -perm -111 2>/dev/null | head -n 1 || true)"
  if [ -n "$cmake_bin" ]; then
    export PATH="$(dirname "$cmake_bin"):$PATH"
    return 0
  fi
  mkdir -p "$CMAKE_CACHE"
  echo "=== 下载便携 cmake 3.31.12（不装进系统） ==="
  curl -L --fail --retry 3 -o "$CMAKE_TGZ" "$CMAKE_URL"
  tar -xzf "$CMAKE_TGZ" -C "$CMAKE_CACHE"
  cmake_bin="$(find "$CMAKE_CACHE" -type f -name cmake -perm -111 | head -n 1)"
  test -n "$cmake_bin" || { echo "解压后找不到 cmake" >&2; exit 1; }
  export PATH="$(dirname "$cmake_bin"):$PATH"
}

ensure_cmake
cmake --version | head -n 1

rm -rf "$WORKDIR"
mkdir -p "$WORKDIR" "$OUT"
"$PY312" -m venv "$WORKDIR/venv"
# shellcheck disable=SC1091
source "$WORKDIR/venv/bin/activate"
python -m pip install -U pip setuptools wheel >/dev/null
export MACOSX_DEPLOYMENT_TARGET=14.0
export CMAKE_ARGS="-DCMAKE_OSX_DEPLOYMENT_TARGET=14.0 -DCMAKE_OSX_ARCHITECTURES=arm64 -DCMAKE_BUILD_TYPE=Release"
export CMAKE_OSX_DEPLOYMENT_TARGET=14.0
python -m pip install --no-binary llama-cpp-python 'llama-cpp-python==0.3.36'

SITE="$(python -c 'import llama_cpp, pathlib; print(pathlib.Path(llama_cpp.__file__).resolve().parent)')"
SP="$(python -c 'import llama_cpp, pathlib; print(pathlib.Path(llama_cpp.__file__).resolve().parent.parent)')"
rm -rf "$OUT"
mkdir -p "$OUT"
# 包内同时存在 llama_cpp/lib 与 site-packages/lib 两套库，两边都要替换。
if [ -d "$SITE/lib" ]; then
  cp -R "$SITE/lib/." "$OUT/"
else
  echo "重编后找不到 llama_cpp/lib" >&2
  exit 1
fi
if [ -d "$SP/lib" ]; then
  cp -R "$SP/lib/." "$OUT/"
fi

python3 - <<PY
import subprocess, sys
from pathlib import Path
out = Path("$OUT")
bad = []
found = 0
for p in sorted(out.glob("*.dylib")):
    if p.is_symlink():
        continue
    found += 1
    text = subprocess.check_output(["otool", "-l", str(p)], text=True)
    minos = None
    for line in text.splitlines():
        s = line.strip()
        if s.startswith("minos "):
            minos = s.split()[1]
            break
    if minos is None:
        raise SystemExit(f"读不到 minos: {p}")
    print(f"minos {minos} {p.name}")
    parts = tuple(int(x) for x in minos.split("."))
    if parts > (14, 0):
        bad.append((p.name, minos))
if found == 0:
    raise SystemExit("重编后没有 llama dylib")
if bad:
    raise SystemExit(f"llama 库仍高于 macOS 14: {bad}")
print("MACOS14_LLAMA_OK", out)
PY
