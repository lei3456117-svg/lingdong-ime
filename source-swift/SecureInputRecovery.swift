import Foundation

/// 安全输入（密码框）退出后自动切回灵动的状态机（纯逻辑，依赖全部注入，便于离线行为测试）。
///
/// 背景：宿主（Chrome 等）在密码框上调用 `EnableSecureEventInput()` 时，macOS 会强制把当前输入源
/// 切到 `com.apple.keylayout.ABC`（灵动会被 `deactivateServer`）；安全输入结束
/// （`DisableSecureEventInput()`）后，部分宿主不会把输入源切回灵动，系统就停在 ABC
/// （用户感受：Shift 切中英文无效、打不了中文，见 2026-12-19 / 2026-12-18 两次取证）。
///
/// 规则（零误抢）：
/// 1. 只有「被踢出当下 `IsSecureEventInputEnabled() == true`」才上桩；非安全输入下的
///    `deactivateServer`（用户自己切走 ABC / 切到别的输入法）永不上桩。
/// 2. 安全输入期间（true）绝不做任何切换，完全保留 ABC 的密码输入保护。
/// 3. 安全输入结束后先等 grace 秒给宿主自己恢复的机会；期间收到 `activateServer` 立即撤桩。
/// 4. 到点仍停在纯键盘布局（`com.apple.keylayout.*`，含 ABC/US）或取不到输入源 → 切回灵动一次；
///    若已变成微信输入法 / 系统拼音等其他输入源（用户自己切的）→ 不动。
/// 5. 单实例：重复 `deactivateServer` 不叠加观察；最长观察 `maxWatch` 秒后放弃。
final class SecureInputRecovery {
    struct Env {
        var isSecureInputEnabled: () -> Bool
        var currentInputSourceID: () -> String?
        var selectLingdong: () -> Void
        var now: () -> TimeInterval
        var log: (String) -> Void
    }

    enum Phase: Equatable { case idle, watching, grace }

    let env: Env
    let tickInterval: TimeInterval
    let graceInterval: TimeInterval
    let maxWatch: TimeInterval

    private(set) var phase: Phase = .idle
    private(set) var armedAt: TimeInterval = 0
    private(set) var graceEndsAt: TimeInterval = 0

    init(env: Env,
         tickInterval: TimeInterval = 0.15,
         graceInterval: TimeInterval = 0.20,
         maxWatch: TimeInterval = 600) {
        self.env = env
        self.tickInterval = tickInterval
        self.graceInterval = graceInterval
        self.maxWatch = maxWatch
    }

    var isArmed: Bool { phase != .idle }

    /// `deactivateServer` 调用：只有安全输入期间被踢出才上桩。
    func noteDeactivated() {
        if phase == .grace {
            // 宽限期内又进了安全输入：回到观察态，不叠计时
            if env.isSecureInputEnabled() {
                phase = .watching
                env.log("🔐 安全输入再次开启，继续观察")
            }
            return
        }
        if phase != .idle { return }            // 单实例：已上桩，不叠计时
        guard env.isSecureInputEnabled() else { return }
        phase = .watching
        armedAt = env.now()
        env.log("🔐 安全输入期间被踢出，观察退出后是否切回")
    }

    /// `activateServer` 调用：灵动已重新接管输入框（宿主自己恢复或用户手动切回），撤桩。
    func noteActivated() {
        guard phase != .idle else { return }
        phase = .idle
        env.log("🔐 已重新激活，撤销自动切回观察")
    }

    /// 由定时器（生产）或单测（直接调用）推进状态机。
    func tick() {
        guard phase != .idle else { return }
        let now = env.now()
        if now - armedAt > maxWatch {
            phase = .idle
            env.log("🔐 观察超时（>\(Int(maxWatch))s），放弃自动切回")
            return
        }
        switch phase {
        case .idle:
            return
        case .watching:
            if env.isSecureInputEnabled() { return }        // 安全输入期间绝不切换
            phase = .grace
            graceEndsAt = now + graceInterval
            env.log("🔐 安全输入结束，等待宿主自行恢复")
        case .grace:
            if env.isSecureInputEnabled() {                 // 又回到安全输入
                phase = .watching
                return
            }
            if now < graceEndsAt { return }
            let id = env.currentInputSourceID() ?? ""
            phase = .idle
            if id.isEmpty || id.hasPrefix("com.apple.keylayout.") {
                env.log("🔐 安全输入退出后仍停在 \(id.isEmpty ? "未知键盘布局" : id)，切回灵动")
                env.selectLingdong()
            } else {
                env.log("🔐 安全输入退出后当前输入源为 \(id)，不抢回")
            }
        }
    }

    func reset() { phase = .idle }
}
