#!/usr/bin/env python3
"""Regression check: Info.plist ComponentInputModeDict + localization + version sync + selectable mode lookup."""
import os
import plistlib
import re
import subprocess

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def test_info_plist_has_component_input_mode_dict():
    with open(os.path.join(ROOT, "source-swift/Info.plist"), "rb") as f:
        pl = plistlib.load(f)

    assert "tsInputModeListKey" not in pl, "tsInputModeListKey 不应放在顶层，必须包在 ComponentInputModeDict 内"
    assert "tsVisibleInputModeOrderedArrayKey" not in pl, "tsVisibleInputModeOrderedArrayKey 必须包在 ComponentInputModeDict 内"
    assert pl.get("LSHasLocalizedDisplayName") is True, "Info.plist 应声明 LSHasLocalizedDisplayName = true"
    assert pl.get("LSMinimumSystemVersion") == "14.0", pl.get("LSMinimumSystemVersion")

    comp = pl.get("ComponentInputModeDict")
    assert isinstance(comp, dict), "缺少 ComponentInputModeDict"
    modes = comp.get("tsInputModeListKey")
    assert isinstance(modes, dict) and modes, "ComponentInputModeDict.tsInputModeListKey 为空"

    mode_id = "com.lingdong.inputmethod.LingdongIME.zh-Hans"
    assert mode_id in modes, f"缺少输入模式 {mode_id}"
    m = modes[mode_id]
    assert m.get("TISInputSourceID") == mode_id
    assert m.get("tsInputModeIsVisibleKey") is True
    assert m.get("tsInputModeDefaultStateKey") is True
    assert m.get("tsInputModePrimaryInScriptKey") is True
    assert m.get("tsInputModeScriptKey") == "smSimpChinese"
    rep = m.get("tsInputModeCharacterRepertoireKey") or []
    assert "Hans" in rep and "Latn" in rep, f"tsInputModeCharacterRepertoireKey 须含 Hans 与 Latn（否则 asciiCap=false 易被系统切回 ABC）: {rep}"
    assert m.get("tsInputModeMenuIconFileKey") == "menu_icon.pdf"
    assert m.get("tsInputModePaletteIconFileKey") == "menu_icon.pdf"
    assert m.get("tsInputModeAlternateMenuIconFileKey") == "menu_icon.pdf"
    assert pl.get("tsInputMethodIconFileKey") == "menu_icon.pdf"
    assert os.path.exists(os.path.join(ROOT, "source-swift/menu_icon.pdf")), "缺少 source-swift/menu_icon.pdf 源文件"

    ordered = comp.get("tsVisibleInputModeOrderedArrayKey")
    assert ordered == [mode_id], f"tsVisibleInputModeOrderedArrayKey 异常: {ordered}"

    with open(os.path.join(ROOT, "source-python/app_native_d.py"), encoding="utf-8") as f:
        py = f.read()
    m_ver = re.search(r'^APP_VERSION\s*=\s*"([^"]+)"', py, re.M)
    assert m_ver, "未找到 APP_VERSION"
    assert pl.get("CFBundleShortVersionString") == m_ver.group(1)
    assert pl.get("CFBundleVersion") == m_ver.group(1)


def test_localized_input_mode_strings():
    strings_path = os.path.join(ROOT, "source-swift/zh-Hans.lproj/InfoPlist.strings")
    assert os.path.exists(strings_path), "缺少 source-swift/zh-Hans.lproj/InfoPlist.strings"
    subprocess.run(["plutil", "-lint", "-s", strings_path], check=True)
    txt = open(strings_path, encoding="utf-8").read()
    assert '"com.lingdong.inputmethod.LingdongIME.zh-Hans"' in txt, "InfoPlist.strings 缺少 Input Mode 名称映射"
    assert "灵动输入法" in txt


def test_main_swift_and_select_ime_prefer_selectable_input_mode():
    for rel in ("source-swift/main.swift", "source-swift/select_ime.swift"):
        path = os.path.join(ROOT, rel)
        assert os.path.exists(path), f"缺少 {rel}"
        with open(path, encoding="utf-8") as f:
            src = f.read()
        assert "kTISPropertyInputSourceIsSelectCapable" in src, f"{rel} 应检查 kTISPropertyInputSourceIsSelectCapable"
        assert '!= "com.lingdong.inputmethod.LingdongIME"' in src or "!= lingdongPrefix" in src, (
            f"{rel} 应优先选择 Input Mode 而非不可选的容器 ID"
        )

    built_select_ime = os.path.join(
        ROOT, "source-swift/build/LingdongInputMethod.app/Contents/Resources/bin/select_ime"
    )
    if os.path.exists(built_select_ime):
        out = subprocess.check_output(["otool", "-Iv", built_select_ime], text=True)
        assert "kTISPropertyInputSourceIsSelectCapable" in out, (
            "已构建的 select_ime 未链接 kTISPropertyInputSourceIsSelectCapable"
        )


def test_tsm_port_switch_and_root_strings_packaging():
    required_tsm_tokens = (
        "com.apple.tsm.portname",
        "tsmInputSourceSelectedInpSrcKey",
        "_CreateFlattenedInputSource",
        "CFMessagePortCreatePerProcessRemote",
        "CFMessagePortSendRequest",
        "TISSelectInputSource",
    )
    for rel in ("source-swift/main.swift", "source-swift/select_ime.swift"):
        with open(os.path.join(ROOT, rel), encoding="utf-8") as f:
            src = f.read()
        for tok in required_tsm_tokens:
            assert tok in src, f"{rel} 缺少 TSM 端口切换关键符号: {tok}"

    for rel in ("source-swift/build.sh", "tools/package_dmg.sh"):
        with open(os.path.join(ROOT, rel), encoding="utf-8") as f:
            sh = f.read()
        assert ("Resources/InfoPlist.strings" in sh or '$RESOURCES_DIR/InfoPlist.strings' in sh), (
            f"{rel} 应同步复制根级 InfoPlist.strings"
        )
        assert "-framework AppKit" in sh, f"{rel} 编译 select_ime 必须链接 AppKit"
        assert "menu_icon.pdf" in sh, f"{rel} 应复制 / 校验菜单图标 menu_icon.pdf"

    with open(os.path.join(ROOT, "tools/package_pkg.sh"), encoding="utf-8") as f:
        pkg = f.read()
    assert "Resources/menu_icon.pdf" in pkg, "package_pkg.sh 校验函数应检查 menu_icon.pdf"

    # 2.3.70：UpdatePBInputSourcesInUIOrder 未导出，禁止再假装刷新；refresh-intl 以系统缓存文件为判据
    with open(os.path.join(ROOT, "source-swift/main.swift"), encoding="utf-8") as f:
        mn = f.read()
    assert 'dlsym(h, "UpdatePBInputSourcesInUIOrder")' not in mn
    with open(os.path.join(ROOT, "source-swift/select_ime.swift"), encoding="utf-8") as f:
        si = f.read()
    assert "com.apple.IntlDataCache.le.kbdx" in si, "select_ime refresh-intl 应按系统级缓存文件判断"


if __name__ == "__main__":
    test_info_plist_has_component_input_mode_dict()
    test_localized_input_mode_strings()
    test_main_swift_and_select_ime_prefer_selectable_input_mode()
    test_tsm_port_switch_and_root_strings_packaging()
    print("INFO_PLIST_INPUT_MODE_OK 4")
