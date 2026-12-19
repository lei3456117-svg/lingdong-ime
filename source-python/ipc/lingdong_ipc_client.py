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
import subprocess
import sys
import threading
import time
import uuid

SOCKET_PATH = "/tmp/lingdong_ime.sock"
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
    def __init__(self, socket_path: str = SOCKET_PATH, event_callback=None):
        self.socket_path = socket_path
        self._sock = None
        self._send_lock = threading.Lock()
        self._resp_queue = queue.Queue()
        self.event_callback = event_callback
        self._running = True
        self._reader_thread = threading.Thread(target=self._reader_loop, daemon=True)
        self._reader_thread.start()

    def connect(self) -> bool:
        with self._send_lock:
            return self._connect_unlocked()

    def _connect_unlocked(self) -> bool:
        if self._sock is not None:
            return True
        try:
            s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            s.connect(self.socket_path)
            self._sock = s
            return True
        except Exception:
            self._sock = None
            return False

    def close(self):
        with self._send_lock:
            self._close_unlocked()

    def _close_unlocked(self):
        if self._sock:
            try:
                self._sock.close()
            except Exception:
                pass
            self._sock = None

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
            try:
                chunk = sock.recv(4096)
                if not chunk:
                    self.close()
                    time.sleep(0.10)
                    continue
                buf += chunk
                while b"\n" in buf:
                    line_bytes, buf = buf.split(b"\n", 1)
                    line = line_bytes.decode("utf-8", "ignore").strip()
                    if not line:
                        continue
                    try:
                        msg = json.loads(line)
                    except Exception:
                        continue
                    if "event" in msg:
                        cb = self.event_callback
                        if cb is not None:
                            try:
                                cb(msg)
                            except Exception:
                                pass
                    elif "status" in msg:
                        try:
                            self._resp_queue.put_nowait(msg)
                        except Exception:
                            pass
            except Exception:
                self.close()
                time.sleep(0.10)

    def _send(self, payload: dict) -> bool:
        with self._send_lock:
            if not self._sock:
                if not self._connect_unlocked():
                    return False
            try:
                data = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")
                self._sock.sendall(data)
                return True
            except Exception:
                self._close_unlocked()
                return False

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

    def commit_text(self, text: str, timeout: float = 0.40) -> bool:
        """松手原子定稿上屏（等待输入法 ACK；若当前窗口未切换为灵动输入法，返回 False 触发极速兜底注入）

        回执配对：每次请求生成唯一 token；只有 token 完全一致且 status == ok 的回执才算成功，
        陈旧/其他请求的回执一律丢弃，超时视为失败（从而走既有 Quartz 兜底注入）。
        """
        self._drain()
        token = uuid.uuid4().hex
        if not self._send({"cmd": "commit_text", "text": text, "token": token}):
            return False
        deadline = time.monotonic() + timeout
        while True:
            remain = deadline - time.monotonic()
            if remain <= 0:
                return False
            try:
                resp = self._resp_queue.get(timeout=remain)
            except queue.Empty:
                return False
            if not isinstance(resp, dict):
                continue
            if resp.get("token") != token:
                continue  # 非本次请求的回执：丢弃，不当作成功
            return resp.get("status") == "ok"

    def cancel(self) -> bool:
        """取消预编辑（撤销光标处的下划线草稿）"""
        return self._send({"cmd": "cancel"})
