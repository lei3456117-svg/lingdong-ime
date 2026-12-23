#!/usr/bin/env bash
# 核对 .app 内加密 .so 是否对应当前 source-python。对不上就失败。
# 用法：tools/check_app_payload.sh <LingdongInputMethod.app>
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
APP="${1:?用法: tools/check_app_payload.sh <LingdongInputMethod.app>}"
DAEMON="$APP/Contents/Resources/daemon"

shopt -s nullglob
SO_FILES=("$DAEMON"/lingdong_runtime.*.so)
if [ "${#SO_FILES[@]}" -ne 1 ]; then
  echo "daemon .so 数量异常: ${SO_FILES[*]:-none}" >&2
  exit 1
fi

PY312="${LD_PYTHON312:-}"
if [ -z "$PY312" ]; then
  if command -v python3.12 >/dev/null 2>&1; then
    PY312="$(command -v python3.12)"
  elif [ -x "$HOME/.local/bin/python3.12" ]; then
    PY312="$HOME/.local/bin/python3.12"
  else
    echo "找不到 python3.12，无法 inspect_payload" >&2
    exit 1
  fi
fi

"$PY312" "$ROOT/tools/inspect_payload.py" "${SO_FILES[0]}" "$ROOT/source-python"
