import AppKit
import Carbon
import Foundation

let lingdongPrefix = "com.lingdong.inputmethod.LingdongIME"
let fallbackWeType = "com.tencent.inputmethod.wetype.pinyin"
let fallbackABC = "com.apple.keylayout.ABC"
let prevFile = "/tmp/lingdong_prev_ime.txt"

private typealias CreateFlattenedInputSourceFn = @convention(c) (
    TISInputSource,
    UnsafeMutablePointer<Unmanaged<CFTypeRef>?>
) -> DarwinBoolean

private typealias CreatePerProcessRemotePortFn = @convention(c) (
    CFAllocator?,
    CFString,
    pid_t
) -> Unmanaged<CFMessagePort>?

private func loadTSMHelpers() -> (CreateFlattenedInputSourceFn?, CreatePerProcessRemotePortFn?) {
    let hi = dlopen("/System/Library/Frameworks/Carbon.framework/Frameworks/HIToolbox.framework/HIToolbox", RTLD_LAZY)
    let cf = dlopen("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation", RTLD_LAZY)
    let flatten: CreateFlattenedInputSourceFn? = hi.flatMap { dlsym($0, "_CreateFlattenedInputSource") }.map {
        unsafeBitCast($0, to: CreateFlattenedInputSourceFn.self)
    }
    let remotePort: CreatePerProcessRemotePortFn? = cf.flatMap { dlsym($0, "CFMessagePortCreatePerProcessRemote") }.map {
        unsafeBitCast($0, to: CreatePerProcessRemotePortFn.self)
    }
    return (flatten, remotePort)
}

private func candidatePIDsForApp(_ app: NSRunningApplication?) -> [pid_t] {
    let selfPID = ProcessInfo.processInfo.processIdentifier
    var pids: [pid_t] = []
    if let front = app, front.processIdentifier > 0, front.processIdentifier != selfPID {
        pids.append(front.processIdentifier)
    }
    // 与 main.swift 一致：同 .app 包内的子进程（如微信的 WeChatAppEx）也可能持有输入上下文
    if let front = app, let bundlePath = front.bundleURL?.path, !bundlePath.isEmpty {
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

private func selectViaTSMPort(_ source: TISInputSource) -> (ok: Bool, pid: pid_t, count: Int) {
    let selfPID = ProcessInfo.processInfo.processIdentifier
    guard let front = NSWorkspace.shared.frontmostApplication,
          front.processIdentifier > 0,
          front.processIdentifier != selfPID,
          let bid = front.bundleIdentifier,
          !bid.isEmpty,
          !bid.hasPrefix(lingdongPrefix) else {
        return (false, 0, 0)
    }
    let pids = candidatePIDsForApp(front)
    guard !pids.isEmpty else { return (false, 0, 0) }
    let (createFlattened, createPort) = loadTSMHelpers()
    guard let flatten = createFlattened, let makePort = createPort else {
        return (false, pids[0], pids.count)
    }
    var flattenedUnmanaged: Unmanaged<CFTypeRef>? = nil
    guard flatten(source, &flattenedUnmanaged).boolValue,
          let flattened = flattenedUnmanaged?.takeRetainedValue() else {
        return (false, pids[0], pids.count)
    }
    let payload: NSDictionary = ["tsmInputSourceSelectedInpSrcKey": flattened]
    guard let plistData = CFPropertyListCreateData(
        kCFAllocatorDefault,
        payload,
        .xmlFormat_v1_0,
        0,
        nil
    )?.takeRetainedValue() else {
        return (false, pids[0], pids.count)
    }
    var lastPID: pid_t = pids[0]
    var anyOK = false
    for pid in pids {
        guard let port = makePort(kCFAllocatorDefault, "com.apple.tsm.portname" as CFString, pid)?.takeRetainedValue() else {
            continue
        }
        let rc = CFMessagePortSendRequest(port, 7, plistData, 0.5, 0.0, nil, nil)
        CFMessagePortInvalidate(port)
        lastPID = pid
        if rc == kCFMessagePortSuccess { anyOK = true }
    }
    return (anyOK, lastPID, pids.count)
}

private func selectInputSourceReliably(_ source: TISInputSource) -> Bool {
    let tsm = selectViaTSMPort(source)
    // 与 main.swift 的 selectInputSourceReliably 保持一致：TSM 消息 7 之后始终补一次全局切换，
    // 否则切源只对收消息的那个进程生效、全局当前输入源仍停在旧输入法。
    let status = TISSelectInputSource(source)
    CFRunLoopRunInMode(CFRunLoopMode.defaultMode, 0.04, false)
    if tsm.ok { return true }
    return status == noErr
}

/// 供安装脚本（postinstall）刷新 IntlDataCache：沙盒应用（如微信）只能读系统级缓存，
/// 它过期时会缺少 com.lingdong.inputmethod.LingdongIME.zh-Hans，切输入法浮窗会崩。
private func refreshIntlFileCache() -> Bool {
    let hi = dlopen("/System/Library/Frameworks/Carbon.framework/Frameworks/HIToolbox.framework/HIToolbox", RTLD_LAZY)
    typealias UpdateIntlFileCacheFn = @convention(c) () -> Void
    if let h = hi, let sym = dlsym(h, "TISUpdateIntlFileCache") {
        let fn = unsafeBitCast(sym, to: UpdateIntlFileCacheFn.self)
        fn()
    }
    // 判据以系统级缓存文件为准：沙盒应用只能读这一份，进程内 TIS 列表一直含灵动，不能当成功依据
    let path = "/System/Library/Caches/com.apple.IntlDataCache.le.kbdx"
    guard let data = FileManager.default.contents(atPath: path) else { return false }
    let needle = Data("com.lingdong.inputmethod.LingdongIME.zh-Hans".utf8)
    return data.range(of: needle) != nil
}

func inputSourceID(_ source: TISInputSource) -> String? {
    guard let ptr = TISGetInputSourceProperty(source, kTISPropertyInputSourceID) else {
        return nil
    }
    return Unmanaged<CFString>.fromOpaque(ptr).takeUnretainedValue() as String
}

func isSelectCapable(_ source: TISInputSource) -> Bool {
    guard let capPtr = TISGetInputSourceProperty(source, kTISPropertyInputSourceIsSelectCapable) else {
        return true
    }
    return CFBooleanGetValue(Unmanaged<CFBoolean>.fromOpaque(capPtr).takeUnretainedValue())
}

func findSource(_ targetId: String, in list: [TISInputSource]) -> TISInputSource? {
    if targetId == lingdongPrefix {
        var fallback: TISInputSource?
        for source in list {
            guard let id = inputSourceID(source),
                  id.hasPrefix(lingdongPrefix),
                  isSelectCapable(source) else {
                continue
            }
            if id != lingdongPrefix {
                return source
            }
            if fallback == nil {
                fallback = source
            }
        }
        return fallback
    }
    for source in list {
        guard let id = inputSourceID(source),
              id == targetId,
              isSelectCapable(source) else {
            continue
        }
        return source
    }
    return nil
}

let action = CommandLine.arguments.count >= 2 ? CommandLine.arguments[1] : "select"

if action == "refresh-intl" {
    // 安装脚本 postinstall 调用：强制重建 IntlDataCache，让沙盒应用也能看到灵动输入模式
    let ok = refreshIntlFileCache()
    print("INTL_CACHE_REFRESH \(ok ? "OK" : "MISSING")")
    exit(ok ? 0 : 2)
}

guard let list = TISCreateInputSourceList(nil, false)?.takeRetainedValue() as? [TISInputSource] else {
    exit(1)
}

if action == "restore" {
    var saved = ""
    if let content = try? String(contentsOfFile: prevFile, encoding: .utf8) {
        let trimmed = content.trimmingCharacters(in: .whitespacesAndNewlines)
        if !trimmed.isEmpty && !trimmed.hasPrefix(lingdongPrefix) {
            saved = trimmed
        }
    }
    let target = (!saved.isEmpty ? findSource(saved, in: list) : nil)
        ?? findSource(fallbackWeType, in: list)
        ?? findSource(fallbackABC, in: list)
    guard let src = target else {
        exit(1)
    }
    exit(selectInputSourceReliably(src) ? 0 : 2)
}

var curId = ""
if let cur = TISCopyCurrentKeyboardInputSource()?.takeRetainedValue(),
   let id = inputSourceID(cur) {
    curId = id
    if curId.hasPrefix(lingdongPrefix) && isSelectCapable(cur) {
        if curId != lingdongPrefix || findSource(lingdongPrefix, in: list).flatMap(inputSourceID) == lingdongPrefix {
            exit(0)
        }
    }
}

if !curId.isEmpty && !curId.hasPrefix(lingdongPrefix) {
    try? curId.write(toFile: prevFile, atomically: true, encoding: .utf8)
}

guard let target = findSource(lingdongPrefix, in: list) else {
    exit(1)
}
exit(selectInputSourceReliably(target) ? 0 : 2)
