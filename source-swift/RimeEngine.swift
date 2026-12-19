import Foundation

/// 封装与 librime C API 的桥接调用
class RimeEngine {
    static let shared = RimeEngine()
    private(set) var isInitialized = false

    func start() {
        if isInitialized { return }
        
        let bundleRes = Bundle.main.resourcePath ?? ""
        let sharedDir = "\(bundleRes)/rime-data"

        let userDir = FileManager.default.homeDirectoryForCurrentUser
            .appendingPathComponent("Library/Application Support/LingdongIME/rime")
            .path
        // 编译好的词库表写入用户目录：包可能装在 /Library 且为 root 所有，
        // 写回包内会失败。librime 由 sharedDir 只读取数据。
        let buildDir = "\(userDir)/build"

        try? FileManager.default.createDirectory(atPath: userDir, withIntermediateDirectories: true, attributes: nil)
        try? FileManager.default.createDirectory(atPath: buildDir, withIntermediateDirectories: true, attributes: nil)
        
        sharedDir.withCString { sDir in
            userDir.withCString { uDir in
                buildDir.withCString { bDir in
                    if rime_bridge_init(sDir, uDir, bDir) {
                        isInitialized = true
                        imeLog("🎉 RimeEngine 启动成功！共享词库目录: \(sharedDir)")
                    } else {
                        imeLog("❌ RimeEngine 初始化失败")
                    }
                }
            }
        }
    }

    var isComposing: Bool {
        return isInitialized && rime_bridge_is_composing()
    }

    var preedit: String? {
        guard isInitialized, let cstr = rime_bridge_get_preedit() else { return nil }
        return String(cString: cstr)
    }

    var commitText: String? {
        guard isInitialized, let cstr = rime_bridge_get_commit() else { return nil }
        return String(cString: cstr)
    }

    var candidates: [String] {
        guard isInitialized else { return [] }
        let count = rime_bridge_get_candidate_count()
        var list: [String] = []
        for i in 0..<count {
            if let cstr = rime_bridge_get_candidate(Int32(i)) {
                list.append(String(cString: cstr))
            }
        }
        return list
    }

    var highlightedIndex: Int {
        guard isInitialized else { return 0 }
        return Int(rime_bridge_get_highlighted_index())
    }

    func processKey(keyCode: Int32, mask: Int32) -> Bool {
        guard isInitialized else { return false }
        return rime_bridge_process_key(keyCode, mask)
    }

    func selectCandidate(index: Int) -> Bool {
        guard isInitialized else { return false }
        return rime_bridge_select_candidate(Int32(index))
    }

    func clear() {
        guard isInitialized else { return }
        rime_bridge_clear()
    }

    func syncUserData() {
        guard isInitialized else { return }
        rime_bridge_sync_user_data()
    }
}
