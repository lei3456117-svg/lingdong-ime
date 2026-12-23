#!/usr/bin/env python3
"""热键「松开」语义离线单测（不启动 daemon、不碰真机按键）。

直接从 source-python/app_native_d.py 里抽出 decide_hotkey_release 与两个窗口常量执行，
断言的就是将来打进 .so 的那段源码本身，不是复制品。

跑法：python3 tools/test_hotkey_policy.py
"""
import ast
import pathlib
import sys

REPO = pathlib.Path(__file__).resolve().parents[1]
SRC = REPO / "source-python" / "app_native_d.py"


def load_policy(path=SRC):
    text = path.read_text(encoding="utf-8")
    tree = ast.parse(text)
    wanted_consts = {"HOTKEY_HOLD_SECONDS", "HOTKEY_TAP_WINDOW"}
    wanted_funcs = {"decide_hotkey_release"}
    picked = []
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name in wanted_funcs:
            picked.append(node)
        elif isinstance(node, (ast.Assign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            if any(isinstance(t, ast.Name) and t.id in wanted_consts for t in targets):
                picked.append(node)
    missing = wanted_consts | wanted_funcs
    got = set()
    for n in picked:
        if isinstance(n, ast.FunctionDef):
            got.add(n.name)
        elif isinstance(n, ast.Assign):
            got.add(n.targets[0].id)
        else:
            got.add(n.target.id)
    assert missing <= got, f"源码里定位不到: {sorted(missing - got)}"
    mod = ast.Module(body=picked, type_ignores=[])
    ast.fix_missing_locations(mod)
    ns = {}
    exec(compile(mod, str(path), "exec"), ns)
    return ns


POLICY = load_policy()
decide = POLICY["decide_hotkey_release"]
HOLD = POLICY["HOTKEY_HOLD_SECONDS"]
WINDOW = POLICY["HOTKEY_TAP_WINDOW"]

CASES = [
    # 名称, kwargs, 期望
    ("长按 0.9s 松开 → 即按即停定稿",
     dict(press_duration=0.90), "hold_commit"),
    ("长按阈值边界 0.20s → 仍算长按",
     dict(press_duration=HOLD), "hold_commit"),
    ("0.199s 未到阈值且首击 → 挂起",
     dict(press_duration=HOLD - 0.001), "tap_wait"),
    ("check_hold 已确认（is_hold）即使时长短 → 定稿",
     dict(press_duration=0.05, is_hold=True), "hold_commit"),
    ("夹带其他键的组合快捷键 → 取消，优先级最高",
     dict(press_duration=0.90, other_key=True), "combo_cancel"),
    ("单击第一下（0.08s，未在录音）→ 挂起等第二击",
     dict(press_duration=0.08), "tap_wait"),
    ("双击第二击（间隔 0.20s 落在窗口内）→ 自由畅谈常开",
     dict(press_duration=0.08, tap_age=0.20, was_recording=True), "double_tap_on"),
    ("双击窗口边界 0.35s → 仍算双击",
     dict(press_duration=0.08, tap_age=WINDOW, was_recording=True), "double_tap_on"),
    ("间隔超过窗口 0.36s → 不算双击，按首击挂起",
     dict(press_duration=0.08, tap_age=WINDOW + 0.01), "tap_wait"),
    ("常开录音中单击（未在窗口内）→ 立刻停",
     dict(press_duration=0.08, was_recording=True), "free_talk_stop"),
    ("常开录音中长按松开 → 照样定稿收句",
     dict(press_duration=0.60, was_recording=True), "hold_commit"),
    ("上一次单击超时线程被拖延：不按“停止定稿”处理，按首击挂起",
     dict(press_duration=0.08, was_recording=True, unresolved_tap=True), "tap_wait"),
]


def main():
    failures = []
    for name, kwargs, expect in CASES:
        got = decide(**kwargs)
        ok = got == expect
        print(f"{'PASS' if ok else 'FAIL'}  {name}  → {got}（期望 {expect}）")
        if not ok:
            failures.append(name)
    print()
    # P0-1: 组合键取消必须走丢弃语义（置 _session_cancelled、失效声纹、清草稿、不走定稿上屏）
    import threading
    src_text = SRC.read_text(encoding="utf-8")
    tree = ast.parse(src_text)
    methods = {}
    for node in tree.body:
        if isinstance(node, ast.ClassDef) and node.name == "ASRDesktopEngine":
            for sub in node.body:
                if isinstance(sub, ast.FunctionDef) and sub.name in (
                    "_invalidate_voiceprint_session",
                    "_discard_voice_session",
                    "_discard_tap_session",
                ):
                    methods[sub.name] = sub
    assert set(methods) == {
        "_invalidate_voiceprint_session",
        "_discard_voice_session",
        "_discard_tap_session",
    }, f"缺少丢弃方法: {sorted(methods)}"

    class _FakeController:
        def __init__(self):
            self.lock = threading.Lock()

    class _FakeVP:
        def __init__(self):
            self.controller = _FakeController()
            self.invalid = False

    class _FakeIME:
        def __init__(self):
            self.cancelled = 0
        def cancel(self):
            self.cancelled += 1

    class _FakeEngine:
        def __init__(self, current_session_id=7, is_recording=True):
            self.lock = threading.Lock()
            self._start_lock = threading.Lock()
            self.typing_lock = threading.Lock()
            self.current_session_id = current_session_id
            self.is_recording = is_recording
            self._session_cancelled = False
            self._voiceprint_session = _FakeVP()
            self._has_uncommitted_marked_text = True
            self.ime_client = _FakeIME()
            self.stopped = []
            self.js_calls = []

        def stop_recording(self, expected_session_id=None, expected_press=None):
            self.stopped.append((expected_session_id, expected_press))
            return {"status": "stopped"}

        def safe_eval_js(self, code, session=None):
            self.js_calls.append((code, session))

    ns = {}
    mod = ast.Module(body=list(methods.values()), type_ignores=[])
    ast.fix_missing_locations(mod)
    exec(compile(mod, str(SRC), "exec"), ns)
    for name, fn in ns.items():
        if name in methods:
            setattr(_FakeEngine, name, fn)

    p01_checks = []
    # 1) 已发布会话走 combo_cancel 丢弃：置取消标志、声纹失效、清 marked、按会话号停录
    eng = _FakeEngine(current_session_id=7, is_recording=True)
    ok_discard = eng._discard_voice_session({"session": 7, "cancelled": False, "stop_after_start": False}, reason="组合键取消")
    p01_checks.append((
        "P0-1 已发布会话 combo_cancel 置取消+声纹失效+清marked+停录",
        ok_discard is True
        and eng._session_cancelled is True
        and eng._voiceprint_session.invalid is True
        and eng._has_uncommitted_marked_text is False
        and eng.ime_client.cancelled == 1
        and eng.stopped == [(7, None)]
        and eng.js_calls == [("window.setRecordingState(false);", 7)],
    ))

    # 2) 未发布会话（排队启动中）走 combo_cancel：标记 cancelled + stop_after_start，且不误停其他会话
    eng2 = _FakeEngine(current_session_id=7, is_recording=True)
    p2 = {"session": None, "cancelled": False, "stop_after_start": False}
    earlier2 = {"session": None, "cancelled": False, "stop_after_start": False}
    ok2 = eng2._discard_voice_session(p2, earlier=earlier2, reason="组合键取消")
    p01_checks.append((
        "P0-1 未发布会话 combo_cancel 标记 cancelled + stop_after_start",
        ok2 is False
        and p2["cancelled"] is True and p2["stop_after_start"] is True
        and earlier2["cancelled"] is True and earlier2["stop_after_start"] is True
        and eng2.stopped == [] and eng2._session_cancelled is False,
    ))

    # 3) 过期会话号不误杀新会话
    eng3 = _FakeEngine(current_session_id=9, is_recording=True)
    ok3 = eng3._discard_voice_session({"session": 7, "cancelled": False, "stop_after_start": False}, reason="组合键取消")
    p01_checks.append((
        "P0-1 过期会话号不误杀当前录音",
        ok3 is False and eng3._session_cancelled is False and eng3.stopped == [],
    ))

    # 4) 源码核验：dispatch_flags_changed 中 combo_cancel 走 _discard_voice_session，不与 hold_commit 混用 stop_recording
    idx_cc = src_text.index("if action == 'combo_cancel':")
    idx_hc = src_text.index("elif action == 'hold_commit':", idx_cc)
    cc_block = src_text[idx_cc:idx_hc]
    p01_checks.append((
        "P0-1 源码 combo_cancel 调用 _discard_voice_session 且置 stop_after_start",
        "_discard_voice_session" in cc_block
        and "stop_after_start" in cc_block
        and "if action in ('hold_commit', 'free_talk_stop'):" in src_text,
    ))

    for name, ok in p01_checks:
        print(f"{'PASS' if ok else 'FAIL'}  {name}")
        if not ok:
            failures.append(name)

    print()
    if failures:
        print(f"HOTKEY_POLICY_FAIL 失败 {len(failures)} 项: {failures}")
        return 1
    print(f"HOTKEY_POLICY_OK 全部 {len(CASES) + len(p01_checks)} 项通过（HOLD={HOLD}s, TAP_WINDOW={WINDOW}s）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
