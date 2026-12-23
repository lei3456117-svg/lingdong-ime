import Foundation

/// 输入控制器跨应用与托管系统面板（如 NSOpenPanel / NSSavePanel 的 XPC 服务）选择规则。
/// 纯逻辑可单测，不依赖 AppKit / InputMethodKit，被 LingdongInputController.bestController(forBundle:) 直接调用。
public enum ControllerRouting {
    public struct Snapshot {
        public let index: Int
        public let bundleId: String
        public let isActive: Bool
        public let isCurrentActive: Bool
        public let lastActiveTimestamp: TimeInterval
        public let hasRecentCaret: Bool
        public let isIgnored: Bool
        public let ownerBundleId: String

        public init(
            index: Int,
            bundleId: String,
            isActive: Bool,
            isCurrentActive: Bool,
            lastActiveTimestamp: TimeInterval,
            hasRecentCaret: Bool,
            isIgnored: Bool = false,
            ownerBundleId: String = ""
        ) {
            self.index = index
            self.bundleId = bundleId
            self.isActive = isActive
            self.isCurrentActive = isCurrentActive
            self.lastActiveTimestamp = lastActiveTimestamp
            self.hasRecentCaret = hasRecentCaret
            self.isIgnored = isIgnored
            self.ownerBundleId = ownerBundleId
        }
    }

    /// 系统代表前台宿主拉起的外部 UI 面板 XPC 服务（如「添加文件夹 / 打开 / 保存 / 新建文件夹 / 重命名」）。
    /// 面板持有真实文本焦点时，NSWorkspace.frontmostApplication 仍停在宿主 App，宿主往往也尚未 deactivateServer；
    /// 因此仅当该面板处于活跃且为 currentActive 时允许接管语音上屏与光标刷新，关窗/失活后立即失效。
    public static func isHostedPanelBundle(_ bid: String) -> Bool {
        if bid.isEmpty { return false }
        if bid.hasPrefix("com.apple.appkit.xpc.") { return true }
        if bid.hasPrefix("com.apple.security.pboxd") { return true }
        if bid.hasPrefix("com.apple.quicklook.") { return true }
        return false
    }

    public static func selectBestIndex(candidates: [Snapshot], frontBundle: String) -> Int? {
        var bestIdx: Int?
        // 严格分级元组比较：(matchTier, activeTier, currentActiveTier, recentCaretTier, lastActiveTimestamp)
        // 绝不把 systemUptime 秒数与匹配加分直接相加，避免运行数十分钟后空 bundle 凭时间戳盖过精确 bundle 匹配。
        var bestKey: (Int, Int, Int, Int, TimeInterval)?

        for c in candidates {
            let cid = c.bundleId
            if !cid.isEmpty && c.isIgnored {
                continue
            }
            let isActiveHostedPanel = isHostedPanelBundle(cid)
                && c.isActive
                && c.isCurrentActive
                && (frontBundle.isEmpty || (!c.ownerBundleId.isEmpty && c.ownerBundleId == frontBundle))
            if !frontBundle.isEmpty && !cid.isEmpty && cid != frontBundle && !isActiveHostedPanel {
                continue
            }

            let matchTier: Int
            if isActiveHostedPanel {
                matchTier = 3
            } else if !frontBundle.isEmpty && cid == frontBundle {
                matchTier = 2
            } else if frontBundle.isEmpty && !cid.isEmpty {
                matchTier = 2
            } else {
                // cid.isEmpty：仅作无精确匹配时的降级兜底，层级永远低于精确匹配
                matchTier = 1
            }

            let key = (
                matchTier,
                c.isActive ? 1 : 0,
                c.isCurrentActive ? 1 : 0,
                c.hasRecentCaret ? 1 : 0,
                c.lastActiveTimestamp
            )

            if let cur = bestKey {
                if key > cur {
                    bestKey = key
                    bestIdx = c.index
                }
            } else {
                bestKey = key
                bestIdx = c.index
            }
        }
        return bestIdx
    }
}
