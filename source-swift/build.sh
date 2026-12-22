#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
APP_NAME="LingdongInputMethod.app"
BUILD_DIR="$SCRIPT_DIR/build"
APP_DIR="$BUILD_DIR/$APP_NAME"
MACOS_DIR="$APP_DIR/Contents/MacOS"
FRAMEWORKS_DIR="$APP_DIR/Contents/Frameworks"
RESOURCES_DIR="$APP_DIR/Contents/Resources"

# 🔐 代码签名身份：用固定证书签名，TCC 才会把「麦克风/辅助功能」授权记住
# 原因：adhoc 签名(--sign -)的 designated requirement 是 cdhash，每次重新打包都变，
#      macOS 认为是一个新 App，于是重装后必定重弹一次「允许」。
# 证书签名后 requirement 变成 identifier + certificate leaf，重打包也不再重问。
# 覆盖方式：LINGDONG_SIGN_ID="其他证书名" ./build.sh
SIGN_ID="${LINGDONG_SIGN_ID:-Lingdong Local Codesign}"
if ! security find-certificate -c "$SIGN_ID" >/dev/null 2>&1; then
    echo "⚠️  未找到代码签名证书「$SIGN_ID」，本次退回 adhoc 签名（重装后会重新询问麦克风权限）"
    SIGN_ID="-"
fi

echo "=== 正在构建 macOS 原生输入法 LingdongInputMethod.app (含 Rime 拼音引擎与独立 Frameworks) ==="
rm -rf "$BUILD_DIR"
mkdir -p "$MACOS_DIR" "$FRAMEWORKS_DIR" "$RESOURCES_DIR"

# 1. 复制 Info.plist
cp "$SCRIPT_DIR/Info.plist" "$APP_DIR/Contents/"

# 2. 编译 C 桥接模块
clang -c -O2 \
    -target arm64-apple-macosx12.0 \
    -I/opt/homebrew/opt/librime/include \
    "$SCRIPT_DIR/RimeBridge.c" \
    -o "$BUILD_DIR/RimeBridge.o"

# 3. 复制并打包独立 C++ / Rime 动态库到 Contents/Frameworks/ (彻底脱离 Homebrew 依赖)
echo "=== 打包独立动态依赖库到 Contents/Frameworks/ ==="
cp /opt/homebrew/opt/librime/lib/librime.1.dylib "$FRAMEWORKS_DIR/"
cp /opt/homebrew/opt/glog/lib/libglog.2.dylib "$FRAMEWORKS_DIR/"
cp /opt/homebrew/opt/yaml-cpp/lib/libyaml-cpp.0.9.dylib "$FRAMEWORKS_DIR/"
cp /opt/homebrew/opt/gflags/lib/libgflags.2.3.dylib "$FRAMEWORKS_DIR/"
cp /opt/homebrew/opt/leveldb/lib/libleveldb.1.dylib "$FRAMEWORKS_DIR/"
cp /opt/homebrew/opt/snappy/lib/libsnappy.1.dylib "$FRAMEWORKS_DIR/"
cp /opt/homebrew/opt/marisa/lib/libmarisa.0.dylib "$FRAMEWORKS_DIR/"
cp /opt/homebrew/opt/opencc/lib/libopencc.1.4.dylib "$FRAMEWORKS_DIR/"
ln -sf librime.1.dylib "$FRAMEWORKS_DIR/librime.dylib"
chmod 755 "$FRAMEWORKS_DIR"/*.dylib

for f in "$FRAMEWORKS_DIR"/*.dylib; do
    base=$(basename "$f")
    install_name_tool -id "@rpath/$base" "$f"
done

install_name_tool -change /opt/homebrew/opt/glog/lib/libglog.2.dylib @rpath/libglog.2.dylib "$FRAMEWORKS_DIR/librime.1.dylib"
install_name_tool -change /opt/homebrew/opt/yaml-cpp/lib/libyaml-cpp.0.9.dylib @rpath/libyaml-cpp.0.9.dylib "$FRAMEWORKS_DIR/librime.1.dylib"
install_name_tool -change /opt/homebrew/opt/gflags/lib/libgflags.2.3.dylib @rpath/libgflags.2.3.dylib "$FRAMEWORKS_DIR/librime.1.dylib"
install_name_tool -change /opt/homebrew/opt/leveldb/lib/libleveldb.1.dylib @rpath/libleveldb.1.dylib "$FRAMEWORKS_DIR/librime.1.dylib"
install_name_tool -change /opt/homebrew/opt/marisa/lib/libmarisa.0.dylib @rpath/libmarisa.0.dylib "$FRAMEWORKS_DIR/librime.1.dylib"
install_name_tool -change /opt/homebrew/opt/opencc/lib/libopencc.1.4.dylib @rpath/libopencc.1.4.dylib "$FRAMEWORKS_DIR/librime.1.dylib"

install_name_tool -change /opt/homebrew/opt/gflags/lib/libgflags.2.3.dylib @rpath/libgflags.2.3.dylib "$FRAMEWORKS_DIR/libglog.2.dylib"
install_name_tool -change /opt/homebrew/opt/snappy/lib/libsnappy.1.dylib @rpath/libsnappy.1.dylib "$FRAMEWORKS_DIR/libleveldb.1.dylib"
install_name_tool -change /opt/homebrew/opt/marisa/lib/libmarisa.0.dylib @rpath/libmarisa.0.dylib "$FRAMEWORKS_DIR/libopencc.1.4.dylib"

# 对所有动态库单独签名
for f in "$FRAMEWORKS_DIR"/*.dylib; do
    codesign --force --sign "$SIGN_ID" "$f"
done

# 4. 编译 Swift 源文件并链接 librime (@rpath)
swiftc -O \
    -target arm64-apple-macosx12.0 \
    -framework Cocoa \
    -framework InputMethodKit \
    -framework Carbon \
    -framework AVFoundation \
    -I/opt/homebrew/opt/librime/include \
    -L"$FRAMEWORKS_DIR" -lrime \
    -Xlinker -rpath -Xlinker @loader_path/../Frameworks \
    -import-objc-header "$SCRIPT_DIR/RimeBridge.h" \
    -o "$MACOS_DIR/LingdongInputMethod" \
    "$BUILD_DIR/RimeBridge.o" \
    "$SCRIPT_DIR/CandidateStrip.swift" \
    "$SCRIPT_DIR/RimeEngine.swift" \
    "$SCRIPT_DIR/SecureInputRecovery.swift" \
    "$SCRIPT_DIR/ControllerRouting.swift" \
    "$SCRIPT_DIR/LingdongInputController.swift" \
    "$SCRIPT_DIR/IPCBridge.swift" \
    "$SCRIPT_DIR/main.swift"

install_name_tool -change /opt/homebrew/opt/librime/lib/librime.1.dylib @rpath/librime.1.dylib "$MACOS_DIR/LingdongInputMethod" 2>/dev/null || true
install_name_tool -add_rpath @loader_path/../Frameworks "$MACOS_DIR/LingdongInputMethod" 2>/dev/null || true
install_name_tool -delete_rpath /opt/homebrew/opt/librime/lib "$MACOS_DIR/LingdongInputMethod" 2>/dev/null || true

echo "=== 编译成功: $MACOS_DIR/LingdongInputMethod ==="

# 5. 复制本地化名称、图标与 select_ime 工具
if [ -f "$SCRIPT_DIR/zh-Hans.lproj/InfoPlist.strings" ]; then
    mkdir -p "$RESOURCES_DIR/zh-Hans.lproj"
    cp "$SCRIPT_DIR/zh-Hans.lproj/InfoPlist.strings" "$RESOURCES_DIR/zh-Hans.lproj/InfoPlist.strings"
    cp "$SCRIPT_DIR/zh-Hans.lproj/InfoPlist.strings" "$RESOURCES_DIR/InfoPlist.strings"
fi

# Info.plist 的 tsInputMethodIconFileKey / tsInputModeMenuIconFileKey 指向 menu_icon.pdf
if [ ! -f "$SCRIPT_DIR/menu_icon.pdf" ]; then
    echo "缺少菜单图标源文件: $SCRIPT_DIR/menu_icon.pdf" >&2
    exit 1
fi
cp "$SCRIPT_DIR/menu_icon.pdf" "$RESOURCES_DIR/menu_icon.pdf"
# 内置同音词库（与 package_dmg.sh 同步；缺源文件直接失败）
REPO_DIR="$(dirname "$SCRIPT_DIR")"
if [ ! -f "$REPO_DIR/source-python/custom_dict.json" ]; then
    echo "缺少内置词库源文件: $REPO_DIR/source-python/custom_dict.json" >&2
    exit 1
fi
cp "$REPO_DIR/source-python/custom_dict.json" "$RESOURCES_DIR/custom_dict.json"

if [ -f "$SCRIPT_DIR/select_ime.swift" ]; then
    mkdir -p "$RESOURCES_DIR/bin"
    swiftc -O -target arm64-apple-macosx12.0 \
        -framework AppKit -framework Carbon -framework Foundation \
        -o "$RESOURCES_DIR/bin/select_ime" \
        "$SCRIPT_DIR/select_ime.swift"
    chmod 755 "$RESOURCES_DIR/bin/select_ime"
fi

if [ -f "$SCRIPT_DIR/icon.icns" ]; then
    cp "$SCRIPT_DIR/icon.icns" "$RESOURCES_DIR/icon.icns"
    cp "$SCRIPT_DIR/icon.icns" "$RESOURCES_DIR/AppIcon.icns"
fi

# 6. 统一代码签名（证书签名：TCC 授权跨版本保留）
codesign --force --deep --sign "$SIGN_ID" "$APP_DIR"
codesign --verify --deep --strict "$APP_DIR"
echo "签名身份: $SIGN_ID"
codesign -d -r- "$APP_DIR" 2>&1 | tail -1

echo "✅ 构建完成！App 路径: $APP_DIR"
