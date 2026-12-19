import Cocoa
import InputMethodKit
import Carbon
import AVFoundation

let kConnectionName = "Lingdong_1_Connection_Name"
var server: IMKServer?
var daemonProcess: Process?

var lastWakeTimestamp: TimeInterval = 0
var lastKnownUserApp: NSRunningApplication?

/// 灵动输入法是否仍在用户的「已启用输入法」列表中（用户在系统设置里移除后返回 false）
func isLingdongEnabledByUser() -> Bool {
    guard let list = TISCreateInputSourceList(nil, false)?.takeRetainedValue() as? [TISInputSource] else {
        return false
    }
    for source in list {
        guard let ptr = TISGetInputSourceProperty(source, kTISPropertyInputSourceID) else { continue }
        let id = Unmanaged<CFString>.fromOpaque(ptr).takeUnretainedValue() as String
        if id.hasPrefix("com.lingdong.inputmethod.LingdongIME") {
            return true
        }
    }
    return false
}

private typealias CreateFlattenedInputSourceFn = @convention(c) (
    TISInputSource,
    UnsafeMutablePointer<Unmanaged<CFTypeRef>?>
) -> DarwinBoolean

private typealias CreatePerProcessRemotePortFn = @convention(c) (
    CFAllocator?,
    CFString,
    pid_t
) -> Unmanaged<CFMessagePort>?

private let tsmCreateFlattenedInputSource: CreateFlattenedInputSourceFn? = {
    guard let h = dlopen("/System/Library/Frameworks/Carbon.framework/Frameworks/HIToolbox.framework/HIToolbox", RTLD_LAZY),
          let sym = dlsym(h, "_CreateFlattenedInputSource") else {
        return nil
    }
    return unsafeBitCast(sym, to: CreateFlattenedInputSourceFn.self)
}()

private let tsmCreatePerProcessRemotePort: CreatePerProcessRemotePortFn? = {
    guard let h = dlopen("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation", RTLD_LAZY),
          let sym = dlsym(h, "CFMessagePortCreatePerProcessRemote") else {
        return nil
    }
    return unsafeBitCast(sym, to: CreatePerProcessRemotePortFn.self)
}()

private typealias CopySelectableInUIOrderFn = @convention(c) () -> Unmanaged<CFArray>?

private let tsmCopySelectableInUIOrder: CopySelectableInUIOrderFn? = {
    guard let h = dlopen("/System/Library/Frameworks/Carbon.framework/Frameworks/HIToolbox.framework/HIToolbox", RTLD_LAZY),
          let sym = dlsym(h, "_TSMCopySelectableInputSourcesInUIOrder") else {
        return nil
    }
    return unsafeBitCast(sym, to: CopySelectableInUIOrderFn.self)
}()

/// `AppleInputSourcesInUIOrderPasteboard` 是 HIToolbox 跨进程共享的「可选输入法」快照。
/// 快照里没有灵动时，顶部菜单不会列出灵动、宿主收到 TSM 消息 7 也可能丢弃。
/// 系统用来重写快照的 UpdatePBInputSourcesInUIOrder 没有导出（dlsym 恒 NULL），进程内改不了它，
/// 所以这里只检查、不假装刷新；缺的时候提示一次让用户到系统设置里删除后重新添加。
func inputSourcesInUIOrderContainsLingdong() -> Bool {
    guard let copyFn = tsmCopySelectableInUIOrder,
          let array = copyFn()?.takeRetainedValue() else {
        return false
    }
    // 这里的元素是 TSMInputSource（不是 TISInputSource），不能用 TISGetInputSourceProperty 读属性；
    // 用它的描述文字判断，形如 "Input Mode: com.lingdong.inputmethod.LingdongIME.zh-Hans (Parent = ...)"。
    let count = CFArrayGetCount(array)
    for index in 0..<count {
        guard let raw = CFArrayGetValueAtIndex(array, index) else { continue }
        let object = unsafeBitCast(raw, to: NSObject.self)
        if object.description.contains("com.lingdong.inputmethod.LingdongIME") {
            return true
        }
    }
    return false
}

private var didLogUIOrderHint = false

/// 只做检查：快照含灵动返回 true；不含则提示一次并返回 false（不重试、不刷屏）。
@discardableResult
func refreshInputSourcesInUIOrderIfNeeded() -> Bool {
    guard isLingdongEnabledByUser(), inputSourcesInUIOrderContainsLingdong() else {
        if !didLogUIOrderHint {
            didLogUIOrderHint = true
            imeLog("ℹ️ 系统输入法可选清单尚未包含灵动输入法：请在「系统设置 → 键盘 → 输入法」把灵动输入法删除后重新添加")
        }
        return false
    }
    return true
}

private func resolveFocusedTargetPID(explicitPID: pid_t?) -> pid_t? {
    let selfPID = ProcessInfo.processInfo.processIdentifier
    if let pid = explicitPID, pid > 0, pid != selfPID {
        return pid
    }
    if let front = NSWorkspace.shared.frontmostApplication,
       front.processIdentifier > 0,
       front.processIdentifier != selfPID,
       let bid = front.bundleIdentifier,
       !bid.isEmpty,
       !LingdongInputController.isIgnoredBundle(bid) {
        return front.processIdentifier
    }
    if let last = lastKnownUserApp,
       last.processIdentifier > 0,
       last.processIdentifier != selfPID {
        return last.processIdentifier
    }
    return nil
}

/// 通过前台聚焦应用自身的 TSM 端口（com.apple.tsm.portname, Message ID 7）请求切换输入源。
/// 与 macOS 系统顶部输入法菜单（TextInputMenuUI）走完全相同的协议，绕开后台进程调用
/// TISSelectInputSource 切换 CJKV TISTypeKeyboardInputMode 静默失效的系统缺陷。
/// 收集与前台应用同属一个 .app 包的所有进程（含 Helper / WeChatAppEx 等子进程）。
/// 部分宿主（如微信）把输入焦点放在子进程里，只给主进程发 TSM 消息不会触发它的输入上下文重建。
private func candidatePIDsForApp(_ app: NSRunningApplication?, explicitPID: pid_t?) -> [pid_t] {
    let selfPID = ProcessInfo.processInfo.processIdentifier
    var pids: [pid_t] = []
    if let pid = resolveFocusedTargetPID(explicitPID: explicitPID), pid != selfPID {
        pids.append(pid)
    }
    if explicitPID == nil, let app = app, let bundlePath = app.bundleURL?.path, !bundlePath.isEmpty {
        for running in NSWorkspace.shared.runningApplications {
            let pid = running.processIdentifier
            guard pid > 0, pid != selfPID, !pids.contains(pid) else { continue }
            let exe = running.executableURL?.path ?? ""
            let bpath = running.bundleURL?.path ?? ""
            if exe.hasPrefix(bundlePath) || bpath.hasPrefix(bundlePath) {
                pids.append(pid)
            }
        }
    }
    return pids
}

private func currentFrontmostApp() -> NSRunningApplication? {
    var app = NSWorkspace.shared.frontmostApplication
    if let bid = app?.bundleIdentifier, bid.isEmpty || LingdongInputController.isIgnoredBundle(bid) {
        app = lastKnownUserApp
    }
    if app == nil || (app?.bundleIdentifier ?? "").isEmpty || LingdongInputController.isIgnoredBundle(app?.bundleIdentifier ?? "") {
        app = lastKnownUserApp
    }
    return app
}

/// 通过前台聚焦应用自身的 TSM 端口（com.apple.tsm.portname, Message ID 7）请求切换输入源。
/// 与 macOS 系统顶部输入法菜单（TextInputMenuUI）走完全相同的协议，绕开后台进程调用
/// TISSelectInputSource 切换 CJKV TISTypeKeyboardInputMode 静默失效的系统缺陷。
private func selectInputSourceViaTSMPort(_ source: TISInputSource, targetPID: pid_t?) -> (ok: Bool, pid: pid_t, status: Int32, pids: [pid_t]) {
    guard let createFlattened = tsmCreateFlattenedInputSource,
          let createPort = tsmCreatePerProcessRemotePort else {
        return (false, 0, -1, [])
    }
    let front = currentFrontmostApp()
    let pids = candidatePIDsForApp(front, explicitPID: targetPID)
    guard !pids.isEmpty else { return (false, 0, -1, []) }
    var flattenedUnmanaged: Unmanaged<CFTypeRef>? = nil
    guard createFlattened(source, &flattenedUnmanaged).boolValue,
          let flattened = flattenedUnmanaged?.takeRetainedValue() else {
        return (false, pids[0], -2, pids)
    }
    let payload: NSDictionary = ["tsmInputSourceSelectedInpSrcKey": flattened]
    guard let plistData = CFPropertyListCreateData(
        kCFAllocatorDefault,
        payload,
        .xmlFormat_v1_0,
        0,
        nil
    )?.takeRetainedValue() else {
        return (false, pids[0], -3, pids)
    }
    var lastStatus: Int32 = -4
    var lastPID: pid_t = pids[0]
    var anyOK = false
    for pid in pids {
        guard let port = createPort(kCFAllocatorDefault, "com.apple.tsm.portname" as CFString, pid)?.takeRetainedValue() else {
            continue
        }
        let rc = CFMessagePortSendRequest(port, 7, plistData, 0.5, 0.0, nil, nil)
        CFMessagePortInvalidate(port)
        lastStatus = rc
        lastPID = pid
        if rc == kCFMessagePortSuccess { anyOK = true }
    }
    return (anyOK, lastPID, lastStatus, pids)
}

private func selectInputSourceReliably(_ source: TISInputSource, targetPID: pid_t?) -> (method: String, status: Int32) {
    let tsm = selectInputSourceViaTSMPort(source, targetPID: targetPID)
    // 系统级广播必须补齐：顶部菜单选中时 TextInputMenuUI 除了给宿主发 TSM 消息 7，
    // 还会让 HIToolbox 全局更新当前输入源并向所有 App 广播 TIS 变更通知。
    // 只发消息 7（如微信这类宿主）不会重建输入上下文，所以这里始终补一次全局切换。
    let selStatus = TISSelectInputSource(source)
    if tsm.ok {
        return ("tsm_port(pid=\(tsm.pid),n=\(tsm.pids.count))+tis(rc=\(selStatus))", tsm.status)
    }
    return ("tis_fallback(tsm=\(tsm.status),pid=\(tsm.pid))", Int32(selStatus))
}

/// 仅在用户已启用灵动输入法时切换到它。
/// 绝不调用 TISRegisterInputSource / TISEnableInputSource：
/// 这两个调用会触发 macOS「允许」确认框，并把用户已移除的输入法重新加回列表。
func enableAndSelectLingdongIME(forceBounce: Bool = false, targetPID: pid_t? = nil, bypassCurrentCheck: Bool = false) {
    guard FileManager.default.fileExists(atPath: Bundle.main.bundlePath), isLingdongEnabledByUser() else {
        return
    }

    if !forceBounce && !bypassCurrentCheck,
       let cur = TISCopyCurrentKeyboardInputSource()?.takeRetainedValue(),
       let ptr = TISGetInputSourceProperty(cur, kTISPropertyInputSourceID) {
        let curId = Unmanaged<CFString>.fromOpaque(ptr).takeUnretainedValue() as String
        if curId.contains("com.lingdong.inputmethod.LingdongIME") {
            return
        }
    }
    guard let list = TISCreateInputSourceList(nil, false)?.takeRetainedValue() as? [TISInputSource] else {
        return
    }
    var abcSource: TISInputSource?
    var ldSource: TISInputSource?
    var ldId: String = "com.lingdong.inputmethod.LingdongIME"
    for source in list {
        guard let ptr = TISGetInputSourceProperty(source, kTISPropertyInputSourceID) else { continue }
        let id = Unmanaged<CFString>.fromOpaque(ptr).takeUnretainedValue() as String
        if id == "com.apple.keylayout.ABC" || id == "com.apple.keylayout.US" {
            abcSource = source
        } else if id.hasPrefix("com.lingdong.inputmethod.LingdongIME") {
            let selectCapable: Bool = {
                guard let capPtr = TISGetInputSourceProperty(source, kTISPropertyInputSourceIsSelectCapable) else { return true }
                return CFBooleanGetValue(Unmanaged<CFBoolean>.fromOpaque(capPtr).takeUnretainedValue())
            }()
            if selectCapable && (ldSource == nil || id != "com.lingdong.inputmethod.LingdongIME") {
                ldSource = source
                ldId = id
            }
        }
    }
    if forceBounce, let abc = abcSource {
        _ = selectInputSourceReliably(abc, targetPID: targetPID)
        CFRunLoopRunInMode(CFRunLoopMode.defaultMode, 0.04, false)
    }
    if let source = ldSource {
        let res = selectInputSourceReliably(source, targetPID: targetPID)
        CFRunLoopRunInMode(CFRunLoopMode.defaultMode, 0.04, false)
        imeLog("🎯 选中灵动输入法 (\(ldId)): method=\(res.method), status=\(res.status), bounce=\(forceBounce)")
        // 选源后检查一次系统可选清单；缺灵动只提示一次，不再假装刷新（该内部符号未导出）
        DispatchQueue.main.asyncAfter(deadline: .now() + 0.8) {
            _ = refreshInputSourcesInUIOrderIfNeeded()
        }
    }
}

/// 安全输入（密码框）退出后自动切回灵动的定时驱动；状态机本体在 SecureInputRecovery.swift（纯逻辑、可单测）。
/// 生命周期：deactivateServer 时看是否要上桩并开 150ms 定时器；activateServer 或状态机收尾后关定时器。
final class SecureInputRecoveryMonitor {
    static let shared = SecureInputRecoveryMonitor()
    private let recovery: SecureInputRecovery
    private var timer: Timer?

    private init() {
        func currentSourceID() -> String? {
            guard let cur = TISCopyCurrentKeyboardInputSource()?.takeRetainedValue(),
                  let ptr = TISGetInputSourceProperty(cur, kTISPropertyInputSourceID) else { return nil }
            return Unmanaged<CFString>.fromOpaque(ptr).takeUnretainedValue() as String
        }
        self.recovery = SecureInputRecovery(env: SecureInputRecovery.Env(
            isSecureInputEnabled: { IsSecureEventInputEnabled() },
            currentInputSourceID: { currentSourceID() },
            selectLingdong: { enableAndSelectLingdongIME(forceBounce: false, bypassCurrentCheck: true) },
            now: { ProcessInfo.processInfo.systemUptime },
            log: { imeLog($0) }
        ))
    }

    func noteActivated() {
        recovery.noteActivated()
        if !recovery.isArmed { stopTimer() }
    }

    func noteDeactivated() {
        recovery.noteDeactivated()
        if recovery.isArmed { startTimerIfNeeded() }
    }

    private func startTimerIfNeeded() {
        guard timer == nil else { return }
        let t = Timer(timeInterval: recovery.tickInterval, repeats: true) { [weak self] _ in
            guard let self = self else { return }
            self.recovery.tick()
            if !self.recovery.isArmed { self.stopTimer() }
        }
        RunLoop.main.add(t, forMode: .common)
        timer = t
    }

    private func stopTimer() {
        timer?.invalidate()
        timer = nil
    }
}

/// 零权限唤醒宿主应用的 NSTextInputContext 并立即建立 IMKInputController 连接（无需敲击键盘、无需辅助功能权限，绝不抢夺前台窗口焦点）
func wakeAndBindFrontmostApp(force: Bool = false) {
    guard FileManager.default.fileExists(atPath: Bundle.main.bundlePath), isLingdongEnabledByUser() else {
        return
    }
    let now = ProcessInfo.processInfo.systemUptime
    if !force && (now - lastWakeTimestamp) < 0.75 {
        return
    }

    var targetApp: NSRunningApplication? = NSWorkspace.shared.frontmostApplication
    if let bid = targetApp?.bundleIdentifier, bid.isEmpty || LingdongInputController.isIgnoredBundle(bid) {
        targetApp = lastKnownUserApp
    }
    if targetApp == nil || (targetApp?.bundleIdentifier ?? "").isEmpty || LingdongInputController.isIgnoredBundle(targetApp?.bundleIdentifier ?? "") {
        targetApp = lastKnownUserApp
    }
    guard let app = targetApp,
          let bid = app.bundleIdentifier,
          !bid.isEmpty,
          !LingdongInputController.isIgnoredBundle(bid) else {
        enableAndSelectLingdongIME(forceBounce: force, bypassCurrentCheck: true)
        return
    }

    if !force, LingdongInputController.bestController(forBundle: bid) != nil {
        enableAndSelectLingdongIME(forceBounce: false, targetPID: app.processIdentifier)
        return
    }

    lastWakeTimestamp = now
    if NSWorkspace.shared.frontmostApplication?.processIdentifier != app.processIdentifier {
        app.activate(options: [.activateIgnoringOtherApps])
        CFRunLoopRunInMode(CFRunLoopMode.defaultMode, 0.03, false)
    }
    enableAndSelectLingdongIME(forceBounce: force, targetPID: app.processIdentifier, bypassCurrentCheck: true)
}

func isDaemonProcessRunning() -> Bool {
    let pipe = Pipe()
    let proc = Process()
    proc.executableURL = URL(fileURLWithPath: "/usr/bin/pgrep")
    proc.arguments = ["-f", "python3\\.12 -u .*/daemon/app_native_d\\.py"]
    proc.standardOutput = pipe
    proc.standardError = FileHandle.nullDevice
    do {
        try proc.run()
        proc.waitUntilExit()
        let data = pipe.fileHandleForReading.readDataToEndOfFile()
        if let out = String(data: data, encoding: .utf8), !out.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty {
            return true
        }
    } catch {
        return false
    }
    return false
}

func launchDaemonIfNeeded() {
    if isDaemonProcessRunning() {
        imeLog("✅ 检测到后端 ASR 核心服务已在线")
        return
    }

    let bundleRes = Bundle.main.resourcePath ?? ""
    let pythonBin = "\(bundleRes)/python-isolated/bin/python3.12"
    let daemonScript = "\(bundleRes)/daemon/app_native_d.py"

    guard FileManager.default.fileExists(atPath: pythonBin),
          FileManager.default.fileExists(atPath: daemonScript) else {
        imeLog("ℹ️ 未在 Bundle 内发现内置 Python 运行时，等待外部或开发环境服务拉起")
        return
    }

    imeLog("🚀 正在拉起 Bundle 内置 ASR 核心服务...")
    let task = Process()
    task.executableURL = URL(fileURLWithPath: pythonBin)
    task.arguments = ["-u", daemonScript]
    var env = ProcessInfo.processInfo.environment
    env["LINGDONG_RES_DIR"] = bundleRes
    task.environment = env

    let logPath = "/tmp/lingdong_daemon.log"
    FileManager.default.createFile(atPath: logPath, contents: nil)
    if let logHandle = FileHandle(forWritingAtPath: logPath) {
        task.standardOutput = logHandle
        task.standardError = logHandle
    }

    do {
        try task.run()
        daemonProcess = task
        imeLog("✅ Bundle 内置 ASR 核心服务拉起成功 (PID: \(task.processIdentifier))")
    } catch {
        imeLog("❌ 拉起 ASR 核心服务失败: \(error)")
    }
}

func checkAndAutoInstallIfFromDMG() -> Bool {
    // 自动安装已禁用：过去这个分支会在外部路径启动时 pkill 进程、
    // 删除并覆盖已安装副本，存在误杀与数据丢失风险。
    // 现在安装一律由用户手动完成：把 .app 放入 /Library/Input Methods/
    // 再到「系统设置 → 键盘 → 输入法」添加。这里不注册、不复制、不杀进程。
    return false
}

class AppDelegate: NSObject, NSApplicationDelegate {
    private var globalFlagsMonitor: Any?

    func applicationDidFinishLaunching(_ notification: Notification) {
        if checkAndAutoInstallIfFromDMG() {
            return
        }

        if let front = NSWorkspace.shared.frontmostApplication,
           let bid = front.bundleIdentifier,
           !bid.isEmpty,
           !LingdongInputController.isIgnoredBundle(bid) {
            lastKnownUserApp = front
        }

        NSWorkspace.shared.notificationCenter.addObserver(
            forName: NSWorkspace.didActivateApplicationNotification,
            object: nil,
            queue: .main
        ) { note in
            // 只记录用户最近使用的应用；绝不在切换应用时抢切输入法
            if let app = note.userInfo?[NSWorkspace.applicationUserInfoKey] as? NSRunningApplication,
               let bid = app.bundleIdentifier,
               !bid.isEmpty,
               !LingdongInputController.isIgnoredBundle(bid) {
                lastKnownUserApp = app
            }
        }

        let bundleID = Bundle.main.bundleIdentifier ?? "com.lingdong.inputmethod.LingdongIME"
        server = IMKServer(name: kConnectionName, bundleIdentifier: bundleID)
        imeLog("🚀 原生输入法 IMKServer 启动就绪: \(kConnectionName), server valid: \(server != nil)")

        // 仅在用户刚从「应用程序」里双击安装时，注册并启用一次（用户主动操作，系统确认框只出现这一次）
        if CommandLine.arguments.contains("--just-installed") {
            _ = TISRegisterInputSource(Bundle.main.bundleURL as CFURL)
            if let list = TISCreateInputSourceList(nil, true)?.takeRetainedValue() as? [TISInputSource] {
                for source in list {
                    guard let ptr = TISGetInputSourceProperty(source, kTISPropertyInputSourceID) else { continue }
                    let id = Unmanaged<CFString>.fromOpaque(ptr).takeUnretainedValue() as String
                    if id.hasPrefix("com.lingdong.inputmethod.LingdongIME") {
                        imeLog("🆕 首次安装启用灵动输入法: enable=\(TISEnableInputSource(source))")
                    }
                }
            }
        }

        // 启动时检查一次系统可选输入法清单；缺灵动只提示一次（UpdatePBInputSourcesInUIOrder 未导出，无法进程内刷新）
        _ = refreshInputSourcesInUIOrderIfNeeded()

        // 启动 Unix Domain Socket 桥接服务
        IPCBridge.shared.start()

        // 挂载全局修饰键辅助监听，配合 IMKInputController.handle 形成双通道零权限按键直通
        globalFlagsMonitor = NSEvent.addGlobalMonitorForEvents(matching: [.flagsChanged]) { event in
            IPCBridge.shared.broadcastFlagsChanged(keyCode: event.keyCode, flags: event.modifierFlags.rawValue)
        }

        // 启动 Rime 拼音引擎
        RimeEngine.shared.start()

        // 立即拉起内置 ASR 核心服务（不阻塞于 TCC 弹窗回调）
        launchDaemonIfNeeded()

        // 守护：用户删除 App 或在系统设置里移除灵动输入法后，立即停掉后端并退出，绝不自我加回；
        // 后端意外退出时最多每分钟自动重启 3 次，防止无限重启。
        var restartTimes: [TimeInterval] = []
        var wasEverEnabled = isLingdongEnabledByUser()
        let launchTime = ProcessInfo.processInfo.systemUptime
        Timer.scheduledTimer(withTimeInterval: 2.0, repeats: true) { _ in
            let bundleGone = !FileManager.default.fileExists(atPath: Bundle.main.bundlePath)
            let isEnabled = isLingdongEnabledByUser()
            if isEnabled {
                wasEverEnabled = true
            }
            let uptime = ProcessInfo.processInfo.systemUptime - launchTime
            if bundleGone || (wasEverEnabled && !isEnabled) || (uptime > 45.0 && !isEnabled) {
                imeLog("🛑 灵动输入法已被删除或从输入法列表移除 (bundleGone=\(bundleGone), wasEver=\(wasEverEnabled), isEnabled=\(isEnabled))，停止后端并退出")
                daemonProcess?.terminate()
                IPCBridge.shared.stop()
                exit(0)
            }
            if let dp = daemonProcess, dp.isRunning {
                return
            }
            let now = ProcessInfo.processInfo.systemUptime
            restartTimes = restartTimes.filter { now - $0 < 60 }
            if restartTimes.count >= 3 {
                return
            }
            restartTimes.append(now)
            launchDaemonIfNeeded()
        }
    }

    func applicationWillTerminate(_ notification: Notification) {
        if let mon = globalFlagsMonitor {
            NSEvent.removeMonitor(mon)
            globalFlagsMonitor = nil
        }
        daemonProcess?.terminate()
        IPCBridge.shared.stop()
        imeLog("🛑 输入法服务终止")
    }
}

// 写 socket 时对端已断不能把输入法进程带走：EPIPE 只当写失败处理（配合 SO_NOSIGPIPE 双保险）
signal(SIGPIPE, SIG_IGN)

let app = NSApplication.shared
let delegate = AppDelegate()
app.delegate = delegate
app.run()
