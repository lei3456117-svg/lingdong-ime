#!/usr/bin/env bash
# 把已按 macOS 14 重编的 llama 库装进 app 的 python-isolated。
# 用法: tools/install_macos14_llama.sh <LingdongInputMethod.app> <arm64|x86_64>
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
APP="${1:?用法: tools/install_macos14_llama.sh <app> <arm64|x86_64>}"
ARCH="${2:?用法: tools/install_macos14_llama.sh <app> <arm64|x86_64>}"

if [ "$ARCH" != "arm64" ]; then
  echo "Intel 包沿用底座里已低于 macOS 14 的 llama 库，跳过替换"
  exit 0
fi

SRC="$ROOT/vendor/macos14/arm64/llama"
test -d "$SRC" || { echo "缺少 $SRC，请先运行 tools/rebuild_llama_macos14.sh" >&2; exit 1; }

SP="$APP/Contents/Resources/python-isolated/lib/python3.12/site-packages"
for dest in "$SP/llama_cpp/lib" "$SP/lib"; do
  test -d "$dest" || { echo "缺少目标目录: $dest" >&2; exit 1; }
  copied=0
  for src in "$SRC"/*.dylib; do
    [ -f "$src" ] || continue
    base="$(basename "$src")"
    if [ -e "$dest/$base" ] || [ -L "$dest/$base" ]; then
      cp "$src" "$dest/$base"
      copied=$((copied + 1))
    fi
  done
  echo "llama_copied $copied -> $dest"
  test "$copied" -gt 0 || { echo "没有替换到任何 llama 库: $dest" >&2; exit 1; }
done
