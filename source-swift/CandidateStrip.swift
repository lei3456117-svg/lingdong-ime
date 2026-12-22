import Cocoa

// Coordinate inputs and results use AppKit global screen points, including negative origins.
enum StripLayout {
    static func anchor(caret: NSRect?, searchWindow: NSRect?) -> NSRect? {
        guard let window = searchWindow else { return caret }
        // A client can return an on-screen but stale/local caret. Only trust it inside the query row.
        let band = NSRect(x: window.minX, y: window.maxY-min(64,window.height), width: window.width, height: min(64,window.height))
        if let c = caret, band.contains(NSPoint(x:c.midX,y:c.midY)) { return c }
        return NSRect(x: window.minX+min(56,window.width/4), y:window.maxY-min(48,window.height-2), width:2,height:20)
    }
    static func shouldReposition(current: NSRect?, next: NSRect, dxThreshold: CGFloat = 16.0, dyThreshold: CGFloat = 6.0) -> Bool {
        guard let cur = current else { return true }
        return abs(cur.origin.x - next.origin.x) > dxThreshold || abs(cur.origin.y - next.origin.y) > dyThreshold
    }
    /// 同组拼音内跟随光标的死区：微信/Qt 聊天框每字仅横移 4–6pt，降到 2pt 保证逐字跟随，同时挡住 1–2pt 子像素抖动。
    static let inCompositionDxThreshold: CGFloat = 2.0
    static let inCompositionDyThreshold: CGFloat = 4.0
    static func shouldRepositionInComposition(current: NSRect?, next: NSRect) -> Bool {
        return shouldReposition(current: current, next: next, dxThreshold: inCompositionDxThreshold, dyThreshold: inCompositionDyThreshold)
    }
    /// 2.3.82：普通应用默认全程走 macOS 系统候选窗 IMKCandidates（由系统原生贴光标，且保持
    /// InputMethodKit 客户端几何状态就绪——实测改画自绘条后跨 6 个 App 后台 attributes 100% 返回 0）；
    /// 仅 Spotlight 或宿主无系统候选窗时才使用自绘条 CandidateStrip。
    static func shouldUseCustomStrip(bundleId: String, hasSystemCandidatesWindow: Bool) -> Bool {
        if !hasSystemCandidatesWindow { return true }
        return bundleId.lowercased() == "com.apple.spotlight"
    }
    /// attributes(forCharacterIndex:) 探针索引：打字组合态绝不用 index 0（那是拼音起点，且微信偶发回顶部搜索框）；
    /// 语音空框（isTyping=false 或 compLen=0）仍保留 [0]。
    static func attributeProbeIndices(compositionLength: Int, isTyping: Bool) -> [Int] {
        let comp = max(0, compositionLength)
        if isTyping && comp > 0 {
            return comp >= 2 ? [comp, comp - 1] : [1]
        }
        return [0]
    }
    /// 候选条每行可用宽度：取「光标左边缘 → 屏幕右边缘」的剩余空间；剩余不足 280pt
    /// （光标贴屏幕右边）才退回整屏宽、由 frame() 夹回屏内。否则候选变宽时 frame()
    /// 会把整条贴到屏幕右边，每打一个字就左右弹（实测副屏可用 634pt、单行最宽 952pt）。
    static func contentBudget(anchorMinX: CGFloat, screen: NSRect) -> CGFloat {
        let x0 = min(max(anchorMinX, screen.minX), screen.maxX)
        let avail = screen.maxX - x0
        return avail >= 280 ? avail : screen.width
    }
    static func frame(anchor a:NSRect, size:NSSize, screen s:NSRect) -> NSRect {
        let w=min(s.width,size.width), h=min(s.height,size.height)
        let x=min(max(a.minX,s.minX),s.maxX-w), below=a.minY-h-4
        let y=below >= s.minY ? below : min(s.maxY-h,max(s.minY,a.maxY+4))
        return NSRect(x:x,y:y,width:w,height:h)
    }
    static func label(_ index:Int, _ word:String, selected:Bool) -> NSAttributedString {
        let color = selected ? NSColor.selectedMenuItemTextColor : NSColor.labelColor
        let n=NSMutableAttributedString(string:"\((index+1)%10) ",attributes:[.font:NSFont.monospacedDigitSystemFont(ofSize:14,weight:.semibold),.foregroundColor:color]); n.append(NSAttributedString(string:word,attributes:[.font:NSFont.systemFont(ofSize:16),.foregroundColor:color]));return n
    }
    // Query window geometry only for a known Spotlight client, never window titles or images.
    static func spotlightWindow(_ bundle:String) -> (NSRect,Int)? {
        guard bundle.lowercased()=="com.apple.spotlight", let pid=NSRunningApplication.runningApplications(withBundleIdentifier:bundle).first?.processIdentifier,
              let displays=NSScreen.screens.first,
              let list=CGWindowListCopyWindowInfo([.optionOnScreenOnly,.excludeDesktopElements], kCGNullWindowID) as? [[String:Any]] else {return nil}
        for item in list where (item[kCGWindowOwnerPID as String] as? NSNumber)?.int32Value==pid {
            guard let b=item[kCGWindowBounds as String] as? [String:CGFloat], let x=b["X"], let y=b["Y"], let w=b["Width"], let h=b["Height"], w>=240, h>=36, w <= 1800, h<=1500,(item[kCGWindowAlpha as String] as? NSNumber)?.doubleValue != 0 else {continue}
            let rect=NSRect(x:x,y:displays.frame.maxY-y-h,width:w,height:h)
            guard !NSScreen.screens.contains(where:{$0.frame.equalTo(rect)}) else {continue}
            return (rect,(item[kCGWindowLayer as String] as? NSNumber)?.intValue ?? 0)
        }
        return nil
    }
}
/// 按宿主 Bundle 记录「仅 attributes 有效」的快路径缓存（只在串行 caretQueue 上读写）。
/// 微信/Qt、Electron 等宿主 markedRange/selectedRange/firstRect 全返回空，首次探出后后续打字
/// 直接只查 attributes(comp / comp-1)，把单次 XPC 从 8~10 次降到 1~2 次；连续 3 次全空则退回全探重检。
struct HostAttributesProbeCache {
    private(set) var preferredBundles: Set<String> = []
    private var consecutiveMisses: [String: Int] = [:]
    let missResetThreshold: Int

    init(missResetThreshold: Int = 3) {
        self.missResetThreshold = max(1, missResetThreshold)
    }

    func shouldUseFastPath(bundleId: String, isTyping: Bool, compositionLength: Int) -> Bool {
        return isTyping && compositionLength > 0 && !bundleId.isEmpty && preferredBundles.contains(bundleId)
    }

    mutating func recordResult(bundleId: String, usedFastPath: Bool, succeededViaAttributes: Bool, succeeded: Bool) {
        guard !bundleId.isEmpty else { return }
        if succeeded {
            consecutiveMisses[bundleId] = 0
            if succeededViaAttributes {
                preferredBundles.insert(bundleId)
            } else if !usedFastPath {
                preferredBundles.remove(bundleId)
            }
        } else if usedFastPath {
            let misses = (consecutiveMisses[bundleId] ?? 0) + 1
            if misses >= missResetThreshold {
                preferredBundles.remove(bundleId)
                consecutiveMisses[bundleId] = 0
            } else {
                consecutiveMisses[bundleId] = misses
            }
        }
    }
}

private final class StripPanel:NSPanel {override var canBecomeKey:Bool {false};override var canBecomeMain:Bool {false}}
private final class StripButton:NSButton {
    var invoke:(()->Void)?
    override func acceptsFirstMouse(for event:NSEvent?)->Bool {true}
    @objc func pressed(){invoke?()}
}
final class CandidateStrip {
    private let panel:StripPanel
    private let root:NSVisualEffectView
    private var buttons:[StripButton]=[]
    init(){
        panel=StripPanel(contentRect:.zero,styleMask:[.borderless,.nonactivatingPanel],backing:.buffered,defer:true)
        panel.hidesOnDeactivate=false;panel.isReleasedWhenClosed=false;panel.hasShadow=true;panel.isOpaque=false;panel.animationBehavior = .none;panel.backgroundColor = .clear;panel.collectionBehavior=[.moveToActiveSpace,.fullScreenAuxiliary,.ignoresCycle];panel.isExcludedFromWindowsMenu=true
        root=NSVisualEffectView();root.material = .popover;root.state = .active;root.wantsLayer=true;root.layer?.cornerRadius=8;root.layer?.masksToBounds=true
        panel.contentView=root
    }
    func hide(){
        panel.orderOut(nil)
        for b in buttons {b.isHidden=true;b.invoke=nil}
    }
    func show(words:[String],highlight:Int,anchor:NSRect,screen:NSRect,level:Int,pick:@escaping(Int)->Void,page:@escaping(Bool)->Void){
        // 单行/换行的宽度预算 = 光标到屏幕右边的剩余宽度，避免候选变宽时整条贴右边缘左右弹
        let budget = StripLayout.contentBudget(anchorMinX: anchor.minX, screen: screen)
        var x:CGFloat=4, row=0, maxX:CGFloat=4
        var specs:[(title:NSAttributedString,ax:String,selected:Bool,frame:NSRect,action:()->Void)]=[]
        func enqueue(_ title:NSAttributedString,_ ax:String,_ selected:Bool,_ action:@escaping()->Void){
            let width=min(max(18,budget-8),ceil(title.size().width)+12)
            if x>4 && x+width+4>budget {row+=1;x=4}
            let f=NSRect(x:x,y:CGFloat(row)*30+3,width:width,height:28)
            x+=width;maxX=max(maxX,x)
            specs.append((title,ax,selected,f,action))
        }
        for (i,word) in words.enumerated(){enqueue(StripLayout.label(i,word,selected:i==highlight),"\((i+1)%10) \(word)",i==highlight){pick(i)}}
        for (text,next) in [("‹",false),("›",true)] {enqueue(NSAttributedString(string:text,attributes:[.font:NSFont.systemFont(ofSize:16),.foregroundColor:NSColor.labelColor]),next ? "下一页" : "上一页",false){page(next)}}
        let size=NSSize(width:maxX+4,height:CGFloat(row+1)*30+6)
        while buttons.count < specs.count {
            let b=StripButton();b.isBordered=false;b.setButtonType(.momentaryChange);b.focusRingType = .none;b.target=b;b.action = #selector(StripButton.pressed);b.lineBreakMode = .byTruncatingTail;b.wantsLayer=true;b.layer?.cornerRadius=5
            root.addSubview(b);buttons.append(b)
        }
        NSAnimationContext.beginGrouping()
        NSAnimationContext.current.duration=0
        NSAnimationContext.current.allowsImplicitAnimation=false
        for (idx,spec) in specs.enumerated() {
            let b=buttons[idx]
            var f=spec.frame;f.origin.y=size.height-f.maxY
            b.attributedTitle=spec.title;b.setAccessibilityLabel(spec.ax);b.invoke=spec.action;b.frame=f
            b.layer?.backgroundColor=spec.selected ? NSColor.selectedContentBackgroundColor.cgColor : nil
            b.isHidden=false
        }
        for idx in specs.count..<buttons.count {
            buttons[idx].isHidden=true;buttons[idx].invoke=nil
        }
        if !root.frame.size.equalTo(size) {root.frame=NSRect(origin:.zero,size:size)}
        let targetLevel=NSWindow.Level(rawValue:min(NSWindow.Level.screenSaver.rawValue-1,max(NSWindow.Level.popUpMenu.rawValue,level+1)))
        if panel.level != targetLevel {panel.level=targetLevel}
        let targetFrame=StripLayout.frame(anchor:anchor,size:size,screen:screen)
        if !panel.frame.equalTo(targetFrame) {panel.setFrame(targetFrame,display:true)}
        NSAnimationContext.endGrouping()
        if !panel.isVisible {panel.orderFrontRegardless()}
    }
}
