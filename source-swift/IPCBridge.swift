import Foundation
import Cocoa
import Security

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

/// 单条 IPC 客户端连接状态：全部字段仅在 IPCBridge.ioQueue 串行队列上访问。
/// 写队列按整帧排队（ACK 优先于可丢弃按键事件），局部写遇到 EAGAIN 时通过 writeSource 续写，绝不吐出半帧 JSON。
private final class IPCClientConn {
    let fd: Int32
    let readSource: DispatchSourceRead
    var writeSource: DispatchSourceWrite?
    var writeSourceResumed: Bool = false
    var authTimer: DispatchSourceTimer?
    var authenticated: Bool = false
    var closed: Bool = false
    var readBuffer = Data()
    var currentFrame: Data?
    var currentOffset: Int = 0
    var pendingAckFrames: [Data] = []
    var pendingEventFrames: [Data] = []

    init(fd: Int32, readSource: DispatchSourceRead) {
        self.fd = fd
        self.readSource = readSource
    }
}

/// Unix Domain Socket 桥接服务：接收 Python ASR 进程推过来的实时流式字句与定稿命令
class IPCBridge {
    static let shared = IPCBridge()
    let socketPath: String
    let tokenPath: String
    private let runDir: String
    private let authTimeout: TimeInterval
    private var authToken: String = ""
    private let ioQueue = DispatchQueue(label: "com.lingdong.ipc.io", qos: .userInteractive)
    private let ioQueueKey = DispatchSpecificKey<UInt8>()
    private let maxClients = 4
    private let maxPendingAcks = 128
    private let maxPendingEvents = 64
    private let maxReadBufferBytes = 1024 * 1024
    private var serverSource: DispatchSourceRead?
    private var serverFd: Int32 = -1
    private var clients: [Int32: IPCClientConn] = [:]
    private var lastForwardedKeyCode: UInt16 = 0
    private var lastForwardedFlags: UInt = 0
    private var lastForwardedTime: TimeInterval = 0

    static func resolveDefaultPaths() -> (runDir: String, socketPath: String, tokenPath: String) {
        let homeRunDir = (NSHomeDirectory() as NSString).appendingPathComponent("Library/Application Support/LingdongIME/run")
        let primarySock = (homeRunDir as NSString).appendingPathComponent("ime.sock")
        if primarySock.utf8.count < 100 {
            return (homeRunDir, primarySock, (homeRunDir as NSString).appendingPathComponent("ipc.token"))
        }
        let tmpBase = (NSTemporaryDirectory() as NSString).standardizingPath
        let fallbackDir = (tmpBase as NSString).appendingPathComponent("lingdong-ime-\(getuid())")
        return (
            fallbackDir,
            (fallbackDir as NSString).appendingPathComponent("ime.sock"),
            (fallbackDir as NSString).appendingPathComponent("ipc.token")
        )
    }

    init(socketPath: String? = nil, tokenPath: String? = nil, authTimeout: TimeInterval = 2.0) {
        let defaults = IPCBridge.resolveDefaultPaths()
        let resolvedSock = socketPath ?? defaults.socketPath
        self.socketPath = resolvedSock
        self.runDir = (resolvedSock as NSString).deletingLastPathComponent
        self.tokenPath = tokenPath ?? ((self.runDir as NSString).appendingPathComponent("ipc.token"))
        self.authTimeout = authTimeout
        ioQueue.setSpecific(key: ioQueueKey, value: 1)
    }

    private func verifyDirectorySafe(_ dirPath: String, createIfMissing: Bool) -> Bool {
        let uid = getuid()
        var st = stat()
        if lstat(dirPath, &st) == 0 {
            guard (st.st_mode & S_IFMT) == S_IFDIR, st.st_uid == uid else {
                imeLog("[IPC] ⚠️ 运行目录不安全（非目录或属主不匹配）: \(dirPath)")
                return false
            }
            chmod(dirPath, 0o700)
            return true
        }
        guard errno == ENOENT, createIfMissing else {
            return false
        }
        let parent = (dirPath as NSString).deletingLastPathComponent
        if !parent.isEmpty && parent != "/" {
            var pst = stat()
            if lstat(parent, &pst) == 0 {
                if (pst.st_mode & S_IFMT) == S_IFLNK || (pst.st_mode & S_IFMT) != S_IFDIR || pst.st_uid != uid {
                    imeLog("[IPC] ⚠️ 父目录不安全（存在软链或属主不匹配）: \(parent)")
                    return false
                }
            } else if errno == ENOENT {
                do {
                    try FileManager.default.createDirectory(
                        atPath: parent,
                        withIntermediateDirectories: true,
                        attributes: [.posixPermissions: 0o700]
                    )
                } catch {
                    imeLog("[IPC] ⚠️ 创建父目录失败: \(parent)")
                    return false
                }
            }
        }
        if mkdir(dirPath, 0o700) != 0 && errno != EEXIST {
            imeLog("[IPC] ⚠️ 创建运行目录失败: \(dirPath), errno=\(errno)")
            return false
        }
        guard lstat(dirPath, &st) == 0,
              (st.st_mode & S_IFMT) == S_IFDIR,
              st.st_uid == uid else {
            imeLog("[IPC] ⚠️ 新建运行目录校验失败: \(dirPath)")
            return false
        }
        chmod(dirPath, 0o700)
        return true
    }

    private func generateRandomHexToken() -> String? {
        var bytes = [UInt8](repeating: 0, count: 32)
        let rc = SecRandomCopyBytes(kSecRandomDefault, bytes.count, &bytes)
        guard rc == errSecSuccess else { return nil }
        return bytes.map { String(format: "%02x", $0) }.joined()
    }

    private func writeAuthTokenAtomically(_ token: String) -> Bool {
        let dir = (tokenPath as NSString).deletingLastPathComponent
        guard verifyDirectorySafe(dir, createIfMissing: true) else { return false }
        var st = stat()
        if lstat(tokenPath, &st) == 0 {
            guard (st.st_mode & S_IFMT) == S_IFREG, st.st_uid == getuid() else {
                imeLog("[IPC] ⚠️ token 文件路径不安全: \(tokenPath)")
                return false
            }
        }
        let tmpPath = (dir as NSString).appendingPathComponent(".ipc.token.tmp.\(getpid()).\(UInt32.random(in: 0...UInt32.max))")
        let tfd = open(tmpPath, O_WRONLY | O_CREAT | O_EXCL | O_NOFOLLOW, 0o600)
        guard tfd >= 0 else {
            imeLog("[IPC] ⚠️ 创建临时 token 文件失败: errno=\(errno)")
            return false
        }
        let payload = Array((token + "\n").utf8)
        var written = 0
        var writeOk = true
        payload.withUnsafeBytes { buf in
            guard let base = buf.baseAddress else { writeOk = false; return }
            while written < payload.count {
                let n = Darwin.write(tfd, base + written, payload.count - written)
                if n > 0 {
                    written += n
                } else if n < 0 && errno == EINTR {
                    continue
                } else {
                    writeOk = false
                    break
                }
            }
        }
        _ = fchmod(tfd, 0o600)
        close(tfd)
        guard writeOk else {
            unlink(tmpPath)
            return false
        }
        if rename(tmpPath, tokenPath) != 0 {
            unlink(tmpPath)
            return false
        }
        chmod(tokenPath, 0o600)
        return true
    }

    private func constantTimeEquals(_ a: String, _ b: String) -> Bool {
        let ba = Array(a.utf8)
        let bb = Array(b.utf8)
        guard !ba.isEmpty, ba.count == bb.count else { return false }
        var diff: UInt8 = 0
        for i in 0..<ba.count {
            diff |= (ba[i] ^ bb[i])
        }
        return diff == 0
    }

    func start() {
        ioQueue.sync {
            self.stopOnIOQueue()

            guard self.verifyDirectorySafe(self.runDir, createIfMissing: true) else {
                NSLog("[LingdongIME-IPC] Run directory unsafe or unavailable: %@", self.runDir)
                return
            }

            guard self.socketPath.utf8.count < 104 else {
                NSLog("[LingdongIME-IPC] Socket path exceeds sun_path limit: %d", self.socketPath.utf8.count)
                return
            }

            var sockSt = stat()
            if lstat(self.socketPath, &sockSt) == 0 {
                let kind = sockSt.st_mode & S_IFMT
                guard (kind == S_IFSOCK || kind == S_IFREG), sockSt.st_uid == getuid() else {
                    imeLog("[IPC] ⚠️ 拒绝清理非当前用户或软链 socket: \(self.socketPath)")
                    return
                }
                unlink(self.socketPath)
            }

            guard let newToken = self.generateRandomHexToken(),
                  self.writeAuthTokenAtomically(newToken) else {
                NSLog("[LingdongIME-IPC] Failed to generate/write IPC auth token")
                return
            }
            self.authToken = newToken

            let fd = socket(AF_UNIX, SOCK_STREAM, 0)
            guard fd >= 0 else {
                NSLog("[LingdongIME-IPC] Failed to create socket: %d", errno)
                return
            }

            var addr = sockaddr_un()
            addr.sun_family = sa_family_t(AF_UNIX)
            _ = withUnsafeMutablePointer(to: &addr.sun_path.0) { ptr in
                self.socketPath.withCString { cstr in
                    strncpy(ptr, cstr, 104)
                }
            }

            let bindRes = withUnsafePointer(to: &addr) { ptr in
                ptr.withMemoryRebound(to: sockaddr.self, capacity: 1) { sa in
                    bind(fd, sa, socklen_t(MemoryLayout<sockaddr_un>.size))
                }
            }

            guard bindRes == 0 else {
                NSLog("[LingdongIME-IPC] Failed to bind socket: %d", errno)
                close(fd)
                return
            }

            chmod(self.socketPath, 0o600)
            guard listen(fd, 5) == 0 else {
                NSLog("[LingdongIME-IPC] Failed to listen: %d", errno)
                close(fd)
                unlink(self.socketPath)
                return
            }

            self.serverFd = fd
            let source = DispatchSource.makeReadSource(fileDescriptor: fd, queue: self.ioQueue)
            source.setEventHandler { [weak self] in
                self?.acceptClientOnIOQueue()
            }
            source.setCancelHandler {
                close(fd)
            }
            self.serverSource = source
            source.resume()
            imeLog("🚀 Unix Socket 监听服务启动成功: \(self.socketPath)")
        }
    }

    func stop() {
        if DispatchQueue.getSpecific(key: ioQueueKey) != nil {
            stopOnIOQueue()
        } else {
            ioQueue.sync {
                self.stopOnIOQueue()
            }
        }
    }

    private func stopOnIOQueue() {
        if let src = serverSource {
            serverSource = nil
            serverFd = -1
            src.cancel()
        } else if serverFd >= 0 {
            close(serverFd)
            serverFd = -1
        }
        let all = Array(clients.values)
        clients.removeAll()
        for conn in all {
            closeClientOnIOQueue(conn, resetVoiceIfEmpty: false)
        }
        DispatchQueue.main.async {
            LingdongInputController.isVoiceSessionActive = false
        }
        authToken = ""
        unlink(socketPath)
        unlink(tokenPath)
    }

    private func closeClientOnIOQueue(_ conn: IPCClientConn, resetVoiceIfEmpty: Bool = true) {
        if conn.closed { return }
        conn.closed = true
        conn.authenticated = false
        clients.removeValue(forKey: conn.fd)
        if let at = conn.authTimer {
            conn.authTimer = nil
            at.cancel()
        }
        conn.currentFrame = nil
        conn.currentOffset = 0
        conn.pendingAckFrames.removeAll()
        conn.pendingEventFrames.removeAll()
        if let ws = conn.writeSource {
            conn.writeSource = nil
            if !conn.writeSourceResumed {
                ws.resume()
            }
            conn.writeSourceResumed = false
            ws.cancel()
        }
        // readSource 的 cancelHandler 负责统一 close(fd)，消除 close 与并发读写的 fd 复用竞态
        conn.readSource.cancel()
        if resetVoiceIfEmpty && clients.isEmpty {
            DispatchQueue.main.async {
                LingdongInputController.isVoiceSessionActive = false
            }
        }
    }

    private func acceptClientOnIOQueue() {
        guard serverFd >= 0 else { return }
        var clientAddr = sockaddr_un()
        var clientLen = socklen_t(MemoryLayout<sockaddr_un>.size)
        let clientFd = withUnsafeMutablePointer(to: &clientAddr) { ptr in
            ptr.withMemoryRebound(to: sockaddr.self, capacity: 1) { sa in
                accept(serverFd, sa, &clientLen)
            }
        }

        guard clientFd >= 0 else { return }

        var peerUid: uid_t = 0
        var peerGid: gid_t = 0
        if getpeereid(clientFd, &peerUid, &peerGid) != 0 || peerUid != getuid() {
            imeLog("[IPC] ⚠️ 拒绝非当前用户进程连接 (fd=\(clientFd), peerUid=\(peerUid))")
            close(clientFd)
            return
        }

        if clients.count >= maxClients {
            imeLog("[IPC] ⚠️ 并发连接数已达上限 (\(maxClients))，拒绝新连接 (fd=\(clientFd))")
            close(clientFd)
            return
        }

        // 对端不读时绝不能让主线程阻塞在 write 上：非阻塞 + 禁止 SIGPIPE 终止进程。
        // net.local.stream.sendspace 只有 8KB，Python 读线程被饿住就会写满，阻塞写等于整机打字卡住。
        var noSigPipe: Int32 = 1
        _ = setsockopt(clientFd, SOL_SOCKET, SO_NOSIGPIPE, &noSigPipe, socklen_t(MemoryLayout<Int32>.size))
        let curFlags = fcntl(clientFd, F_GETFL, 0)
        if curFlags >= 0 { _ = fcntl(clientFd, F_SETFL, curFlags | O_NONBLOCK) }
        imeLog("Python ASR 引擎已连接，等待鉴权 (fd: \(clientFd))")

        let clientSource = DispatchSource.makeReadSource(fileDescriptor: clientFd, queue: ioQueue)
        let conn = IPCClientConn(fd: clientFd, readSource: clientSource)
        clientSource.setCancelHandler {
            close(clientFd)
        }
        clientSource.setEventHandler { [weak self, weak conn] in
            guard let self = self, let conn = conn, !conn.closed else { return }
            var tempBuf = [UInt8](repeating: 0, count: 4096)
            let readBytes = read(conn.fd, &tempBuf, tempBuf.count)
            if readBytes < 0 && (errno == EAGAIN || errno == EWOULDBLOCK || errno == EINTR) {
                return
            }
            if readBytes <= 0 {
                self.closeClientOnIOQueue(conn, resetVoiceIfEmpty: false)
                if self.clients.isEmpty {
                    DispatchQueue.main.async {
                        LingdongInputController.isVoiceSessionActive = false
                    }
                }
                NSLog("[LingdongIME-IPC] Client fd %d disconnected", conn.fd)
                return
            }
            conn.readBuffer.append(tempBuf, count: readBytes)
            if conn.readBuffer.count > self.maxReadBufferBytes {
                imeLog("[IPC] ⚠️ 客户端 fd \(conn.fd) 读缓冲超限 (>1MB)，断开保护")
                self.closeClientOnIOQueue(conn)
                return
            }
            self.processBuffer(&conn.readBuffer, clientFd: conn.fd)
        }
        let authTimer = DispatchSource.makeTimerSource(queue: ioQueue)
        authTimer.schedule(deadline: .now() + authTimeout)
        authTimer.setEventHandler { [weak self, weak conn] in
            guard let self = self, let conn = conn, !conn.closed, !conn.authenticated else { return }
            imeLog("[IPC] ⚠️ 客户端 fd \(conn.fd) 鉴权超时，断开连接")
            self.closeClientOnIOQueue(conn, resetVoiceIfEmpty: false)
        }
        conn.authTimer = authTimer
        // 先登记连接表再 resume()，防止首包立即断开时出现表项竞态
        clients[clientFd] = conn
        clientSource.resume()
        authTimer.resume()
    }

    /// 整帧非阻塞写队列：绝不在部分写（EAGAIN）时丢弃剩余字节破坏 JSON 帧边界；
    /// ACK/回执优先于可丢弃按键事件；队列满时只丢弃尚未开始发送的整条按键事件。
    /// socket 已设 O_NONBLOCK 与 SO_NOSIGPIPE，且所有真实写操作均在 ioQueue 串行执行，不阻塞按键主线程。
    private func writeAll(fd: Int32, data: Data, priority: Bool = false) {
        if DispatchQueue.getSpecific(key: ioQueueKey) != nil {
            enqueueAndFlushOnIOQueue(fd: fd, data: data, priority: priority)
        } else {
            ioQueue.async { [weak self] in
                self?.enqueueAndFlushOnIOQueue(fd: fd, data: data, priority: priority)
            }
        }
    }

    private func enqueueAndFlushOnIOQueue(fd: Int32, data: Data, priority: Bool) {
        guard let conn = clients[fd], !conn.closed, !data.isEmpty else { return }
        if priority {
            if conn.pendingAckFrames.count >= maxPendingAcks {
                conn.pendingAckFrames.removeFirst()
            }
            conn.pendingAckFrames.append(data)
        } else {
            if conn.pendingEventFrames.count >= maxPendingEvents {
                // 只丢弃整条尚未发送的按键事件，绝不破坏正在发送的帧
                return
            }
            conn.pendingEventFrames.append(data)
        }
        flushWritesOnIOQueue(conn)
    }

    private func ensureWriteSourceOnIOQueue(_ conn: IPCClientConn) {
        if conn.writeSource == nil {
            let ws = DispatchSource.makeWriteSource(fileDescriptor: conn.fd, queue: ioQueue)
            ws.setEventHandler { [weak self, weak conn] in
                guard let self = self, let conn = conn, !conn.closed else { return }
                self.flushWritesOnIOQueue(conn)
            }
            conn.writeSource = ws
            conn.writeSourceResumed = false
        }
        if let ws = conn.writeSource, !conn.writeSourceResumed {
            conn.writeSourceResumed = true
            ws.resume()
        }
    }

    private func suspendWriteSourceOnIOQueue(_ conn: IPCClientConn) {
        if let ws = conn.writeSource, conn.writeSourceResumed {
            ws.suspend()
            conn.writeSourceResumed = false
        }
    }

    private func flushWritesOnIOQueue(_ conn: IPCClientConn) {
        while !conn.closed {
            if conn.currentFrame == nil {
                if !conn.pendingAckFrames.isEmpty {
                    conn.currentFrame = conn.pendingAckFrames.removeFirst()
                    conn.currentOffset = 0
                } else if !conn.pendingEventFrames.isEmpty {
                    conn.currentFrame = conn.pendingEventFrames.removeFirst()
                    conn.currentOffset = 0
                } else {
                    suspendWriteSourceOnIOQueue(conn)
                    return
                }
            }
            guard let frame = conn.currentFrame else { return }
            var needWaitWritable = false
            var fatalWriteError = false
            frame.withUnsafeBytes { (buf: UnsafeRawBufferPointer) in
                guard let base = buf.baseAddress else { return }
                while conn.currentOffset < frame.count {
                    let n = write(conn.fd, base + conn.currentOffset, frame.count - conn.currentOffset)
                    if n > 0 {
                        conn.currentOffset += n
                        continue
                    }
                    if n < 0 && errno == EINTR {
                        continue
                    }
                    if n < 0 && (errno == EAGAIN || errno == EWOULDBLOCK) {
                        needWaitWritable = true
                        return
                    }
                    fatalWriteError = true
                    return
                }
            }
            if fatalWriteError {
                closeClientOnIOQueue(conn)
                return
            }
            if needWaitWritable {
                ensureWriteSourceOnIOQueue(conn)
                return
            }
            conn.currentFrame = nil
            conn.currentOffset = 0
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
        ioQueue.async { [weak self] in
            guard let self = self else { return }
            for (fd, conn) in self.clients where !conn.closed && conn.authenticated {
                self.writeAll(fd: fd, data: data)
            }
        }
    }

    /// 通道 A：转发普通按键事件（如 Esc 强制停止、组合键的时候打断）给 Python 守护进程
    func broadcastKeyDown(keyCode: UInt16, flags: UInt) {
        let msg = "{\"event\":\"key_down\",\"keycode\":\(keyCode),\"flags\":\(flags)}\n"
        guard let data = msg.data(using: .utf8) else { return }
        ioQueue.async { [weak self] in
            guard let self = self else { return }
            for (fd, conn) in self.clients where !conn.closed && conn.authenticated {
                self.writeAll(fd: fd, data: data)
            }
        }
    }

    // 最近提交 token 的结果表（主线程读写，有界 64 条），供 Python 超时后 query_commit_status 查证
    private var commitTokenStates: [String: String] = [:]
    private var commitTokenOrder: [String] = []
    private let maxTrackedCommitTokens = 64

    private func recordCommitState(token: String, state: String) {
        guard !token.isEmpty else { return }
        if commitTokenStates[token] == nil {
            commitTokenOrder.append(token)
            if commitTokenOrder.count > maxTrackedCommitTokens {
                let oldest = commitTokenOrder.removeFirst()
                commitTokenStates.removeValue(forKey: oldest)
            }
        }
        commitTokenStates[token] = state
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
            writeAll(fd: clientFd, data: data, priority: true)
        }
    }

    private func processBuffer(_ buffer: inout Data, clientFd: Int32) {
        while let newlineIndex = buffer.firstIndex(of: 0x0A) { // '\n'
            let lineData = buffer.subdata(in: 0..<newlineIndex)
            buffer.removeSubrange(0...newlineIndex)
            guard let conn = clients[clientFd], !conn.closed else { return }
            guard let json = try? JSONSerialization.jsonObject(with: lineData) as? [String: Any] else {
                if !conn.authenticated {
                    imeLog("[IPC] ⚠️ 未鉴权客户端 fd \(clientFd) 发送非法帧，断开连接")
                    closeClientOnIOQueue(conn, resetVoiceIfEmpty: false)
                    return
                }
                continue
            }
            let cmd = (json["cmd"] as? String) ?? ""
            if !conn.authenticated {
                let supplied = (json["token"] as? String) ?? ""
                if cmd == "auth" && constantTimeEquals(supplied, authToken) {
                    conn.authenticated = true
                    if let at = conn.authTimer {
                        conn.authTimer = nil
                        at.cancel()
                    }
                    imeLog("Python ASR 引擎鉴权成功 (fd: \(clientFd))")
                    if let ackData = "{\"status\":\"ok\",\"cmd\":\"auth\"}\n".data(using: .utf8) {
                        writeAll(fd: clientFd, data: ackData, priority: true)
                    }
                } else {
                    imeLog("[IPC] ⚠️ 客户端 fd \(clientFd) 未通过鉴权 (cmd=\(cmd))，拒绝并断开")
                    closeClientOnIOQueue(conn, resetVoiceIfEmpty: false)
                    return
                }
                continue
            }
            if cmd == "auth" {
                if let ackData = "{\"status\":\"ok\",\"cmd\":\"auth\"}\n".data(using: .utf8) {
                    writeAll(fd: clientFd, data: ackData, priority: true)
                }
                continue
            }
            handleCommand(json, clientFd: clientFd)
        }
    }

    private func resolveTargetController(frontBundle: String) -> LingdongInputController? {
        return LingdongInputController.bestController(forBundle: frontBundle)
    }

    private func currentFrontUserBundle() -> String {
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
        return frontBundle
    }

    private func bundleMatchesTarget(_ liveFront: String, targetBundle: String) -> Bool {
        if targetBundle.isEmpty { return true }
        return !liveFront.isEmpty && liveFront == targetBundle
    }

    private func handleCommand(_ json: [String: Any], clientFd: Int32) {
        guard let cmd = json["cmd"] as? String else { return }
        let text = (json["text"] as? String) ?? ""
        // 请求 token 原样回显到回执；老客户端不带 token 时保持原回执格式
        let token = (json["token"] as? String) ?? ""
        let targetBundle = (json["target_bundle"] as? String) ?? ""

        DispatchQueue.main.async {
            let frontBundle = self.currentFrontUserBundle()

            if cmd == "query_commit_status" {
                let queryToken = (json["query_token"] as? String) ?? ""
                let state = queryToken.isEmpty ? "not_found" : (self.commitTokenStates[queryToken] ?? "not_found")
                self.sendResponse(clientFd, status: state, token: token)
                return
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

            if cmd == "commit_text" {
                self.recordCommitState(token: token, state: "in_progress")
                let expectedBundle = targetBundle.isEmpty ? frontBundle : targetBundle
                if !self.bundleMatchesTarget(frontBundle, targetBundle: targetBundle) {
                    imeLog("[IPC] ⚠️ commit_text 前台已切换 (target=\(targetBundle), front=\(frontBundle))，拒绝跨窗上屏")
                    self.recordCommitState(token: token, state: "focus_mismatch")
                    self.sendResponse(clientFd, status: "focus_mismatch", token: token)
                    return
                }
                if let c = targetController, c.commitFinalText(text) {
                    self.recordCommitState(token: token, state: "ok")
                    self.sendResponse(clientFd, status: "ok", token: token)
                } else {
                    if targetController == nil {
                        wakeAndBindFrontmostApp(force: false)
                        imeLog("[IPC] ⚠️ 当前前台应用(\(frontBundle))尚无匹配输入控制器，已触发零权限上下文唤醒")
                    }
                    // 控制器缺失或未激活：弹跳重绑后递增重试，但每次重试前必须重核当前前台应用
                    self.commitWithRebind(text: text, token: token, clientFd: clientFd,
                                          targetBundle: expectedBundle)
                }
                return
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
                }
                return
            }

            switch cmd {
            case "marked_text":
                c.updateMarkedText(text)
                // 组合态文字每帧更新后顺带刷新光标（后台队列，不阻塞主线程）
                c.refreshCaretRectForVoice()
            case "cancel":
                c.cancelComposition()
            default:
                imeLog("[IPC] 未知命令")
            }
        }
    }

    /// 提交失败（控制器未激活 / 宿主尚未认领输入框）时的统一恢复：
    /// 先弹跳重绑一次（切走再切回灵动输入法，强制宿主重建输入上下文），
    /// 再按递增间隔重新解析控制器并重试提交；每次重试前重核当前前台应用，
    /// 若用户已切换应用立即中止并返回 focus_mismatch，绝不跨窗写错应用。
    private func commitWithRebind(text: String, token: String, clientFd: Int32,
                                  targetBundle: String, attempt: Int = 0) {
        let liveBefore = self.currentFrontUserBundle()
        if !self.bundleMatchesTarget(liveBefore, targetBundle: targetBundle) {
            imeLog("[IPC] ⚠️ commitWithRebind 重试前前台已切换 (target=\(targetBundle), live=\(liveBefore))，立即中止")
            self.recordCommitState(token: token, state: "focus_mismatch")
            self.sendResponse(clientFd, status: "focus_mismatch", token: token)
            return
        }
        let delays: [Double] = [0.20, 0.45, 0.90]
        guard attempt < delays.count else {
            imeLog("[IPC] ⚠️ 弹跳重绑重试耗尽，仍无法提交 [\(targetBundle)]")
            self.recordCommitState(token: token, state: "no_focus")
            self.sendResponse(clientFd, status: "no_focus", token: token)
            return
        }
        if attempt == 0 {
            enableAndSelectLingdongIME(forceBounce: true)
        }
        DispatchQueue.main.asyncAfter(deadline: .now() + delays[attempt]) { [weak self] in
            guard let self = self else { return }
            let liveFront = self.currentFrontUserBundle()
            if !self.bundleMatchesTarget(liveFront, targetBundle: targetBundle) {
                imeLog("[IPC] ⚠️ commitWithRebind 延迟后前台已切换 (target=\(targetBundle), live=\(liveFront))，放弃提交")
                self.recordCommitState(token: token, state: "focus_mismatch")
                self.sendResponse(clientFd, status: "focus_mismatch", token: token)
                return
            }
            // 弹跳后宿主可能重建了输入控制器：必须重新解析，不能复用旧引用
            if let ctrl = self.resolveTargetController(frontBundle: liveFront),
               ctrl.commitFinalText(text) {
                self.recordCommitState(token: token, state: "ok")
                self.sendResponse(clientFd, status: "ok", token: token)
                return
            }
            self.commitWithRebind(text: text, token: token, clientFd: clientFd,
                                  targetBundle: targetBundle, attempt: attempt + 1)
        }
    }
}
