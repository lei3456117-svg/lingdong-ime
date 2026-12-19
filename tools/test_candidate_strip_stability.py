#!/usr/bin/env python3
"""候选条打字防抖行为与结构回归测试。

1. 真实编译并运行 CandidateStrip.swift 的 StripLayout 行为（死区防抖、换行重定位、大跨度重定位）；
2. 校验 CandidateStrip 不再每次 show() 销毁重建 NSVisualEffectView / contentView；
3. 校验同一拼音组合期内不从系统 IMKCandidates 中途闪换成自绘条。
"""
import os
import subprocess
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
STRIP_SWIFT = os.path.join(ROOT, "source-swift", "CandidateStrip.swift")
CTRL_SWIFT = os.path.join(ROOT, "source-swift", "LingdongInputController.swift")


def test_strip_layout_reposition_behavior():
    driver = """
import Cocoa

let base = NSRect(x: 1200, y: 500, width: 2, height: 18)
// 首次出现必须定位
assert(StripLayout.shouldReposition(current: nil, next: base))
// 同词轻微水平漂移 (<= 16pt) 与微小行高微调 (<= 6pt)：不抖动重排
assert(!StripLayout.shouldReposition(current: base, next: NSRect(x: 1210, y: 502, width: 2, height: 18)))
assert(!StripLayout.shouldReposition(current: base, next: NSRect(x: 1216, y: 506, width: 2, height: 18)))
// 换行或显著竖直变化 (> 6pt)：立即跟过去
assert(StripLayout.shouldReposition(current: base, next: NSRect(x: 1204, y: 470, width: 2, height: 18)))
// 同一行大跨度光标移动 (> 16pt)：跟过去
assert(StripLayout.shouldReposition(current: base, next: NSRect(x: 1260, y: 500, width: 2, height: 18)))

// 2.3.74：宽度预算 = 光标左边缘到屏幕右边缘的剩余宽，预算内 frame 的 x 不随候选宽度变化
let side = NSRect(x: -1920, y: 0, width: 1920, height: 1055)
assert(StripLayout.contentBudget(anchorMinX: -634, screen: side) == 634, "副屏实测可用宽 634")
assert(StripLayout.contentBudget(anchorMinX: -1920, screen: side) == 1920)
assert(StripLayout.contentBudget(anchorMinX: -100, screen: side) == 1920, "剩余不足 280 退回整屏宽")
let mainScr = NSRect(x: 0, y: 0, width: 1470, height: 900)
assert(StripLayout.contentBudget(anchorMinX: 400, screen: mainScr) == 1070)
let anchor = NSRect(x: -634, y: 670, width: 2, height: 18)
let f1 = StripLayout.frame(anchor: anchor, size: NSSize(width: 300, height: 36), screen: side)
let f2 = StripLayout.frame(anchor: anchor, size: NSSize(width: 634, height: 36), screen: side)
assert(f1.origin.x == -634 && f2.origin.x == -634, "预算内候选变宽，x 必须恒等于光标 x（不再贴右边缘左右弹）")
let f3 = StripLayout.frame(anchor: anchor, size: NSSize(width: 500, height: 66), screen: side)
assert(f3.origin.x == -634 && abs((f3.origin.y + f3.size.height) - (f1.origin.y + f1.size.height)) < 0.001,
       "换行变高时底边仍贴光标下方，不上下跳")
print("SWIFT_STRIP_BEHAVIOR_OK")
"""
    with tempfile.TemporaryDirectory() as td:
        main_swift = os.path.join(td, "main.swift")
        bin_path = os.path.join(td, "strip_test")
        with open(main_swift, "w", encoding="utf-8") as f:
            f.write(driver)
        subprocess.run(
            ["swiftc", "-framework", "Cocoa", STRIP_SWIFT, main_swift, "-o", bin_path],
            check=True,
        )
        out = subprocess.check_output([bin_path], text=True)
        assert "SWIFT_STRIP_BEHAVIOR_OK" in out, out


def test_candidate_strip_reuses_visual_effect_view():
    with open(STRIP_SWIFT, encoding="utf-8") as f:
        src = f.read()
    assert "panel.contentView=nil" not in src and "panel.contentView = nil" not in src, (
        "hide() 不得销毁 contentView，否则每次弹出/重绘必闪"
    )
    show_part = src.split("func show(")[1]
    assert "NSVisualEffectView(" not in show_part, (
        "show() 不得每次新建 NSVisualEffectView 替换视图树"
    )


def test_candidate_strip_no_fade_and_uses_content_budget():
    with open(STRIP_SWIFT, encoding="utf-8") as f:
        src = f.read()
    assert "panel.animationBehavior = .none" in src, "候选条必须关掉 orderOut 淡出（alpha 淡出会闪一下发虚）"
    assert "StripLayout.contentBudget(anchorMinX: anchor.minX, screen: screen)" in src, "show() 必须用光标右侧剩余宽做预算"
    show_part = src.split("func show(")[1]
    assert "screen.width-8" not in show_part and ">screen.width" not in show_part, "show() 里不得再用整屏宽换行预算"


def test_controller_locks_window_kind_within_word():
    with open(CTRL_SWIFT, encoding="utf-8") as f:
        src = f.read()
    assert "compositionWindowKind" in src, "同一拼音组合期必须锁住候选窗类型，不得从系统窗中途闪换成自绘条"
    assert "StripLayout.shouldReposition" in src, "queryCaret 与 presentPage 必须共享防抖死区"
    assert "lastStripAnchor" in src, "2.3.74：新起拼音须沿用上一轮锚点（死区内不跟随 ±3px 抖动）"
    assert "lastStripAnchor = nil" in src, "deactivateServer 须清掉 lastStripAnchor（换输入框不沿用旧锚点）"


if __name__ == "__main__":
    tests = [v for k, v in list(globals().items()) if k.startswith("test_")]
    failed = 0
    for fn in tests:
        try:
            fn()
            print(f"OK {fn.__name__}")
        except Exception as e:
            failed += 1
            print(f"RED {fn.__name__}: {e}")
    if failed:
        raise SystemExit(1)
    print(f"CANDIDATE_STRIP_STABILITY_OK {len(tests)}")
