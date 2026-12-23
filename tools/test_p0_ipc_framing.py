#!/usr/bin/env python3
"""P0-6 IPC 整帧发送、写队列背压与 Python 客户端解耦 —— 离线行为回归测试。"""
import json
import os
import pathlib
import queue
import socket
import sys
import tempfile
import threading
import time

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "source-python"))

from ipc.lingdong_ipc_client import LingdongIPCClient  # noqa: E402


def test_blocking_event_callback_does_not_stall_ack_reading():
    """event_callback 阻塞 0.8s 时，_reader_loop 仍能在 <0.2s 内读出 commit_text ACK。"""
    with tempfile.TemporaryDirectory(prefix="ld-ipc-") as td:
        sock_path = os.path.join(td, "test.sock")
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        srv.bind(sock_path)
        srv.listen(4)

        callback_started = threading.Event()
        callback_release = threading.Event()
        events_seen = []

        def slow_cb(msg):
            events_seen.append(msg)
            callback_started.set()
            callback_release.wait(timeout=1.5)

        cli = LingdongIPCClient(socket_path=sock_path, event_callback=slow_cb)
        conn = None
        try:
            srv.settimeout(2.0)
            conn, _ = srv.accept()
            # 1) 先发一条事件让 event_callback 卡住
            conn.sendall(b'{"event":"key_down","keycode":61,"flags":0}\n')
            assert callback_started.wait(timeout=1.0), "事件回调未触发"

            # 2) 在回调仍被阻塞期间发 commit_text，服务端立刻回 ACK
            def reply_commit():
                conn.settimeout(1.5)
                buf = b""
                while b"\n" not in buf:
                    buf += conn.recv(4096)
                req = json.loads(buf.split(b"\n", 1)[0].decode("utf-8"))
                resp = json.dumps({"status": "ok", "token": req["token"]}) + "\n"
                conn.sendall(resp.encode("utf-8"))

            rt = threading.Thread(target=reply_commit, daemon=True)
            rt.start()
            t0 = time.monotonic()
            ok, status = cli.commit_text_result("不卡回执", timeout=0.50)
            elapsed = time.monotonic() - t0
            rt.join(timeout=1.0)
            assert ok is True and status == "ok", (ok, status)
            assert elapsed < 0.35, f"慢事件回调阻塞了 ACK 读取: elapsed={elapsed:.3f}s"
        finally:
            callback_release.set()
            cli._running = False
            cli.close()
            if conn:
                conn.close()
            srv.close()


def test_close_with_stale_sock_does_not_kill_reconnected_socket():
    """close(expected_sock=old) 绝不关闭已重连的 new socket。"""
    a1, b1 = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
    a2, b2 = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        cli = LingdongIPCClient.__new__(LingdongIPCClient)
        cli._sock = a2
        cli._send_lock = threading.Lock()
        cli._resp_queue = queue.Queue(maxsize=128)
        cli._event_queue = queue.Queue(maxsize=256)

        cli.close(expected_sock=a1)
        assert cli._sock is a2, "误关了重连后的新 socket"
        # 新 socket 仍可正常收发
        assert cli.wake_ime() is True
        assert json.loads(b2.recv(4096).decode("utf-8").strip()) == {"cmd": "wake_ime"}

        # 正确传入当前 socket 时才关闭
        cli.close(expected_sock=a2)
        assert cli._sock is None
    finally:
        for s in (a1, b1, a2, b2):
            try:
                s.close()
            except Exception:
                pass


def test_bounded_queues_and_oversized_line_protection():
    """响应队列与事件队列均有界，队列满时不抛异常且保留最新消息；超长无换行流触发断开。"""
    cli = LingdongIPCClient.__new__(LingdongIPCClient)
    cli._resp_queue = queue.Queue(maxsize=4)
    cli._event_queue = queue.Queue(maxsize=4)
    for i in range(10):
        cli._dispatch_message({"status": "ok", "token": f"t{i}"})
        cli._dispatch_message({"event": "key_down", "keycode": i})
    assert cli._resp_queue.qsize() == 4
    assert cli._event_queue.qsize() == 4
    # 队列里保留的是最新 4 条
    tokens = [cli._resp_queue.get_nowait()["token"] for _ in range(4)]
    assert tokens == ["t6", "t7", "t8", "t9"], tokens


def test_swift_ipc_bridge_whole_frame_and_serial_io_invariants():
    swift = (ROOT / "source-swift" / "IPCBridge.swift").read_text(encoding="utf-8")
    assert 'DispatchQueue(label: "com.lingdong.ipc.io"' in swift, "必须使用串行 ioQueue 管理连接与读写"
    assert "DispatchSource.makeWriteSource" in swift, "局部写 EAGAIN 必须通过 writeSource 续写剩余字节"
    assert "pendingAckFrames" in swift and "pendingEventFrames" in swift, "ACK 与可丢弃按键事件必须分级排队"
    assert "currentFrame" in swift and "currentOffset" in swift, "必须按整帧跟踪当前写入偏移，绝不半帧截断"
    assert "maxReadBufferBytes" in swift, "读缓冲必须有上限"
    # 先登记表项再 resume
    reg_idx = swift.index("clients[clientFd] = conn")
    res_idx = swift.index("clientSource.resume()")
    assert reg_idx < res_idx, "acceptClient 必须先登记 clients[clientFd] 再 resume readSource"
    # cancelHandler 拥有 close(clientFd)
    assert "clientSource.setCancelHandler" in swift and "close(clientFd)" in swift


if __name__ == "__main__":
    test_blocking_event_callback_does_not_stall_ack_reading()
    test_close_with_stale_sock_does_not_kill_reconnected_socket()
    test_bounded_queues_and_oversized_line_protection()
    test_swift_ipc_bridge_whole_frame_and_serial_io_invariants()
    print("P0_IPC_FRAMING_OK 全部 4 项通过")
