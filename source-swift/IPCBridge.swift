import Foundation
import Cocoa

private let logQueue = DispatchQueue(label: "com.lingdong.log", qos: .utility)
private let logISO = ISO8601DateFormatter()
private var logHandle: FileHandle?
private var logLines: Int = 0
private let logPath = "/tmp/lingdong_ime.log"
private let logRotateBytes: UInt64 = 8 * 1024 * 1024

/// 单例常驻 handle：每行都 open/seek/close 会在按键路径上反复开关文件；
/// 超过 8MB 原地截断，handle 不关，避免留下半截文件。
func imeLog(_ msg: String) {
    logQueue.async {
        let line = "[\(logISO.string(from: Date()))] \(msg)\n"
        guard let data = line.data(using: .utf8) else { return }
        if logHandle == nil {
            if !FileManager.default.fileExists(atPath: logPath) {
                FileManager.default.createFile(atPath: logPath, contents: nil)
            }
            logHandle = FileHandle(forWritingAtPath: logPath)
            logHandle?.seekToEndOfFile()
        }
        logLines &+= 1
        if logLines % 200 == 0, let h = logHandle, h.offsetInFile > logRotateBytes {
            try? h.truncate(atOffset: 0)
            h.seek(toFileOffset: 0)
        }
        if let h = logHandle {
            try? h.write(contentsOf: data)
        } else {
            try? data.write(to: URL(fileURLWithPath: logPath))
        }
    }
}

/// Unix Domain Socket 桥接服务：接收 Python ASR 进程推过来的实时流式字句与定稿命令
class IPCBridge {
    static let shared = IPCBridge()
    private let socketPath = "/tmp/lingdong_ime.sock"
    private var serverSource: DispatchSourceRead?
    private var serverFd: Int32 = -1
    private var clientSources: [Int32: DispatchSourceRead] = [:]
    private let clientLock = NSLock()
    private var lastForwardedKeyCode: UInt16 = 0
    private var lastForwardedFlags: UInt = 0
    private var lastForwardedTime: TimeInterval = 0

    func start() {
        stop()
        unlink(socketPath)

        serverFd = socket(AF_UNIX, SOCK_STREAM, 0)
        guard serverFd >= 0 else {
            NSLog("[LingdongIME-IPC] Failed to create socket: %d", errno)
            return
        }

        var addr = sockaddr_un()
        addr.sun_family = sa_family_t(AF_UNIX)
        _ = withUnsafeMutablePointer(to: &addr.sun_path.0) { ptr in
            socketPath.withCString { cstr in
                strncpy(ptr, cstr, 104)
            }
        }

        let bindRes = withUnsafePointer(to: &addr) { ptr in
            ptr.withMemoryRebound(to: sockaddr.self, capacity: 1) { sa in
                bind(serverFd, sa, socklen_t(MemoryLayout<sockaddr_un>.size))
            }
        }

        guard bindRes == 0 else {
            NSLog("[LingdongIME-IPC] Failed to bind socket: %d", errno)
            close(serverFd)
            return
        }

        chmod(socketPath, 0o777)
        guard listen(serverFd, 5) == 0 else {
            NSLog("[LingdongIME-IPC] Failed to listen: %d", errno)
            close(serverFd)
            return
        }

        let source = DispatchSource.makeReadSource(fileDescriptor: serverFd, queue: .global(qos: .userInteractive))
        source.setEventHandler { [weak self] in
            self?.acceptClient()
        }
        source.resume()
        serverSource = source
        imeLog("🚀 Unix Socket 监听服务启动成功: \(socketPath)")
    }

    func stop() {
        serverSource?.cancel()
        serverSource = nil
        if serverFd >= 0 {
            close(serverFd)
            serverFd = -1
        }
        clientLock.lock()
        for (fd, src) in clientSources {
            src.cancel()
            close(fd)
        }
        clientSources.removeAll()
        clientLock.unlock()
        DispatchQueue.main.async {
            LingdongInputController.isVoiceSessionActive = false
        }
        unlink(socketPath)
    }

    private func acceptClient() {
        var clientAddr = sockaddr_un()
        var clientLen = socklen_t(MemoryLayout<sockaddr_un>.size)
        let clientFd = withUnsafeMutablePointer(to: &clientAddr) { ptr in
            ptr.withMemoryRebound(to: sockaddr.self, capacity: 1) { sa in
                accept(serverFd, sa, &clientLen)
            }
        }

        guard clientFd >= 0 else { return }
        // 对端不读时绝不能让主线程阻塞在 write 上：非阻塞 + 禁止 SIGPIPE 终止进程。
        // net.local.stream.sendspace 只有 8KB，Python 读线程被饿住就会写满，阻塞写等于整机打字卡住。
        var noSigPipe: Int32 = 1
        _ = setsockopt(clientFd, SOL_SOCKET, SO_NOSIGPIPE, &noSigPipe, socklen_t(MemoryLayout<Int32>.size))
        let curFlags = fcntl(clientFd, F_GETFL, 0)
        if curFlags >= 0 { _ = fcntl(clientFd, F_SETFL, curFlags | O_NONBLOCK) }
        imeLog("Python ASR 引擎已连接 (fd: \(clientFd))")

        var buffer = Data()
        let clientSource = DispatchSource.makeReadSource(fileDescriptor: clientFd, queue: .global(qos: .userInteractive))
        clientSource.setEventHandler { [weak self] in
            var tempBuf = [UInt8](repeating: 0, count: 4096)
            let readBytes = read(clientFd, &tempBuf, tempBuf.count)
            if readBytes <= 0 {
                clientSource.cancel()
                close(clientFd)
                var noClientsLeft = true
                if let strongSelf = self {
                    strongSelf.clientLock.lock()
                    strongSelf.clientSources.removeValue(forKey: clientFd)
                    noClientsLeft = strongSelf.clientSources.isEmpty
                    strongSelf.clientLock.unlock()
                }
                if noClientsLeft {
                    DispatchQueue.main.async {
                        LingdongInputController.isVoiceSessionActive = false
                    }
                }
                NSLog("[LingdongIME-IPC] Client fd %d disconnected", clientFd)
                return
            }
            buffer.append(tempBuf, count: readBytes)
            self?.processBuffer(&buffer, clientFd: clientFd)
        }
        clientSource.resume()
        clientLock.lock()
        clientSources[clientFd] = clientSource
        clientLock.unlock()
    }

    /// 非阻塞写：缓冲满（EAGAIN）就丢掉这一条事件，绝不让按键路径等对端。
    /// 按键/修饰键事件可丢，卡住不可。socket 已设 O_NONBLOCK 与 SO_NOSIGPIPE。
    private func writeAll(fd: Int32, data: Data) {
        data.withUnsafeBytes { (buf: UnsafeRawBufferPointer) in
            guard let base = buf.baseAddress else { return }
            var sent = 0
            while sent < data.count {
                let n = write(fd, base + sent, data.count - sent)
                if n > 0 { sent += n; continue }
                if n < 0 && errno == EINTR { continue }
                return
            }
        }
    }

    /// 通道 A（零权限原生输入法直通）：将 IMKInputController / NSEvent 捕获到的修饰键事件直接转发给 Python 守护进程
    func broadcastFlagsChanged(keyCode: UInt16, flags: UInt) {
        let now = ProcessInfo.processInfo.systemUptime
        if keyCode == lastForwardedKeyCode && flags == lastForwardedFlags && (now - lastForwardedTime) < 0.015 {
            return
        }
        lastForwardedKeyCode = keyCode
        lastForwardedFlags = flags
        lastForwardedTime = now

        let msg = "{\"event\":\"flags_changed\",\"keycode\":\(keyCode),\"flags\":\(flags)}\n"
        guard let data = msg.data(using: .utf8) else { return }
        clientLock.lock()
        let fds = Array(clientSources.keys)
        clientLock.unlock()
        for fd in fds {
            writeAll(fd: fd, data: data)
        }
    }

    /// 通道 A：转发普通按键事件（如 Esc 强制停止、组合键的时候打断）给 Python 守护进程
    func broadcastKeyDown(keyCode: UInt16, flags: UInt) {
        let msg = "{\"event\":\"key_down\",\"keycode\":\(keyCode),\"flags\":\(flags)}\n"
        guard let data = msg.data(using: .utf8) else { return }
        clientLock.lock()
        let fds = Array(clientSources.keys)
        clientLock.unlock()
        for fd in fds {
            writeAll(fd: fd, data: data)
        }
    }

    /// 回执构造：把请求里的 token 原样回显，Python 端据此把回执与本次请求配对
    static func responseLine(status: String, token: String) -> String {
        if token.isEmpty {
            return "{\"status\":\"\(status)\"}\n"
        }
        let escaped = token.replacingOccurrences(of: "\\", with: "\\\\")
            .replacingOccurrences(of: "\"", with: "\\\"")
        return "{\"status\":\"\(status)\",\"token\":\"\(escaped)\"}\n"
    }

    private func sendResponse(_ clientFd: Int32, status: String, token: String) {
        let resp = IPCBridge.responseLine(status: status, token: token)
        if let data = resp.data(using: .utf8) {
            writeAll(fd: clientFd, data: data)
        }
    }

    private func processBuffer(_ buffer: inout Data, clientFd: Int32) {
        while let newlineIndex = buffer.firstIndex(of: 0x0A) { // '\n'
            let lineData = buffer.subdata(in: 0..<newlineIndex)
            buffer.removeSubrange(0...newlineIndex)
            if let json = try? JSONSerialization.jsonObject(with: lineData) as? [String: Any] {
                handleCommand(json, clientFd: clientFd)
            }
        }
    }

    private func resolveTargetController(frontBundle: String) -> LingdongInputController? {
        return LingdongInputController.bestController(forBundle: frontBundle)
    }

    private func handleCommand(_ json: [String: Any], clientFd: Int32) {
        guard let cmd = json["cmd"] as? String else { return }
        let text = (json["text"] as? String) ?? ""
        // 请求 token 原样回显到回执；老客户端不带 token 时保持原回执格式
        let token = (json["token"] as? String) ?? ""

        DispatchQueue.main.async {
            var frontBundle = NSWorkspace.shared.frontmostApplication?.bundleIdentifier ?? ""
            if frontBundle.isEmpty || LingdongInputController.isIgnoredBundle(frontBundle) {
                if let lastBid = lastKnownUserApp?.bundleIdentifier, !lastBid.isEmpty && !LingdongInputController.isIgnoredBundle(lastBid) {
                    frontBundle = lastBid
                } else {
                    for app in NSWorkspace.shared.runningApplications {
                        if app.isActive,
                           let bid = app.bundleIdentifier,
                           !bid.isEmpty,
                           !LingdongInputController.isIgnoredBundle(bid) {
                            frontBundle = bid
                            break
                        }
                    }
                }
            }

            if cmd == "wake_ime" {
                LingdongInputController.isVoiceSessionActive = false
                if self.resolveTargetController(frontBundle: frontBundle) == nil {
                    wakeAndBindFrontmostApp(force: false)
                } else {
                    enableAndSelectLingdongIME(forceBounce: false)
                }
                return
            }

            if cmd == "prepare_session" {
                LingdongInputController.isVoiceSessionActive = true
                LingdongInputController.hideCandidatesWindow()
                RimeEngine.shared.clear()
                // 会话卡住（Python 不回消息也不断开）时键盘不能一直按英文直通
                LingdongInputController.armVoiceWatchdog()
                if self.resolveTargetController(frontBundle: frontBundle) == nil {
                    wakeAndBindFrontmostApp(force: false)
                } else {
                    enableAndSelectLingdongIME(forceBounce: false)
                }
                // 胶囊定位要的新鲜光标：全部在后台队列里问宿主，主线程不等。
                // 只探 0.10/0.40/1.00 三次不够：微信这类宿主 markedRange/selectedRange 全报
                // NSNotFound，只有 attributes 偶发命中（实测 31%），Orca/Electron 更低。
                // 铺开到 4 秒，命中即停（queryCaret 拿到合法矩形才会写盘）。
                LingdongInputController.scheduleVoiceCaretRefresh(
                    delays: [0.08, 0.30, 0.60, 1.00, 1.50, 2.10, 2.80, 3.60],
                    forBundle: frontBundle)
                return
            }

            let targetController = self.resolveTargetController(frontBundle: frontBundle)

            // 无论当前前台是否有匹配的控制器，语音结束/撤销都必须无条件重置语音状态，防止打字失灵
            if cmd == "commit_text" || cmd == "cancel" {
                LingdongInputController.isVoiceSessionActive = false
                LingdongInputController.disarmVoiceWatchdog()
            } else if cmd == "marked_text" {
                LingdongInputController.isVoiceSessionActive = true
                LingdongInputController.armVoiceWatchdog()
                LingdongInputController.hideCandidatesWindow()
                RimeEngine.shared.clear()
            }

            guard let c = targetController else {
                wakeAndBindFrontmostApp(force: false)
                imeLog("[IPC] ⚠️ 当前前台应用(\(frontBundle))尚无匹配输入控制器，已触发零权限上下文唤醒")
                if cmd == "marked_text" {
                    for delay in [0.04, 0.12] {
                        DispatchQueue.main.asyncAfter(deadline: .now() + delay) {
                            if let retryCtrl = self.resolveTargetController(frontBundle: frontBundle),
                               LingdongInputController.isVoiceSessionActive {
                                retryCtrl.updateMarkedText(text)
                            }
                        }
                    }
                } else if cmd == "commit_text" {
                    // 无控制器：唤醒后统一走“弹跳重绑 + 递增重试”，不再用 0.05/0.10 秒的短重试
                    self.commitWithRebind(text: text, token: token, clientFd: clientFd,
                                          frontBundle: frontBundle)
                }
                return
            }

            switch cmd {
            case "marked_text":
                c.updateMarkedText(text)
                // 组合态文字每帧更新后顺带刷新光标（后台队列，不阻塞主线程）
                c.refreshCaretRectForVoice()
            case "commit_text":
                if c.commitFinalText(text) {
                    self.sendResponse(clientFd, status: "ok", token: token)
                } else {
                    // 控制器存在但未激活（宿主输入框还没认领当前输入法）：
                    // 弹跳重绑后重新解析控制器再试，绝不把 no_focus 直接甩给下游盲打。
                    self.commitWithRebind(text: text, token: token, clientFd: clientFd,
                                          frontBundle: frontBundle)
                }
            case "cancel":
                c.cancelComposition()
            default:
                imeLog("[IPC] 未知命令")
            }
        }
    }

    /// 提交失败（控制器未激活 / 宿主尚未认领输入框）时的统一恢复：
    /// 先弹跳重绑一次（切走再切回灵动输入法，强制宿主重建输入上下文），
    /// 再按递增间隔重新解析控制器并重试提交；全部失败才回 no_focus。
    /// 绝不在失败后让下游盲目直打——宿主会吞字并产生“假成功”。
    private func commitWithRebind(text: String, token: String, clientFd: Int32,
                                  frontBundle: String, attempt: Int = 0) {
        let delays: [Double] = [0.20, 0.45, 0.90]
        guard attempt < delays.count else {
            imeLog("[IPC] ⚠️ 弹跳重绑重试耗尽，仍无法提交 [\(frontBundle)]")
            self.sendResponse(clientFd, status: "no_focus", token: token)
            return
        }
        if attempt == 0 {
            enableAndSelectLingdongIME(forceBounce: true)
        }
        DispatchQueue.main.asyncAfter(deadline: .now() + delays[attempt]) { [weak self] in
            guard let self = self else { return }
            // 弹跳后宿主可能重建了输入控制器：必须重新解析，不能复用旧引用
            if let ctrl = self.resolveTargetController(frontBundle: frontBundle),
               ctrl.commitFinalText(text) {
                self.sendResponse(clientFd, status: "ok", token: token)
                return
            }
            self.commitWithRebind(text: text, token: token, clientFd: clientFd,
                                  frontBundle: frontBundle, attempt: attempt + 1)
        }
    }
}
