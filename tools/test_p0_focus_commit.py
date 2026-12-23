#!/usr/bin/env python3
"""P0-2 定稿前核对焦点锚点与会话 —— 离线行为单测。"""
import ast
import json
import os
import pathlib
import queue
import socket
import sys
import threading

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "source-python"))


def test_ipc_client_sends_session_and_target_bundle_and_records_mismatch():
    from ipc.lingdong_ipc_client import LingdongIPCClient

    a, b = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        cli = LingdongIPCClient.__new__(LingdongIPCClient)
        cli._sock = a
        cli._send_lock = threading.Lock()
        cli._resp_queue = queue.Queue()

        def server():
            raw = b.recv(4096).decode("utf-8").strip()
            req = json.loads(raw)
            assert req["cmd"] == "commit_text"
            assert req["session_id"] == 42
            assert req["target_bundle"] == "com.tencent.xinWeChat"
            cli._resp_queue.put({"status": "focus_mismatch", "token": req["token"]})

        t = threading.Thread(target=server, daemon=True)
        t.start()
        ok = cli.commit_text("测试文本", timeout=1.0, session_id=42, target_bundle="com.tencent.xinWeChat")
        t.join(timeout=1.0)
        assert ok is False, "focus_mismatch 不应返回 True"
        assert cli.last_commit_status == "focus_mismatch", cli.last_commit_status
    finally:
        a.close()
        b.close()


def test_check_commit_target_valid_forces_refresh_and_blocks_mismatch():
    src = (ROOT / "source-python" / "app_native_d.py").read_text(encoding="utf-8")
    tree = ast.parse(src)
    fn_node = None
    for node in tree.body:
        if isinstance(node, ast.ClassDef) and node.name == "ASRDesktopEngine":
            for sub in node.body:
                if isinstance(sub, ast.FunctionDef) and sub.name == "_check_commit_target_valid":
                    fn_node = sub
                    break
    assert fn_node is not None, "缺少 _check_commit_target_valid"
    mod = ast.Module(body=[fn_node], type_ignores=[])
    ast.fix_missing_locations(mod)
    ns = {}
    exec(compile(mod, str(ROOT / "source-python" / "app_native_d.py"), "exec"), ns)
    check_fn = ns["_check_commit_target_valid"]

    class FakeInjector:
        def __init__(self, secure=False, anchor_ok=True):
            self.secure = secure
            self.anchor_ok = anchor_ok
            self.force_refresh_seen = []

        def is_available(self):
            return True

        def get_focused_context(self, max_chars=1, force_refresh=False):
            self.force_refresh_seen.append(force_refresh)
            return {"is_secure": self.secure}

        def is_focus_anchor_matched(self, anchor):
            return self.anchor_ok

    class FakeEng:
        def __init__(self, injector, anchor, target_bundle, live_bundle):
            self.platform_injector = injector
            self._session_focus_anchor = anchor
            self._session_target_bundle = target_bundle
            self._live_bundle = live_bundle

        def _capture_frontmost_bundle(self):
            return self._live_bundle

    # 1) 密码框必须 force_refresh=True 且拦下
    inj1 = FakeInjector(secure=True, anchor_ok=True)
    e1 = FakeEng(inj1, {"pid": 100}, "com.app.a", "com.app.a")
    assert check_fn(e1, session_id=1) == (False, "secure_field")
    assert inj1.force_refresh_seen == [True], "安全复核必须强制刷新绕过 0.8s 缓存"

    # 2) 焦点锚点变化必须判 focus_mismatch
    inj2 = FakeInjector(secure=False, anchor_ok=False)
    e2 = FakeEng(inj2, {"pid": 100}, "com.app.a", "com.app.a")
    assert check_fn(e2, session_id=1) == (False, "focus_mismatch")

    # 3) 前台 bundle 变化必须判 focus_mismatch
    inj3 = FakeInjector(secure=False, anchor_ok=True)
    e3 = FakeEng(inj3, None, "com.app.a", "com.app.b")
    assert check_fn(e3, session_id=1) == (False, "focus_mismatch")

    # 4) 同窗同控件非密码框放行
    inj4 = FakeInjector(secure=False, anchor_ok=True)
    e4 = FakeEng(inj4, {"pid": 100}, "com.app.a", "com.app.a")
    assert check_fn(e4, session_id=1) == (True, "ok")

    # 5) 读焦点抛错必须拦住，不能放行
    class BoomInjector(FakeInjector):
        def get_focused_context(self, max_chars=1, force_refresh=False):
            self.force_refresh_seen.append(force_refresh)
            raise RuntimeError("ax failed")

    inj5 = BoomInjector()
    e5 = FakeEng(inj5, {"pid": 100}, "com.app.a", "com.app.a")
    ok5, reason5 = check_fn(e5, session_id=1)
    assert ok5 is False, "焦点读取抛错时不得放行"
    assert reason5 in ("secure_field", "focus_mismatch", "focus_unreadable")

    # 6) 读焦点返回空必须拦住
    class EmptyInjector(FakeInjector):
        def get_focused_context(self, max_chars=1, force_refresh=False):
            self.force_refresh_seen.append(force_refresh)
            return None

    inj6 = EmptyInjector()
    e6 = FakeEng(inj6, {"pid": 100}, "com.app.a", "com.app.a")
    ok6, reason6 = check_fn(e6, session_id=1)
    assert ok6 is False, "焦点上下文为空时不得放行"
    assert reason6 in ("secure_field", "focus_mismatch", "focus_unreadable")


def test_macos_get_focused_context_accepts_force_refresh_and_anchor_guard():
    src = (ROOT / "source-python" / "platform_adapter" / "macos.py").read_text(encoding="utf-8")
    assert "def get_focused_context(self, max_chars: int = 120, force_refresh: bool = False)" in src
    assert "self._get_focused_element(force_refresh=force_refresh)" in src
    assert "if focus_anchor is not None and not self.is_focus_anchor_matched(focus_anchor):" in src


def test_sync_live_typing_rechecks_focus_before_commit_text():
    src = (ROOT / "source-python" / "app_native_d.py").read_text(encoding="utf-8")
    tree = ast.parse(src)
    fn_node = None
    for node in tree.body:
        if isinstance(node, ast.ClassDef) and node.name == "ASRDesktopEngine":
            for sub in node.body:
                if isinstance(sub, ast.FunctionDef) and sub.name == "_sync_live_typing":
                    fn_node = sub
                    break
    assert fn_node is not None, "缺少 _sync_live_typing"
    body = ast.get_source_segment(src, fn_node) or ""
    commit_at = body.find("commit_text_result")
    assert commit_at > 0, "_sync_live_typing 缺少 commit_text_result"
    before = body[:commit_at]
    assert "_check_commit_target_valid" in before, "发送 commit_text 前必须再核对焦点和密码框"


def test_swift_commit_rechecks_target_bundle_on_every_retry():
    swift = (ROOT / "source-swift" / "IPCBridge.swift").read_text(encoding="utf-8")
    assert 'json["target_bundle"]' in swift
    idx = swift.index("private func commitWithRebind(")
    body = swift[idx:]
    assert body.count("currentFrontUserBundle()") >= 2, "commitWithRebind 重试前后都必须重核当前前台应用"
    assert body.count("focus_mismatch") >= 2, "前台切换必须立刻返回 focus_mismatch"


if __name__ == "__main__":
    test_ipc_client_sends_session_and_target_bundle_and_records_mismatch()
    test_check_commit_target_valid_forces_refresh_and_blocks_mismatch()
    test_macos_get_focused_context_accepts_force_refresh_and_anchor_guard()
    test_sync_live_typing_rechecks_focus_before_commit_text()
    test_swift_commit_rechecks_target_bundle_on_every_retry()
    print("P0_FOCUS_COMMIT_OK 全部 6 项通过")
