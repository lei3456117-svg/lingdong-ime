"""光标 JSON 的唯一判定规则。

Swift 侧写入 /tmp/lingdong_caret.json，字段约定：
  x, y, w, h, ts      光标矩形与写入时间
  space               "appkit" = AppKit 全局左下原点（新版必写）
                      "" 或缺失 = 老版本文件，坐标系未知
  source              "marked" | "selection" | "typing"（仅用于日志，不参与判定）

这里只有两个纯函数，不 import 任何 GUI 依赖，方便离线单测。
"""

import math

_EARLY_WINDOW = 0.5  # 会话准备阶段（session_start 之前）先写坐标的宽限
_RECENT_TYPING_WINDOW = 120.0  # 开口前 2 分钟内刚打完字留下的光标，位置通常还在原处
_ANCHOR_TTL = 120.0  # 最后已知锚点：与 is_recent 同口径——只复用两分钟内真实写过的坐标
_CLOCK_SKEW = 60.0  # 记录时间比现在还晚这么多，按时钟回拨处理

__all__ = [
    "is_fresh",
    "is_recent",
    "appkit_point",
    "centered_x",
    "anchor_is_usable",
    "bundle_matches",
    "point_in_rect",
    "select_anchor_source",
]


def _finite(value):
    try:
        v = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(v):
        return None
    return v


def is_fresh(cts, session_start, now):
    """只认本次语音会话开始之后写入的光标。

    没有会话起点（session_start <= 0）时一律不新鲜 —— 不许有任何按秒数放行的兜底窗口。
    session_start 之前 0.5 秒内也算新鲜（会话准备阶段先写的坐标）。
    """
    ts = _finite(cts)
    start = _finite(session_start)
    if ts is None or start is None:
        return False
    if start <= 0.0:
        return False
    if ts <= 0.0:
        return False
    return ts >= start - _EARLY_WINDOW


def is_recent(cts, session_start, now):
    """开口前刚打完字留下的光标：位置通常还在原处，可以拿来摆胶囊。

    只认 session_start 之前、且写入时间距 now 不超过 2 分钟的坐标；
    这类坐标不算「精确锚点」（会话中光标可能已被移走），只用来避免胶囊
    掉到屏幕固定位。会话内坐标仍由 is_fresh 判定。
    """
    ts = _finite(cts)
    start = _finite(session_start)
    n = _finite(now)
    if ts is None or start is None or n is None:
        return False
    if start <= 0.0 or ts <= 0.0:
        return False
    if ts >= start - _EARLY_WINDOW:
        return False
    return (n - ts) <= _RECENT_TYPING_WINDOW


def appkit_point(cx, cy, ch, space, primary_h, inside_raw, inside_flipped):
    """把 JSON 里的坐标统一到 AppKit 全局左下原点。

    space == "appkit" → 原样返回 (cx, cy)，不看任何猜测。
    space 缺失/为空（老文件）→ 兼容旧行为：inside_raw 为真则原样；
    否则只有 inside_flipped 为真才翻转 y = primary_h - cy - ch。
    primary_h <= 0 时无法翻转，原样返回。
    返回 (x, y, flipped_flag)。
    """
    x = _finite(cx)
    y = _finite(cy)
    if x is None or y is None:
        raise ValueError("caret 坐标必须是有限数值: %r, %r" % (cx, cy))
    h = _finite(ch)
    if h is None or h < 0.0:
        h = 0.0

    declared = (space or "").strip().lower() if isinstance(space, str) else ""
    if declared == "appkit":
        # 写入方已声明坐标系：一个像素都不许猜
        return (x, y, False)

    ph = _finite(primary_h)
    if inside_raw:
        return (x, y, False)
    if ph is None or ph <= 0.0:
        return (x, y, False)
    if inside_flipped:
        return (x, ph - y - h, True)
    return (x, y, False)


def centered_x(ax, aw, width, min_x, max_x):
    """输入框只能给整框几何时的水平落点：居中于框，再夹进屏幕可用区间。

    贴框左端（老行为 ax + 4）在 Electron/Chromium 宿主上会离光标很远：
    Orca 的输入框宽 816pt，光标常在右半边，胶囊却挂在框左外侧。
    aw <= 0（宿主没给宽度）时退回 ax 本身，仍然夹取。
    """
    x = _finite(ax)
    if x is None:
        x = 0.0
    w = _finite(width)
    if w is None or w <= 0.0:
        w = 0.0
    box_w = _finite(aw)
    if box_w is None or box_w <= 0.0:
        box_w = 0.0
    raw = x + (box_w - w) / 2.0 if box_w > 0.0 else x

    lo = _finite(min_x)
    hi = _finite(max_x)
    if lo is not None and hi is not None:
        if hi - w >= lo:
            return min(max(raw, lo), hi - w)
        return lo
    if lo is not None:
        return max(raw, lo)
    if hi is not None:
        return min(raw, hi - w)
    return raw


def anchor_is_usable(entry, bundle, now, ttl=_ANCHOR_TTL):
    """最后已知锚点能否沿用。entry = (bundle, ts, x, y, h)。

    规则：必须是同一个前台应用、写入时间在 ttl（默认 120s，与 is_recent 同口径）内，
    且时间戳不能明显晚于现在（时钟回拨不认）。用处是兜底——宁可摆在
    「两分钟内那个真实光标」附近，也不要掉到屏幕固定位。
    超过两分钟的旧坐标一律作废：人会挪光标，旧值等于把胶囊放到别处。
    """
    if not entry:
        return False
    try:
        entry_bundle = entry[0]
        ts = _finite(entry[1])
    except (TypeError, IndexError):
        return False
    n = _finite(now)
    if ts is None or n is None:
        return False
    if not bundle or entry_bundle != bundle:
        return False
    if ts > n + _CLOCK_SKEW:
        return False
    return (n - ts) <= ttl


def bundle_matches(caret_bundle, front_bundle) -> bool:
    """光标 JSON 是否属于当前前台应用。

    跨应用污染硬隔离：一旦已知当前前台应用，缺 bundle 字段的老文件/脏文件或
    来自上一个应用的坐标一律拒收。
    """
    cb = caret_bundle.strip() if isinstance(caret_bundle, str) else ""
    fb = front_bundle.strip() if isinstance(front_bundle, str) else ""
    return bool(cb and fb and cb == fb)


def point_in_rect(x, y, rect, margin=24.0) -> bool:
    """判断点 (x, y) 是否落在矩形 (rx, ry, rw, rh) 及其容差范围内。"""
    if not rect:
        return False
    px = _finite(x)
    py = _finite(y)
    m = _finite(margin)
    if px is None or py is None:
        return False
    if m is None or m < 0.0:
        m = 0.0
    try:
        rx = _finite(rect[0])
        ry = _finite(rect[1])
        rw = _finite(rect[2])
        rh = _finite(rect[3])
    except (TypeError, IndexError):
        return False
    if rx is None or ry is None or rw is None or rh is None:
        return False
    if rw <= 0.0 or rh <= 0.0:
        return False
    return (rx - m) <= px <= (rx + rw + m) and (ry - m) <= py <= (ry + rh + m)


def select_anchor_source(
    *,
    front_bundle,
    caret_bundle,
    caret_point,
    caret_fresh,
    caret_recent,
    ax_bounds,
    cached_entry,
    win_rects,
    now,
    caret_box_height_threshold=40.0,
    margin=24.0,
):
    """按 4 级优先级选定胶囊锚点，严禁跨应用串用坐标。

    1. 会话内新鲜 IMK 光标（同 bundle + is_fresh）
    2. 实时 AX 光标行（ax_bounds 且 bh <= 40）
    3a. 实时 AX 输入框：同应用 recent 若落在该框内则细化到 recent，否则居中于框
    3b. AX 无返回：同应用在当前窗口内的 recent / cached -> 当前前台窗口底缘
    4. 屏幕底缘安全区
    """
    same_bundle = bundle_matches(caret_bundle, front_bundle)
    has_caret_pt = caret_point is not None and len(caret_point) >= 3

    if caret_fresh and same_bundle and has_caret_pt:
        return ("session_caret", tuple(caret_point[:3]))

    if ax_bounds and len(ax_bounds) >= 4:
        bx, by, bw, bh = ax_bounds[:4]
        bh_val = _finite(bh)
        if bh_val is not None and bh_val <= caret_box_height_threshold:
            return ("ax_caret", (bx, by, bw, bh))
        if caret_recent and same_bundle and has_caret_pt:
            if point_in_rect(caret_point[0], caret_point[1], ax_bounds, margin=margin):
                return ("recent_in_box", tuple(caret_point[:3]))
        return ("ax_box", (bx, by, bw, bh))

    wins = list(win_rects or ())
    if caret_recent and same_bundle and has_caret_pt:
        if not wins or any(point_in_rect(caret_point[0], caret_point[1], wr, margin=margin) for wr in wins):
            return ("recent_in_window", tuple(caret_point[:3]))

    if cached_entry and anchor_is_usable(cached_entry, front_bundle, now):
        cax, cay, cah = cached_entry[2], cached_entry[3], cached_entry[4]
        if not wins or any(point_in_rect(cax, cay, wr, margin=margin) for wr in wins):
            return ("cached", (cax, cay, cah))

    if wins:
        return ("window_bottom", tuple(wins[0][:4]))

    return ("screen_bottom", None)
