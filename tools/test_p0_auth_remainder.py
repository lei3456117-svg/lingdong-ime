#!/usr/bin/env python3
"""P0 鉴权成功后，同一包里的后续按键事件不得丢失。"""
import json
import os
import pathlib
import socket
import sys
import tempfile
import threading
import time

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "source-python"))

from ipc.lingdong_ipc_client import LingdongIPCClient  # noqa: E402


def test_auth_ok_and_keydown_in_same_packet_are_delivered():
    with tempfile.TemporaryDirectory(prefix="ld-auth-rem-") as td:
        sock_path = os.path.join(td, "ime.sock")
        tok_path = os.path.join(td, "ipc.token")
        pathlib.Path(tok_path).write_text("a" * 64, encoding="utf-8")
        os.chmod(tok_path, 0o600)

        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        srv.bind(sock_path)
        os.chmod(sock_path, 0o600)
        srv.listen(1)
        srv.settimeout(2.0)

        events = []
        got_event = threading.Event()

        def on_ev(msg):
            events.append(msg)
            got_event.set()

        def server():
            conn, _ = srv.accept()
            try:
                buf = b""
                conn.settimeout(2.0)
                while b"\n" not in buf:
                    chunk = conn.recv(4096)
                    if not chunk:
                        return
                    buf += chunk
                req = json.loads(buf.split(b"\n", 1)[0].decode("utf-8"))
                assert req.get("cmd") == "auth"
                # 鉴权成功回执与 Esc 按键事件故意塞进同一次 send
                payload = (
                    json.dumps({"status": "ok"}, ensure_ascii=False)
                    + "\n"
                    + json.dumps({"event": "key_down", "keycode": 53, "flags": 0}, ensure_ascii=False)
                    + "\n"
                ).encode("utf-8")
                conn.sendall(payload)
                time.sleep(0.8)
            finally:
                conn.close()

        t = threading.Thread(target=server, daemon=True)
        t.start()
        cli = LingdongIPCClient(socket_path=sock_path, token_path=tok_path, event_callback=on_ev)
        try:
            assert cli.connect() is True, "鉴权应该成功"
            assert got_event.wait(timeout=1.5), f"同包按键事件丢失, events={events!r}"
            assert events[0].get("event") == "key_down" and events[0].get("keycode") == 53, events
        finally:
            cli._running = False
            cli.close()
            srv.close()
            t.join(timeout=1.0)


if __name__ == "__main__":
    test_auth_ok_and_keydown_in_same_packet_are_delivered()
    print("P0_AUTH_REMAINDER_OK")
