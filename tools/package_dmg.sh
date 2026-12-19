#!/usr/bin/env bash
# 灵动输入法出包：从既有底座 stage 拆出包体，只替换本轮改动过的部分，再签、再压、再回读。
# 用法：tools/package_dmg.sh <arm64|x86_64>
# 底座（只读复用，不改写）：
#   LD_BASE_ARM64  默认 ~/.hermes/cache/scratch/ld248/stage-arm64
#   LD_BASE_X86    默认 ~/.hermes/cache/scratch/ld248/stage-x86
# 产物：<工作树>/灵动输入法-<版本>-macOS-<arch>-证书签名.dmg
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
ARCH="${1:?用法: tools/package_dmg.sh <arm64|x86_64>}"
SIGN_ID="${LINGDONG_SIGN_ID:--}"
VER="$(/usr/libexec/PlistBuddy -c 'Print :CFBundleShortVersionString' "$ROOT/source-swift/Info.plist")"
case "$ARCH" in
  arm64)  BASE="${LD_BASE_ARM64:-$HOME/.hermes/cache/scratch/ld248/stage-arm64}"; DAEMON_TARGET="arm64" ;;
  x86_64) BASE="${LD_BASE_X86:-$HOME/.hermes/cache/scratch/ld248/stage-x86}";     DAEMON_TARGET="x86" ;;
  *) echo "未知架构: $ARCH" >&2; exit 2 ;;
esac
OUT="$ROOT/build/pkg-$ARCH"
STAGE="$OUT/stage"
APP="$STAGE/LingdongInputMethod.app"
DMG="$ROOT/灵动输入法-$VER-macOS-$ARCH-证书签名.dmg"

test -d "$BASE/LingdongInputMethod.app" || { echo "缺少底座: $BASE" >&2; exit 1; }
rm -rf "$OUT"; mkdir -p "$OUT"
/usr/bin/ditto "$BASE" "$STAGE"

# 1. Swift 主程序（arm64 走 build.sh 产物；x86 现场用 Intel 底座的 Frameworks 编）
if [ "$ARCH" = "arm64" ]; then
  /usr/bin/ditto "$ROOT/source-swift/build/LingdongInputMethod.app/Contents/MacOS/LingdongInputMethod" "$APP/Contents/MacOS/LingdongInputMethod"
  rm -rf "$APP/Contents/Frameworks"
  /usr/bin/ditto "$ROOT/source-swift/build/LingdongInputMethod.app/Contents/Frameworks" "$APP/Contents/Frameworks"
else
  "$ROOT/source-swift/build-x86.sh" "$APP" >/dev/null
  /usr/bin/ditto "$ROOT/build/daemon-x86-bootstrap/LingdongInputMethod" "$APP/Contents/MacOS/LingdongInputMethod"
fi
/usr/bin/lipo -verify_arch "$( [ "$ARCH" = "arm64" ] && echo arm64 || echo x86_64 )" "$APP/Contents/MacOS/LingdongInputMethod"

# 2. Info.plist + 本地化 Input Mode 名称 + select_ime
cp "$ROOT/source-swift/Info.plist" "$APP/Contents/Info.plist"
mkdir -p "$APP/Contents/Resources/zh-Hans.lproj"
cp "$ROOT/source-swift/zh-Hans.lproj/InfoPlist.strings" "$APP/Contents/Resources/zh-Hans.lproj/InfoPlist.strings"
cp "$ROOT/source-swift/zh-Hans.lproj/InfoPlist.strings" "$APP/Contents/Resources/InfoPlist.strings"
test -f "$ROOT/source-swift/menu_icon.pdf" || { echo "缺少菜单图标源文件: source-swift/menu_icon.pdf" >&2; exit 1; }
cp "$ROOT/source-swift/menu_icon.pdf" "$APP/Contents/Resources/menu_icon.pdf"
test -f "$ROOT/source-python/custom_dict.json" || { echo "缺少内置词库源文件: source-python/custom_dict.json" >&2; exit 1; }
cp "$ROOT/source-python/custom_dict.json" "$APP/Contents/Resources/custom_dict.json"
mkdir -p "$APP/Contents/Resources/bin"
if [ "$ARCH" = "arm64" ]; then
  cp "$ROOT/source-swift/build/LingdongInputMethod.app/Contents/Resources/bin/select_ime" "$APP/Contents/Resources/bin/select_ime"
else
  swiftc -O -target x86_64-apple-macosx14.0 \
    -framework AppKit -framework Carbon -framework Foundation \
    -o "$APP/Contents/Resources/bin/select_ime" \
    "$ROOT/source-swift/select_ime.swift"
fi
chmod 755 "$APP/Contents/Resources/bin/select_ime"
/usr/bin/lipo -verify_arch "$( [ "$ARCH" = "arm64" ] && echo arm64 || echo x86_64 )" "$APP/Contents/Resources/bin/select_ime"

# 3. daemon：187B 引导壳 + 加密 .so（绝不能拷源码）
DAEMON_SRC="${LD_DAEMON_ROOT:-$HOME/.hermes/cache/scratch/ld249}/daemon-$DAEMON_TARGET"
test -f "$DAEMON_SRC/app_native_d.py" || { echo "缺少 daemon 产物: $DAEMON_SRC" >&2; exit 1; }
test "$(stat -f%z "$DAEMON_SRC/app_native_d.py")" = "187" || { echo "引导壳不是 187B" >&2; exit 1; }
mkdir -p "$APP/Contents/Resources/daemon"
cp "$DAEMON_SRC/app_native_d.py" "$APP/Contents/Resources/daemon/app_native_d.py"
cp "$DAEMON_SRC"/lingdong_runtime.*.so "$APP/Contents/Resources/daemon/"

# 4. 签名与验签（在 stage 上验，装到 /Library 后 custom_dict.json 是 root:600 会 Permission denied）
/usr/bin/codesign --force --deep --sign "$SIGN_ID" "$APP"
/usr/bin/codesign --verify --deep --strict "$APP"
echo "签名身份: $SIGN_ID"

# 5. 出盘
rm -f "$DMG"
/usr/bin/hdiutil create -volname "灵动输入法 $VER" -srcfolder "$STAGE" -ov -format UDZO "$DMG" >/dev/null
echo "=== 产物 ==="
ls -l "$DMG"
/usr/bin/shasum -a 256 "$DMG"

# 6. 挂载回读：包内版本、Swift 哈希、.so 哈希必须与 stage 一致
MNT="$(mktemp -d "$OUT/mnt.XXXX")"
/usr/bin/hdiutil attach -readonly -nobrowse -mountpoint "$MNT" "$DMG" >/dev/null
trap '/usr/bin/hdiutil detach "$MNT" >/dev/null 2>&1 || true' EXIT
echo "=== 回读 ==="
/usr/libexec/PlistBuddy -c 'Print :CFBundleShortVersionString' "$MNT/LingdongInputMethod.app/Contents/Info.plist"
stat -f "壳 %z B" "$MNT/LingdongInputMethod.app/Contents/Resources/daemon/app_native_d.py"
/usr/bin/shasum -a 256 "$MNT/LingdongInputMethod.app/Contents/MacOS/LingdongInputMethod" "$MNT/LingdongInputMethod.app/Contents/Resources/daemon"/lingdong_runtime.*.so
/usr/bin/codesign --verify --deep --strict "$MNT/LingdongInputMethod.app" && echo "DMG 内验签 OK"
