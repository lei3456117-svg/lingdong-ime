#!/usr/bin/env python3
"""P0-3 commit 超时（结果未知）保护与 socket 超时 —— 离线行为单测。"""
import ast
import json
import pathlib
import queue
import socket
import sys
import threading
import time

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "source-python"))

from ipc.lingdong_ipc_client import LingdongIPCClient  # noqa: E402


def _make_pair_client():
    a, b = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
    cli = LingdongIPCClient.__new__(LingdongIPCClient)
    cli._sock = a
    cli._send_lock = threading.Lock()
    cli._resp_queue = queue.Queue()
    cli.event_callback = None
    cli._running = True
    cli.socket_path = "/tmp/nonexistent_test.sock"
    return cli, a, b


def _read_json_line(sock, timeout=1.0):
    sock.settimeout(timeout)
    buf = b""
    while b"\n" not in buf:
        chunk = sock.recv(4096)
        if not chunk:
            return None
        buf += chunk
    line, _ = buf.split(b"\n", 1)
    return json.loads(line.decode("utf-8"))


def test_timeout_queries_swift_and_recovers_committed_ok():
    """主等待超时后，Swift 实际已上屏并在 query_commit_status 返回 ok → 判成功，不触发兜底。"""
    cli, a, b = _make_pair_client()
    try:
        def server():
            req1 = _read_json_line(b, timeout=1.0)
            assert req1["cmd"] == "commit_text"
            tok1 = req1["token"]
            # 模拟主 ACK 丢失/极慢，等待客户端发 query_commit_status
            req2 = _read_json_line(b, timeout=1.5)
            assert req2["cmd"] == "query_commit_status"
            assert req2["query_token"] == tok1
            cli._resp_queue.put({"status": "ok", "token": req2["token"]})

        t = threading.Thread(target=server, daemon=True)
        t.start()
        ok, status = cli.commit_text_result("你好世界", timeout=0.08, late_wait=0.2)
        t.join(timeout=1.0)
        assert ok is True and status == "ok", (ok, status)
    finally:
        a.close()
        b.close()


def test_timeout_in_progress_then_late_ack_succeeds():
    """Swift 查证回复 in_progress 后在 late_wait 内迟到回执 ok → 判成功，不重复上屏。"""
    cli, a, b = _make_pair_client()
    try:
        def server():
            req1 = _read_json_line(b, timeout=1.0)
            tok1 = req1["token"]
            req2 = _read_json_line(b, timeout=1.5)
            assert req2["cmd"] == "query_commit_status"
            cli._resp_queue.put({"status": "in_progress", "token": req2["token"]})
            time.sleep(0.05)
            cli._resp_queue.put({"status": "ok", "token": tok1})

        t = threading.Thread(target=server, daemon=True)
        t.start()
        ok, status = cli.commit_text_result("延迟成功", timeout=0.08, late_wait=0.35)
        t.join(timeout=1.0)
        assert ok is True and status == "ok", (ok, status)
    finally:
        a.close()
        b.close()


def test_dead_peer_returns_timeout_and_never_triggers_fallback_nor_holds_lock():
    """对端无响应 → 返回 timeout；_sync_live_typing 不调用 AX/粘贴兜底，且等待期不持有 typing_lock。"""
    src = (ROOT / "source-python" / "app_native_d.py").read_text(encoding="utf-8")
    tree = ast.parse(src)
    sync_fn = None
    for node in tree.body:
        if isinstance(node, ast.ClassDef) and node.name == "ASRDesktopEngine":
            for sub in node.body:
                if isinstance(sub, ast.FunctionDef) and sub.name == "_sync_live_typing":
                    sync_fn = sub
                    break
    assert sync_fn is not None
    mod = ast.Module(body=[sync_fn], type_ignores=[])
    ast.fix_missing_locations(mod)
    ns = {"time": time}
    exec(compile(mod, str(ROOT / "source-python" / "app_native_d.py"), "exec"), ns)
    sync_method = ns["_sync_live_typing"]

    lock_was_free_during_ipc = []

    class SlowTimeoutIME:
        def __init__(self, lock):
            self._lock = lock
        def commit_text_result(self, text, timeout=2.2, session_id=None, target_bundle=""):
            # 关键断言：等待 IPC ACK 期间 typing_lock 必须已释放（非阻塞可拿）
            acquired = self._lock.acquire(blocking=False)
            lock_was_free_during_ipc.append(acquired)
            if acquired:
                self._lock.release()
            return False, "timeout"

    class SpyInjector:
        def __init__(self):
            self.ax_calls = 0
            self.paste_calls = 0
        def is_available(self):
            return True
        def insert_text(self, text, focus_anchor=None):
            self.ax_calls += 1
            return True
        def insert_text_via_paste(self, text, focus_anchor=None):
            self.paste_calls += 1
            return True

    class FakeEng:
        def __init__(self, ime, injector):
            self.typing_lock = threading.Lock()  # 非重入锁：若持锁进 IPC，acquire(False) 立马为 False
            self.current_session_id = 11
            self._is_secure_session = False
            self._session_cancelled = False
            self._seg_frozen_by_cmd_a = False
            self._confirm_delete_dialog_open = False
            self._voiceprint_session = None
            self._session_target_bundle = "com.app.demo"
            self._session_focus_anchor = None
            self.ime_client = ime
            self.platform_injector = injector
            self.typed_in_seg = ""
            self.tips = []
        def _check_commit_target_valid(self, session_id=None):
            return True, "ok"
        def safe_eval_js(self, js):
            self.tips.append(js)

    inj = SpyInjector()
    eng = FakeEng(None, inj)
    eng.ime_client = SlowTimeoutIME(eng.typing_lock)
    sync_method(eng, "不要重复粘贴", is_final=True, is_session_end=True, already_cleaned=True, session_id=11)

    assert lock_was_free_during_ipc == [True], f"等待 IPC 时不应持有 typing_lock: {lock_was_free_during_ipc}"
    assert inj.ax_calls == 0 and inj.paste_calls == 0, f"timeout 结果未知时禁止兜底注入: ax={inj.ax_calls}, paste={inj.paste_calls}"
    assert eng.typed_in_seg == "", "timeout 未确认上屏，不应标为已提交"

    # 对照：明确 no_focus 时允许兜底
    class NoFocusIME:
        def commit_text_result(self, text, timeout=2.2, session_id=None, target_bundle=""):
            return False, "no_focus"

    inj2 = SpyInjector()
    eng2 = FakeEng(NoFocusIME(), inj2)
    sync_method(eng2, "明确未聚焦允许兜底", is_final=True, is_session_end=True, already_cleaned=True, session_id=11)
    assert inj2.ax_calls == 1 and eng2.typed_in_seg == "明确未聚焦允许兜底", (inj2.ax_calls, eng2.typed_in_seg)


def test_swift_and_client_have_status_query_and_socket_timeouts():
    swift = (ROOT / "source-swift" / "IPCBridge.swift").read_text(encoding="utf-8")
    assert 'if cmd == "query_commit_status"' in swift
    assert "commitTokenStates" in swift
    cli_src = (ROOT / "source-python" / "ipc" / "lingdong_ipc_client.py").read_text(encoding="utf-8")
    assert "SO_SNDTIMEO" in cli_src and "CONNECT_TIMEOUT" in cli_src


if __name__ == "__main__":
    test_timeout_queries_swift_and_recovers_committed_ok()
    test_timeout_in_progress_then_late_ack_succeeds()
    test_dead_peer_returns_timeout_and_never_triggers_fallback_nor_holds_lock()
    test_swift_and_client_have_status_query_and_socket_timeouts()
    print("P0_COMMIT_TIMEOUT_OK 全部 4 项通过")
