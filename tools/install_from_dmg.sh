#!/usr/bin/env bash
# 用刚出的 DMG 整包装机（走系统授权框，不代输密码）。
# 关键：把 root 侧动作写进独立脚本，再让 osascript 只执行 `/bin/bash <脚本>`。
# 直接把多行 shell 塞进 AppleScript 字符串会丢特权（实测 ditto 报 Operation not permitted），别再用那种写法。
# 用法：tools/install_from_dmg.sh <DMG 路径> [备份名]
set -euo pipefail
DMG="$(cd "$(dirname "$1")" && pwd)/$(basename "$1")"
STAMP="$(date +%Y%m%d-%H%M%S)"
BACKUP="${2:-/tmp/replaced-$(basename "$DMG" .dmg)-$STAMP.app.replaced}"
TARGET="/Library/Input Methods/LingdongInputMethod.app"
ROOTSH="$(mktemp -t ld-install)"
trap 'rm -f "$ROOTSH"' EXIT
LOG="/tmp/ld-install-$(date +%H%M%S).log"

cat > "$ROOTSH" <<EOF
#!/bin/bash
exec > "$LOG" 2>&1
set -x
id -u
DMG="$DMG"
BACKUP="$BACKUP"
TARGET="$TARGET"
MNT="\$(mktemp -d /tmp/ld-mnt.XXXX)"
trap '/usr/bin/hdiutil detach "\$MNT" >/dev/null 2>&1 || true; rmdir "\$MNT" >/dev/null 2>&1 || true' EXIT
/usr/bin/hdiutil attach -readonly -nobrowse -mountpoint "\$MNT" "\$DMG" >/dev/null || exit 11
SRC="\$MNT/LingdongInputMethod.app"
test -d "\$SRC" || exit 12
STAGE="\$TARGET.new"
rm -rf "\$STAGE" 2>/dev/null
/usr/bin/ditto "\$SRC" "\$STAGE" || { echo "DITTO_FAIL rc=\$?"; rm -rf "\$STAGE" 2>/dev/null; exit 13; }
test -f "\$STAGE/Contents/Info.plist" || { echo "NO_PLIST"; rm -rf "\$STAGE" 2>/dev/null; exit 14; }
test -d "\$STAGE/Contents/Resources/models" || { echo "NO_MODELS"; rm -rf "\$STAGE" 2>/dev/null; exit 15; }
test -d "\$TARGET" && mv "\$TARGET" "\$BACKUP"
mv "\$STAGE" "\$TARGET"
/usr/sbin/chown -R root:wheel "\$TARGET"
/usr/bin/xattr -dr com.apple.quarantine "\$TARGET" 2>/dev/null || true
/usr/libexec/PlistBuddy -c 'Print :CFBundleShortVersionString' "\$TARGET/Contents/Info.plist"
echo INSTALL_DONE
EOF
chmod 755 "$ROOTSH"

/usr/bin/osascript -e "do shell script \"/bin/bash $ROOTSH\" with administrator privileges with prompt \"安装灵动输入法\"" >/dev/null
grep -q INSTALL_DONE "$LOG" || { echo "装机脚本没跑完，日志: $LOG" >&2; tail -20 "$LOG" >&2; exit 1; }
test -f "$TARGET/Contents/Info.plist" || { echo "装完缺 Info.plist，包是坏的，日志: $LOG" >&2; exit 1; }

# LaunchServices 注册库按当前登录用户维护，必须在用户态注销旧备份并注册新包
LSREG="/System/Library/Frameworks/CoreServices.framework/Versions/A/Frameworks/LaunchServices.framework/Versions/A/Support/lsregister"
"$LSREG" -u "$BACKUP" >/dev/null 2>&1 || true
"$LSREG" -f "$TARGET" >/dev/null 2>&1 || true

killall -9 LingdongInputMethod 2>/dev/null || true
pkill -9 -f "daemon/app_native_d.py" 2>/dev/null || true
killall TextInputMenuAgent 2>/dev/null || true
killall -9 TextInputSwitcher 2>/dev/null || true

# 等待 launchd (KeepAlive=true) 自动拉起 TextInputMenuAgent（TextInputSwitcher 无 KeepAlive，按需启动）
MENU_PID=""
for _ in 1 2 3 4 5 6; do
  MENU_PID="$(pgrep -x TextInputMenuAgent 2>/dev/null | head -n 1 || true)"
  if [ -n "$MENU_PID" ]; then
    break
  fi
  sleep 0.5
done

"$TARGET/Contents/Resources/bin/select_ime" select >/dev/null 2>&1 || true
sleep 1.0
if ! pgrep -fl "LingdongInputMethod.app" >/dev/null 2>&1; then
  open -g "$TARGET" >/dev/null 2>&1 || true
  sleep 1.5
fi

echo "=== 装机核验 ==="
/usr/libexec/PlistBuddy -c 'Print :CFBundleShortVersionString' "$TARGET/Contents/Info.plist"
/usr/bin/shasum -a 256 "$TARGET/Contents/MacOS/LingdongInputMethod" "$TARGET/Contents/Resources/bin/select_ime"
stat -f "壳 %z B" "$TARGET/Contents/Resources/daemon/app_native_d.py"
ls -ld "$TARGET"
pgrep -fl "LingdongInputMethod.app" || echo "（未自启：输入源可能需要重选）"
ps -axo pid,lstart,command | grep '[T]extInputMenuAgent' || echo "（TextInputMenuAgent 未运行）"
ps -axo pid,lstart,command | grep '[T]extInputSwitcher' || echo "（TextInputSwitcher 按需启动，当前未常驻属正常）"
echo "旧包: $BACKUP"
echo "root 日志: $LOG"
