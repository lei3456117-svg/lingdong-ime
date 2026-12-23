#!/usr/bin/env bash
# 用当前 source-python 重编加密 daemon，并立刻 inspect_payload 核对。
# 用法：tools/rebuild_daemon.sh <arm64|x86_64> <out_daemon_dir>
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
ARCH="${1:?用法: tools/rebuild_daemon.sh <arm64|x86_64> <out_daemon_dir>}"
OUT_DIR="${2:?用法: tools/rebuild_daemon.sh <arm64|x86_64> <out_daemon_dir>}"

case "$ARCH" in
  arm64)  WANT_MACHINE="arm64";  TRIPLE="arm64-apple-macosx14.0" ;;
  x86_64) WANT_MACHINE="x86_64"; TRIPLE="x86_64-apple-macosx13.0" ;;
  *) echo "未知架构: $ARCH" >&2; exit 2 ;;
esac

pick_python312() {
  local want_machine="$1"
  local cand machine
  local candidates=()
  if [ -n "${LD_PYTHON312:-}" ]; then
    candidates+=("$LD_PYTHON312")
  fi
  if command -v python3.12 >/dev/null 2>&1; then
    candidates+=("$(command -v python3.12)")
  fi
  candidates+=("$HOME/.local/bin/python3.12")
  local uv
  for uv in "$HOME/.local/share/uv/python"/cpython-3.12.*-macos-*-none/bin/python3.12; do
    [ -x "$uv" ] && candidates+=("$uv")
  done
  for cand in "${candidates[@]}"; do
    [ -x "$cand" ] || continue
    machine="$("$cand" -c 'import platform; print(platform.machine())' 2>/dev/null || true)"
    if [ "$machine" = "$want_machine" ]; then
      echo "$cand"
      return 0
    fi
  done
  return 1
}

# 字节码由本机 python3.12 生成即可；x86 的 python 在 Rosetta 下会把 clang/xcrun 拉成 x86，
# 而本机 CommandLineTools 只有 arm64，交叉编译必须走宿主 clang + 目标架构 Python.h。
HOST_MACHINE="$(uname -m)"
PY312="$(pick_python312 "$HOST_MACHINE")" || { echo "找不到本机 python3.12，无法重编 daemon" >&2; exit 1; }
PY_INC_PY="$(pick_python312 "$WANT_MACHINE")" || { echo "找不到 $ARCH 的 python3.12 头文件来源" >&2; exit 1; }
PY_INCLUDE="$("$PY_INC_PY" -c 'import sysconfig; print(sysconfig.get_path("include"))')"
test -f "$PY_INCLUDE/Python.h" || { echo "缺少 Python.h: $PY_INCLUDE" >&2; exit 1; }

mkdir -p "$OUT_DIR"
echo "=== 用当前源码重编 daemon ($ARCH) ==="
"$PY312" "$ROOT/source-python/bin/build_encrypted_daemon.py" \
  "$ROOT/source-python" "$OUT_DIR" "$TRIPLE" "$PY_INCLUDE"

SO_FILE="$OUT_DIR/lingdong_runtime.cpython-312-darwin.so"
test -f "$SO_FILE" || { echo "重编后缺少 $SO_FILE" >&2; exit 1; }
test "$(stat -f%z "$OUT_DIR/app_native_d.py")" = "187" || { echo "引导壳不是 187B" >&2; exit 1; }

echo "=== inspect_payload 核对当前源码 ==="
"$PY312" "$ROOT/tools/inspect_payload.py" "$SO_FILE" "$ROOT/source-python"
