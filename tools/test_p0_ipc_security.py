#!/usr/bin/env python3
"""P0-7 IPC socket 权限、同用户校验、随机 Token 鉴权与连接上限 —— 真实 Swift+Python 行为回归。"""
import json
import os
import pathlib
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "source-python"))

from ipc.lingdong_ipc_client import LingdongIPCClient, _default_ipc_paths  # noqa: E402


HARNESS_SWIFT = r"""
import Foundation
import Cocoa

var lastKnownUserApp: NSRunningApplication? = nil

func wakeAndBindFrontmostApp(force: Bool) {}
func enableAndSelectLingdongIME(forceBounce: Bool) {}

final class RimeEngine {
    static let shared = RimeEngine()
    func clear() {}
}

final class LingdongInputController {
    static var isVoiceSessionActive = false
    static func hideCandidatesWindow() {}
    static func armVoiceWatchdog() {}
    static func disarmVoiceWatchdog() {}
    static func scheduleVoiceCaretRefresh(delays: [Double], forBundle: String) {}
    static func bestController(forBundle: String) -> LingdongInputController? { return sharedStub }
    static func isIgnoredBundle(_ bundleId: String) -> Bool { return false }
    static let sharedStub = LingdongInputController()

    func commitFinalText(_ text: String) -> Bool {
        print("COMMIT_TEXT:" + text)
        fflush(stdout)
        return true
    }
    func updateMarkedText(_ text: String) {}
    func refreshCaretRectForVoice() {}
    func cancelComposition() {}
}

guard CommandLine.arguments.count >= 3 else { exit(2) }
let sockPath = CommandLine.arguments[1]
let tokPath = CommandLine.arguments[2]
let bridge = IPCBridge(socketPath: sockPath, tokenPath: tokPath, authTimeout: 0.45)
bridge.start()
print("READY")
fflush(stdout)

DispatchQueue.global().async {
    while let line = readLine() {
        if line == "BROADCAST" {
            DispatchQueue.main.async {
                bridge.broadcastKeyDown(keyCode: 53, flags: 0)
            }
        } else if line == "RESTART" {
            bridge.stop()
            bridge.start()
            print("RESTARTED")
            fflush(stdout)
        } else if line == "QUIT" {
            bridge.stop()
            exit(0)
        }
    }
}

RunLoop.main.run()
"""


def _compile_harness(td: str) -> str:
    main_swift = os.path.join(td, "main.swift")
    bin_path = os.path.join(td, "ipc_harness")
    with open(main_swift, "w", encoding="utf-8") as f:
        f.write(HARNESS_SWIFT)
    subprocess.run(
        [
            "xcrun", "swiftc", "-O",
            "-framework", "Cocoa",
            "-framework", "Security",
            "-o", bin_path,
            str(ROOT / "source-swift" / "IPCBridge.swift"),
            main_swift,
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    return bin_path


def _wait_line(proc, prefix, timeout=3.0):
    deadline = time.monotonic() + timeout
    out = []
    while time.monotonic() < deadline:
        line = proc.stdout.readline()
        if not line:
            break
        line = line.strip()
        out.append(line)
        if line.startswith(prefix):
            return line
    raise AssertionError(f"timeout waiting for {prefix}, got {out}")


def test_real_swift_ipc_auth_permissions_and_isolation():
    with tempfile.TemporaryDirectory(prefix="ld-sec-") as td:
        bin_path = _compile_harness(td)
        run_dir = os.path.join(td, "run")
        sock_path = os.path.join(run_dir, "ime.sock")
        tok_path = os.path.join(run_dir, "ipc.token")

        proc = subprocess.Popen(
            [bin_path, sock_path, tok_path],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            _wait_line(proc, "READY")

            # 1) 目录 0700、socket 0600、token 0600 且为 64 位 hex
            assert stat.S_IMODE(os.lstat(run_dir).st_mode) == 0o700
            assert stat.S_IMODE(os.lstat(sock_path).st_mode) == 0o600
            assert stat.S_IMODE(os.lstat(tok_path).st_mode) == 0o600
            tok1 = pathlib.Path(tok_path).read_text(encoding="utf-8").strip()
            assert len(tok1) == 64 and all(c in "0123456789abcdef" for c in tok1)

            # 2) 未鉴权连接：发命令被拒并立即断开
            bad = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            bad.settimeout(1.5)
            bad.connect(sock_path)
            bad.sendall(b'{"cmd":"commit_text","text":"evil","token":"x"}\n')
            assert bad.recv(1024) == b"", "未鉴权发送命令必须立即断开"
            bad.close()

            # 3) 错误 token 鉴权失败立即断开
            wrong = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            wrong.settimeout(1.5)
            wrong.connect(sock_path)
            wrong.sendall(b'{"cmd":"auth","token":"deadbeef"}\n')
            assert wrong.recv(1024) == b"", "错误 token 必须断开"
            wrong.close()

            # 4) 合法客户端连接鉴权 + 另一条静默未鉴权连接屏蔽按键广播并超时断开
            events = []
            ev_ready = threading.Event()

            def on_ev(msg):
                events.append(msg)
                ev_ready.set()

            cli = LingdongIPCClient(socket_path=sock_path, token_path=tok_path, event_callback=on_ev)
            assert cli.connect() is True, "合法客户端鉴权连接失败"

            silent = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            silent.settimeout(1.5)
            silent.connect(sock_path)

            # 触发广播：已鉴权 cli 必须收到，未鉴权 silent 绝不能收到
            proc.stdin.write("BROADCAST\n")
            proc.stdin.flush()
            assert ev_ready.wait(timeout=1.5), "已鉴权客户端未收到按键广播"
            assert events[0].get("event") == "key_down" and events[0].get("keycode") == 53

            # silent 应在 authTimeout (0.45s) 后被关闭，且未收到广播 JSON
            data = b""
            for _ in range(10):
                try:
                    chunk = silent.recv(1024)
                    if not chunk:
                        break
                    data += chunk
                except socket.timeout:
                    break
            assert data == b"", f"未鉴权连接收到了广播或响应: {data!r}"
            silent.close()

            # 已鉴权客户端 commit_text 成功
            ok, status = cli.commit_text_result("安全上屏", timeout=1.0)
            assert ok is True and status == "ok", (ok, status)
            _wait_line(proc, "COMMIT_TEXT:安全上屏")

            # 5) 并发连接上限 4（cli 已占 1 个，再开 3 个占位，第 5 个必须被拒）
            holders = []
            for _ in range(3):
                h = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                h.settimeout(1.5)
                h.connect(sock_path)
                h.sendall((json.dumps({"cmd": "auth", "token": tok1}) + "\n").encode("utf-8"))
                assert b'"ok"' in h.recv(1024)
                holders.append(h)

            overflow = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            overflow.settimeout(1.5)
            overflow.connect(sock_path)
            assert overflow.recv(1024) == b"", "超过 maxClients=4 的第 5 个连接必须被拒绝"
            overflow.close()
            for h in holders:
                h.close()

            # 6) Swift 重启轮换 token 后，客户端自动重读新 token 并恢复连接
            proc.stdin.write("RESTART\n")
            proc.stdin.flush()
            _wait_line(proc, "RESTARTED")
            tok2 = pathlib.Path(tok_path).read_text(encoding="utf-8").strip()
            assert tok2 != tok1 and len(tok2) == 64

            reconnected = False
            for _ in range(25):
                ok, status = cli.commit_text_result("重启恢复", timeout=0.6)
                if ok and status == "ok":
                    reconnected = True
                    break
                time.sleep(0.1)
            assert reconnected, f"Swift 重启更换 token 后未能重连成功 (last={cli.last_commit_status})"

            cli._running = False
            cli.close()
            proc.stdin.write("QUIT\n")
            proc.stdin.flush()
            proc.wait(timeout=3.0)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=2.0)


def test_python_client_rejects_symlink_socket_and_token():
    with tempfile.TemporaryDirectory(prefix="ld-sym-") as td:
        real_file = os.path.join(td, "real.txt")
        pathlib.Path(real_file).write_text("abc", encoding="utf-8")
        sym_tok = os.path.join(td, "tok.link")
        os.symlink(real_file, sym_tok)
        sock_path = os.path.join(td, "ime.sock")
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        srv.bind(sock_path)
        srv.listen(1)
        try:
            cli = LingdongIPCClient(socket_path=sock_path, token_path=sym_tok)
            try:
                assert cli.connect() is False, "必须拒绝符号链接 token 文件"
            finally:
                cli._running = False
                cli.close()
        finally:
            srv.close()

        # symlink socket 同样拒绝
        sym_sock = os.path.join(td, "sock.link")
        os.symlink(real_file, sym_sock)
        cli2 = LingdongIPCClient(socket_path=sym_sock, token_path=None)
        try:
            assert cli2.connect() is False, "必须拒绝符号链接 socket"
        finally:
            cli2._running = False
            cli2.close()


def test_long_home_path_falls_back_to_tmpdir_and_source_invariants():
    old_home = os.environ.get("HOME")
    try:
        os.environ["HOME"] = "/Users/" + ("a" * 80)
        sock_p, tok_p = _default_ipc_paths()
        assert len(sock_p.encode("utf-8")) < 100, f"回退路径仍过长: {sock_p}"
        assert f"lingdong-ime-{os.getuid()}" in sock_p and tok_p.endswith("ipc.token")
    finally:
        if old_home is not None:
            os.environ["HOME"] = old_home

    swift = (ROOT / "source-swift" / "IPCBridge.swift").read_text(encoding="utf-8")
    assert "0o777" not in swift, "禁止再把 socket 设为 0777"
    assert "getpeereid(" in swift, "必须校验 peer UID"
    assert "SecRandomCopyBytes" in swift, "必须使用加密随机 token"
    assert "0o600" in swift and "0o700" in swift


if __name__ == "__main__":
    test_real_swift_ipc_auth_permissions_and_isolation()
    test_python_client_rejects_symlink_socket_and_token()
    test_long_home_path_falls_back_to_tmpdir_and_source_invariants()
    print("P0_IPC_SECURITY_OK 全部 3 项通过")
