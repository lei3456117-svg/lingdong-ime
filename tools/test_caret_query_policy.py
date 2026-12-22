#!/usr/bin/env python3
"""主线程不得问宿主光标几何；光标只许有一条后台通路。

微信这类宿主对 markedRange / selectedRange / firstRect / attributes / windowLevel
的 IMK XPC 会卡几秒到几十秒。输入法和按键走同一条主线程，问一次就卡一次。
asyncAfter 到主队列也算主线程，不能把问光标换个延迟就当修好。

2.3.49 起：语音与打字共用 com.lingdong.caret 一条队列，唯一写入点是 queryCaret()。
"""
import os
import re
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SWIFT = os.path.join(ROOT, "source-swift", "LingdongInputController.swift")
IPC = os.path.join(ROOT, "source-swift", "IPCBridge.swift")
PY = os.path.join(ROOT, "source-python", "app_native_d.py")

HOST_GEOMETRY = (
    "markedRange()",
    "selectedRange()",
    "firstRect(forCharacterRange",
    "attributes(forCharacterIndex",
    "windowLevel()",
)
CARET_ENTRIES = ("queryCaret(", "queryAndSaveCaretRect", "refreshCaretRect")


def _read(path):
    with open(path, encoding="utf-8") as f:
        return f.read()


def _method(src, name):
    pat = re.compile(
        r"(?:open\s+override\s+|public\s+|private\s+|@objc\s+public\s+|@discardableResult\s+@objc\s+public\s+|@discardableResult\s+|@objc\s+)*"
        r"func\s+" + re.escape(name) + r"\s*\("
    )
    m = pat.search(src)
    if not m:
        raise AssertionError(f"missing func {name}")
    start = src.find("{", m.end())
    if start < 0:
        raise AssertionError(f"no body for {name}")
    depth = 0
    for i, ch in enumerate(src[start:], start):
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return src[start:i + 1]
    raise AssertionError(f"unclosed func {name}")


def _assert_no_host_geometry(body, name):
    for api in HOST_GEOMETRY:
        assert api not in body, f"{name} still calls {api}"
    for entry in CARET_ENTRIES:
        assert entry not in body, f"{name} still queries caret"


def test_update_marked_text_never_queries_caret_on_main():
    body = _method(_read(SWIFT), "updateMarkedText")
    _assert_no_host_geometry(body, "updateMarkedText")
    assert "refreshCaretForTyping" in body, "组合态更新后必须丢一条后台光标查询给候选条"
    assert "DispatchQueue.main" not in body, body


def test_activate_server_does_not_query_host_caret():
    _assert_no_host_geometry(_method(_read(SWIFT), "activateServer"), "activateServer")


def test_commit_and_cancel_do_not_query_caret():
    src = _read(SWIFT)
    _assert_no_host_geometry(_method(src, "commitFinalText"), "commitFinalText")
    _assert_no_host_geometry(_method(src, "cancelComposition"), "cancelComposition")


def test_present_page_does_not_call_window_level():
    body = _method(_read(SWIFT), "presentPage")
    assert ".windowLevel()" not in body, body
    for api in ("markedRange()", "selectedRange()", "firstRect(forCharacterRange", "attributes(forCharacterIndex"):
        assert api not in body, api


def test_best_controller_does_not_call_host_firstrect():
    body = _method(_read(SWIFT), "bestController")
    assert "firstRect(forCharacterRange" not in body, body
    assert "selectedRange()" not in body, body


def test_deactivate_resets_marked_text_state():
    body = _method(_read(SWIFT), "deactivateServer")
    assert "hasActiveMarkedText = false" in body, "切窗口必须复位组合态标志，否则同步 XPC 会回到主线程"


def test_caret_entries_are_thin_and_never_touch_main_thread():
    src = _read(SWIFT)
    for name in ("refreshCaretRectForVoice", "refreshCaretForTyping"):
        body = _method(src, name)
        assert "scheduleCaretQuery" in body, f"{name} 必须走统一调度"
        assert "DispatchQueue.main" not in body, body
        _assert_no_host_geometry(body, name)


def test_single_caret_queue_and_single_flight():
    src = _read(SWIFT)
    assert src.count('DispatchQueue(label: "com.lingdong.caret"') == 1, "光标只许一条后台队列"
    body = _method(src, "scheduleCaretQuery")
    assert "caretInFlight" in body and "caretLock" in body, "必须限流 + 单飞"


def test_query_caret_is_the_only_host_reader():
    src = _read(SWIFT)
    body = _method(src, "queryCaret")
    assert "markedRange()" in body and "selectedRange()" in body, body
    assert "isSaneCaretRect" in body, "后台线程只做数值判定，屏幕归属回主线程"
    assert 'space' in body and 'appkit' in body, "写入必须声明坐标系"
    for name in ("handle", "inputText", "candidates", "candidateSelected",
                 "updateMarkedText", "commitFinalText", "cancelComposition",
                 "presentPage", "activateServer", "deactivateServer", "bestController"):
        try:
            other = _method(src, name)
        except AssertionError:
            continue
        for api in HOST_GEOMETRY:
            assert api not in other, f"{name} calls {api}"


def test_voice_probe_wired_to_session_commands_only():
    ipc = _read(IPC)
    assert ipc.count("scheduleVoiceCaretRefresh") == 1, "prepare_session 只挂一次光标探测"
    assert ipc.count("refreshCaretRectForVoice") == 1, "每帧刷新只挂在 marked_text 上"


def test_key_path_never_blocks_on_socket():
    ipc = _read(IPC)
    assert "O_NONBLOCK" in ipc, "clientFd 必须非阻塞"
    assert "SO_NOSIGPIPE" in ipc, "对端断开不许把进程带走"
    assert "func writeAll" in ipc, "统一走非阻塞写"
    assert "write(fd, ptr.baseAddress" not in ipc, "还有阻塞写没换掉"
    for name in ("broadcastKeyDown", "broadcastFlagsChanged"):
        assert "writeAll(fd:" in _method(ipc, name), f"{name} 必须用非阻塞写"


def test_capsule_rejects_stale_caret():
    py = _read(PY)
    assert "_caret_is_fresh(cts)" in py, "胶囊必须按会话新鲜度校验光标"
    calc = py.split("def _calc_frame")[1].split("bounds = None")[0]
    assert "< 600.0" not in calc, "600 秒陈旧窗口不许回来"
    assert "caret_is_fresh(cts, getattr" in py, "锚点精确判定必须走同一套新鲜度"


def test_present_page_falls_back_to_system_candidates_not_mouse():
    body = _method(_read(SWIFT), "presentPage")
    assert "candidatesWindow" in body, "拿不到光标必须交回系统候选窗"
    assert body.count("mouseLocation") == 1, "鼠标只能当最后手段，且只出现一次"
    i_cw = body.find("candidatesWindow == nil")
    i_m = body.find("mouseLocation")
    assert 0 <= i_cw < i_m, "必须先判系统候选窗可用，再退鼠标"
    assert "m.y - 22" in body, "鼠标兜底要落在鼠标下方，别压正文"
    assert "StripLayout.shouldUseCustomStrip(" in body, "2.3.82：presentPage 必须默认走系统 IMKCandidates（仅 Spotlight/无系统窗才用自绘条）"



def test_caret_json_enforces_bundle_isolation():
    qbody = _method(_read(SWIFT), "queryCaret")
    assert '"bundle"' in qbody, "Swift queryCaret 写入 /tmp/lingdong_caret.json 必须带 bundle"
    sbody = _method(_read(SWIFT), "scheduleVoiceCaretRefresh")
    assert "bestController(forBundle:" in sbody, "语音探测必须在每个周期按 frontBundle 重新解析控制器"
    py = _read(PY)
    calc = py.split("def _calc_frame")[1].split("def _cancel_timer")[0]
    assert "bundle_matches(" in calc, "_calc_frame 必须按前台 bundle 校验 caret.json"
    assert "select_anchor_source(" in calc, "_calc_frame 必须走统一 4 级锚点优先级"

def test_typing_caret_refresh_is_debounced_and_fast_path_cached():
    src = _read(SWIFT)
    body = _method(src, "refreshCaretForTyping")
    assert "typingCaretWorkItems" in body and ".cancel()" in body, "打字光标查询必须防抖并取消旧定时器"
    assert "0.10" in body and "0.35" in body, "打字查询应为 0.10s 防抖 + 0.35s 补查"
    assert "lastSucceededTypingGen" in body, "0.10s 命中真值后 0.35s 补查应跳过"
    qbody = _method(src, "queryCaret")
    assert "hostProbeCache" in qbody, "queryCaret 必须按宿主记住 attributes 快路径以减压 XPC"
    assert "StripLayout.attributeProbeIndices(" in qbody, "queryCaret 必须走统一 attributeProbeIndices（打字态不含 0）"


if __name__ == "__main__":
    tests = [v for k, v in list(globals().items()) if k.startswith("test_")]
    failed = 0
    for fn in tests:
        try:
            fn()
            print(f"OK {fn.__name__}")
        except AssertionError as e:
            failed += 1
            print(f"RED {fn.__name__}: {e}")
    if failed:
        sys.exit(1)
    print(f"CARET_QUERY_POLICY_OK {len(tests)}")
