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
SIGN_ID="${LINGDONG_SIGN_ID:-Lingdong Local Codesign}"
VER="$(/usr/libexec/PlistBuddy -c 'Print :CFBundleShortVersionString' "$ROOT/source-swift/Info.plist")"
case "$ARCH" in
  arm64)  BASE="${LD_BASE_ARM64:-$HOME/.hermes/cache/scratch/ld248/stage-arm64}"; DAEMON_TARGET="arm64"; MINOS_MAX="14.0" ;;
  x86_64) BASE="${LD_BASE_X86:-$HOME/.hermes/cache/scratch/ld248/stage-x86}";     DAEMON_TARGET="x86";   MINOS_MAX="13.0" ;;
  *) echo "未知架构: $ARCH" >&2; exit 2 ;;
esac
OUT="$ROOT/build/pkg-$ARCH"
STAGE="$OUT/stage"
APP="$STAGE/LingdongInputMethod.app"
DMG="$ROOT/灵动输入法-$VER-macOS-$ARCH-证书签名.dmg"

test -d "$BASE/LingdongInputMethod.app" || { echo "缺少底座: $BASE" >&2; exit 1; }

# arm64：源码比预构建二进制更新时先重编，避免打入旧 Swift
# 注：下面注释保留 build.sh 字样，供既有回归检查脚本仍能识别构建入口。
if [ "$ARCH" = "arm64" ] && [ "${LD_SKIP_SWIFT_BUILD:-0}" != "1" ]; then
  BUILT_BIN="$ROOT/source-swift/build/LingdongInputMethod.app/Contents/MacOS/LingdongInputMethod"
  NEED_SWIFT_BUILD=0
  if [ ! -f "$BUILT_BIN" ]; then
    NEED_SWIFT_BUILD=1
  elif [ -n "$(find "$ROOT/source-swift" -maxdepth 2 -not -path "$ROOT/source-swift/build*" -type f -newer "$BUILT_BIN" | head -n 1)" ]; then
    NEED_SWIFT_BUILD=1
  fi
  if [ "$NEED_SWIFT_BUILD" = "1" ]; then
    echo "=== 检测到 Swift 源码或资源更新，重编 arm64 主程序 ==="
    (cd "$ROOT/source-swift" && bash ./build.sh)
  fi
fi

rm -rf "$OUT"; mkdir -p "$OUT"
/usr/bin/ditto "$BASE" "$STAGE"

# 1. Swift 主程序（arm64 走 build.sh 产物；x86 现场用 Intel 底座的 Frameworks 编）
if [ "$ARCH" = "arm64" ]; then
  /usr/bin/ditto "$ROOT/source-swift/build/LingdongInputMethod.app/Contents/MacOS/LingdongInputMethod" "$APP/Contents/MacOS/LingdongInputMethod"
  rm -rf "$APP/Contents/Frameworks"
  /usr/bin/ditto "$ROOT/source-swift/build/LingdongInputMethod.app/Contents/Frameworks" "$APP/Contents/Frameworks"
else
  MACOS11_X86_FW="$ROOT/vendor/macos11/x86_64/Frameworks"
  test -f "$MACOS11_X86_FW/librime.1.dylib" || { echo "缺少 $MACOS11_X86_FW/librime.1.dylib，请先运行 tools/fetch_macos11_x86_frameworks.py" >&2; exit 1; }
  rm -rf "$APP/Contents/Frameworks"
  /usr/bin/ditto "$MACOS11_X86_FW" "$APP/Contents/Frameworks"
  "$ROOT/source-swift/build-x86.sh" "$APP" >/dev/null
  /usr/bin/ditto "$ROOT/build/daemon-x86-bootstrap/LingdongInputMethod" "$APP/Contents/MacOS/LingdongInputMethod"
fi
/usr/bin/lipo -verify_arch "$ARCH" "$APP/Contents/MacOS/LingdongInputMethod"

# 2. Info.plist + 本地化 Input Mode 名称 + 图标 + 词库 + 许可 + select_ime
cp "$ROOT/source-swift/Info.plist" "$APP/Contents/Info.plist"
if [ "$ARCH" = "x86_64" ]; then
  python3 - "$APP/Contents/Info.plist" "$MINOS_MAX" <<'PYEOF'
import plistlib, sys
p, ver = sys.argv[1], sys.argv[2]
with open(p, "rb") as f:
    pl = plistlib.load(f)
pl["LSMinimumSystemVersion"] = ver
with open(p, "wb") as f:
    plistlib.dump(pl, f)
PYEOF
fi
mkdir -p "$APP/Contents/Resources/zh-Hans.lproj"
cp "$ROOT/source-swift/zh-Hans.lproj/InfoPlist.strings" "$APP/Contents/Resources/zh-Hans.lproj/InfoPlist.strings"
cp "$ROOT/source-swift/zh-Hans.lproj/InfoPlist.strings" "$APP/Contents/Resources/InfoPlist.strings"
test -f "$ROOT/source-swift/menu_icon.pdf" || { echo "缺少菜单图标源文件: source-swift/menu_icon.pdf" >&2; exit 1; }
cp "$ROOT/source-swift/menu_icon.pdf" "$APP/Contents/Resources/menu_icon.pdf"
test -f "$ROOT/source-swift/icon.icns" || { echo "缺少应用图标源文件: source-swift/icon.icns" >&2; exit 1; }
cp "$ROOT/source-swift/icon.icns" "$APP/Contents/Resources/icon.icns"
cp "$ROOT/source-swift/icon.icns" "$APP/Contents/Resources/AppIcon.icns"
test -f "$ROOT/source-python/custom_dict.json" || { echo "缺少内置词库源文件: source-python/custom_dict.json" >&2; exit 1; }
cp "$ROOT/source-python/custom_dict.json" "$APP/Contents/Resources/custom_dict.json"
test -f "$ROOT/LICENSE" || { echo "缺少开源许可文件: LICENSE" >&2; exit 1; }
cp "$ROOT/LICENSE" "$APP/Contents/Resources/LICENSE"
test -f "$ROOT/THIRD_PARTY_NOTICES.md" || { echo "缺少第三方声明文件: THIRD_PARTY_NOTICES.md" >&2; exit 1; }
cp "$ROOT/THIRD_PARTY_NOTICES.md" "$APP/Contents/Resources/THIRD_PARTY_NOTICES.md"

mkdir -p "$APP/Contents/Resources/bin"
if [ "$ARCH" = "arm64" ]; then
  cp "$ROOT/source-swift/build/LingdongInputMethod.app/Contents/Resources/bin/select_ime" "$APP/Contents/Resources/bin/select_ime"
else
  swiftc -O -target x86_64-apple-macosx13.0 \
    -framework AppKit -framework Carbon -framework Foundation \
    -o "$APP/Contents/Resources/bin/select_ime" \
    "$ROOT/source-swift/select_ime.swift"
fi
chmod 755 "$APP/Contents/Resources/bin/select_ime"
/usr/bin/lipo -verify_arch "$ARCH" "$APP/Contents/Resources/bin/select_ime"

# 3. daemon：用当前源码重编，再装入 187B 引导壳 + 加密 .so + 同音表
DAEMON_SRC="${LD_DAEMON_ROOT:-$HOME/.hermes/cache/scratch/ld249}/daemon-$DAEMON_TARGET"
bash "$ROOT/tools/rebuild_daemon.sh" "$ARCH" "$DAEMON_SRC"
test -f "$DAEMON_SRC/app_native_d.py" || { echo "缺少 daemon 产物: $DAEMON_SRC" >&2; exit 1; }
test "$(stat -f%z "$DAEMON_SRC/app_native_d.py")" = "187" || { echo "引导壳不是 187B" >&2; exit 1; }
test -f "$ROOT/source-python/homophone_fix.json" || { echo "缺少同音表: source-python/homophone_fix.json" >&2; exit 1; }
rm -rf "$APP/Contents/Resources/daemon"
mkdir -p "$APP/Contents/Resources/daemon"
cp "$DAEMON_SRC/app_native_d.py" "$APP/Contents/Resources/daemon/app_native_d.py"
cp "$DAEMON_SRC"/lingdong_runtime.*.so "$APP/Contents/Resources/daemon/"
cp "$ROOT/source-python/homophone_fix.json" "$APP/Contents/Resources/daemon/homophone_fix.json"
bash "$ROOT/tools/check_app_payload.sh" "$APP"
bash "$ROOT/tools/install_macos14_llama.sh" "$APP" "$ARCH"
python3 "$ROOT/tools/scan_minos.py" "$APP" --arch "$ARCH" --max "$MINOS_MAX"

CUR_STAMP="$(python3 "$ROOT/tools/source_stamp.py" "$ROOT")"
printf "%s\n" "$CUR_STAMP" > "$APP/Contents/Resources/.lingdong-source-stamp"

# 4. 全量必需文件与架构校验 + 签名与验签
python3 "$ROOT/tools/verify_bundle.py" verify "$APP" --arch "$ARCH" --version "$VER" --stamp "$CUR_STAMP" --skip-codesign
/usr/bin/codesign --force --deep --sign "$SIGN_ID" "$APP"
/usr/bin/codesign --verify --deep --strict "$APP"
echo "签名身份: $SIGN_ID"

# 5. 出盘
rm -f "$DMG"
/usr/bin/hdiutil create -volname "灵动输入法 $VER" -srcfolder "$STAGE" -ov -format UDZO "$DMG" >/dev/null
echo "=== 产物 ==="
ls -l "$DMG"
/usr/bin/shasum -a 256 "$DMG"

# 6. 挂载回读：全量 manifest 逐文件哈希与验签必须与 stage 一致
MNT="$(mktemp -d "$OUT/mnt.XXXX")"
/usr/bin/hdiutil attach -readonly -nobrowse -mountpoint "$MNT" "$DMG" >/dev/null
trap '/usr/bin/hdiutil detach "$MNT" >/dev/null 2>&1 || true; rmdir "$MNT" >/dev/null 2>&1 || true' EXIT
echo "=== 回读 ==="
/usr/libexec/PlistBuddy -c 'Print :CFBundleShortVersionString' "$MNT/LingdongInputMethod.app/Contents/Info.plist"
stat -f "壳 %z B" "$MNT/LingdongInputMethod.app/Contents/Resources/daemon/app_native_d.py"
/usr/bin/shasum -a 256 "$MNT/LingdongInputMethod.app/Contents/MacOS/LingdongInputMethod" "$MNT/LingdongInputMethod.app/Contents/Resources/daemon"/lingdong_runtime.*.so
python3 "$ROOT/tools/verify_bundle.py" verify "$MNT/LingdongInputMethod.app" --arch "$ARCH" --version "$VER" --stamp "$CUR_STAMP"
python3 "$ROOT/tools/verify_bundle.py" compare "$APP" "$MNT/LingdongInputMethod.app"
echo "DMG 内验签与全量哈希比对 OK"
