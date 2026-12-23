#!/usr/bin/env bash
# 用刚出的 DMG 整包装机（走系统授权框，不代输密码）。
# 用法：tools/install_from_dmg.sh <DMG 路径> [备份名]
# LD_INSTALL_DRY_RUN=1 时只生成并校验脚本，不弹授权、不装机。
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
DMG_ARG="${1:?用法: tools/install_from_dmg.sh <DMG 路径> [备份名]}"
test -f "$DMG_ARG" || { echo "DMG 不存在: $DMG_ARG" >&2; exit 2; }
DMG_DIR="$(cd "$(dirname "$DMG_ARG")" && pwd)"
DMG="$DMG_DIR/$(basename "$DMG_ARG")"
STAMP="$(date +%Y%m%d-%H%M%S)"
BACKUP="${2:-/tmp/replaced-lingdong-${STAMP}.replaced}"
TARGET="/Library/Input Methods/LingdongInputMethod.app"
VERIFY_PY="$ROOT/tools/verify_bundle.py"

ENVFILE="$(mktemp "${TMPDIR:-/tmp}/ld-install-env.XXXXXX")"
ROOTSH="$(mktemp "${TMPDIR:-/tmp}/ld-install-root.XXXXXX")"
LOG="$(mktemp /tmp/ld-install-log.XXXXXX)"
chmod 600 "$ENVFILE" "$LOG"
trap 'rm -f "$ENVFILE" "$ROOTSH"' EXIT

/usr/bin/python3 - "$ENVFILE" "$DMG" "$BACKUP" "$TARGET" "$LOG" "$VERIFY_PY" <<'PYEOF'
import shlex
import sys

env_path, dmg, backup, target, log, verify_py = sys.argv[1:7]
with open(env_path, "w", encoding="utf-8") as f:
    for key, val in (
        ("DMG", dmg),
        ("BACKUP", backup),
        ("TARGET", target),
        ("LOG", log),
        ("VERIFY_PY", verify_py),
    ):
        f.write(f"{key}={shlex.quote(val)}\n")
PYEOF

cat > "$ROOTSH" <<'EOF'
#!/bin/bash
set -euo pipefail
ENVFILE="${1:?missing env file}"
test -f "$ENVFILE" && test ! -L "$ENVFILE"
# shellcheck disable=SC1090
source "$ENVFILE"
test -f "$LOG" && test ! -L "$LOG"
exec > "$LOG" 2>&1
set -x
id -u

test -f "$DMG" || { echo "MISSING_DMG"; exit 10; }
MNT="$(mktemp -d /tmp/ld-mnt.XXXXXX)"
STAGE="${TARGET}.new"
cleanup() {
  /usr/bin/hdiutil detach "$MNT" >/dev/null 2>&1 || true
  rmdir "$MNT" >/dev/null 2>&1 || true
}
trap cleanup EXIT

/usr/bin/hdiutil attach -readonly -nobrowse -mountpoint "$MNT" "$DMG" >/dev/null || exit 11
SRC="$MNT/LingdongInputMethod.app"
test -d "$SRC" || exit 12
test -f "$SRC/Contents/Info.plist" || exit 12

APP_VER="$(/usr/libexec/PlistBuddy -c 'Print :CFBundleShortVersionString' "$SRC/Contents/Info.plist" 2>/dev/null || true)"
test -n "$APP_VER" || { echo "NO_VERSION"; exit 12; }
APP_ARCH="$(/usr/bin/lipo -archs "$SRC/Contents/MacOS/LingdongInputMethod" 2>/dev/null | awk '{print $1}')"
case "$APP_ARCH" in
  arm64|x86_64) ;;
  *) echo "BAD_ARCH=$APP_ARCH"; exit 19 ;;
esac

/usr/bin/codesign --verify --deep --strict "$SRC" || { echo "SRC_CODESIGN_FAIL"; exit 20; }
/usr/bin/lipo -verify_arch "$APP_ARCH" "$SRC/Contents/MacOS/LingdongInputMethod" || { echo "SRC_ARCH_FAIL"; exit 20; }
/usr/bin/lipo -verify_arch "$APP_ARCH" "$SRC/Contents/Resources/bin/select_ime" || { echo "SRC_SELECT_ARCH_FAIL"; exit 20; }
if [ -f "$VERIFY_PY" ]; then
  /usr/bin/python3 "$VERIFY_PY" verify "$SRC" --arch "$APP_ARCH" --version "$APP_VER" || { echo "PREINSTALL_VERIFY_FAIL"; exit 20; }
fi
test -f "$SRC/Contents/Resources/daemon/app_native_d.py" || { echo "NO_BOOT_SHELL"; exit 12; }
[ "$(stat -f%z "$SRC/Contents/Resources/daemon/app_native_d.py")" = "187" ] || { echo "BAD_BOOT_SHELL"; exit 12; }
test -d "$SRC/Contents/Resources/models" || { echo "NO_MODELS"; exit 12; }

rm -rf "$STAGE" 2>/dev/null || true
/usr/bin/ditto "$SRC" "$STAGE" || { echo "DITTO_FAIL rc=$?"; rm -rf "$STAGE" 2>/dev/null || true; exit 13; }
/bin/chmod -R a+rX "$STAGE"
test -f "$STAGE/Contents/Info.plist" || { echo "NO_PLIST"; rm -rf "$STAGE" 2>/dev/null || true; exit 14; }
test -d "$STAGE/Contents/Resources/models" || { echo "NO_MODELS"; rm -rf "$STAGE" 2>/dev/null || true; exit 15; }
/usr/bin/codesign --verify --deep --strict "$STAGE" || { echo "STAGE_CODESIGN_FAIL"; rm -rf "$STAGE" 2>/dev/null || true; exit 21; }

OLD_MOVED=0
if [ -d "$TARGET" ]; then
  if ! mv "$TARGET" "$BACKUP"; then
    echo "BACKUP_MOVE_FAIL"
    rm -rf "$STAGE" 2>/dev/null || true
    exit 16
  fi
  OLD_MOVED=1
fi

if ! mv "$STAGE" "$TARGET"; then
  echo "TARGET_SWAP_FAIL"
  if [ "$OLD_MOVED" = "1" ] && [ -d "$BACKUP" ] && [ ! -e "$TARGET" ]; then
    mv "$BACKUP" "$TARGET" >/dev/null 2>&1 || true
  fi
  rm -rf "$STAGE" 2>/dev/null || true
  exit 17
fi

if ! /usr/sbin/chown -R root:wheel "$TARGET"; then
  echo "CHOWN_FAIL"
  rm -rf "$TARGET" 2>/dev/null || true
  if [ "$OLD_MOVED" = "1" ] && [ -d "$BACKUP" ] && [ ! -e "$TARGET" ]; then
    mv "$BACKUP" "$TARGET" >/dev/null 2>&1 || true
  fi
  exit 18
fi

/usr/bin/xattr -dr com.apple.quarantine "$TARGET" 2>/dev/null || true
/usr/libexec/PlistBuddy -c 'Print :CFBundleShortVersionString' "$TARGET/Contents/Info.plist"
echo INSTALL_DONE
EOF
chmod 755 "$ROOTSH"
/bin/bash -n "$ROOTSH"

if [ "${LD_INSTALL_DRY_RUN:-0}" = "1" ]; then
  /bin/bash -c 'set -euo pipefail; source "$1"; test -f "$DMG" && test -n "$BACKUP" && test -n "$TARGET" && test -f "$LOG"' _ "$ENVFILE"
  echo "DRY_RUN_OK"
  exit 0
fi

/usr/bin/osascript -e "do shell script \"/bin/bash '$ROOTSH' '$ENVFILE'\" with administrator privileges with prompt \"安装灵动输入法\"" >/dev/null
grep -q INSTALL_DONE "$LOG" || { echo "装机脚本没跑完，日志: $LOG" >&2; tail -20 "$LOG" >&2; exit 1; }
test -f "$TARGET/Contents/Info.plist" || { echo "装完缺 Info.plist，包是坏的，日志: $LOG" >&2; exit 1; }

LSREG="/System/Library/Frameworks/CoreServices.framework/Versions/A/Frameworks/LaunchServices.framework/Versions/A/Support/lsregister"
"$LSREG" -u "$BACKUP" >/dev/null 2>&1 || true
"$LSREG" -f "$TARGET" >/dev/null 2>&1 || true

MY_UID="$(id -u)"
stop_scoped_pids() {
  local pat="$1"
  local pids
  pids="$(/usr/bin/pgrep -u "$MY_UID" -f "$pat" 2>/dev/null || true)"
  if [ -n "$pids" ]; then
    /bin/kill -TERM $pids 2>/dev/null || true
    /bin/sleep 0.3
    pids="$(/usr/bin/pgrep -u "$MY_UID" -f "$pat" 2>/dev/null || true)"
    if [ -n "$pids" ]; then
      /bin/kill -KILL $pids 2>/dev/null || true
    fi
  fi
}

stop_scoped_pids "^/Library/Input Methods/LingdongInputMethod\\.app/Contents/MacOS/LingdongInputMethod"
stop_scoped_pids "/Library/Input Methods/LingdongInputMethod\\.app/Contents/Resources/daemon/app_native_d\\.py"

/usr/bin/pkill -u "$MY_UID" -x TextInputMenuAgent 2>/dev/null || true
/usr/bin/pkill -u "$MY_UID" -KILL -x TextInputSwitcher 2>/dev/null || true

for _ in 1 2 3 4 5 6; do
  if /usr/bin/pgrep -u "$MY_UID" -x TextInputMenuAgent >/dev/null 2>&1; then
    break
  fi
  sleep 0.5
done

"$TARGET/Contents/Resources/bin/select_ime" select >/dev/null 2>&1 || true
sleep 1.0
if ! /usr/bin/pgrep -u "$MY_UID" -f "^/Library/Input Methods/LingdongInputMethod\\.app/Contents/MacOS/LingdongInputMethod" >/dev/null 2>&1; then
  open -g "$TARGET" >/dev/null 2>&1 || true
  sleep 1.5
fi

echo "=== 装机核验 ==="
/usr/libexec/PlistBuddy -c 'Print :CFBundleShortVersionString' "$TARGET/Contents/Info.plist"
/usr/bin/shasum -a 256 "$TARGET/Contents/MacOS/LingdongInputMethod" "$TARGET/Contents/Resources/bin/select_ime"
stat -f "壳 %z B" "$TARGET/Contents/Resources/daemon/app_native_d.py"
ls -ld "$TARGET"
/usr/bin/pgrep -u "$MY_UID" -fl "/Library/Input Methods/LingdongInputMethod\\.app" || echo "（未自启：输入源可能需要重选）"
ps -axo pid,lstart,command | grep '[T]extInputMenuAgent' || echo "（TextInputMenuAgent 未运行）"
ps -axo pid,lstart,command | grep '[T]extInputSwitcher' || echo "（TextInputSwitcher 按需启动，当前未常驻属正常）"
echo "旧包: $BACKUP"
echo "root 日志: $LOG"
