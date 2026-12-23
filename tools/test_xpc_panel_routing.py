#!/usr/bin/env python3
"""系统托管 XPC 面板（NSOpenPanel / 新建文件夹 / 重命名）控制器路由回归测试。

真实编译 source-swift/ControllerRouting.swift + Swift 测试驱动并运行：
1. 宿主 App（如 Hermes）未失活但系统 XPC 面板（openAndSavePanelService）当前活跃且为 currentActive → 面板获胜；
2. 面板关闭/失活（isActive=false）后，即便曾经时间戳较新也不再劫持，交回宿主 App；
3. 普通跨应用切换（如 frontBundle=Chrome 而 WeChat 仍标 active）→ 严格隔离，返回 nil；
4. 同宿主多控制器仍按活跃标记、最近光标、时间戳正确择优；
5. 结构不变量：LingdongInputController.bestController 已接入 ControllerRouting，且主线程光标契约不变。
"""
import os
import shutil
import subprocess
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SWIFT_DIR = os.path.join(ROOT, "source-swift")
ROUTING_SWIFT = os.path.join(SWIFT_DIR, "ControllerRouting.swift")
CTRL_SWIFT = os.path.join(SWIFT_DIR, "LingdongInputController.swift")

HARNESS = r'''
import Foundation

var failures = 0
func check(_ cond: Bool, _ msg: String) {
    if cond { print("ok - \(msg)") } else { print("FAIL - \(msg)"); failures += 1 }
}

typealias S = ControllerRouting.Snapshot

// 1) Hermes 对话窗口未 deactivateServer，但 openAndSavePanelService 的「新建文件夹」面板已 activateServer 且为 currentActive（owner 匹配 Hermes）
do {
    let candidates = [
        S(index: 0, bundleId: "com.nousresearch.hermes-bundled", isActive: true, isCurrentActive: false, lastActiveTimestamp: 100.0, hasRecentCaret: true),
        S(index: 1, bundleId: "com.apple.appkit.xpc.openAndSavePanelService", isActive: true, isCurrentActive: true, lastActiveTimestamp: 105.0, hasRecentCaret: false, ownerBundleId: "com.nousresearch.hermes-bundled"),
    ]
    let got = ControllerRouting.selectBestIndex(candidates: candidates, frontBundle: "com.nousresearch.hermes-bundled")
    check(got == 1, "XPC 新建/重命名文件夹面板活跃且 owner 匹配时必须优先于未失活的宿主主窗 (got=\(String(describing: got)))")
}

// 1b) Cmd+Tab 切到 Chrome 后，Hermes 的 XPC 面板若尚未收到 deactivateServer，绝不得劫持 Chrome
do {
    let both = [
        S(index: 0, bundleId: "com.google.Chrome", isActive: true, isCurrentActive: false, lastActiveTimestamp: 200.0, hasRecentCaret: true),
        S(index: 1, bundleId: "com.apple.appkit.xpc.openAndSavePanelService", isActive: true, isCurrentActive: true, lastActiveTimestamp: 199.0, hasRecentCaret: false, ownerBundleId: "com.nousresearch.hermes-bundled"),
    ]
    check(ControllerRouting.selectBestIndex(candidates: both, frontBundle: "com.google.Chrome") == 0, "切到 Chrome 后陈旧 Hermes XPC 面板不得胜过 Chrome")
    let onlyStale = [
        S(index: 0, bundleId: "com.apple.appkit.xpc.openAndSavePanelService", isActive: true, isCurrentActive: true, lastActiveTimestamp: 199.0, hasRecentCaret: false, ownerBundleId: "com.nousresearch.hermes-bundled"),
    ]
    check(ControllerRouting.selectBestIndex(candidates: onlyStale, frontBundle: "com.google.Chrome") == nil, "Chrome 无控制器时陈旧 Hermes XPC 面板必须拒收")
    let noOwner = [
        S(index: 0, bundleId: "com.apple.appkit.xpc.openAndSavePanelService", isActive: true, isCurrentActive: true, lastActiveTimestamp: 199.0, hasRecentCaret: false),
    ]
    check(ControllerRouting.selectBestIndex(candidates: noOwner, frontBundle: "com.google.Chrome") == nil, "未知 owner 的 XPC 面板必须 fail-closed 拒收")
}

// 2) 关闭 XPC 面板后（isActive=false, isCurrentActive=false），即便 lastActiveTimestamp 较新也不得再拦截
do {
    let candidates = [
        S(index: 0, bundleId: "com.nousresearch.hermes-bundled", isActive: true, isCurrentActive: false, lastActiveTimestamp: 100.0, hasRecentCaret: true),
        S(index: 1, bundleId: "com.apple.appkit.xpc.openAndSavePanelService", isActive: false, isCurrentActive: false, lastActiveTimestamp: 120.0, hasRecentCaret: true, ownerBundleId: "com.nousresearch.hermes-bundled"),
    ]
    let got = ControllerRouting.selectBestIndex(candidates: candidates, frontBundle: "com.nousresearch.hermes-bundled")
    check(got == 0, "XPC 面板关闭/失活后必须回落到宿主 App")
}

// 3) 面板虽仍 isActive 但用户点击回主窗使 currentActive 已切走，也不得继续劫持
do {
    let candidates = [
        S(index: 0, bundleId: "com.nousresearch.hermes-bundled", isActive: true, isCurrentActive: true, lastActiveTimestamp: 130.0, hasRecentCaret: false),
        S(index: 1, bundleId: "com.apple.appkit.xpc.openAndSavePanelService", isActive: true, isCurrentActive: false, lastActiveTimestamp: 120.0, hasRecentCaret: true, ownerBundleId: "com.nousresearch.hermes-bundled"),
    ]
    let got = ControllerRouting.selectBestIndex(candidates: candidates, frontBundle: "com.nousresearch.hermes-bundled")
    check(got == 0, "currentActive 回到宿主后宿主获胜")
}

// 4) 普通第三方应用跨应用隔离：切到 Chrome 且 Chrome 尚无控制器时，微信的控制器哪怕 isActive+currentActive 也必须拒收
do {
    let candidates = [
        S(index: 0, bundleId: "com.tencent.xinWeChat", isActive: true, isCurrentActive: true, lastActiveTimestamp: 200.0, hasRecentCaret: true),
    ]
    let got = ControllerRouting.selectBestIndex(candidates: candidates, frontBundle: "com.google.Chrome")
    check(got == nil, "普通跨应用（微信 -> Chrome）必须严格拒绝串台")
}

// 5) 托管系统面板识别边界：只放行系统 UI XPC / Powerbox / QuickLook，不误放普通 Apple 应用
do {
    check(ControllerRouting.isHostedPanelBundle("com.apple.appkit.xpc.openAndSavePanelService"), "识别 openAndSavePanelService")
    check(ControllerRouting.isHostedPanelBundle("com.apple.security.pboxd"), "识别 Powerbox 面板")
    check(ControllerRouting.isHostedPanelBundle("com.apple.quicklook.ui.helper"), "识别 QuickLook 面板")
    check(!ControllerRouting.isHostedPanelBundle("com.apple.Notes"), "普通 Apple Notes 不算托管面板")
    check(!ControllerRouting.isHostedPanelBundle("com.apple.Safari.xpc.Helper"), "非 UI 面板的普通 Apple XPC 服务不算托管面板")
    check(!ControllerRouting.isHostedPanelBundle("com.tencent.xinWeChat"), "第三方 App 不算托管面板")
}

// 6) 同应用多实例打分不受影响
do {
    let candidates = [
        S(index: 0, bundleId: "com.nousresearch.hermes-bundled", isActive: false, isCurrentActive: false, lastActiveTimestamp: 90.0, hasRecentCaret: false),
        S(index: 1, bundleId: "com.nousresearch.hermes-bundled", isActive: true, isCurrentActive: true, lastActiveTimestamp: 95.0, hasRecentCaret: true),
    ]
    let got = ControllerRouting.selectBestIndex(candidates: candidates, frontBundle: "com.nousresearch.hermes-bundled")
    check(got == 1, "同应用多实例优先选中活跃控制器")
}

// 7) P0-4：高开机时长（+100000s）下，空 bundle 控制器绝不能凭时间戳盖过精确 bundle 匹配
do {
    let candidates = [
        S(index: 0, bundleId: "com.tencent.xinWeChat", isActive: true, isCurrentActive: false, lastActiveTimestamp: 1000.0, hasRecentCaret: false),
        S(index: 1, bundleId: "", isActive: true, isCurrentActive: true, lastActiveTimestamp: 100000.0, hasRecentCaret: true),
    ]
    let got = ControllerRouting.selectBestIndex(candidates: candidates, frontBundle: "com.tencent.xinWeChat")
    check(got == 0, "P0-4 高 uptime 下精确 bundle 必须始终胜过空 bundle (got=\(String(describing: got)))")
}

// 8) P0-4：同 bundle 内活跃控制器无论时间戳差多少，必须胜过已失活控制器
do {
    let candidates = [
        S(index: 0, bundleId: "com.tencent.xinWeChat", isActive: true, isCurrentActive: false, lastActiveTimestamp: 500.0, hasRecentCaret: false),
        S(index: 1, bundleId: "com.tencent.xinWeChat", isActive: false, isCurrentActive: false, lastActiveTimestamp: 50000.0, hasRecentCaret: true),
    ]
    let got = ControllerRouting.selectBestIndex(candidates: candidates, frontBundle: "com.tencent.xinWeChat")
    check(got == 0, "P0-4 同 bundle 内活跃控制器必须胜过失活控制器 (got=\(String(describing: got)))")
}

// 9) P0-4：无精确匹配时，空 bundle 仍可作为降级兜底
do {
    let candidates = [
        S(index: 0, bundleId: "", isActive: true, isCurrentActive: true, lastActiveTimestamp: 12345.0, hasRecentCaret: false),
    ]
    let got = ControllerRouting.selectBestIndex(candidates: candidates, frontBundle: "com.electron.app")
    check(got == 0, "P0-4 无精确匹配时空 bundle 仍可降级命中")
}

print(failures == 0 ? "XPC_PANEL_ROUTING_SWIFT_OK" : "XPC_PANEL_ROUTING_SWIFT_FAIL \(failures)")
exit(failures == 0 ? 0 : 1)
'''


def test_swift_controller_routing_behavior():
    assert os.path.exists(ROUTING_SWIFT), "缺少 source-swift/ControllerRouting.swift"
    work = tempfile.mkdtemp(prefix="ld-routing-")
    try:
        harness = os.path.join(work, "main.swift")
        with open(harness, "w", encoding="utf-8") as f:
            f.write(HARNESS)
        exe = os.path.join(work, "routing_test")
        subprocess.run(
            ["xcrun", "swiftc", "-O", ROUTING_SWIFT, harness, "-o", exe],
            check=True, capture_output=True, text=True,
        )
        proc = subprocess.run([exe], capture_output=True, text=True)
        out = proc.stdout
        assert proc.returncode == 0 and "XPC_PANEL_ROUTING_SWIFT_OK" in out, (
            f"Swift 路由测试失败:\n{out}\n{proc.stderr}"
        )
        failed = [l for l in out.splitlines() if l.startswith("FAIL")]
        assert not failed, f"Swift 行为断言失败: {failed}"
    finally:
        shutil.rmtree(work, ignore_errors=True)


def test_controller_wired_and_builds_include_routing():
    ctrl = open(CTRL_SWIFT, encoding="utf-8").read()
    assert "ControllerRouting.selectBestIndex" in ctrl, "bestController 必须调用 ControllerRouting.selectBestIndex"
    # P0-4: init 不得调用 registerActive 抢占活跃态；deactivateServer 须清 activeClient 且按 compositionOwner 保护全局 Rime；中英文按 bundle 隔离
    init_idx = ctrl.index("public override init!(server:")
    init_block = ctrl[init_idx:init_idx + 260]
    assert "registerInstance(" in init_block and "registerActive(" not in init_block, "init 不得抢占活跃态"
    deact_idx = ctrl.index("open override func deactivateServer(")
    deact_block = ctrl[deact_idx:deact_idx + 1700]
    assert "self.activeClient = nil" in deact_block, "deactivateServer 必须释放 activeClient"
    assert "ownsComposition" in deact_block and "compositionOwner" in deact_block, "deactivateServer 须按组合态归属清理 Rime"
    assert "asciiModeByBundle" in ctrl and "effectiveAsciiMode()" in ctrl, "中英文直通态必须按宿主 bundle 隔离"
    for script in ("build.sh", "build-x86.sh"):
        b = open(os.path.join(SWIFT_DIR, script), encoding="utf-8").read()
        assert "ControllerRouting.swift" in b, f"{script} 必须编译 ControllerRouting.swift"


if __name__ == "__main__":
    test_swift_controller_routing_behavior()
    test_controller_wired_and_builds_include_routing()
    print("XPC_PANEL_ROUTING_OK 2")
