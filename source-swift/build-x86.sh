#!/usr/bin/env bash
set -euo pipefail
# Intel (x86_64) 版 Swift 启动器构建：与 build.sh 同源，换目标架构与链接库来源。
# 用法：./build-x86.sh [<App 路径>]    默认取 <工作区>/stage/LingdongInputMethod.app
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
WORK="$(cd "$SCRIPT_DIR/.." && pwd)"
APP="${1:-$WORK/stage/LingdongInputMethod.app}"
BUILD_DIR="$WORK/build/daemon-x86-bootstrap"
FW="$APP/Contents/Frameworks"
TARGET="x86_64-apple-macosx13.0"

test -d "$FW" || { echo "缺少 Intel 底座 Frameworks：$FW" >&2; exit 1; }
test -f "$FW/librime.1.dylib" || { echo "缺少 $FW/librime.1.dylib" >&2; exit 1; }
/usr/bin/lipo -archs "$FW/librime.1.dylib" | /usr/bin/grep -q x86_64 || { echo "librime 不含 x86_64" >&2; exit 1; }
test -f /opt/homebrew/opt/librime/include/rime_api.h || { echo "缺少 Rime 头文件" >&2; exit 1; }
/usr/bin/grep -q 'RIME_STRUCT_H' /opt/homebrew/opt/librime/include/rime_api.h || { echo "Rime 头文件版本异常" >&2; exit 1; }
mkdir -p "$BUILD_DIR"

clang -c -O2 -target "$TARGET" \
    -I/opt/homebrew/opt/librime/include \
    "$SCRIPT_DIR/RimeBridge.c" -o "$BUILD_DIR/RimeBridge.o"

swiftc -O -target "$TARGET" \
    -framework Cocoa -framework InputMethodKit -framework Carbon -framework AVFoundation \
    -I/opt/homebrew/opt/librime/include \
    -L"$FW" -lrime \
    -Xlinker -rpath -Xlinker @loader_path/../Frameworks \
    -import-objc-header "$SCRIPT_DIR/RimeBridge.h" \
    -o "$BUILD_DIR/LingdongInputMethod" \
    "$BUILD_DIR/RimeBridge.o" \
    "$SCRIPT_DIR/CandidateStrip.swift" \
    "$SCRIPT_DIR/RimeEngine.swift" \
    "$SCRIPT_DIR/SecureInputRecovery.swift" \
    "$SCRIPT_DIR/ControllerRouting.swift" \
    "$SCRIPT_DIR/LingdongInputController.swift" \
    "$SCRIPT_DIR/IPCBridge.swift" \
    "$SCRIPT_DIR/main.swift"

/usr/bin/lipo -verify_arch x86_64 "$BUILD_DIR/LingdongInputMethod"
echo "=== 编译完成: $BUILD_DIR/LingdongInputMethod ==="
