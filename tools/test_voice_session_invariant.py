#!/usr/bin/env python3
"""验证语音态不变量（防止重启/异常退出/麦未就绪把键盘锁死在英文直通）"""
import ast
import json
import pathlib
import socket
import threading

ROOT = pathlib.Path(__file__).resolve().parents[1]
SRC_PY = ROOT / "source-python"
SRC_SWIFT = ROOT / "source-swift"


def test_ipc_wake_ime_payload():
    import sys
    sys.path.insert(0, str(SRC_PY))
    from ipc.lingdong_ipc_client import LingdongIPCClient

    a, b = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        cli = LingdongIPCClient.__new__(LingdongIPCClient)
        cli._sock = a
        cli._send_lock = threading.Lock()
        assert cli.wake_ime() is True
        data = b.recv(4096).decode("utf-8").strip()
        assert json.loads(data) == {"cmd": "wake_ime"}, f"unexpected payload: {data}"
    finally:
        a.close()
        b.close()


def test_startup_uses_wake_ime_not_prepare_session():
    src = (SRC_PY / "app_native_d.py").read_text(encoding="utf-8")
    tree = ast.parse(src)
    # Find main() -> on_window_start() -> init_on_main_thread()
    startup_calls = []
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name == "init_on_main_thread":
            for sub in ast.walk(node):
                if isinstance(sub, ast.Call) and isinstance(sub.func, ast.Attribute):
                    if sub.func.attr in ("prepare_session", "wake_ime"):
                        startup_calls.append(sub.func.attr)
    assert startup_calls == ["wake_ime"], f"startup calls mismatch: {startup_calls}"


def test_not_capture_ready_cancels_ime_session():
    src = (SRC_PY / "app_native_d.py").read_text(encoding="utf-8")
    idx = src.index("if not capture_ready:")
    block = src[idx:idx + 350]
    assert "self.ime_client.cancel()" in block, "not capture_ready branch must cancel ime_client"


def test_swift_ipc_bridge_invariants():
    swift = (SRC_SWIFT / "IPCBridge.swift").read_text(encoding="utf-8")
    assert "if cmd == \"wake_ime\"" in swift
    wi_idx = swift.index("if cmd == \"wake_ime\"")
    wi_block = swift[wi_idx:wi_idx + 350]
    assert "LingdongInputController.isVoiceSessionActive = false" in wi_block
    disc_idx = swift.index("if readBytes <= 0")
    disc_block = swift[disc_idx:disc_idx + 600]
    assert "LingdongInputController.isVoiceSessionActive = false" in disc_block


if __name__ == "__main__":
    test_ipc_wake_ime_payload()
    test_startup_uses_wake_ime_not_prepare_session()
    test_not_capture_ready_cancels_ime_session()
    test_swift_ipc_bridge_invariants()
    print("VOICE_SESSION_INVARIANT_OK 全部 4 项通过")
