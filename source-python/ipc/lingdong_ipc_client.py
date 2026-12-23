#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
灵动原生输入法 Unix Socket IPC 客户端
负责向 LingdongInputMethod 原生 App 发送 marked_text (草稿下划线) 与 commit_text (定稿上屏)
"""

import json
import os
import queue
import socket
import stat
import struct
import subprocess
import sys
import tempfile
import threading
import time
import uuid


def _default_ipc_paths():
    run_dir = os.path.expanduser("~/Library/Application Support/LingdongIME/run")
    sock_path = os.path.join(run_dir, "ime.sock")
    if len(sock_path.encode("utf-8")) < 100:
        return sock_path, os.path.join(run_dir, "ipc.token")
    tmp_base = os.path.normpath(os.environ.get("TMPDIR") or tempfile.gettempdir())
    fallback_dir = os.path.join(tmp_base, f"lingdong-ime-{os.getuid()}")
    return os.path.join(fallback_dir, "ime.sock"), os.path.join(fallback_dir, "ipc.token")


SOCKET_PATH, TOKEN_PATH = _default_ipc_paths()
def _find_select_bin() -> str:
    candidates = []
    if "__file__" in globals() and __file__:
        here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        candidates.append(os.path.join(here, "bin", "select_ime"))
        candidates.append(os.path.join(os.path.dirname(os.path.abspath(__file__)), "bin", "select_ime"))
    res_dir = os.environ.get("LINGDONG_RES_DIR", "")
    if res_dir:
        candidates.append(os.path.join(res_dir, "bin", "select_ime"))
        candidates.append(os.path.join(res_dir, "daemon", "bin", "select_ime"))
    candidates.append(os.path.expanduser("~/Library/Input Methods/LingdongInputMethod.app/Contents/Resources/bin/select_ime"))
    for p in candidates:
        if p and os.path.exists(p):
            return p
    return candidates[0] if candidates else ""


SELECT_BIN = _find_select_bin()


def ensure_lingdong_ime_selected():
    """确保 macOS 当前输入法已切换为灵动原生输入法（耗时约 4ms），并自动记录切换前的输入法"""
    bin_path = SELECT_BIN if (SELECT_BIN and os.path.exists(SELECT_BIN)) else _find_select_bin()
    if bin_path and os.path.exists(bin_path):
        try:
            subprocess.run([bin_path, "select"], capture_output=True, timeout=0.2)
        except Exception:
            pass


def restore_previous_ime():
    """松手定稿后，自动将 macOS 输入法无感切回用户原本的键盘输入法（如微信输入法）"""
    bin_path = SELECT_BIN if (SELECT_BIN and os.path.exists(SELECT_BIN)) else _find_select_bin()
    if bin_path and os.path.exists(bin_path):
        try:
            subprocess.run([bin_path, "restore"], capture_output=True, timeout=0.2)
        except Exception:
            pass


class LingdongIPCClient:
    CONNECT_TIMEOUT = 0.50
    SEND_TIMEOUT = 0.50
    MAX_LINE_BYTES = 1024 * 1024
    MAX_RESP_QUEUE = 128
    MAX_EVENT_QUEUE = 256

    def __init__(self, socket_path: str = None, event_callback=None, token_path: str = None):
        if socket_path is None:
            default_sock, default_tok = _default_ipc_paths()
            self.socket_path = default_sock
            self.token_path = default_tok if token_path is None else token_path
        else:
            self.socket_path = socket_path
            self.token_path = token_path
        self._sock = None
        self._send_lock = threading.Lock()
        self._pending_recv = b""
        self._resp_queue = queue.Queue(maxsize=self.MAX_RESP_QUEUE)
        self._event_queue = queue.Queue(maxsize=self.MAX_EVENT_QUEUE)
        self.event_callback = event_callback
        self._running = True
        self._event_thread = threading.Thread(target=self._event_worker_loop, daemon=True)
        self._event_thread.start()
        self._reader_thread = threading.Thread(target=self._reader_loop, daemon=True)
        self._reader_thread.start()

    def connect(self) -> bool:
        with self._send_lock:
            return self._connect_unlocked()

    def _apply_send_timeout(self, sock):
        try:
            sec = int(self.SEND_TIMEOUT)
            usec = int((self.SEND_TIMEOUT - sec) * 1_000_000)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDTIMEO, struct.pack("ll", sec, usec))
        except Exception:
            pass

    def _read_auth_token(self) -> str:
        tp = getattr(self, "token_path", None)
        if not tp:
            return ""
        try:
            st = os.lstat(tp)
            if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
                return ""
            if st.st_uid != os.getuid():
                return ""
            with open(tp, "r", encoding="utf-8") as f:
                return f.read().strip()
        except Exception:
            return ""

    def _perform_auth_handshake(self, sock) -> bool:
        tp = getattr(self, "token_path", None)
        if not tp:
            return True
        token = self._read_auth_token()
        if not token:
            return False
        frame = (json.dumps({"cmd": "auth", "token": token}, ensure_ascii=False) + "\n").encode("utf-8")
        sock.settimeout(self.CONNECT_TIMEOUT)
        sock.sendall(frame)
        buf = b""
        deadline = time.monotonic() + self.CONNECT_TIMEOUT
        while True:
            remain = deadline - time.monotonic()
            if remain <= 0:
                return False
            sock.settimeout(remain)
            chunk = sock.recv(4096)
            if not chunk:
                return False
            buf += chunk
            if len(buf) > self.MAX_LINE_BYTES and b"\n" not in buf:
                return False
            while b"\n" in buf:
                line_bytes, buf = buf.split(b"\n", 1)
                if len(line_bytes) > self.MAX_LINE_BYTES:
                    continue
                line = line_bytes.decode("utf-8", "ignore").strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line)
                except Exception:
                    continue
                if isinstance(msg, dict) and "status" in msg:
                    ok = msg.get("status") == "ok"
                    if ok:
                        # 同一次 recv 里可能已经带上后续按键事件，交给读线程，不能丢
                        self._pending_recv = buf
                    return ok

    def _connect_unlocked(self) -> bool:
        if self._sock is not None:
            return True
        tp = getattr(self, "token_path", None)
        if tp and not self._read_auth_token():
            return False
        try:
            st = os.lstat(self.socket_path)
            if stat.S_ISLNK(st.st_mode) or not stat.S_ISSOCK(st.st_mode):
                return False
            if st.st_uid != os.getuid():
                return False
        except FileNotFoundError:
            return False
        except Exception:
            return False
        s = None
        try:
            s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            s.settimeout(self.CONNECT_TIMEOUT)
            s.connect(self.socket_path)
            if not self._perform_auth_handshake(s):
                try:
                    s.close()
                except Exception:
                    pass
                return False
            s.settimeout(None)
            self._apply_send_timeout(s)
            self._sock = s
            return True
        except Exception:
            if s is not None:
                try:
                    s.close()
                except Exception:
                    pass
            self._sock = None
            return False

    def close(self, expected_sock=None):
        with self._send_lock:
            self._close_unlocked(expected_sock=expected_sock)

    def _close_unlocked(self, expected_sock=None):
        sock = self._sock
        if sock is None:
            return
        if expected_sock is not None and sock is not expected_sock:
            # 已经被重连成新 socket，绝不误关新连接
            return
        try:
            sock.shutdown(socket.SHUT_RDWR)
        except Exception:
            pass
        try:
            sock.close()
        except Exception:
            pass
        self._sock = None

    @staticmethod
    def _put_bounded(q: queue.Queue, item):
        try:
            q.put_nowait(item)
        except queue.Full:
            try:
                q.get_nowait()
            except Exception:
                pass
            try:
                q.put_nowait(item)
            except Exception:
                pass

    def _event_worker_loop(self):
        """独立事件回调线程：避免慢回调阻塞 _reader_loop 读取 commit_text ACK。"""
        while self._running:
            try:
                msg = self._event_queue.get(timeout=0.5)
            except queue.Empty:
                continue
            cb = self.event_callback
            if cb is not None:
                try:
                    cb(msg)
                except Exception:
                    pass

    def _dispatch_message(self, msg: dict):
        if "event" in msg:
            eq = getattr(self, "_event_queue", None)
            if eq is not None:
                self._put_bounded(eq, msg)
            else:
                cb = getattr(self, "event_callback", None)
                if cb is not None:
                    try:
                        cb(msg)
                    except Exception:
                        pass
        elif "status" in msg:
            self._put_bounded(self._resp_queue, msg)

    def _take_pending_recv(self) -> bytes:
        pending = getattr(self, "_pending_recv", b"") or b""
        self._pending_recv = b""
        return pending

    def _dispatch_buffered_lines(self, buf: bytes) -> bytes:
        while b"\n" in buf:
            line_bytes, buf = buf.split(b"\n", 1)
            if len(line_bytes) > self.MAX_LINE_BYTES:
                continue
            line = line_bytes.decode("utf-8", "ignore").strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except Exception:
                continue
            if isinstance(msg, dict):
                self._dispatch_message(msg)
        return buf

    def _reader_loop(self):
        buf = b""
        while self._running:
            sock = self._sock
            if sock is None:
                if not self.connect():
                    time.sleep(0.15)
                    continue
                sock = self._sock
                buf = b""
            pending = self._take_pending_recv()
            if pending:
                buf += pending
            buf = self._dispatch_buffered_lines(buf)
            try:
                chunk = sock.recv(4096)
                if not chunk:
                    self.close(expected_sock=sock)
                    buf = b""
                    time.sleep(0.10)
                    continue
                buf += chunk
                if len(buf) > self.MAX_LINE_BYTES and b"\n" not in buf:
                    # 超长无换行异常流：丢弃缓冲并断开重连，防止内存无限增长
                    buf = b""
                    self.close(expected_sock=sock)
                    time.sleep(0.10)
                    continue
                buf = self._dispatch_buffered_lines(buf)
            except Exception:
                self.close(expected_sock=sock)
                buf = b""
                time.sleep(0.10)

    def _send_with_reason(self, payload: dict):
        with self._send_lock:
            if not self._sock:
                if not self._connect_unlocked():
                    return False, "not_connected"
            sock = self._sock
            try:
                self._apply_send_timeout(sock)
                data = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")
                sock.sendall(data)
                return True, "sent"
            except Exception:
                self._close_unlocked(expected_sock=sock)
                return False, "send_error"

    def _send(self, payload: dict) -> bool:
        ok, _ = self._send_with_reason(payload)
        return ok

    def _drain(self):
        """清空响应队列中积压的旧 ACK，确保本次 commit 同步"""
        while not self._resp_queue.empty():
            try:
                self._resp_queue.get_nowait()
            except Exception:
                break

    def wake_ime(self) -> bool:
        """启动或切窗后仅唤醒并绑定当前窗口的 IMKInputController，绝不进入语音态"""
        return self._send({"cmd": "wake_ime"})

    def prepare_session(self) -> bool:
        """录音启动瞬间（0ms）预先唤醒并绑定当前窗口的 IMKInputController，确保首字即出蓝色下划线"""
        return self._send({"cmd": "prepare_session"})

    def update_marked_text(self, text: str) -> bool:
        """推流未定稿文本（在宿主应用光标处实时渲染原生蓝色下划线组合态）"""
        return self._send({"cmd": "marked_text", "text": text})

    def _wait_for_token(self, expected_tokens, timeout: float):
        """等待任意一个 expected_tokens 对应的回执，返回 (matched_token, status) 或 (None, 'timeout')。"""
        deadline = time.monotonic() + max(0.0, timeout)
        while True:
            remain = deadline - time.monotonic()
            if remain <= 0:
                return None, "timeout"
            try:
                resp = self._resp_queue.get(timeout=remain)
            except queue.Empty:
                return None, "timeout"
            if not isinstance(resp, dict):
                continue
            rtok = resp.get("token")
            if rtok in expected_tokens:
                return rtok, str(resp.get("status") or "unknown")

    def query_commit_status(self, commit_token: str, timeout: float = 0.45) -> str:
        """向 Swift 侧查证某次 commit_text token 的实际执行状态，避免把迟到 ACK 误判为未上屏。"""
        if not commit_token:
            return "unknown"
        req_token = uuid.uuid4().hex
        ok, _ = self._send_with_reason({
            "cmd": "query_commit_status",
            "query_token": commit_token,
            "token": req_token,
        })
        if not ok:
            return "unknown"
        matched, status = self._wait_for_token({req_token, commit_token}, timeout=timeout)
        if matched is None:
            return "unknown"
        return status

    def commit_text_result(
        self,
        text: str,
        timeout: float = 0.40,
        session_id=None,
        target_bundle: str = "",
        late_wait: float = 0.80,
    ):
        """松手原子定稿上屏并返回 (ok: bool, status: str)。

        语义：
        - 'ok'：Swift 明确确认已上屏
        - 'no_focus' / 'not_found' / 'not_connected'：明确未上屏，上层可按需走安全兜底
        - 'focus_mismatch'：前台应用已切换，绝不兜底
        - 'timeout' / 'unknown' / 'send_error'：结果未知，绝不盲目兜底粘贴（防重复上屏）
        """
        self.last_commit_status = "unknown"
        self._drain()
        token = uuid.uuid4().hex
        self.last_commit_token = token
        payload = {"cmd": "commit_text", "text": text, "token": token}
        if session_id is not None:
            payload["session_id"] = session_id
        if target_bundle:
            payload["target_bundle"] = target_bundle
        sent_ok, send_reason = self._send_with_reason(payload)
        if not sent_ok:
            self.last_commit_status = send_reason
            return False, send_reason
        matched, status = self._wait_for_token({token}, timeout=timeout)
        if matched == token:
            self.last_commit_status = status
            return status == "ok", status

        # 主等待超时 = 结果未知：向 Swift 查证该 token 真实结果，并容忍短窗口迟到 ACK
        queried = self.query_commit_status(token, timeout=min(0.45, max(0.20, timeout * 0.5)))
        if queried == "ok":
            self.last_commit_status = "ok"
            return True, "ok"
        if queried == "in_progress" and late_wait > 0:
            late_tok, late_status = self._wait_for_token({token}, timeout=late_wait)
            if late_tok == token:
                self.last_commit_status = late_status
                return late_status == "ok", late_status
            queried = self.query_commit_status(token, timeout=0.30)
            if queried == "ok":
                self.last_commit_status = "ok"
                return True, "ok"
        if queried in ("no_focus", "focus_mismatch", "not_found"):
            self.last_commit_status = queried
            return False, queried
        self.last_commit_status = "timeout" if queried in ("in_progress", "unknown") else queried
        return False, self.last_commit_status

    def commit_text(
        self,
        text: str,
        timeout: float = 0.40,
        session_id=None,
        target_bundle: str = "",
    ) -> bool:
        """兼容接口：调用 commit_text_result 并返回 bool，详细状态写入 self.last_commit_status。"""
        ok, _ = self.commit_text_result(
            text, timeout=timeout, session_id=session_id, target_bundle=target_bundle
        )
        return ok

    def cancel(self) -> bool:
        """取消预编辑（撤销光标处的下划线草稿）"""
        return self._send({"cmd": "cancel"})
