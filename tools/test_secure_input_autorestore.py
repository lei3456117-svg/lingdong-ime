#!/usr/bin/env python3
"""v2.3.73 回归：安全输入（密码框）退出后自动切回灵动的状态机 —— 真行为测试。

做法：把 source-swift/SecureInputRecovery.swift（纯逻辑、依赖全部注入）与本文件生成的最小
Swift 驱动（伪造 IsSecureEventInputEnabled / 当前输入源 / selectLingdong / 时钟）一起 swiftc
编译成可执行文件跑真实场景，不是读源码断子串。

覆盖：
1) 安全输入期间被踢 → 期间绝不切 → 结束进宽限期 → 宽限后仍 ABC 切回灵动一次（只一次）
2) 退出后当前源已是灵动/微信/系统拼音 → 不抢回
3) 宽限期内 activateServer（宿主自己恢复）→ 撤桩不切
4) 非安全输入下的 deactivateServer（用户手动切走）→ 永不上桩
5) 安全输入期间多次 deactivateServer 不叠计时，仍只切一次
6) 宽限期内再次进入安全输入 → 回到观察态、期间不切
7) 安全输入超时未结束 → 放弃，之后不再切
另附两条结构不变量：控制器 activate/deactivate 已接上监控钩子。
"""
import os
import shutil
import subprocess
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SWIFT_DIR = os.path.join(ROOT, "source-swift")
RECOVERY_SWIFT = os.path.join(SWIFT_DIR, "SecureInputRecovery.swift")

HARNESS = r'''
import Foundation

var failures = 0
func check(_ cond: Bool, _ msg: String) {
    if cond { print("ok - \(msg)") } else { print("FAIL - \(msg)"); failures += 1 }
}

final class Fake {
    var secure = false
    var source: String? = "com.apple.keylayout.ABC"
    var now: Double = 1000.0
    var selects = 0
    var logs: [String] = []
    func make() -> SecureInputRecovery {
        SecureInputRecovery(env: SecureInputRecovery.Env(
            isSecureInputEnabled: { self.secure },
            currentInputSourceID: { self.source },
            selectLingdong: { self.selects += 1 },
            now: { self.now },
            log: { self.logs.append($0) }
        ))
    }
}

// 1) 安全输入踢出 → 期间不切 → 退出宽限后仍 ABC → 切回一次
do {
    let f = Fake(); let r = f.make()
    f.secure = true
    r.noteDeactivated()
    check(r.phase == .watching, "安全输入期间 deactivateServer 上桩")
    for _ in 0..<5 { f.now += 0.15; r.tick() }
    check(f.selects == 0, "安全输入期间绝不切换")
    f.secure = false
    f.now += 0.15; r.tick()
    check(r.phase == .grace, "安全输入结束进入宽限期")
    check(f.selects == 0, "宽限期内不立即切换")
    f.now += 0.25; r.tick()
    check(f.selects == 1, "宽限期后仍停在 ABC 则切回灵动一次")
    check(r.phase == .idle, "切回后收尾")
    f.now += 1.0; r.tick()
    check(f.selects == 1, "只切一次，不重复触发")
}

// 2) 退出后当前源已是灵动 / 微信 / 系统拼音 → 不抢回
for src in ["com.lingdong.inputmethod.LingdongIME.zh-Hans",
            "com.tencent.inputmethod.wetype.pinyin",
            "com.apple.inputmethod.SCIM.ITABC"] {
    let f = Fake(); let r = f.make()
    f.secure = true; r.noteDeactivated()
    f.secure = false; f.source = src
    f.now += 0.15; r.tick()
    f.now += 0.25; r.tick()
    check(f.selects == 0, "退出后当前源为 \(src) 不抢回")
    check(r.phase == .idle, "不抢回也收尾 \(src)")
}

// 3) 宽限期内宿主自己 activateServer → 撤桩
do {
    let f = Fake(); let r = f.make()
    f.secure = true; r.noteDeactivated()
    f.secure = false
    f.now += 0.15; r.tick()
    r.noteActivated()
    check(!r.isArmed, "activateServer 立即撤桩")
    f.now += 1.0; r.tick()
    check(f.selects == 0, "activateServer 后不切回")
}

// 4) 非安全输入下的 deactivateServer（用户手动切走）→ 永不上桩
do {
    let f = Fake(); let r = f.make()
    f.secure = false
    r.noteDeactivated()
    check(r.phase == .idle, "非安全输入 deactivateServer 不上桩")
    f.now += 1.0; r.tick()
    check(f.selects == 0, "用户手动切到 ABC 不抢回")
}

// 5) 安全输入期间多次 deactivateServer 不叠计时
do {
    let f = Fake(); let r = f.make()
    f.secure = true; f.now = 2000.0
    r.noteDeactivated()
    let armed = r.armedAt
    f.now += 1.0; r.noteDeactivated(); r.noteDeactivated()
    check(r.armedAt == armed, "重复 deactivateServer 不重置/不叠计时")
    f.secure = false
    f.now += 0.15; r.tick()
    f.now += 0.25; r.tick()
    check(f.selects == 1, "多次 deactivateServer 也只切一次")
}

// 6) 宽限期内再次进入安全输入 → 回到观察态、期间不切
do {
    let f = Fake(); let r = f.make()
    f.secure = true; r.noteDeactivated()
    f.secure = false
    f.now += 0.15; r.tick()
    f.secure = true
    f.now += 0.30; r.tick()
    check(f.selects == 0, "宽限期内回到安全输入不切换")
    check(r.phase == .watching, "回到观察态")
    f.secure = false
    f.now += 0.15; r.tick(); f.now += 0.25; r.tick()
    check(f.selects == 1, "再次退出安全输入后仍 ABC 则切回")
}

// 7) 超时保护：安全输入一直不结束 → 放弃
do {
    let f = Fake(); let r = f.make()
    f.secure = true; r.noteDeactivated()
    f.now += 601; r.tick()
    check(r.phase == .idle, "超过最大观察时长放弃")
    f.secure = false; f.now += 1; r.tick()
    check(f.selects == 0, "超时后不再切回")
}

print(failures == 0 ? "SECURE_INPUT_AUTORESTORE_SWIFT_OK" : "SECURE_INPUT_AUTORESTORE_SWIFT_FAIL \(failures)")
exit(failures == 0 ? 0 : 1)
'''


def test_swift_state_machine_behavior():
    assert os.path.exists(RECOVERY_SWIFT), "缺少 source-swift/SecureInputRecovery.swift"
    work = tempfile.mkdtemp(prefix="ld-secin-")
    try:
        harness = os.path.join(work, "main.swift")
        with open(harness, "w", encoding="utf-8") as f:
            f.write(HARNESS)
        exe = os.path.join(work, "secin_test")
        subprocess.run(
            ["xcrun", "swiftc", "-O", RECOVERY_SWIFT, harness, "-o", exe],
            check=True, capture_output=True, text=True,
        )
        proc = subprocess.run([exe], capture_output=True, text=True)
        out = proc.stdout
        assert proc.returncode == 0 and "SECURE_INPUT_AUTORESTORE_SWIFT_OK" in out, \
            f"Swift 行为测试失败:\n{out}\n{proc.stderr}"
        failed = [l for l in out.splitlines() if l.startswith("FAIL")]
        assert not failed, f"Swift 行为断言失败: {failed}"
        pass_count = sum(1 for l in out.splitlines() if l.startswith("ok - "))
        assert pass_count >= 15, f"断言数不足: {pass_count}"
    finally:
        shutil.rmtree(work, ignore_errors=True)


def test_controller_hooks_wired():
    ctrl = open(os.path.join(SWIFT_DIR, "LingdongInputController.swift"), encoding="utf-8").read()
    a = ctrl.index("override func activateServer")
    a_block = ctrl[a:a + 700]
    assert "SecureInputRecoveryMonitor.shared.noteActivated()" in a_block, "activateServer 未接 noteActivated"
    d = ctrl.index("override func deactivateServer")
    d_end = ctrl.index("override func candidates(", d)
    d_block = ctrl[d:d_end]
    assert "SecureInputRecoveryMonitor.shared.noteDeactivated()" in d_block, "deactivateServer 未接 noteDeactivated"
    main = open(os.path.join(SWIFT_DIR, "main.swift"), encoding="utf-8").read()
    assert "final class SecureInputRecoveryMonitor" in main, "main.swift 缺 SecureInputRecoveryMonitor"
    assert "IsSecureEventInputEnabled()" in main, "监控未使用系统安全输入状态"
    assert "enableAndSelectLingdongIME(forceBounce: false, bypassCurrentCheck: true)" in main, \
        "监控未接灵动切回函数"


if __name__ == "__main__":
    test_swift_state_machine_behavior()
    test_controller_hooks_wired()
    print("SECURE_INPUT_AUTORESTORE_OK 全部 2 项通过")
