import Cocoa
import InputMethodKit

@objc(LingdongInputController)
open class LingdongInputController: IMKInputController {
    
    /// 当前持有焦点的输入控制器实例
    public static weak var currentActive: LingdongInputController?
    public static weak var lastActive: LingdongInputController?
    /// 按宿主应用 Bundle ID 索引的控制器弱引用表，防止内存泄漏，杜绝误绑
    public static var controllersByBundle: NSMapTable<NSString, LingdongInputController> = NSMapTable.strongToWeakObjects()
    /// 按宿主应用 Bundle ID 维护的多实例弱引用集合（解决 Electron / Cola 智能体等多输入上下文竞争导致焦点丢失）
    public static var controllerListByBundle: [String: NSPointerArray] = [:]

    public static func registerInPool(_ ctrl: LingdongInputController, bundleId: String) {
        guard !bundleId.isEmpty else { return }
        let arr: NSPointerArray
        if let existing = controllerListByBundle[bundleId] {
            arr = existing
        } else {
            arr = NSPointerArray.weakObjects()
            controllerListByBundle[bundleId] = arr
        }
        arr.compact()
        let ptr = Unmanaged.passUnretained(ctrl).toOpaque()
        for i in 0..<arr.count {
            if arr.pointer(at: i) == ptr {
                return
            }
        }
        arr.addPointer(ptr)
    }

    /// 全局存活控制器弱引用池（解决 Electron/Chromium 在 init/activateServer 瞬间 bundleIdentifier 尚未就绪为空的异步延迟问题）
    public static var allControllers: NSPointerArray = NSPointerArray.weakObjects()

    public static func isIgnoredBundle(_ bid: String) -> Bool {
        if bid.isEmpty { return false }
        let ignored: Set<String> = [
            "com.lingdong.inputmethod.LingdongIME",
            "com.apple.UserNotificationCenter",
            "com.apple.notificationcenterui",
            "com.apple.controlcenter",
            "com.apple.SecurityAgent",
            "com.apple.LocalAuthentication.UIAgent",
            "com.apple.CoreServicesUIAgent",
            "com.apple.systemevents"
        ]
        return ignored.contains(bid)
    }

    public static func registerInAll(_ ctrl: LingdongInputController) {
        allControllers.compact()
        let ptr = Unmanaged.passUnretained(ctrl).toOpaque()
        for i in 0..<allControllers.count {
            if allControllers.pointer(at: i) == ptr {
                return
            }
        }
        allControllers.addPointer(ptr)
    }

    /// 跨多实例智能选取当前宿主应用最匹配的活跃输入控制器（100% 不挑软件）
    public static func bestController(forBundle frontBundle: String) -> LingdongInputController? {
        var candidates: [LingdongInputController] = []
        let addUnique: (LingdongInputController?) -> Void = { c in
            guard let ctrl = c, ctrl.hasValidClient else { return }
            if !candidates.contains(where: { $0 === ctrl }) {
                candidates.append(ctrl)
            }
        }

        addUnique(currentActive)
        if !frontBundle.isEmpty {
            addUnique(controllersByBundle.object(forKey: frontBundle as NSString))
            if let arr = controllerListByBundle[frontBundle] {
                arr.compact()
                for i in stride(from: arr.count - 1, through: 0, by: -1) {
                    if let p = arr.pointer(at: i) {
                        let ctrl = Unmanaged<LingdongInputController>.fromOpaque(p).takeUnretainedValue()
                        addUnique(ctrl)
                    }
                }
            }
        }
        allControllers.compact()
        for i in stride(from: allControllers.count - 1, through: 0, by: -1) {
            if let p = allControllers.pointer(at: i) {
                let ctrl = Unmanaged<LingdongInputController>.fromOpaque(p).takeUnretainedValue()
                addUnique(ctrl)
            }
        }
        addUnique(lastActive)

        if candidates.isEmpty {
            return nil
        }

        // 按（托管 XPC 面板活跃优先、Bundle 精确匹配、活跃标记、最近有效光标坐标、最近激活/事件时间戳）综合打分
        // 不在这里对宿主做 selectedRange / firstRect：那是同步 XPC，用最近一次光标时间戳即可。
        let now = ProcessInfo.processInfo.systemUptime
        let snapshots = candidates.enumerated().map { idx, c in
            let cid = c.clientBundleId
            return ControllerRouting.Snapshot(
                index: idx,
                bundleId: cid,
                isActive: c.isActive,
                isCurrentActive: c === currentActive,
                lastActiveTimestamp: c.lastActiveTimestamp,
                hasRecentCaret: (now - c.lastValidCaretTimestamp) < 30.0,
                isIgnored: !cid.isEmpty && isIgnoredBundle(cid),
                ownerBundleId: c.ownerBundleId
            )
        }
        guard let bestIdx = ControllerRouting.selectBestIndex(candidates: snapshots, frontBundle: frontBundle) else {
            return nil
        }
        return candidates[bestIdx]
    }

    /// 标记当前是否正在进行语音会话（语音期间物理按键不介入拼音拦截）
    public static var isVoiceSessionActive: Bool = false

    private static var voiceWatchdog: DispatchWorkItem?

    /// 语音会话期间 Python 卡住（不回消息、也不断开）时，键盘不能被永久按成英文直通。
    /// 每来一条 marked_text 重新计时，45 秒无事件就复位。
    @objc public static func armVoiceWatchdog(timeout: Double = 45.0) {
        voiceWatchdog?.cancel()
        let work = DispatchWorkItem {
            guard isVoiceSessionActive else { return }
            isVoiceSessionActive = false
            imeLog("⌛️ 语音会话看门狗：\(Int(timeout))s 无事件，已复位键盘直通")
        }
        voiceWatchdog = work
        DispatchQueue.main.asyncAfter(deadline: .now() + timeout, execute: work)
    }

    @objc public static func disarmVoiceWatchdog() {
        voiceWatchdog?.cancel()
        voiceWatchdog = nil
    }

    /// 标记当前是否处于英文直通模式（按宿主 bundle 隔离，单按 Shift 键切换 中文 ⇄ 英文）
    public static var isAsciiMode: Bool = false
    public static var asciiModeByBundle: [String: Bool] = [:]
    private static weak var compositionOwner: LingdongInputController?
    private static var shiftTapCandidate: Bool = false
    private static var shiftPressTimestamp: TimeInterval = 0
    private static var rawPinyinInputBuffer: String = ""
    private static var modeTipPanel: NSPanel?
    private static var modeTipLabel: NSTextField?
    private static var modeTipHideWorkItem: DispatchWorkItem?

    /// 全局共享单例候选词窗口（避免跨应用切换时重复创建导致内存与渲染浪费）
    private static var sharedCandidatesWindow: IMKCandidates?
    public static func getCandidatesWindow(server: IMKServer?) -> IMKCandidates? {
        if sharedCandidatesWindow == nil, let s = server {
            if let panel = IMKCandidates(
                server: s,
                panelType: IMKCandidatePanelType(kIMKSingleRowSteppingCandidatePanel)
            ) {
                let attrs: [AnyHashable: Any] = [
                    NSAttributedString.Key.font: NSFont.systemFont(ofSize: 16),
                    IMKCandidatesOpacityAttributeName: NSNumber(value: 1.0),
                    IMKCandidatesSendServerKeyEventFirst: NSNumber(value: true)
                ]
                panel.setAttributes(attrs)
                sharedCandidatesWindow = panel
            }
        }
        return sharedCandidatesWindow
    }

    private enum CompositionWindowKind {
        case none
        case systemCandidates
        case customStrip
    }
    private static var strip: CandidateStrip?
    private var measuredCaret: NSRect?
    private var stripGeneration: UInt64 = 0
    private var compositionWindowKind: CompositionWindowKind = .none
    private var compositionAnchor: NSRect?
    /// 上一个拼音组合期用过的候选条锚点：新组合的光标与它相差在死区（dx≤16,dy≤6）内就沿用旧 x，防 ±3px 抖
    private var lastStripAnchor: NSRect?
    /// 本轮组合期内是否拿到过有效光标 / 是否出现过全 0 返回：
    /// 若整轮组合一次有效光标都没拿到且宿主回过 0（典型：微信内从搜索框切到聊天框，不触发 deactivateServer），
    /// 组合结束时清掉跨控件旧锚点，下一词交回系统候选窗或等新真值，不再把候选条钉在旧搜索框。
    private var compositionSawValidCaret: Bool = false
    private var compositionSawZeroCaret: Bool = false
    private func resetCompositionPresentation() {
        cancelTypingCaretRefreshes()
        if compositionSawZeroCaret && !compositionSawValidCaret {
            measuredCaret = nil
            lastStripAnchor = nil
        }
        compositionSawValidCaret = false
        compositionSawZeroCaret = false
        compositionWindowKind = .none
        compositionAnchor = nil
        activeMarkedTextLength = 0
    }
    public static func hideCandidatesWindow() {
        strip?.hide()
        sharedCandidatesWindow?.hide()
    }

    private var candidatesWindow: IMKCandidates? {
        return LingdongInputController.getCandidatesWindow(server: self.server())
    }

    public var isActive: Bool = false
    public var lastActiveTimestamp: TimeInterval = 0
    public var lastValidCaretTimestamp: TimeInterval = 0
    private var activeClient: Any?
    private var cachedBundleId: String = ""
    public var ownerBundleId: String = ""
    
    public var hasValidClient: Bool {
        return self.getClient() != nil
    }

    public var clientBundleId: String {
        // 按键路径不许同步问宿主：bundleIdentifier() 也是 XPC，微信一慢就拖住打字。
        // 真正解析只在 init / activateServer / 50ms 补齐时做一次，之后读缓存。
        if !cachedBundleId.isEmpty { return cachedBundleId }
        if let bid = self.getClient()?.bundleIdentifier(), !bid.isEmpty {
            cachedBundleId = bid
            return bid
        }
        return ""
    }

    private func effectiveAsciiMode() -> Bool {
        let bid = self.cachedBundleId
        if !bid.isEmpty {
            return LingdongInputController.asciiModeByBundle[bid] ?? false
        }
        return LingdongInputController.isAsciiMode
    }

    private func setEffectiveAsciiMode(_ english: Bool) {
        LingdongInputController.isAsciiMode = english
        let bid = self.cachedBundleId
        if !bid.isEmpty {
            LingdongInputController.asciiModeByBundle[bid] = english
        }
    }

    /// init 阶段仅登记弱引用池与 bundle 缓存，绝不提前标记 isActive 或抢占 currentActive。
    private func registerInstance(_ sender: Any?) {
        LingdongInputController.registerInAll(self)
        let clientObj = (sender as? (any IMKTextInput & NSObjectProtocol)) ?? self.client()
        let realBid = self.cachedBundleId.isEmpty ? (clientObj?.bundleIdentifier() ?? "") : self.cachedBundleId
        if !realBid.isEmpty && !LingdongInputController.isIgnoredBundle(realBid) {
            self.cachedBundleId = realBid
            LingdongInputController.registerInPool(self, bundleId: realBid)
        }
    }

    private func registerActive(_ sender: Any?) {
        if let s = sender {
            self.activeClient = s
        } else if let c = self.client() {
            self.activeClient = c
        }
        LingdongInputController.registerInAll(self)
        let realBid = self.cachedBundleId.isEmpty ? (self.getClient()?.bundleIdentifier() ?? "") : self.cachedBundleId
        if !realBid.isEmpty && LingdongInputController.isIgnoredBundle(realBid) {
            return
        }
        self.isActive = true
        self.lastActiveTimestamp = ProcessInfo.processInfo.systemUptime
        if ControllerRouting.isHostedPanelBundle(realBid) {
            let frontBid = NSWorkspace.shared.frontmostApplication?.bundleIdentifier ?? ""
            if !frontBid.isEmpty && !LingdongInputController.isIgnoredBundle(frontBid) && !ControllerRouting.isHostedPanelBundle(frontBid) {
                self.ownerBundleId = frontBid
            } else if let lastBid = lastKnownUserApp?.bundleIdentifier,
                      !lastBid.isEmpty,
                      !LingdongInputController.isIgnoredBundle(lastBid),
                      !ControllerRouting.isHostedPanelBundle(lastBid) {
                self.ownerBundleId = lastBid
            }
        } else {
            self.ownerBundleId = ""
        }
        LingdongInputController.currentActive = self
        LingdongInputController.lastActive = self
        if !realBid.isEmpty {
            self.cachedBundleId = realBid
            LingdongInputController.controllersByBundle.setObject(self, forKey: realBid as NSString)
            LingdongInputController.registerInPool(self, bundleId: realBid)
            LingdongInputController.isAsciiMode = self.effectiveAsciiMode()
        } else {
            // Electron/Chromium 在 init/activateServer 瞬间 bundleIdentifier 可能尚未通过 XPC 填充，50ms 后异步补齐注册
            DispatchQueue.main.asyncAfter(deadline: .now() + 0.05) { [weak self] in
                guard let self = self else { return }
                let delayedBid = self.getClient()?.bundleIdentifier() ?? ""
                if !delayedBid.isEmpty && !LingdongInputController.isIgnoredBundle(delayedBid) {
                    self.cachedBundleId = delayedBid
                    LingdongInputController.controllersByBundle.setObject(self, forKey: delayedBid as NSString)
                    LingdongInputController.registerInPool(self, bundleId: delayedBid)
                    if LingdongInputController.currentActive === self {
                        LingdongInputController.isAsciiMode = self.effectiveAsciiMode()
                    }
                }
            }
        }
    }
    
    public override init!(server: IMKServer!, delegate: Any!, client: Any!) {
        super.init(server: server, delegate: delegate, client: client)
        self.registerInstance(client)
        imeLog("🎉 Controller initialized, bundle: \(self.clientBundleId)")
    }

    open override func recognizedEvents(_ sender: Any!) -> Int {
        let masks: NSEvent.EventTypeMask = [.keyDown, .flagsChanged]
        return Int(masks.rawValue)
    }

    open override func activateServer(_ sender: Any!) {
        super.activateServer(sender)
        self.registerActive(sender)
        // 按宿主应用恢复中/英文直通态，避免在终端切英文后污染微信等中文窗口
        LingdongInputController.isAsciiMode = self.effectiveAsciiMode()
        // 激活时不问宿主光标：markedRange/selectedRange/firstRect 是同步 XPC，
        // 微信等宿主一慢就会把主线程（含随后的打字）卡住。
        imeLog("🟢 activateServer: 当前活跃输入框已接管, bundle: \(self.clientBundleId)")
        // 宿主自己把输入源切回灵动（或用户手动切回）：撤掉「安全输入退出自动切回」的观察
        SecureInputRecoveryMonitor.shared.noteActivated()
    }

    open override func deactivateServer(_ sender: Any!) {
        super.deactivateServer(sender)
        self.isActive = false
        self.ownerBundleId = ""
        measuredCaret = nil
        lastStripAnchor = nil
        resetCompositionPresentation()
        let hadMarkedText = self.hasActiveMarkedText
        // 宿主已经丢弃了这个输入框的组合态：不复位就会让「能不能问光标」永远为真，
        // 下次回来说不准又把同步 XPC 请回主线程。
        self.hasActiveMarkedText = false
        stripGeneration &+= 1

        let isCurrent = (LingdongInputController.currentActive === self)
        let ownsComposition = (LingdongInputController.compositionOwner === self)
            || (LingdongInputController.compositionOwner == nil && isCurrent)
        if isCurrent {
            LingdongInputController.shiftTapCandidate = false
            LingdongInputController.currentActive = nil
        }
        // 只允许当前组合态归属控制器清理全局 Rime / 拼音缓冲 / 候选窗，
        // 防止迟到的旧控制器失活打断新窗口正在输入的拼音组合。
        if ownsComposition {
            LingdongInputController.rawPinyinInputBuffer = ""
            if RimeEngine.shared.isComposing {
                RimeEngine.shared.clear()
                self.cancelComposition()
            } else if hadMarkedText {
                self.cancelComposition()
            }
            LingdongInputController.compositionOwner = nil
            LingdongInputController.hideCandidatesWindow()
        } else if hadMarkedText {
            self.cancelComposition()
        }
        self.activeClient = nil
        imeLog("⚪ deactivateServer: 输入框焦点释放 (bundle: \(self.clientBundleId))")
        // 安全输入（密码框）踢出时上桩：安全输入结束后若输入源仍停在 ABC，自动切回灵动（只改灵动自身行为）
        SecureInputRecoveryMonitor.shared.noteDeactivated()
    }

    // MARK: - 候选词代理方法 (IMKCandidates Delegate)

    open override func candidates(_ sender: Any!) -> [Any]! {
        let list = RimeEngine.shared.candidates
        return list
    }

    open override func candidateSelected(_ candidateString: NSAttributedString!) {
        guard let str = candidateString?.string else { return }
        let list = RimeEngine.shared.candidates
        if let idx = list.firstIndex(of: str), RimeEngine.shared.selectCandidate(index: idx) {
            if let commit = RimeEngine.shared.commitText, !commit.isEmpty {
                LingdongInputController.rawPinyinInputBuffer = ""
                LingdongInputController.compositionOwner = nil
                LingdongInputController.hideCandidatesWindow()
                self.commitFinalText(commit)
                return
            }
            if RimeEngine.shared.isComposing {
                if let preedit = RimeEngine.shared.preedit {
                    self.updateMarkedText(preedit)
                }
                self.presentPage()
                return
            }
        }
        LingdongInputController.rawPinyinInputBuffer = ""
        LingdongInputController.compositionOwner = nil
        self.commitFinalText(str)
        RimeEngine.shared.clear()
        LingdongInputController.hideCandidatesWindow()
    }

    private var ownsPage: Bool {
        return isActive && Self.currentActive === self && !Self.isVoiceSessionActive && RimeEngine.shared.isComposing
    }
    private func presentPage() {
        stripGeneration &+= 1
        let stamp = stripGeneration, engine = RimeEngine.shared, words = engine.candidates
        guard ownsPage, !words.isEmpty else {resetCompositionPresentation();Self.hideCandidatesWindow();return}
        if compositionWindowKind == .systemCandidates {
            Self.strip?.hide()
            if let p=candidatesWindow {p.update();p.show(IMKCandidatesLocationHint(kIMKLocateCandidatesBelowHint))}
            return
        }
        if !StripLayout.shouldUseCustomStrip(bundleId: clientBundleId, hasSystemCandidatesWindow: candidatesWindow != nil) {
            compositionWindowKind = .systemCandidates; compositionAnchor = nil
            Self.strip?.hide()
            if let p=candidatesWindow {p.update();p.show(IMKCandidatesLocationHint(kIMKLocateCandidatesBelowHint))}
            return
        }
        let search = StripLayout.spotlightWindow(clientBundleId)
        // 光标无效时不许拿鼠标当锚点：候选条会钉在鼠标上、盖住正文（2.3.48 的回归）。
        // 先交回系统 IMKCandidates（由系统贴着真实插入点画，2.3.28–2.3.34 一直是这么做的），
        // 只有宿主连系统候选窗都不支持时，才退到鼠标下方 22pt 当最后手段。
        let freshCaret = measuredCaret.flatMap { isValidCaretRect($0) ? $0 : nil }
        let caret: NSRect?
        if compositionWindowKind == .customStrip, let locked = compositionAnchor {
            if let fresh = freshCaret, StripLayout.shouldRepositionInComposition(current: locked, next: fresh) {
                caret = fresh
            } else {
                caret = locked
            }
        } else if let fresh = freshCaret, let last = lastStripAnchor,
                  !StripLayout.shouldReposition(current: last, next: fresh) {
            // 新起一个拼音：新光标与上一轮锚点只差几个像素（WeChat attributes 探测有 ±3px 抖动）就沿用旧锚点
            caret = last
        } else {
            caret = freshCaret
        }
        var anchorRect = StripLayout.anchor(caret: caret, searchWindow: search?.0)
        if anchorRect == nil && candidatesWindow == nil {
            let m = NSEvent.mouseLocation
            anchorRect = NSRect(x: m.x, y: m.y - 22, width: 2, height: 18)
        }
        guard let a = anchorRect,
              let s = NSScreen.screens.first(where:{$0.frame.contains(NSPoint(x:a.minX,y:a.midY))}) else {
            compositionWindowKind = .systemCandidates; compositionAnchor = nil
            Self.strip?.hide(); if let p=candidatesWindow {p.update();p.show(IMKCandidatesLocationHint(kIMKLocateCandidatesBelowHint))};return
        }
        compositionWindowKind = .customStrip
        compositionAnchor = a
        lastStripAnchor = a
        if Self.sharedCandidatesWindow?.isVisible() == true {Self.sharedCandidatesWindow?.hide()}
        if Self.strip == nil {Self.strip=CandidateStrip()}
        // 不向宿主问窗口层级：那也是同步 XPC，按键路径上不能碰。
        let level = max(NSWindow.Level.popUpMenu.rawValue, search?.1 ?? 0)
        Self.strip?.show(words:words,highlight:engine.highlightedIndex,anchor:a,screen:s.visibleFrame,level:level,pick:{ [weak self] index in
            guard let self=self,self.ownsPage,self.stripGeneration==stamp,engine.candidates==words,words.indices.contains(index),engine.selectCandidate(index:index) else {return}
            self.finishPanelAction()
        },page:{ [weak self] next in
            guard let self=self,self.ownsPage,self.stripGeneration==stamp,engine.candidates==words else {return}
            _ = engine.processKey(keyCode:next ? 0xff56 : 0xff55, mask:0);self.finishPanelAction()
        })
    }
    private func finishPanelAction() {
        let engine=RimeEngine.shared
        if let commit=engine.commitText,!commit.isEmpty {Self.rawPinyinInputBuffer="";Self.compositionOwner=nil;Self.hideCandidatesWindow();commitFinalText(commit);return}
        if let p=engine.preedit {updateMarkedText(p)}
        presentPage()
    }
    private func showModeSwitchTip(isEnglish: Bool) {
        DispatchQueue.main.async {
            if LingdongInputController.modeTipPanel == nil {
                let panel = NSPanel(
                    contentRect: NSRect(x: 0, y: 0, width: 38, height: 28),
                    styleMask: [.borderless, .nonactivatingPanel],
                    backing: .buffered,
                    defer: false
                )
                panel.isFloatingPanel = true
                panel.level = .popUpMenu
                panel.backgroundColor = .clear
                panel.isOpaque = false
                panel.hasShadow = true
                panel.ignoresMouseEvents = true
                panel.collectionBehavior = [.canJoinAllSpaces, .fullScreenAuxiliary]

                let container = NSView(frame: NSRect(x: 0, y: 0, width: 38, height: 28))
                container.wantsLayer = true
                // 黑底白字（中/英 同色）：纯黑不透明，无描边
                container.layer?.backgroundColor = NSColor(calibratedWhite: 0.0, alpha: 1.0).cgColor
                container.layer?.cornerRadius = 7.0
                container.layer?.borderWidth = 0.0
                container.layer?.borderColor = NSColor.clear.cgColor

                let label = NSTextField(labelWithString: "中")
                label.font = NSFont.systemFont(ofSize: 14, weight: .semibold)
                label.textColor = .white
                label.alignment = .center
                label.frame = NSRect(x: 0, y: 4, width: 38, height: 20)
                container.addSubview(label)
                panel.contentView = container

                LingdongInputController.modeTipPanel = panel
                LingdongInputController.modeTipLabel = label
            }

            guard let panel = LingdongInputController.modeTipPanel,
                  let label = LingdongInputController.modeTipLabel else { return }

            label.stringValue = isEnglish ? "英" : "中"
            label.textColor = .white

            var anchorPt = NSEvent.mouseLocation
            if let caret = self.measuredCaret, self.isValidCaretRect(caret) {
                anchorPt = NSPoint(x: caret.origin.x + 4, y: caret.origin.y - 32)
            }
            panel.setFrameOrigin(anchorPt)
            panel.alphaValue = 1.0
            panel.orderFrontRegardless()

            LingdongInputController.modeTipHideWorkItem?.cancel()
            let work = DispatchWorkItem {
                panel.orderOut(nil)
            }
            LingdongInputController.modeTipHideWorkItem = work
            DispatchQueue.main.asyncAfter(deadline: .now() + 0.65, execute: work)
        }
    }

    // MARK: - 接管键盘输入与拼音分流

    /// 接管键盘输入事件
    open override func inputText(_ string: String!, client sender: Any!) -> Bool {
        self.registerActive(sender)
        return false
    }

    /// 接管原生 NSEvent
    open override func handle(_ event: NSEvent!, client sender: Any!) -> Bool {
        self.registerActive(sender)

        // 0. 通道 A（零权限原生输入法直通）：将修饰键变化（右 Option 61 / 右 Command 54 等）与按键事件实时同步给 Python 守护进程
        // 即使未授予辅助功能权限，按右 Option 也能 100% 触发录音与流式滚动上屏
        if event.type == .flagsChanged {
            IPCBridge.shared.broadcastFlagsChanged(keyCode: event.keyCode, flags: event.modifierFlags.rawValue)
        } else if event.type == .keyDown {
            IPCBridge.shared.broadcastKeyDown(keyCode: event.keyCode, flags: event.modifierFlags.rawValue)
        }
        
        // 1. 语音会话进行中，绝不拦截键盘按键
        if LingdongInputController.isVoiceSessionActive {
            LingdongInputController.shiftTapCandidate = false
            return false
        }

        // 1.5 监听单按 Shift 键切换中/英文模式（对齐微信输入法体验）
        if event.type == .flagsChanged {
            let keyCode = event.keyCode
            if keyCode == 56 || keyCode == 60 { // 左 Shift (56) / 右 Shift (60)
                let flags = event.modifierFlags.intersection(.deviceIndependentFlagsMask)
                let isShiftDown = flags.contains(.shift)
                let hasOtherMods = !flags.intersection([.command, .control, .option]).isEmpty
                if isShiftDown && !hasOtherMods {
                    LingdongInputController.shiftTapCandidate = true
                    LingdongInputController.shiftPressTimestamp = ProcessInfo.processInfo.systemUptime
                } else if !isShiftDown {
                    let elapsed = ProcessInfo.processInfo.systemUptime - LingdongInputController.shiftPressTimestamp
                    if LingdongInputController.shiftTapCandidate && !hasOtherMods && elapsed < 0.45 {
                        LingdongInputController.shiftTapCandidate = false
                        if RimeEngine.shared.isComposing {
                            // 正在打拼音时单按 Shift：直接将当前已敲入的英文字母上屏，并切至英文模式
                            let rawEng = !LingdongInputController.rawPinyinInputBuffer.isEmpty
                                ? LingdongInputController.rawPinyinInputBuffer
                                : (RimeEngine.shared.preedit ?? "").replacingOccurrences(of: " ", with: "")
                            LingdongInputController.rawPinyinInputBuffer = ""
                            RimeEngine.shared.clear()
                            LingdongInputController.compositionOwner = nil
                            LingdongInputController.hideCandidatesWindow()
                            if !rawEng.isEmpty {
                                self.commitFinalText(rawEng)
                            } else {
                                self.cancelComposition()
                            }
                            self.setEffectiveAsciiMode(true)
                        } else {
                            self.setEffectiveAsciiMode(!self.effectiveAsciiMode())
                        }
                        self.showModeSwitchTip(isEnglish: self.effectiveAsciiMode())
                        imeLog("🔀 Shift 切换输入模式 [\(self.clientBundleId)]: \(self.effectiveAsciiMode() ? "英文(EN)" : "中文(ZH)")")
                    } else {
                        LingdongInputController.shiftTapCandidate = false
                    }
                } else {
                    LingdongInputController.shiftTapCandidate = false
                }
            } else {
                LingdongInputController.shiftTapCandidate = false
            }
            return false
        }
        
        guard event.type == .keyDown else {
            return false
        }

        // 只要按下了任何普通键（如 Shift+A 输入大写字母），立即取消单按 Shift 切换候选标记
        LingdongInputController.shiftTapCandidate = false

        // 若当前宿主应用处于 Shift 切换后的英文模式，所有按键 100% 原生直通
        if self.effectiveAsciiMode() {
            return false
        }
        
        // 2. 快捷键放行 (Command / Control)，并清理任何未完成的拼音组合态，防止污染快捷键与误删保护
        if event.modifierFlags.contains(.command) || event.modifierFlags.contains(.control) {
            if RimeEngine.shared.isComposing {
                LingdongInputController.rawPinyinInputBuffer = ""
                RimeEngine.shared.clear()
                LingdongInputController.compositionOwner = nil
                self.cancelComposition()
                LingdongInputController.hideCandidatesWindow()
            }
            return false
        }
        
        let chars = event.characters ?? ""
        let isComposing = RimeEngine.shared.isComposing
        let isShift = event.modifierFlags.contains(.shift)
        
        // 3. 未处于拼音组合状态时的按键分流规则
        if !isComposing {
            LingdongInputController.rawPinyinInputBuffer = ""
            guard let firstChar = chars.first else {
                return false
            }
            // 规则 A: 按住 Shift 且输入英文字母（A-Z）-> 原生大写英文直通，不截入拼音
            if isShift && firstChar.isLetter {
                return false
            }
            // 规则 B: 仅小写字母（a-z）和常用中文标点符号交由 Rime 引擎处理；其余（数字、空格、功能键等）原生直通
            let isPinyinLetter = firstChar.isASCII && firstChar.isLowercase
            let isPunctuation = ",./;'[]\\-=`<>?:\"{}|~!@#$%^&*()_+".contains(firstChar)
            if !isPinyinLetter && !isPunctuation {
                return false
            }
        }
        
        // 4. 映射按键编码并维护原始按键缓冲（用于 Shift / Enter 原文上屏）
        var rimeKey: Int32 = 0
        let keyCode = event.keyCode

        if let first = chars.first, first.isASCII && first.isLowercase && !isShift {
            LingdongInputController.rawPinyinInputBuffer.append(first)
        } else if keyCode == 51 && !LingdongInputController.rawPinyinInputBuffer.isEmpty {
            LingdongInputController.rawPinyinInputBuffer.removeLast()
        } else if keyCode == 53 {
            LingdongInputController.rawPinyinInputBuffer = ""
        }
        
        switch keyCode {
        case 51: // BackSpace
            rimeKey = 0xff08
        case 36, 76: // Return / Enter：拼音组合态下按回车直接上屏原始英文串
            if isComposing && !LingdongInputController.rawPinyinInputBuffer.isEmpty {
                let rawEng = LingdongInputController.rawPinyinInputBuffer
                LingdongInputController.rawPinyinInputBuffer = ""
                LingdongInputController.compositionOwner = nil
                RimeEngine.shared.clear()
                LingdongInputController.hideCandidatesWindow()
                self.commitFinalText(rawEng)
                return true
            }
            rimeKey = 0xff0d
        case 53: // Escape
            rimeKey = 0xff1b
        case 49: // Space
            rimeKey = 0x20
        case 48: // Tab
            rimeKey = 0xff09
        case 123: // Left
            rimeKey = 0xff51
        case 124: // Right
            rimeKey = 0xff53
        case 125: // Down
            rimeKey = 0xff54
        case 126: // Up
            rimeKey = 0xff52
        default:
            if let first = chars.first, let ascii = first.asciiValue {
                rimeKey = Int32(ascii)
            }
        }
        
        if rimeKey == 0 {
            return false
        }
        
        var mask: Int32 = 0
        if isShift {
            mask |= 1 // Shift
        }
        
        // 若上一个组合态归属别的控制器（如旧控制器未收到 deactivateServer），先为本控制器接管并清空残留
        if LingdongInputController.compositionOwner !== self && RimeEngine.shared.isComposing {
            RimeEngine.shared.clear()
            LingdongInputController.rawPinyinInputBuffer = ""
        }
        LingdongInputController.compositionOwner = self
        let handled = RimeEngine.shared.processKey(keyCode: rimeKey, mask: mask)
        
        // 5. 检查是否有定稿文本生成（如敲空格或按数字选词完成，或敲全角标点完成）
        if let commit = RimeEngine.shared.commitText, !commit.isEmpty {
            LingdongInputController.rawPinyinInputBuffer = ""
            LingdongInputController.compositionOwner = nil
            LingdongInputController.hideCandidatesWindow()
            self.commitFinalText(commit)
            return true
        }
        
        // 6. 检查当前是否仍在拼音组合状态
        if RimeEngine.shared.isComposing {
            if let preedit = RimeEngine.shared.preedit {
                self.updateMarkedText(preedit)
            }
            self.presentPage()
            return true
        } else if isComposing {
            // 刚才在组合，现在退格或按Esc退出了组合
            LingdongInputController.rawPinyinInputBuffer = ""
            LingdongInputController.compositionOwner = nil
            self.cancelComposition()
            LingdongInputController.hideCandidatesWindow()
            return true
        }
        
        return handled
    }

    private func getClient() -> (any IMKTextInput & NSObjectProtocol)? {
        if let c = self.client() {
            return c
        }
        if let c = self.activeClient as? (any IMKTextInput & NSObjectProtocol) {
            return c
        }
        return nil
    }

    private var hasActiveMarkedText: Bool = false
    /// 当前组合态文本的 UTF-16 长度（拼音预输入长度）；宿主 markedRange/selectedRange 常报 NSNotFound 时，
    /// 用它当光标索引去问 firstRect / attributes（系统拼音走的也是“当前组合范围”这条）。
    private var activeMarkedTextLength: Int = 0

    /// 只做数值判定，不碰 AppKit 屏幕查询，可以在后台队列上调用
    private func isSaneCaretRect(_ rect: NSRect) -> Bool {
        guard rect.origin.x.isFinite, rect.origin.y.isFinite,
              rect.size.width.isFinite, rect.size.height.isFinite else {
            return false
        }
        // 副屏可能位于主屏左侧或上方，其 AppKit 全局坐标为负；
        // 不能要求 x/y >= 1，否则副屏光标会被当成无效丢掉。
        // 只排除 (0,0) 这类"无光标"占位值，真正的有效性交给下面的屏幕归属判断。
        guard !(rect.origin.x == 0 && rect.origin.y == 0) else {
            return false
        }
        guard rect.size.height >= 6.0, rect.size.height <= 200.0,
              rect.size.width >= 0.0, rect.size.width <= 4000.0 else {
            return false
        }
        return true
    }

    /// 数值 + 屏幕归属；只在主线程调用（NSScreen 是本地几何，不碰宿主）
    private func isValidCaretRect(_ rect: NSRect) -> Bool {
        guard isSaneCaretRect(rect) else { return false }
        let pt = NSPoint(x: rect.origin.x, y: rect.origin.y)
        return NSScreen.screens.contains { $0.frame.insetBy(dx: -20.0, dy: -20.0).contains(pt) }
    }

    // MARK: - 光标（候选条 / 胶囊共用一条后台通路）
    //
    // 铁律：宿主几何（markedRange / selectedRange / firstRect）只在 caretQueue 上问。
    // 主线程只读缓存出来的 measuredCaret，绝不同步问宿主——微信一慢就把打字卡死。
    // 语音和打字共用这一套：不许再出现「第二套光标实现」各自判一次。
    private static let caretQueue = DispatchQueue(label: "com.lingdong.caret", qos: .utility)
    private static let caretLock = NSLock()
    private static var caretInFlight = false
    private static var caretLastUptime: TimeInterval = 0
    private static var caretQueryStarted = false
    /// 仅在串行 caretQueue 上读写：记住仅靠 attributes 返回光标的宿主，避免重复发 8~10 次无效 XPC。
    private static var hostProbeCache = HostAttributesProbeCache()
    private var typingCaretWorkItems: [DispatchWorkItem] = []
    private var typingCaretGeneration: UInt64 = 0
    /// 仅在串行 caretQueue 上读写：记录最近一次已拿到有效光标的打字代次，命中后跳过 0.35s 补查。
    private var lastSucceededTypingGen: UInt64 = 0

    private func cancelTypingCaretRefreshes() {
        Self.caretLock.lock()
        let oldItems = typingCaretWorkItems
        typingCaretWorkItems.removeAll()
        typingCaretGeneration &+= 1
        Self.caretLock.unlock()
        for item in oldItems { item.cancel() }
    }

    /// 准备语音会话时排几次探测：组合态出现前（靠 selectedRange）与出现后（靠 markedRange）
    @objc public static func scheduleVoiceCaretRefresh(delays: [Double] = [0.06, 0.30], forBundle frontBundle: String = "") {
        for delay in delays {
            caretQueue.asyncAfter(deadline: .now() + delay) {
                DispatchQueue.main.async {
                    guard isVoiceSessionActive else { return }
                    let ctrl = (!frontBundle.isEmpty ? bestController(forBundle: frontBundle) : nil) ?? currentActive
                    ctrl?.refreshCaretRectForVoice()
                }
            }
        }
    }

    /// 语音文字每帧更新后调用；真正的宿主查询在后台队列里做，本方法立即返回
    @objc public func refreshCaretRectForVoice() {
        scheduleCaretQuery(source: "selection")
    }

    /// 组合态文字更新后调用：候选条要贴在光标下面，而不是跟着鼠标跑。
    /// 2.3.81：去掉每个字母立即查与 4 次轰炸（会把微信 4.2.1 Qt 框压成全 0），改防抖 0.10s 查一次 + 0.35s 补一次；
    /// 新按键立刻取消旧定时器；0.10s 拿到真值后 0.35s 补查自动跳过。
    @objc public func refreshCaretForTyping() {
        guard self.hasActiveMarkedText else { return }
        let len = self.activeMarkedTextLength
        Self.caretLock.lock()
        let oldItems = typingCaretWorkItems
        typingCaretGeneration &+= 1
        let gen = typingCaretGeneration
        let primary = DispatchWorkItem { [weak self] in
            guard let self = self, self.hasActiveMarkedText, self.activeMarkedTextLength == len else { return }
            Self.caretLock.lock()
            let currentGen = self.typingCaretGeneration
            Self.caretLock.unlock()
            guard currentGen == gen else { return }
            self.scheduleCaretQuery(source: "typing", typingGen: gen)
        }
        let backup = DispatchWorkItem { [weak self] in
            guard let self = self, self.hasActiveMarkedText, self.activeMarkedTextLength == len else { return }
            guard self.lastSucceededTypingGen != gen else { return }
            Self.caretLock.lock()
            let currentGen = self.typingCaretGeneration
            Self.caretLock.unlock()
            guard currentGen == gen else { return }
            self.scheduleCaretQuery(source: "typing_delayed", typingGen: gen)
        }
        typingCaretWorkItems = [primary, backup]
        Self.caretLock.unlock()
        for item in oldItems { item.cancel() }
        Self.caretQueue.asyncAfter(deadline: .now() + 0.10, execute: primary)
        Self.caretQueue.asyncAfter(deadline: .now() + 0.35, execute: backup)
    }

    /// 限流 + 单飞：同一时刻只有一条宿主查询在路上，够用就不重复问
    private func scheduleCaretQuery(source: String, typingGen: UInt64 = 0) {
        let now = ProcessInfo.processInfo.systemUptime
        Self.caretLock.lock()
        let throttled = (now - Self.caretLastUptime) < 0.08 || Self.caretInFlight
        if !throttled {
            Self.caretLastUptime = now
            Self.caretInFlight = true
        }
        Self.caretLock.unlock()
        guard !throttled else { return }
        guard let client = self.getClient() else {
            Self.caretLock.lock(); Self.caretInFlight = false; Self.caretLock.unlock()
            imeLog("⚠️ CaretQuery 跳过：没有 client [\(self.clientBundleId)]")
            return
        }
        if !Self.caretQueryStarted {
            Self.caretQueryStarted = true
            imeLog("🕵️ CaretQuery 首条已发出 src=\(source) [\(self.clientBundleId)]")
        }
        let bid = self.clientBundleId
        let compLen = self.activeMarkedTextLength
        Self.caretQueue.async { [weak self, client] in
            defer {
                Self.caretLock.lock(); Self.caretInFlight = false; Self.caretLock.unlock()
            }
            self?.queryCaret(client, bundleId: bid, source: source, compositionLength: compLen, typingGen: typingGen)
        }
    }

    /// 只在 caretQueue 上调用：markedRange → selectedRange → 组合范围 firstRect → attributes。
    /// 宿主 XPC 全在后台；拿到候选矩形后回主线程做屏幕判定与坐标归一，再写盘。
    /// 写出的 JSON 一律声明 space:"appkit" —— 归一化在这里做完，读的一方不许再猜。
    @discardableResult
    private func queryCaret(_ textClient: any IMKTextInput & NSObjectProtocol,
                            bundleId: String,
                            source: String,
                            compositionLength: Int,
                            typingGen: UInt64 = 0) -> Bool {
        var resolvedBundle = bundleId
        if resolvedBundle.isEmpty {
            resolvedBundle = textClient.bundleIdentifier() ?? ""
        }
        let isTyping = (source == "typing" || source == "typing_delayed")
        let compLen = max(0, compositionLength)
        let useFastPath = Self.hostProbeCache.shouldUseFastPath(
            bundleId: resolvedBundle, isTyping: isTyping, compositionLength: compLen
        )

        var rect = NSRect.zero
        var via = useFastPath ? "attributes.fast" : "marked"
        var marked = NSRange(location: NSNotFound, length: 0)
        var rMarked = NSRect.zero
        var sel = NSRange(location: NSNotFound, length: 0)
        var rSel = NSRect.zero

        if !useFastPath {
            marked = textClient.markedRange()
            if marked.location != NSNotFound && marked.location < 10_000_000 {
                rMarked = textClient.firstRect(
                    forCharacterRange: NSRange(location: marked.location, length: 1),
                    actualRange: nil
                )
                if isSaneCaretRect(rMarked) { rect = rMarked }
            }

            sel = textClient.selectedRange()
            if !isSaneCaretRect(rect), sel.location != NSNotFound && sel.location < 10_000_000 {
                rSel = textClient.firstRect(
                    forCharacterRange: NSRange(location: sel.location, length: 0), actualRange: nil
                )
                if !isSaneCaretRect(rSel) {
                    rSel = textClient.firstRect(
                        forCharacterRange: NSRange(location: sel.location, length: 1), actualRange: nil
                    )
                }
                if isSaneCaretRect(rSel) { rect = rSel; via = "selection" }
            }

            // 微信/Qt 常把 markedRange/selectedRange 报成 NSNotFound，补试 2 个组合范围 firstRect
            if !isSaneCaretRect(rect) {
                let probes: [(Int, Int, String)] = compLen > 0
                    ? [(compLen - 1, 1, "firstRect.comp-1"), (0, compLen, "firstRect.0..comp")]
                    : [(0, 1, "firstRect.0..1")]
                for (loc, len, tag) in probes {
                    let r = textClient.firstRect(
                        forCharacterRange: NSRange(location: loc, length: len),
                        actualRange: nil
                    )
                    if isSaneCaretRect(r) { rect = r; via = tag; break }
                }
            }
        }

        // Chromium/Electron 与微信 Qt 框常把 markedRange/selectedRange 报成 NSNotFound，
        // 但实现 attributes(forCharacterIndex:lineHeightRectangle:)；打字态绝不用 index 0（拼音起点）。
        var rAttr = NSRect.zero
        var succeededViaAttributes = false
        if !isSaneCaretRect(rect) {
            let idxs = StripLayout.attributeProbeIndices(compositionLength: compLen, isTyping: isTyping)
            for idx in idxs {
                var lineRect = NSRect.zero
                _ = textClient.attributes(forCharacterIndex: idx, lineHeightRectangle: &lineRect)
                rAttr = lineRect
                if isSaneCaretRect(rAttr) {
                    rect = rAttr
                    via = useFastPath ? "attributes[\(idx)].fast" : "attributes[\(idx)]"
                    succeededViaAttributes = true
                    break
                }
            }
        }

        let gotSaneRect = isSaneCaretRect(rect)
        Self.hostProbeCache.recordResult(
            bundleId: resolvedBundle,
            usedFastPath: useFastPath,
            succeededViaAttributes: succeededViaAttributes,
            succeeded: gotSaneRect
        )
        if isTyping && typingGen != 0 && gotSaneRect {
            self.lastSucceededTypingGen = typingGen
        }
        if Self.caretDiagEnabled() {
            let totalLen = max(0, textClient.length())
            let comp = max(0, compositionLength)
            func fr(_ loc: Int, _ len: Int) -> NSRect {
                guard loc >= 0, loc < 10_000_000 else { return .zero }
                return textClient.firstRect(
                    forCharacterRange: NSRange(location: loc, length: len),
                    actualRange: nil
                )
            }
            func attrRect(_ idx: Int) -> NSRect {
                guard idx >= 0, idx < 10_000_000 else { return .zero }
                var lr = NSRect.zero
                _ = textClient.attributes(forCharacterIndex: idx, lineHeightRectangle: &lr)
                return lr
            }
            let r0_0 = fr(0, 0)
            let rLen0 = fr(totalLen, 0)
            let rMarked0 = (marked.location != NSNotFound && marked.location < 10_000_000) ? fr(marked.location, 0) : .zero
            let rSel0 = (sel.location != NSNotFound && sel.location < 10_000_000) ? fr(sel.location, 0) : .zero
            let rLast1 = totalLen > 0 ? fr(totalLen - 1, 1) : .zero
            let rComp0 = comp > 0 ? fr(comp, 0) : .zero
            let rComp1 = comp > 0 ? fr(comp, 1) : .zero
            let rCompM1 = comp > 0 ? fr(comp - 1, 1) : .zero
            let r0Comp = comp > 0 ? fr(0, comp) : .zero
            let r01 = fr(0, 1)
            let a0 = attrRect(0)
            let aLen = attrRect(totalLen)
            let aMarked = (marked.location != NSNotFound && marked.location < 10_000_000) ? attrRect(marked.location) : .zero
            let aSel = (sel.location != NSNotFound && sel.location < 10_000_000) ? attrRect(sel.location) : .zero
            let aLast = totalLen > 0 ? attrRect(totalLen - 1) : .zero
            let aComp = attrRect(comp)
            let aCompM1 = comp > 0 ? attrRect(comp - 1) : .zero
            let a1 = attrRect(1)
            Self.logCaretDiag(
                bundle: resolvedBundle, source: source, totalLen: totalLen, compLen: comp,
                marked: marked, sel: sel,
                r0_0: r0_0, rLen0: rLen0, rMarked0: rMarked0, rSel0: rSel0, rLast1: rLast1,
                rComp0: rComp0, rComp1: rComp1, rCompM1: rCompM1, r0Comp: r0Comp, r01: r01,
                a0: a0, aLen: aLen, aMarked: aMarked, aSel: aSel, aLast: aLast,
                aComp: aComp, aCompM1: aCompM1, a1: a1
            )
        }
        Self.logCaretProbe(bundle: resolvedBundle, marked: marked, rMarked: rMarked, sel: sel, rSel: rSel, rAttr: rAttr, chosen: rect, via: via)

        DispatchQueue.main.async { [weak self] in
            guard let self = self else { return }
            // 有些宿主（Chromium/Electron）按「主屏左上原点、y 向下」汇报 firstRect：
            // 原值落在屏幕外、垂直翻转后落在屏幕内，就按翻转值用，并记一笔。
            var final = rect
            var converted = false
            if !self.isValidCaretRect(final), let ph = NSScreen.screens.first?.frame.height, ph > 0 {
                let flipped = NSRect(x: rect.origin.x, y: ph - rect.origin.y - rect.size.height,
                                     width: rect.size.width, height: rect.size.height)
                if self.isValidCaretRect(flipped) { final = flipped; converted = true }
            }
            guard self.isValidCaretRect(final) else {
                if isTyping && self.hasActiveMarkedText {
                    self.compositionSawZeroCaret = true
                }
                return
            }
            if isTyping && self.hasActiveMarkedText {
                self.compositionSawValidCaret = true
            }
            var finalBundle = resolvedBundle
            if finalBundle.isEmpty,
               let frontBid = NSWorkspace.shared.frontmostApplication?.bundleIdentifier,
               !frontBid.isEmpty,
               !LingdongInputController.isIgnoredBundle(frontBid) {
                finalBundle = frontBid
            }
            if !finalBundle.isEmpty && self.cachedBundleId.isEmpty {
                self.cachedBundleId = finalBundle
            }
            let h = max(final.size.height, 18.0)
            let w = max(final.size.width, 2.0)
            let caret = NSRect(x: final.origin.x, y: final.origin.y, width: w, height: h)
            let payload: [String: Any] = [
                "x": caret.origin.x,
                "y": caret.origin.y,
                "w": w,
                "h": h,
                "ts": Date().timeIntervalSince1970,
                "space": "appkit",
                "source": source,
                "bundle": finalBundle,
            ]
            if let data = try? JSONSerialization.data(withJSONObject: payload, options: []),
               var json = String(data: data, encoding: .utf8) {
                json += "\n"
                try? json.write(toFile: "/tmp/lingdong_caret.json", atomically: true, encoding: .utf8)
            }
            if source == "selection" {
                imeLog("🎙️ VoiceCaret [\(finalBundle)] via \(via): (\(Int(caret.origin.x)), \(Int(caret.origin.y)), h=\(Int(h)))\(converted ? " [quartz→appkit]" : "")")
            }
            let changed: Bool
            if self.compositionWindowKind == .customStrip, let locked = self.compositionAnchor {
                changed = StripLayout.shouldRepositionInComposition(current: locked, next: caret)
            } else {
                changed = StripLayout.shouldReposition(current: self.compositionAnchor ?? self.measuredCaret, next: caret)
            }
            self.measuredCaret = caret
            self.lastValidCaretTimestamp = ProcessInfo.processInfo.systemUptime
            if changed && self.ownsPage && self.compositionWindowKind != .systemCandidates {
                self.presentPage()
            }
        }
        return true
    }

    /// 宿主几何探针：同一组返回值只记一次，用来判断某个宿主到底给了什么坐标。
    /// 常态下每换一个值才一行，不会刷屏。
    private static var lastProbeSignature: String = ""
    private static func logCaretProbe(bundle: String, marked: NSRange, rMarked: NSRect,
                                      sel: NSRange, rSel: NSRect, rAttr: NSRect,
                                      chosen: NSRect, via: String) {
        func f(_ r: NSRect) -> String { "(\(Int(r.origin.x)),\(Int(r.origin.y)),\(Int(r.size.width)),\(Int(r.size.height)))" }
        let sig = "\(bundle)|\(marked.location),\(marked.length)|\(rMarked)|\(sel.location),\(sel.length)|\(rSel)|\(rAttr)|\(via)"
        guard sig != lastProbeSignature else { return }
        lastProbeSignature = sig
        imeLog("🕵️ CaretProbe [\(bundle)] marked=\(marked.location)/\(marked.length) rMarked=\(f(rMarked)) sel=\(sel.location)/\(sel.length) rSel=\(f(rSel)) rAttr=\(f(rAttr)) → \(via) chosen=\(f(chosen))")
    }

    /// 临时诊断（2.3.78）：空输入框/组合态缺失时，系统拼音式 firstRect 各候选索引返回什么。
    /// 只输出数值与几何，不输出任何用户文本。由环境变量 LINGDONG_CARET_DIAG=1 或
    /// /tmp/lingdong_caret_diag.on 文件开启；定位完成后随下一版删除或默认关闭。
    private static var lastCaretDiagSig: String = ""
    private static func logCaretDiag(
        bundle: String, source: String, totalLen: Int, compLen: Int, marked: NSRange, sel: NSRange,
        r0_0: NSRect, rLen0: NSRect, rMarked0: NSRect, rSel0: NSRect, rLast1: NSRect,
        rComp0: NSRect, rComp1: NSRect, rCompM1: NSRect, r0Comp: NSRect, r01: NSRect,
        a0: NSRect, aLen: NSRect, aMarked: NSRect, aSel: NSRect, aLast: NSRect,
        aComp: NSRect, aCompM1: NSRect, a1: NSRect
    ) {
        func f(_ r: NSRect) -> String { "(\(Int(r.origin.x)),\(Int(r.origin.y)),\(Int(r.size.width)),\(Int(r.size.height)))" }
        let sig = "\(bundle)|\(source)|\(totalLen)|\(compLen)|\(marked.location),\(marked.length)|\(sel.location),\(sel.length)|\(r0_0)|\(rLen0)|\(rMarked0)|\(rSel0)|\(rLast1)|\(rComp0)|\(rComp1)|\(rCompM1)|\(r0Comp)|\(r01)|\(a0)|\(aLen)|\(aMarked)|\(aSel)|\(aLast)|\(aComp)|\(aCompM1)|\(a1)"
        guard sig != lastCaretDiagSig else { return }
        lastCaretDiagSig = sig
        imeLog("🩺 CaretDiag4 [\(bundle)] src=\(source) len=\(totalLen) comp=\(compLen) marked=\(marked.location)/\(marked.length) sel=\(sel.location)/\(sel.length) r0_0=\(f(r0_0)) rLen0=\(f(rLen0)) rMarked0=\(f(rMarked0)) rSel0=\(f(rSel0)) rLast1=\(f(rLast1)) rComp0=\(f(rComp0)) rComp1=\(f(rComp1)) rCompM1=\(f(rCompM1)) r0Comp=\(f(r0Comp)) r01=\(f(r01)) a0=\(f(a0)) aLen=\(f(aLen)) aMarked=\(f(aMarked)) aSel=\(f(aSel)) aLast=\(f(aLast)) aComp=\(f(aComp)) aCompM1=\(f(aCompM1)) a1=\(f(a1))")
    }

    private static func caretDiagEnabled() -> Bool {
        if ProcessInfo.processInfo.environment["LINGDONG_CARET_DIAG"] == "1" { return true }
        return FileManager.default.fileExists(atPath: "/tmp/lingdong_caret_diag.on")
    }

    /// 方案 D 核心能力 1：向宿主应用光标处推送带下划线的原生未定稿组合态文字（Marked Text）
    @objc public func updateMarkedText(_ text: String) {
        guard let textClient = self.getClient() else {
            imeLog("⚠️ client 为空")
            return
        }
        self.hasActiveMarkedText = !text.isEmpty
        self.activeMarkedTextLength = text.isEmpty ? 0 : text.utf16.count
        let attrString = NSAttributedString(
            string: text,
            attributes: [
                .underlineStyle: NSUnderlineStyle.single.rawValue,
                .markedClauseSegment: 0
            ]
        )
        textClient.setMarkedText(
            attrString,
            selectionRange: NSRange(location: text.utf16.count, length: 0),
            replacementRange: NSRange(location: NSNotFound, length: 0)
        )
        // 按键路径只 setMarkedText，宿主查询一律丢到 caretQueue（限流 + 单飞）。
        // 候选条要靠这条后台结果贴光标；语音期间由 IPCBridge 走 selection 那条，别重复触发。
        if !LingdongInputController.isVoiceSessionActive {
            self.refreshCaretForTyping()
        }
        imeLog("✍️ setMarkedText updated [\(self.clientBundleId)]")
    }

    /// 方案 D 核心能力 2：松手定稿时单次提交文本（insertText），替换掉下划线草稿，完成整句上屏
    /// 返回 false 表示当前没有可用的输入客户端（宿主在语音期间重建输入框/释放焦点等），
    /// 调用方须改用系统直打兜底，避免“假成功”丢句。
    @discardableResult @objc public func commitFinalText(_ text: String) -> Bool {
        guard self.isActive, let textClient = self.getClient() else {
            imeLog("⚠️ commitFinalText skipped: inactive or no client [\(self.clientBundleId)]")
            return false
        }
        self.hasActiveMarkedText = false
        self.resetCompositionPresentation()
        textClient.insertText(
            text,
            replacementRange: NSRange(location: NSNotFound, length: 0)
        )
        imeLog("✅ commitFinalText inserted [\(self.clientBundleId)]")
        return true
    }

    /// 取消当前组合态
    open override func cancelComposition() {
        guard let textClient = self.getClient() else { return }
        self.hasActiveMarkedText = false
        self.resetCompositionPresentation()
        textClient.setMarkedText(
            "",
            selectionRange: NSRange(location: 0, length: 0),
            replacementRange: NSRange(location: NSNotFound, length: 0)
        )
        imeLog("🛑 composition cancelled [\(self.clientBundleId)]")
    }
}
