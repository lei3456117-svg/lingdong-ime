#!/usr/bin/env python3
"""caret_policy 的真行为测试（import 后跑函数，不读源码断字符串）。

复审发现两个结构性坑，这里各钉一条：
1) 没有会话起点时按秒数放行（< 600s），机上一个几小时前的陈旧光标仍会被当成新鲜；
2) 坐标空间靠「猜」：老文件靠窗口矩形反推，新版文件明确写了 space=appkit 还去猜。
"""
import datetime
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "source-python"))

from caret_policy import (  # noqa: E402
    anchor_is_usable,
    appkit_point,
    bundle_matches,
    centered_x,
    is_fresh,
    is_recent,
    point_in_rect,
    select_anchor_source,
)

NOW = 1797047000.0  # 2026-12-12 11:43 左右


def test_stale_caret_without_session_start_is_not_fresh():
    # 机上一份 11:39 写下的光标（ts=1797046789.74），此刻没有会话起点
    assert is_fresh(cts=1797046789.74, session_start=0, now=NOW) is False
    # 就算只差几毫秒也不许放行：没有会话起点 = 一律不新鲜
    assert is_fresh(cts=NOW - 0.2, session_start=0, now=NOW) is False
    assert is_fresh(cts=NOW, session_start=-1.0, now=NOW) is False


def test_freshness_is_measured_against_session_start():
    start = 1797046900.0
    assert is_fresh(cts=start - 600.0, session_start=start, now=NOW) is False
    assert is_fresh(cts=start + 1.0, session_start=start, now=NOW) is True
    assert is_fresh(cts=start - 0.3, session_start=start, now=NOW) is True


def test_recent_typing_caret_is_usable_but_not_exact():
    start = NOW - 10.0
    # 开口前 40 秒刚打完字写下的光标：可以拿来摆胶囊
    assert is_recent(cts=NOW - 40.0, session_start=start, now=NOW) is True
    # 开口前 5 分钟的光标：太久，位置可能早变了
    assert is_recent(cts=NOW - 300.0, session_start=start, now=NOW) is False
    # 会话内坐标归 is_fresh 管，不算 recent
    assert is_recent(cts=NOW + 1.0, session_start=start, now=NOW) is False
    # 没有会话起点：没有可用的时间兜底
    assert is_recent(cts=NOW - 10.0, session_start=0, now=NOW) is False


def test_appkit_space_is_trusted_without_flip():
    assert appkit_point(cx=400.0, cy=322.0, ch=18.0, space="appkit",
                        primary_h=1000.0, inside_raw=False, inside_flipped=True) == (400.0, 322.0, False)


def test_legacy_file_outside_raw_window_flips():
    got = appkit_point(cx=400.0, cy=322.0, ch=18.0, space="",
                       primary_h=1000.0, inside_raw=False, inside_flipped=True)
    assert got == (400.0, 660.0, True), got
    assert got[1] == 1000.0 - 322.0 - 18.0


def test_legacy_file_inside_raw_window_never_flips():
    assert appkit_point(cx=400.0, cy=322.0, ch=18.0, space="",
                        primary_h=1000.0, inside_raw=True, inside_flipped=True) == (400.0, 322.0, False)
    # 缺字段与空串同义
    assert appkit_point(cx=400.0, cy=322.0, ch=18.0, space=None,
                        primary_h=1000.0, inside_raw=True, inside_flipped=False) == (400.0, 322.0, False)


def test_unflippable_keeps_raw():
    assert appkit_point(cx=400.0, cy=322.0, ch=18.0, space="",
                        primary_h=0.0, inside_raw=False, inside_flipped=True) == (400.0, 322.0, False)


def test_whole_box_anchor_centers_instead_of_hugging_left_edge():
    # Orca 的输入框（1024 → 1840，宽 816），胶囊宽 200：贴左端是 1028，居中应是 1332
    assert centered_x(ax=1024.0, aw=816.0, width=200.0, min_x=16.0, max_x=2544.0) == 1332.0
    # 微信输入框（1056 → 1778，宽 722），胶囊宽 300
    assert centered_x(ax=1056.0, aw=722.0, width=300.0, min_x=16.0, max_x=2544.0) == 1267.0


def test_centered_x_is_clamped_into_screen():
    # 框贴屏幕右缘：居中后右边出界，夹到 max_x - width
    assert centered_x(ax=2400.0, aw=400.0, width=300.0, min_x=16.0, max_x=2560.0) == 2260.0
    # 框宽为 0（没有几何）：退回 ax 本身，仍然夹取
    assert centered_x(ax=2500.0, aw=0.0, width=300.0, min_x=16.0, max_x=2560.0) == 2260.0
    assert centered_x(ax=0.0, aw=0.0, width=300.0, min_x=16.0, max_x=2560.0) == 16.0
    # 屏幕比胶囊还窄：只保住左边距，不许算出负宽度
    assert centered_x(ax=100.0, aw=800.0, width=300.0, min_x=16.0, max_x=200.0) == 16.0


def test_last_known_anchor_is_reusable_only_for_same_app_and_ttl():
    entry = ("com.stablyai.orca", NOW - 60.0, 1200.0, 500.0, 18.0)
    entry_ts = NOW - 60.0
    assert anchor_is_usable(entry, "com.stablyai.orca", NOW) is True
    # 与 is_recent 同口径：两分钟内可以沿用（同一个输入框、刚写下的真值）
    assert anchor_is_usable(entry, "com.stablyai.orca", entry_ts + 119.0) is True
    # 超过两分钟不再沿用：人会挪光标，旧值等于把胶囊放到别处
    assert anchor_is_usable(entry, "com.stablyai.orca", entry_ts + 121.0) is False
    # 换了前台应用就不认
    assert anchor_is_usable(entry, "com.tencent.xinWeChat", NOW) is False
    # 没有缓存
    assert anchor_is_usable(None, "com.stablyai.orca", NOW) is False
    # 时钟回拨（记录时间在未来超过容差）不认
    assert anchor_is_usable(("com.stablyai.orca", NOW + 600.0, 1.0, 2.0, 18.0),
                            "com.stablyai.orca", NOW) is False



def test_bundle_matches_prevents_cross_app_leakage():
    assert bundle_matches("com.tencent.xinWeChat", "com.tencent.xinWeChat") is True
    # 切到微信后，Orca 留下的光标文件绝对不能沿用
    assert bundle_matches("com.stablyai.orca", "com.tencent.xinWeChat") is False
    # 缺 bundle 字段的老格式/脏文件在已知前台应用时一律拒收
    assert bundle_matches("", "com.tencent.xinWeChat") is False
    assert bundle_matches(None, "com.tencent.xinWeChat") is False
    # 前台 bundle 未知时不冒险放行
    assert bundle_matches("com.stablyai.orca", "") is False


def test_point_in_rect_checks_box_and_window_membership():
    box = (1056.0, 120.0, 722.0, 88.0)
    assert point_in_rect(1350.0, 160.0, box) is True
    # 容差内（输入框边缘）仍算命中
    assert point_in_rect(1040.0, 110.0, box, margin=24.0) is True
    # 刚才在顶部搜索栏(1100, 800)打字，现在焦点在下方聊天框 -> 必须拒收
    assert point_in_rect(1100.0, 800.0, box, margin=24.0) is False
    assert point_in_rect(1100.0, 800.0, None) is False
    assert point_in_rect(1100.0, 800.0, (0.0, 0.0, 0.0, 0.0)) is False


def test_select_anchor_source_cross_app_isolation_and_priority():
    wechat = "com.tencent.xinWeChat"
    orca = "com.stablyai.orca"
    wechat_box = (1056.0, 120.0, 722.0, 88.0)
    wechat_win = (900.0, 80.0, 960.0, 840.0)
    orca_cached = (orca, NOW - 15.0, 1336.0, 223.0, 18.0)

    # 1) 刚从 Orca 切到微信：即使 caret.json 在 120s 内、且 Orca 有 cached，微信有 AX box 时必须落微信 box
    kind, val = select_anchor_source(
        front_bundle=wechat,
        caret_bundle=orca,
        caret_point=(1336.0, 223.0, 18.0),
        caret_fresh=False,
        caret_recent=True,
        ax_bounds=wechat_box,
        cached_entry=orca_cached,
        win_rects=[wechat_win],
        now=NOW,
    )
    assert kind == "ax_box" and val == wechat_box, (kind, val)

    # 2) 微信哪怕 AX 也拿不到（none），仍不得沿用 Orca 的 recent/cached，只能落到微信前台窗口底缘
    kind, val = select_anchor_source(
        front_bundle=wechat,
        caret_bundle=orca,
        caret_point=(1336.0, 223.0, 18.0),
        caret_fresh=False,
        caret_recent=True,
        ax_bounds=None,
        cached_entry=orca_cached,
        win_rects=[wechat_win],
        now=NOW,
    )
    assert kind == "window_bottom" and val == wechat_win, (kind, val)

    # 3) 同一应用内：实测 AX 光标行优先于旧 recent，但不越过本次会话新鲜 IMK 光标
    ax_caret = (1420.0, 155.0, 2.0, 20.0)
    kind, val = select_anchor_source(
        front_bundle=wechat,
        caret_bundle=wechat,
        caret_point=(1350.0, 160.0, 18.0),
        caret_fresh=False,
        caret_recent=True,
        ax_bounds=ax_caret,
        cached_entry=None,
        win_rects=[wechat_win],
        now=NOW,
    )
    assert kind == "ax_caret" and val == ax_caret, (kind, val)

    kind, val = select_anchor_source(
        front_bundle=wechat,
        caret_bundle=wechat,
        caret_point=(1480.0, 155.0, 18.0),
        caret_fresh=True,
        caret_recent=False,
        ax_bounds=ax_caret,
        cached_entry=None,
        win_rects=[wechat_win],
        now=NOW,
    )
    assert kind == "session_caret" and val == (1480.0, 155.0, 18.0), (kind, val)

    # 4) 同一应用换了输入框（recent 在上方搜索框，live AX 在下方聊天框）-> 拒绝 stale recent，用 live AX box
    kind, val = select_anchor_source(
        front_bundle=wechat,
        caret_bundle=wechat,
        caret_point=(1100.0, 800.0, 18.0),
        caret_fresh=False,
        caret_recent=True,
        ax_bounds=wechat_box,
        cached_entry=None,
        win_rects=[wechat_win],
        now=NOW,
    )
    assert kind == "ax_box" and val == wechat_box, (kind, val)

    # 5) 同一应用同一输入框（recent 落在 live AX box 内）-> 细化到 recent 位置
    kind, val = select_anchor_source(
        front_bundle=wechat,
        caret_bundle=wechat,
        caret_point=(1350.0, 160.0, 18.0),
        caret_fresh=False,
        caret_recent=True,
        ax_bounds=wechat_box,
        cached_entry=None,
        win_rects=[wechat_win],
        now=NOW,
    )
    assert kind == "recent_in_box" and val == (1350.0, 160.0, 18.0), (kind, val)

    # 6) 无任何窗口也无可用数据时，最终退到 screen_bottom
    kind, val = select_anchor_source(
        front_bundle=wechat,
        caret_bundle="",
        caret_point=None,
        caret_fresh=False,
        caret_recent=False,
        ax_bounds=None,
        cached_entry=None,
        win_rects=[],
        now=NOW,
    )
    assert kind == "screen_bottom" and val is None, (kind, val)

if __name__ == "__main__":
    tests = [v for k, v in list(globals().items()) if k.startswith("test_")]
    failed = 0
    for fn in tests:
        try:
            fn()
            print("OK %s" % fn.__name__)
        except AssertionError as e:
            failed += 1
            print("RED %s: %s" % (fn.__name__, e))
    if failed:
        sys.exit(1)
    print("CARET_POLICY_BEHAVIOR_OK %d" % len(tests))
