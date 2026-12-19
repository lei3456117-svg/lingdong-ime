#!/usr/bin/env bash
# 灵动输入法 .pkg 标准安装器出包：
# - 把已签名校验的 LingdongInputMethod.app 封装为双击安装 .pkg（安装到 /Library/Input Methods/）
# - 禁用 BundleIsRelocatable，防止 macOS 把输入法错装到其他备份/开发目录
# - 内置 preinstall / postinstall：停旧进程、清旧本体（保留用户声纹与词库）、注册 LaunchServices、刷新输入法菜单
# - 出包后执行 pkgutil --expand-full 回读验签与逐文件哈希核对
#
# 用法：
#   tools/package_pkg.sh <arm64|x86_64> [--rebuild | --from-app <LingdongInputMethod.app>]
# 可选环境变量：
#   LINGDONG_SIGN_ID       .app 签名证书名（默认 -，即 ad-hoc 签名）
#   LINGDONG_PKG_SIGN_ID   .pkg 签名证书名（如 Developer ID Installer，留空则产出未签名 .pkg）
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
ARCH="${1:?用法: tools/package_pkg.sh <arm64|x86_64> [--rebuild | --from-app <app>]}"
shift || true

MODE="reuse"
FROM_APP=""
while [ $# -gt 0 ]; do
  case "$1" in
    --rebuild)
      MODE="rebuild"
      shift
      ;;
    --from-app)
      MODE="from-app"
      FROM_APP="${2:?--from-app 需要提供 .app 路径}"
      shift 2
      ;;
    *)
      echo "未知参数: $1" >&2
      exit 2
      ;;
  esac
done

case "$ARCH" in
  arm64)
    ARCH_LABEL="Apple 芯片 (M 系列)"
    ;;
  x86_64)
    ARCH_LABEL="Intel 芯片"
    ;;
  *)
    echo "未知架构: $ARCH（仅支持 arm64 或 x86_64）" >&2
    exit 2
    ;;
esac

VER="$(/usr/libexec/PlistBuddy -c 'Print :CFBundleShortVersionString' "$ROOT/source-swift/Info.plist")"
STAGE_APP="$ROOT/build/pkg-$ARCH/stage/LingdongInputMethod.app"
PKG="$ROOT/灵动输入法-$VER-macOS-$ARCH.pkg"

verify_app_bundle() {
  local app="$1"
  test -d "$app" || return 1
  local app_ver
  app_ver="$(/usr/libexec/PlistBuddy -c 'Print :CFBundleShortVersionString' "$app/Contents/Info.plist" 2>/dev/null || true)"
  [ "$app_ver" = "$VER" ] || return 1
  test -f "$app/Contents/Resources/daemon/app_native_d.py" || return 1
  [ "$(stat -f%z "$app/Contents/Resources/daemon/app_native_d.py")" = "187" ] || return 1
  test -f "$app/Contents/Resources/zh-Hans.lproj/InfoPlist.strings" || return 1
  test -f "$app/Contents/Resources/InfoPlist.strings" || return 1
  test -f "$app/Contents/Resources/menu_icon.pdf" || return 1
  test -f "$app/Contents/Resources/custom_dict.json" || return 1
  /usr/bin/lipo -verify_arch "$ARCH" "$app/Contents/MacOS/LingdongInputMethod" >/dev/null 2>&1 || return 1
  /usr/bin/lipo -verify_arch "$ARCH" "$app/Contents/Resources/bin/select_ime" >/dev/null 2>&1 || return 1
  /usr/bin/codesign --verify --deep --strict "$app" >/dev/null 2>&1 || return 1
}

SRC_APP=""
if [ "$MODE" = "from-app" ]; then
  SRC_APP="$FROM_APP"
  verify_app_bundle "$SRC_APP" || { echo "指定 .app 未通过校验（版本/架构/187B壳/签名）: $SRC_APP" >&2; exit 1; }
elif [ "$MODE" = "reuse" ] && verify_app_bundle "$STAGE_APP"; then
  echo "复用已验签的 $VER ($ARCH) stage: $STAGE_APP"
  SRC_APP="$STAGE_APP"
else
  echo "stage 不存在、版本不匹配或指定 --rebuild，先刷新 $ARCH stage..."
  "$ROOT/tools/package_dmg.sh" "$ARCH"
  SRC_APP="$STAGE_APP"
  verify_app_bundle "$SRC_APP" || { echo "重建后 stage 校验失败: $SRC_APP" >&2; exit 1; }
fi

WORK="$(mktemp -d "${TMPDIR:-/tmp}/ld-pkg-$ARCH.XXXXXX")"
trap 'rm -rf "$WORK"' EXIT

PAYLOAD_ROOT="$WORK/payload"
PAYLOAD_APP="$PAYLOAD_ROOT/LingdongInputMethod.app"
SCRIPTS_DIR="$WORK/scripts"
RES_DIR="$WORK/resources"
mkdir -p "$PAYLOAD_ROOT" "$SCRIPTS_DIR" "$RES_DIR"

echo "=== 1. 准备 Payload 并修补权限 ==="
/usr/bin/ditto "$SRC_APP" "$PAYLOAD_APP"
# 确保所有资源文件对普通用户可读（避免部分文件 0600 装成 root:wheel 后 daemon 读不到）
/bin/chmod -R a+rX "$PAYLOAD_APP"
/usr/bin/codesign --verify --deep --strict "$PAYLOAD_APP"

echo "=== 2. 生成 Component Plist（禁用重定位）==="
COMP_PLIST="$WORK/components.plist"
/usr/bin/pkgbuild --analyze --root "$PAYLOAD_ROOT" "$COMP_PLIST" >/dev/null
python3 - "$COMP_PLIST" <<'PYEOF'
import plistlib, sys
p = sys.argv[1]
with open(p, "rb") as f:
    arr = plistlib.load(f)
for item in arr:
    item["BundleIsRelocatable"] = False
    item["BundleIsVersionChecked"] = False
    item["BundleHasStrictIdentifier"] = True
    item["BundleOverwriteAction"] = "upgrade"
with open(p, "wb") as f:
    plistlib.dump(arr, f)
PYEOF

echo "=== 3. 生成 preinstall / postinstall 脚本 ==="
cat > "$SCRIPTS_DIR/preinstall" <<'PREEOF'
#!/bin/bash
set -u
LOG="/tmp/lingdong-pkg-install.log"
{
  echo "=== [preinstall] $(date '+%Y-%m-%d %H:%M:%S') uid=$(id -u) ==="
  /usr/bin/pkill -f '/Library/Input Methods/LingdongInputMethod.app/Contents/MacOS/LingdongInputMethod' 2>/dev/null || true
  /usr/bin/pkill -f '/Library/Input Methods/LingdongInputMethod.app/Contents/Resources/daemon/app_native_d.py' 2>/dev/null || true
  /bin/sleep 0.5
  /usr/bin/pkill -9 -f '/Library/Input Methods/LingdongInputMethod.app' 2>/dev/null || true

  # 仅清理旧程序本体，绝不触碰任何用户的 ~/Library/Application Support/LingdongIME（声纹与词库）
  TARGET="/Library/Input Methods/LingdongInputMethod.app"
  if [ -d "$TARGET" ]; then
    echo "[preinstall] Removing existing $TARGET"
    /bin/rm -rf "$TARGET" || true
  fi
  echo "=== [preinstall] DONE ==="
} >> "$LOG" 2>&1
exit 0
PREEOF

cat > "$SCRIPTS_DIR/postinstall" <<'POSTEOF'
#!/bin/bash
set -u
LOG="/tmp/lingdong-pkg-install.log"
TARGET="/Library/Input Methods/LingdongInputMethod.app"
LSREG="/System/Library/Frameworks/CoreServices.framework/Versions/A/Frameworks/LaunchServices.framework/Versions/A/Support/lsregister"

{
  echo "=== [postinstall] $(date '+%Y-%m-%d %H:%M:%S') uid=$(id -u) ==="
  if [ ! -f "$TARGET/Contents/Info.plist" ]; then
    echo "[postinstall] ERROR: missing $TARGET/Contents/Info.plist"
    exit 1
  fi

  /bin/chmod -R a+rX "$TARGET" 2>/dev/null || true
  /usr/bin/xattr -dr com.apple.quarantine "$TARGET" 2>/dev/null || true

  CONSOLE_USER="$(/usr/bin/stat -f '%Su' /dev/console 2>/dev/null || true)"
  echo "[postinstall] console_user=${CONSOLE_USER:-<none>}"
  if [ -n "$CONSOLE_USER" ] && [ "$CONSOLE_USER" != "root" ] && [ "$CONSOLE_USER" != "loginwindow" ]; then
    CONSOLE_UID="$(/usr/bin/id -u "$CONSOLE_USER" 2>/dev/null || true)"
    if [ -n "$CONSOLE_UID" ]; then
      # 1. 在当前登录用户会话中注册 LaunchServices
      /bin/launchctl asuser "$CONSOLE_UID" /usr/bin/sudo -H -u "$CONSOLE_USER" \
        "$LSREG" -f "$TARGET" 2>&1 || true

      # 2. 刷新输入法菜单与切换代理
      /bin/launchctl asuser "$CONSOLE_UID" /usr/bin/sudo -H -u "$CONSOLE_USER" \
        /usr/bin/killall TextInputMenuAgent 2>/dev/null || true
      /bin/launchctl asuser "$CONSOLE_UID" /usr/bin/sudo -H -u "$CONSOLE_USER" \
        /usr/bin/killall -9 TextInputSwitcher 2>/dev/null || true

      for _ in 1 2 3 4 5 6; do
        if /usr/bin/pgrep -u "$CONSOLE_UID" -x TextInputMenuAgent >/dev/null 2>&1; then
          break
        fi
        /bin/sleep 0.5
      done

      # 3. 若用户此前已启用灵动输入法（覆盖升级），自动切回并唤醒；首次安装则静默跳过，等用户在系统设置添加
      if /bin/launchctl asuser "$CONSOLE_UID" /usr/bin/sudo -H -u "$CONSOLE_USER" \
        "$TARGET/Contents/Resources/bin/select_ime" select 2>&1; then
        echo "[postinstall] select_ime select succeeded (upgrade flow)"
        /bin/sleep 0.5
        if ! /usr/bin/pgrep -u "$CONSOLE_UID" -fl "LingdongInputMethod.app" >/dev/null 2>&1; then
          /bin/launchctl asuser "$CONSOLE_UID" /usr/bin/sudo -H -u "$CONSOLE_USER" \
            /usr/bin/open -g "$TARGET" 2>/dev/null || true
        fi
      else
        echo "[postinstall] select_ime skipped (fresh install: add in Keyboard Settings)"
      fi

      # 4. 刷新系统级 IntlDataCache。沙盒应用（如微信）被内核拦住读不到用户级缓存，
      #    只能读 /System/Library/Caches 这一份；旧缓存不含 LingdongIME.zh-Hans 时
      #    沙盒内切输入法的光标浮窗会因 CFRelease(NULL) 崩溃。
      SYSCACHE="/System/Library/Caches/com.apple.IntlDataCache.le.kbdx"
      if /usr/bin/grep -q "com.lingdong.inputmethod.LingdongIME.zh-Hans" "$SYSCACHE" 2>/dev/null; then
        echo "[postinstall] SYSTEM_INTL_CACHE_OK (before refresh)"
      else
        echo "[postinstall] SYSTEM_INTL_CACHE_STALE (before refresh)"
        /bin/launchctl asuser "$CONSOLE_UID" /usr/bin/sudo -H -u "$CONSOLE_USER" \
          "$TARGET/Contents/Resources/bin/select_ime" refresh-intl 2>&1 || true
        "$TARGET/Contents/Resources/bin/select_ime" refresh-intl 2>&1 || true
        /usr/bin/touch "/Library/Input Methods" 2>/dev/null || true
        /bin/sleep 0.5
        # 等 launchd 把刷新后的清单落到系统缓存
        for _ in 1 2 3 4; do
          /usr/bin/grep -q "com.lingdong.inputmethod.LingdongIME.zh-Hans" "$SYSCACHE" 2>/dev/null && break
          /bin/sleep 0.5
        done
        if /usr/bin/grep -q "com.lingdong.inputmethod.LingdongIME.zh-Hans" "$SYSCACHE" 2>/dev/null; then
          echo "[postinstall] SYSTEM_INTL_CACHE_OK (after refresh)"
        else
          echo "[postinstall] SYSTEM_INTL_CACHE_STALE (after refresh; reboot required for sandboxed apps)"
        fi
      fi
    fi
  fi
  echo "=== [postinstall] DONE ==="
} >> "$LOG" 2>&1
exit 0
POSTEOF

chmod 755 "$SCRIPTS_DIR/preinstall" "$SCRIPTS_DIR/postinstall"
/bin/bash -n "$SCRIPTS_DIR/preinstall"
/bin/bash -n "$SCRIPTS_DIR/postinstall"

echo "=== 4. 构建 Component PKG ==="
COMP_PKG="$WORK/LingdongInputMethod-component.pkg"
/usr/bin/pkgbuild \
  --root "$PAYLOAD_ROOT" \
  --component-plist "$COMP_PLIST" \
  --scripts "$SCRIPTS_DIR" \
  --identifier "com.lingdong.inputmethod.LingdongIME.pkg.$ARCH" \
  --version "$VER" \
  --install-location "/Library/Input Methods" \
  --ownership recommended \
  "$COMP_PKG" >/dev/null

echo "=== 5. 构建 Product Archive (.pkg) ==="
cat > "$RES_DIR/welcome.html" <<HTML
<!DOCTYPE html>
<html lang="zh-Hans">
<head><meta charset="utf-8"><style>
body { font-family: -apple-system, BlinkMacSystemFont, "PingFang SC", sans-serif; font-size: 13px; line-height: 1.65; color: #222; }
h2 { font-size: 16px; margin-bottom: 8px; }
ul { padding-left: 18px; }
code { background: #f2f2f2; padding: 1px 5px; border-radius: 4px; }
</style></head>
<body>
<h2>欢迎安装 灵动输入法 v${VER}（${ARCH_LABEL}）</h2>
<ul>
  <li>安装位置：<code>/Library/Input Methods/LingdongInputMethod.app</code></li>
  <li>安装过程中会自动停止旧版进程并刷新系统输入法菜单。</li>
  <li>您的原有声纹模型与自定义词库（<code>~/Library/Application Support/LingdongIME</code>）会完整保留，不会被删除。</li>
</ul>
</body>
</html>
HTML

cat > "$RES_DIR/conclusion.html" <<HTML
<!DOCTYPE html>
<html lang="zh-Hans">
<head><meta charset="utf-8"><style>
body { font-family: -apple-system, BlinkMacSystemFont, "PingFang SC", sans-serif; font-size: 13px; line-height: 1.65; color: #222; }
h2 { font-size: 16px; margin-bottom: 8px; }
ol { padding-left: 18px; }
</style></head>
<body>
<h2>灵动输入法 v${VER} 安装完成</h2>
<ol>
  <li><b>首次安装</b>：打开「系统设置 → 键盘 → 文字输入 → 输入法 → 编辑」，点左下角 <b>+</b>，在「中文，简体」里添加<b>灵动输入法</b>。</li>
  <li><b>权限开启</b>：首次使用语音输入时，按提示在「系统设置 → 隐私与安全性」里开启<b>麦克风</b>与<b>辅助功能</b>。</li>
  <li>如输入法菜单暂未出现，请注销并重新登录 macOS 即可生效。</li>
</ol>
</body>
</html>
HTML

DIST_XML="$WORK/distribution.xml"
cat > "$DIST_XML" <<XMLEOF
<?xml version="1.0" encoding="utf-8"?>
<installer-gui-script minSpecVersion="2">
    <title>灵动输入法 ${VER} (${ARCH_LABEL})</title>
    <welcome file="welcome.html" mime-type="text/html"/>
    <conclusion file="conclusion.html" mime-type="text/html"/>
    <options customize="never" require-scripts="false" hostArchitectures="${ARCH}"/>
    <domains enable_anywhere="false" enable_currentUserHome="false" enable_localSystem="true"/>
    <choices-outline>
        <line choice="default">
            <line choice="com.lingdong.inputmethod.LingdongIME.pkg.${ARCH}"/>
        </line>
    </choices-outline>
    <choice id="default"/>
    <choice id="com.lingdong.inputmethod.LingdongIME.pkg.${ARCH}" visible="false">
        <pkg-ref id="com.lingdong.inputmethod.LingdongIME.pkg.${ARCH}"/>
    </choice>
    <pkg-ref id="com.lingdong.inputmethod.LingdongIME.pkg.${ARCH}" version="${VER}" onConclusion="none">LingdongInputMethod-component.pkg</pkg-ref>
</installer-gui-script>
XMLEOF

rm -f "$PKG"
PB_ARGS=(
  --distribution "$DIST_XML"
  --resources "$RES_DIR"
  --package-path "$WORK"
)
if [ -n "${LINGDONG_PKG_SIGN_ID:-}" ]; then
  PB_ARGS+=(--sign "$LINGDONG_PKG_SIGN_ID")
fi
/usr/bin/productbuild "${PB_ARGS[@]}" "$PKG" >/dev/null

echo "=== 6. 回读验证（pkgutil --expand-full）==="
EXPANDED="$WORK/expanded"
/usr/sbin/pkgutil --expand-full "$PKG" "$EXPANDED"

EXP_COMP="$EXPANDED/LingdongInputMethod-component.pkg"
EXP_APP="$EXP_COMP/Payload/LingdongInputMethod.app"

grep -q "hostArchitectures=\"$ARCH\"" "$EXPANDED/Distribution"
grep -q 'enable_localSystem="true"' "$EXPANDED/Distribution"
grep -q 'install-location="/Library/Input Methods"' "$EXP_COMP/PackageInfo"
grep -q 'relocatable="false"' "$EXP_COMP/PackageInfo"
if grep -q '<relocate>' "$EXP_COMP/PackageInfo"; then
  echo "ERROR: PackageInfo 仍包含 <relocate> 节点！" >&2
  exit 1
fi

test -x "$EXP_COMP/Scripts/preinstall"
test -x "$EXP_COMP/Scripts/postinstall"
/bin/bash -n "$EXP_COMP/Scripts/preinstall"
/bin/bash -n "$EXP_COMP/Scripts/postinstall"

EXP_VER="$(/usr/libexec/PlistBuddy -c 'Print :CFBundleShortVersionString' "$EXP_APP/Contents/Info.plist")"
[ "$EXP_VER" = "$VER" ] || { echo "版本不一致: $EXP_VER != $VER" >&2; exit 1; }
[ "$(stat -f%z "$EXP_APP/Contents/Resources/daemon/app_native_d.py")" = "187" ] || { echo "引导壳不是 187B" >&2; exit 1; }
/usr/bin/plutil -lint "$EXP_APP/Contents/Resources/zh-Hans.lproj/InfoPlist.strings" >/dev/null
/usr/bin/plutil -lint "$EXP_APP/Contents/Resources/InfoPlist.strings" >/dev/null
test -f "$EXP_APP/Contents/Resources/menu_icon.pdf" || { echo "包内缺少 menu_icon.pdf" >&2; exit 1; }
test -f "$EXP_APP/Contents/Resources/custom_dict.json" || { echo "包内缺少 custom_dict.json" >&2; exit 1; }
/usr/bin/lipo -verify_arch "$ARCH" "$EXP_APP/Contents/MacOS/LingdongInputMethod"
/usr/bin/lipo -verify_arch "$ARCH" "$EXP_APP/Contents/Resources/bin/select_ime"
/usr/bin/codesign --verify --deep --strict "$EXP_APP"

# 核对核心二进制与 .so 哈希和 stage 完全一致
for rel in \
  "Contents/MacOS/LingdongInputMethod" \
  "Contents/Resources/bin/select_ime" \
  "Contents/Resources/daemon/app_native_d.py"
do
  h1="$(/usr/bin/shasum -a 256 "$SRC_APP/$rel" | awk '{print $1}')"
  h2="$(/usr/bin/shasum -a 256 "$EXP_APP/$rel" | awk '{print $1}')"
  [ "$h1" = "$h2" ] || { echo "哈希不一致 ($rel): $h1 != $h2" >&2; exit 1; }
done
SRC_SO="$(ls "$SRC_APP"/Contents/Resources/daemon/lingdong_runtime.*.so | head -n 1)"
EXP_SO="$(ls "$EXP_APP"/Contents/Resources/daemon/lingdong_runtime.*.so | head -n 1)"
[ "$(/usr/bin/shasum -a 256 "$SRC_SO" | awk '{print $1}')" = "$(/usr/bin/shasum -a 256 "$EXP_SO" | awk '{print $1}')" ] || {
  echo "加密 .so 哈希不一致" >&2
  exit 1
}

# 确认解包后无 0600 不可读资源文件
UNREADABLE="$(find "$EXP_APP" ! -perm -0004 -type f 2>/dev/null | head -n 5 || true)"
if [ -n "$UNREADABLE" ]; then
  echo "ERROR: 包内存在普通用户不可读文件: $UNREADABLE" >&2
  exit 1
fi

echo "=== 产物 ==="
ls -lh "$PKG"
/usr/bin/shasum -a 256 "$PKG"
echo "PKG_VERIFY_OK $VER $ARCH"
