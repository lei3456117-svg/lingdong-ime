#!/usr/bin/env python3
"""v2.3.75 回归：更新检查（updater.py 真行为 + daemon 接线不变量）。

行为：版本比较（多段数字、v 前缀、预发布后缀、非法字符串一律不提示）、
check_for_update 对 fake GitHub API 的三种结果（有新版本 / 已是最新 / 网络失败）。
结构：加密 daemon 的 MODULES 必须含 updater；daemon 必须有菜单项/手动入口/自动线程/忽略版本持久化。
"""
import io
import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "source-python"))

from updater import check_for_update, fetch_latest_release, is_newer, parse_version  # noqa: E402


class FakeResp:
    def __init__(self, payload, status=200):
        self._data = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
        self.status = status

    def read(self):
        return self._data

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def _opener(payload=None, raise_exc=None):
    calls = []

    def open_(req, timeout=None):
        calls.append((req.full_url, {k.lower(): v for k, v in req.header_items()}, timeout))
        if raise_exc is not None:
            raise raise_exc
        return FakeResp(payload)

    open_.calls = calls
    return open_


def test_parse_version():
    assert parse_version("v2.3.75") == (2, 3, 75)
    assert parse_version("2.3.75") == (2, 3, 75)
    assert parse_version("v2.3.75-beta.1") == (2, 3, 75)
    assert parse_version("  V2.4 ") is None  # 大写 V 不接受
    assert parse_version("latest") is None
    assert parse_version(None) is None
    assert parse_version("v") is None
    assert parse_version("v2..3") is None


def test_is_newer():
    assert is_newer("v2.3.75", "2.3.74") is True
    assert is_newer("v2.4.0", "2.3.99") is True
    assert is_newer("v2.3.10", "2.3.9") is True
    assert is_newer("v2.3.74", "2.3.74") is False
    assert is_newer("v2.3.73", "2.3.74") is False
    assert is_newer("v2.3.74.0", "2.3.74") is False
    assert is_newer("garbage", "2.3.74") is False
    assert is_newer("v2.3.75", "not-a-version") is False
    assert is_newer(None, "2.3.74") is False


def test_check_for_update_three_states():
    payload = {
        "tag_name": "v2.3.75",
        "html_url": "https://github.com/lei3456117-svg/lingdong-ime/releases/tag/v2.3.75",
        "published_at": "2026-12-19T10:00:00Z",
        "assets": [{"name": "LingdongInputMethod-2.3.75-macOS-arm64.pkg", "size": 123,
                    "browser_download_url": "https://example.invalid/a.pkg"}],
    }
    op = _opener(payload)
    r = check_for_update("2.3.74", opener=op)
    assert r["status"] == "update", r
    assert r["latest"]["tag"] == "v2.3.75"
    assert r["latest"]["assets"][0]["name"].endswith("arm64.pkg")
    url, headers, timeout = op.calls[0]
    assert url.endswith("/repos/lei3456117-svg/lingdong-ime/releases/latest")
    assert "user-agent" in headers and "accept" in headers
    assert timeout == 4.0

    r2 = check_for_update("2.3.75", opener=_opener(payload))
    assert r2["status"] == "latest", r2

    r3 = check_for_update("2.3.74", opener=_opener(raise_exc=OSError("no network")))
    assert r3["status"] == "error" and r3["latest"] is None, r3

    r4 = check_for_update("2.3.74", opener=_opener({"message": "rate limited"}))
    assert r4["status"] == "error", r4
    r5 = fetch_latest_release(opener=_opener({"tag_name": "  "}))
    assert r5 is None


def test_daemon_wiring():
    src = open(os.path.join(ROOT, "source-python", "app_native_d.py"), encoding="utf-8").read()
    for token in ("checkForUpdate:", "menu_update_item", "_update_check_loop",
                  "run_update_check", "_show_update_result_dialog", "ignored_update_version"):
        assert token in src, f"app_native_d.py 缺少 {token}"
    # 菜单项必须挂进真正显示的状态栏菜单（status_menu）
    seg = src.split("status_menu.addItem_(ver_item)", 1)[1][:600]
    assert "checkForUpdate:" in seg and "status_menu.addItem_(update_item)" in seg
    # 自动检查线程必须在菜单建好之后启动
    assert src.count("Thread(target=engine._update_check_loop") == 1
    # 忽略版本要进 load/save
    assert src.count('"ignored_update_version"') >= 2
    build = open(os.path.join(ROOT, "source-python", "bin", "build_encrypted_daemon.py"), encoding="utf-8").read()
    assert '("updater", "updater.py", False)' in build, "加密 daemon MODULES 缺 updater"


if __name__ == "__main__":
    tests = [v for k, v in list(globals().items()) if k.startswith("test_")]
    for fn in tests:
        fn()
        print("ok", fn.__name__)
    print(f"UPDATE_CHECK_OK {len(tests)}")
