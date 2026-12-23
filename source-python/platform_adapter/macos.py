"""
macOS 平台无障碍无痕内存直写适配器 (macOS AXUIElement Direct Memory Injector)
对标微信输入法 (WeType) 与闪电说 (shandianshuo) text_field_access 架构：
1. 优先调用 AXUIElement / AXSelectedText 进行纳秒级内存直写，彻底消除 Cmd+V 剪贴板闪烁与覆写；
2. 支持 AXSelectedTextRange 原子选区替换，消除高频退格导致的按键吞字与抖动；
3. 全自动安全降级：遇到终端、游戏或未授权软件时，自动回退到 Quartz HID 键盘事件与剪贴板。
"""
import os
import ctypes
import hashlib
import time
import re
import threading
from typing import Optional, Dict, Any, Tuple
import AppKit

from .base import BasePlatformInjector

# --- CoreFoundation / ApplicationServices 动态链接库初始化 ---
_app_services = ctypes.cdll.LoadLibrary("/System/Library/Frameworks/ApplicationServices.framework/ApplicationServices")
_cf = ctypes.cdll.LoadLibrary("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")

kCFStringEncodingUTF8 = 0x08000100

# CoreFoundation 函数声明
_cf.CFStringCreateWithCString.restype = ctypes.c_void_p
_cf.CFStringCreateWithCString.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_uint32]

_cf.CFStringGetLength.restype = ctypes.c_long
_cf.CFStringGetLength.argtypes = [ctypes.c_void_p]

_cf.CFStringGetCString.restype = ctypes.c_bool
_cf.CFStringGetCString.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_long, ctypes.c_uint32]

_cf.CFRelease.restype = None
_cf.CFRelease.argtypes = [ctypes.c_void_p]

_cf.CFRetain.restype = ctypes.c_void_p
_cf.CFRetain.argtypes = [ctypes.c_void_p]

_cf.CFEqual.restype = ctypes.c_bool
_cf.CFEqual.argtypes = [ctypes.c_void_p, ctypes.c_void_p]

_cf.CFStringGetTypeID.restype = ctypes.c_ulong
_cf.CFStringGetTypeID.argtypes = []

_cf.CFGetTypeID.restype = ctypes.c_ulong
_cf.CFGetTypeID.argtypes = [ctypes.c_void_p]

# ApplicationServices / Accessibility 函数声明
_app_services.AXIsProcessTrusted.restype = ctypes.c_bool
_app_services.AXIsProcessTrusted.argtypes = []

_app_services.AXUIElementCreateSystemWide.restype = ctypes.c_void_p
_app_services.AXUIElementCreateSystemWide.argtypes = []

_app_services.AXUIElementCreateApplication.restype = ctypes.c_void_p
_app_services.AXUIElementCreateApplication.argtypes = [ctypes.c_int]

_app_services.AXUIElementGetPid.restype = ctypes.c_int
_app_services.AXUIElementGetPid.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_int)]

_app_services.AXUIElementCopyAttributeValue.restype = ctypes.c_int
_app_services.AXUIElementCopyAttributeValue.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)]

_app_services.AXUIElementSetAttributeValue.restype = ctypes.c_int
_app_services.AXUIElementSetAttributeValue.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p]

_app_services.AXUIElementSetMessagingTimeout.restype = ctypes.c_int
_app_services.AXUIElementSetMessagingTimeout.argtypes = [ctypes.c_void_p, ctypes.c_float]

_app_services.AXUIElementIsAttributeSettable.restype = ctypes.c_int
_app_services.AXUIElementIsAttributeSettable.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.POINTER(ctypes.c_bool)]

# --- CoreGraphics：剪贴板降级路径用的合成按键（仅 insert_text_via_paste 使用）---
_cg = ctypes.cdll.LoadLibrary("/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics")
_cg.CGEventCreateKeyboardEvent.restype = ctypes.c_void_p
_cg.CGEventCreateKeyboardEvent.argtypes = [ctypes.c_void_p, ctypes.c_uint16, ctypes.c_bool]
_cg.CGEventSetFlags.restype = None
_cg.CGEventSetFlags.argtypes = [ctypes.c_void_p, ctypes.c_uint64]
_cg.CGEventPostToPid.restype = None
_cg.CGEventPostToPid.argtypes = [ctypes.c_int, ctypes.c_void_p]
_cg.CGEventPost.restype = None
_cg.CGEventPost.argtypes = [ctypes.c_uint32, ctypes.c_void_p]

_KVK_ANSI_V = 9
_CMD_FLAG = 1 << 20  # kCGEventFlagMaskCommand


# CFRange 结构体与 AXValue 常量
class CFRange(ctypes.Structure):
    _fields_ = [("location", ctypes.c_long), ("length", ctypes.c_long)]


class CGPoint(ctypes.Structure):
    _fields_ = [("x", ctypes.c_double), ("y", ctypes.c_double)]


class CGSize(ctypes.Structure):
    _fields_ = [("width", ctypes.c_double), ("height", ctypes.c_double)]


class CGRect(ctypes.Structure):
    _fields_ = [("origin", CGPoint), ("size", CGSize)]


kAXValueCGPointType = 1
kAXValueCGSizeType = 2
kAXValueCGRectType = 3
kAXValueCFRangeType = 4

_app_services.AXValueCreate.restype = ctypes.c_void_p
_app_services.AXValueCreate.argtypes = [ctypes.c_int, ctypes.c_void_p]

_app_services.AXValueGetValue.restype = ctypes.c_bool
_app_services.AXValueGetValue.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p]

_app_services.AXUIElementCopyParameterizedAttributeValue.restype = ctypes.c_int
_app_services.AXUIElementCopyParameterizedAttributeValue.argtypes = [
    ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)
]


def _cfstr(s: str) -> ctypes.c_void_p:
    """创建 UTF-8 编码的 CFStringRef 常量"""
    return _cf.CFStringCreateWithCString(None, s.encode("utf-8"), kCFStringEncodingUTF8)


def _cf_to_py_str(cf_ref) -> str:
    """将 CFStringRef 安全转为 Python str"""
    if not cf_ref:
        return ""
    try:
        if _cf.CFGetTypeID(cf_ref) != _cf.CFStringGetTypeID():
            return ""
        length = _cf.CFStringGetLength(cf_ref)
        buffer = ctypes.create_string_buffer(length * 4 + 1)
        if _cf.CFStringGetCString(cf_ref, buffer, len(buffer), kCFStringEncodingUTF8):
            return buffer.value.decode("utf-8", errors="replace")
    except Exception:
        pass
    return ""


def _utf16_len(s: str) -> int:
    """计算文本在 macOS UTF-16 选区中的真实长度（对标 NSString.length）"""
    if not s:
        return 0
    return len(s.encode("utf-16-le")) // 2


def _utf16_offset_to_py_index(s: str, utf16_offset: int) -> int:
    """将 macOS UTF-16 偏移量换算为 Python 字符串真实字符索引 (支持 Emoji 与生僻字)"""
    if utf16_offset <= 0 or not s:
        return 0
    current_utf16 = 0
    for idx, ch in enumerate(s):
        ch_utf16_len = 2 if ord(ch) > 0xFFFF else 1
        if current_utf16 + ch_utf16_len > utf16_offset:
            return idx
        current_utf16 += ch_utf16_len
        if current_utf16 == utf16_offset:
            return idx + 1
    return len(s)



# 进程级预热并常驻的常用无障碍属性常量，避免高频创建销毁
_ATTR_FOCUSED_UI_ELEMENT = _cfstr("AXFocusedUIElement")
_ATTR_FOCUSED_WINDOW = _cfstr("AXFocusedWindow")
_ATTR_WINDOW = _cfstr("AXWindow")
_ATTR_SELECTED_TEXT = _cfstr("AXSelectedText")
_ATTR_SELECTED_TEXT_RANGE = _cfstr("AXSelectedTextRange")
_ATTR_VALUE = _cfstr("AXValue")
_ATTR_ROLE = _cfstr("AXRole")
_ATTR_SUBROLE = _cfstr("AXSubrole")
_ATTR_TITLE = _cfstr("AXTitle")
_ATTR_POSITION = _cfstr("AXPosition")
_ATTR_SIZE = _cfstr("AXSize")
_ATTR_BOUNDS_FOR_RANGE = _cfstr("AXBoundsForRange")
_ATTR_SELECTED_TEXT_MARKER_RANGE = _cfstr("AXSelectedTextMarkerRange")
_ATTR_BOUNDS_FOR_TEXT_MARKER_RANGE = _cfstr("AXBoundsForTextMarkerRange")


class MacOSPlatformInjector(BasePlatformInjector):
    """
    macOS 平台原生 AXUIElement 内存级文本注入器
    """

    # AX 输入区探测的上一组结果（类级，跨实例去重）
    _last_bounds_sig = None

    def __init__(self):
        self._focus_anchor_lock = threading.RLock()
        self._focus_cache_lock = threading.RLock()
        self._cached_elem = None
        self._cached_pid = None
        self._cache_time = 0.0
        self._focus_cache_version = 0
        self._focus_cache_query_pid = None
        self._cache_ttl = 0.8  # 0.8 秒缓存窗口，同一次说话期间复用焦点元素以达 <0.2ms 写入延迟

        # 运行指标统计
        self.stats = {
            "direct_insert_success": 0,
            "direct_replace_success": 0,
            "fallback_count": 0,
        }

    def is_available(self) -> bool:
        """检查 macOS 无障碍权限是否已授予"""
        try:
            return bool(_app_services.AXIsProcessTrusted())
        except Exception:
            return False

    def clear_cache(self):
        """主动清空元素缓存（如录音结束、换应用时调用）"""
        with self._focus_cache_lock:
            self._focus_cache_version += 1
            self._focus_cache_query_pid = None
            elem = self._cached_elem
            self._cached_elem = None
            self._cached_pid = None
            self._cache_time = 0.0
            if elem:
                try:
                    _cf.CFRelease(elem)
                except Exception:
                    pass

    def _get_focused_element(self, force_refresh: bool = False):
        """
        双通道高效获取当前前台应用焦点 UI 元素：
        1. 优先查进程缓存；
        2. 若过期或未命中，优先通过 frontmostApplication().processIdentifier() 创建应用级 UIElement 查找；
        3. 若应用级未取到，降级通过 SystemWide UIElement 查找。
        """
        if not self.is_available():
            return None
        # Never hold the cache lock across workspace/AX calls. Cache and caller
        # each own a reference; generation invalidates queries across clear.
        with self._focus_cache_lock:
            lookup_version = self._focus_cache_version
        front_app = AppKit.NSWorkspace.sharedWorkspace().frontmostApplication()
        if not front_app:
            return None
        current_pid = front_app.processIdentifier()
        with self._focus_cache_lock:
            if lookup_version != self._focus_cache_version:
                return None
            now = time.time()
            if (not force_refresh and self._cached_elem
                    and self._cached_pid == current_pid
                    and (now - self._cache_time) < self._cache_ttl):
                return _cf.CFRetain(self._cached_elem)
            if (force_refresh or self._cached_elem or
                    (self._focus_cache_query_pid is not None and
                     self._focus_cache_query_pid != current_pid)):
                self.clear_cache()
            self._focus_cache_query_pid = current_pid
            version = self._focus_cache_version

        focused = ctypes.c_void_p()
        try:
            err = -1
            app_elem = _app_services.AXUIElementCreateApplication(current_pid)
            if app_elem:
                try:
                    err = _app_services.AXUIElementCopyAttributeValue(
                        app_elem, _ATTR_FOCUSED_UI_ELEMENT, ctypes.byref(focused))
                finally:
                    _cf.CFRelease(app_elem)
            if err != 0 or not focused.value:
                if focused.value:
                    _cf.CFRelease(focused.value)
                    focused.value = None
                sys_wide = _app_services.AXUIElementCreateSystemWide()
                if sys_wide:
                    try:
                        err = _app_services.AXUIElementCopyAttributeValue(
                            sys_wide, _ATTR_FOCUSED_UI_ELEMENT, ctypes.byref(focused))
                    finally:
                        _cf.CFRelease(sys_wide)
            if err != 0 or not focused.value:
                return None
            with self._focus_cache_lock:
                if version != self._focus_cache_version:
                    return None
                if self._cached_elem:
                    # Another query published first; transfer this Copy to caller.
                    result = focused.value
                    focused.value = None
                    return result
                self._cached_elem = focused.value
                self._cached_pid = current_pid
                self._cache_time = time.time()
                focused.value = None
                return _cf.CFRetain(self._cached_elem)
        finally:
            if focused.value:
                _cf.CFRelease(focused.value)

    def _is_attribute_settable(self, elem, attr_cfstr) -> bool:
        if not elem:
            return False
        settable = ctypes.c_bool(False)
        err = _app_services.AXUIElementIsAttributeSettable(elem, attr_cfstr, ctypes.byref(settable))
        return err == 0 and settable.value

    def _get_string_attribute(self, elem, attr_cfstr) -> str:
        if not elem:
            return ""
        val = ctypes.c_void_p()
        err = _app_services.AXUIElementCopyAttributeValue(elem, attr_cfstr, ctypes.byref(val))
        if err == 0 and val.value:
            try:
                return _cf_to_py_str(val.value)
            finally:
                _cf.CFRelease(val)
        return ""

    def _log_bounds_once(self, elem, has_sel: bool, source: str, rect) -> None:
        """AX 输入区探测：同一组结果只记一行。

        source: caret = 宿主给了光标行矩形；box = 只给了整个输入框；none = 有权限但什么都没给。
        胶囊贴不准时先看这行——它决定后面是坐标问题还是「根本拿不到数据」。
        """
        role = ""
        try:
            role = self._get_string_attribute(elem, _ATTR_ROLE)
        except Exception:
            role = ""
        bounded = tuple(int(v) for v in rect) if rect else None
        sig = (role, bool(has_sel), source, bounded)
        if sig == MacOSPlatformInjector._last_bounds_sig:
            return
        MacOSPlatformInjector._last_bounds_sig = sig
        print("[AX] 输入区探测 role=%s selRange=%s -> %s %s"
              % (role or "?", "ok" if has_sel else "none", source, bounded), flush=True)

    def _get_range_attribute(self, elem, attr_cfstr) -> Optional[CFRange]:
        if not elem:
            return None
        val = ctypes.c_void_p()
        err = _app_services.AXUIElementCopyAttributeValue(elem, attr_cfstr, ctypes.byref(val))
        if err == 0 and val.value:
            try:
                r = CFRange()
                if _app_services.AXValueGetValue(val.value, kAXValueCFRangeType, ctypes.byref(r)):
                    return r
            finally:
                _cf.CFRelease(val)
        return None

    def _set_range_attribute(self, elem, attr_cfstr, r: CFRange) -> int:
        ax_val = _app_services.AXValueCreate(kAXValueCFRangeType, ctypes.byref(r))
        if not ax_val:
            return -1
        try:
            return _app_services.AXUIElementSetAttributeValue(elem, attr_cfstr, ax_val)
        finally:
            _cf.CFRelease(ax_val)

    def _capture_delete_selection(self, diagnostic=None):
        """独立持有删除目标；可选收集器只接收固定原因，不接收正文或摘要。"""
        def refuse(reason):
            if diagnostic is not None:
                diagnostic.append(reason)
            return None

        if not self.is_available():
            return refuse("focus_unavailable")
        front = AppKit.NSWorkspace.sharedWorkspace().frontmostApplication()
        if not front:
            return refuse("no_foreground")
        target = {"app": front, "pid": front.processIdentifier(), "element": None, "window": None}
        app_elem = _app_services.AXUIElementCreateApplication(target["pid"])
        if not app_elem:
            return refuse("app_reference_unavailable")
        try:
            for key, owner, attr in (
                ("element", app_elem, _ATTR_FOCUSED_UI_ELEMENT),
                ("window", app_elem, _ATTR_FOCUSED_WINDOW),
            ):
                value = ctypes.c_void_p()
                err = _app_services.AXUIElementCopyAttributeValue(owner, attr, ctypes.byref(value))
                target[key] = value.value
                if err != 0 or not value.value:
                    return refuse("focus_unavailable" if key == "element" else "window_unavailable")
            elem = target["element"]
            if self._get_string_attribute(elem, _ATTR_SUBROLE) == "AXSecureTextField":
                return refuse("secure_field")
            selected_range = self._get_range_attribute(elem, _ATTR_SELECTED_TEXT_RANGE)
            if selected_range is None:
                return refuse("range_unavailable")
            if selected_range.length <= 0:
                return refuse("empty_selection")
            selected = self._get_string_attribute(elem, _ATTR_SELECTED_TEXT)
            if not selected:
                return refuse("text_unavailable")
            if _utf16_len(selected) != selected_range.length:
                return refuse("utf16_mismatch")
            target["range"] = (selected_range.location, selected_range.length)
            target["selection_hash"] = hashlib.sha256(selected.encode("utf-8")).digest()
            # 焦点控件必须确实属于所保存的窗口。
            window = ctypes.c_void_p()
            err = _app_services.AXUIElementCopyAttributeValue(elem, _ATTR_WINDOW, ctypes.byref(window))
            try:
                if err != 0 or not window.value or not _cf.CFEqual(window, target["window"]):
                    return refuse("owner_window_mismatch")
            finally:
                if window.value:
                    _cf.CFRelease(window)
            front_now = AppKit.NSWorkspace.sharedWorkspace().frontmostApplication()
            if not front_now or front_now.processIdentifier() != target["pid"]:
                return refuse("foreground_changed")
            if diagnostic is not None:
                diagnostic.append("ready")
            result, target = target, None
            return result
        finally:
            _cf.CFRelease(app_elem)
            self._release_delete_selection(target)

    def _release_delete_selection(self, target):
        if target:
            for key in ("element", "window"):
                value = target.pop(key, None)
                if value:
                    _cf.CFRelease(value)

    def _request_delete_target_frontmost(self, target, own_pid):
        """只请求保存的原应用到前台；不写正文/选区，不代表可以删除。"""
        if not self.is_available():
            return False
        app_elem = None
        frontmost_attr = None
        try:
            pid = target.get("pid")
            app = target.get("app")
            if (type(pid) is not int or pid <= 0 or type(own_pid) is not int
                    or own_pid <= 0 or app is None or app.processIdentifier() != pid
                    or app.isTerminated() is not False):
                print("[DELETE-REPAIR-v1] frontmost_reason=invalid_target", flush=True)
                return False
            workspace = AppKit.NSWorkspace.sharedWorkspace()

            def allowed(front):
                return (front is not None and (
                    front.processIdentifier() in (pid, own_pid)
                    or front.bundleIdentifier() in {"com.apple.systemevents", "com.apple.osascript"}))

            front = workspace.frontmostApplication()
            if not allowed(front):
                print("[DELETE-REPAIR-v1] frontmost_reason=foreign_foreground", flush=True)
                return False
            if front.processIdentifier() == pid:
                return True
            app_elem = _app_services.AXUIElementCreateApplication(pid)
            if not app_elem:
                print("[DELETE-REPAIR-v1] frontmost_reason=app_reference_unavailable", flush=True)
                return False
            if _app_services.AXUIElementSetMessagingTimeout(app_elem, 0.2) != 0:
                print("[DELETE-REPAIR-v1] frontmost_reason=timeout_setup_failed", flush=True)
                return False
            frontmost_attr = _cfstr("AXFrontmost")
            if not frontmost_attr or not self._is_attribute_settable(app_elem, frontmost_attr):
                print("[DELETE-REPAIR-v1] frontmost_reason=not_settable", flush=True)
                return False
            if not allowed(workspace.frontmostApplication()) or app.isTerminated() is not False:
                print("[DELETE-REPAIR-v1] frontmost_reason=target_or_foreground_changed", flush=True)
                return False
            cf_true = ctypes.c_void_p.in_dll(_cf, "kCFBooleanTrue").value
            if not cf_true:
                print("[DELETE-REPAIR-v1] frontmost_reason=boolean_unavailable", flush=True)
                return False
            ok = _app_services.AXUIElementSetAttributeValue(app_elem, frontmost_attr, cf_true) == 0
            print("[DELETE-REPAIR-v1] frontmost_reason=" + ("requested" if ok else "request_failed"), flush=True)
            return ok
        except Exception:
            print("[DELETE-REPAIR-v1] frontmost_reason=exception", flush=True)
            return False
        finally:
            if frontmost_attr:
                _cf.CFRelease(frontmost_attr)
            if app_elem:
                _cf.CFRelease(app_elem)

    def _delete_selection_status(self, target, diagnostic=None):
        front = AppKit.NSWorkspace.sharedWorkspace().frontmostApplication()
        if not front or front.processIdentifier() != target["pid"]:
            if diagnostic is not None:
                diagnostic.append("foreground_wait")
            return "waiting"
        current = self._capture_delete_selection(diagnostic=diagnostic)
        if not current:
            return "waiting"
        try:
            unchanged = (
                current["pid"] == target["pid"]
                and _cf.CFEqual(current["window"], target["window"])
                and _cf.CFEqual(current["element"], target["element"])
                and current["range"] == target["range"]
                and current["selection_hash"] == target["selection_hash"]
            )
            if diagnostic is not None:
                diagnostic.append("ready" if unchanged else "selection_changed")
            return "ready" if unchanged else "changed"
        finally:
            self._release_delete_selection(current)

    def capture_focus_anchor(self) -> Optional[Dict[str, Any]]:
        """捕获当前前台应用与焦点控件轻量级锚点，用于防跨窗口/跨控件误删"""
        if not self.is_available():
            return None
        front = AppKit.NSWorkspace.sharedWorkspace().frontmostApplication()
        if not front:
            return None
        pid = front.processIdentifier()
        try:
            bundle_id = front.bundleIdentifier() or ""
        except Exception:
            bundle_id = ""
        # Hermes may expose a readable caret but reject verified selection replacement.
        # Bind final-only typing to this captured target, not the async app-name cache.
        try:
            defer_stream = front.localizedName() == "Hermes"
        except Exception:
            defer_stream = False
        app_elem = _app_services.AXUIElementCreateApplication(pid)
        if not app_elem:
            return {"pid": pid, "bundle_id": bundle_id, "element": None, "window": None}
        elem_ref = None
        win_ref = None
        try:
            val = ctypes.c_void_p()
            if _app_services.AXUIElementCopyAttributeValue(app_elem, _ATTR_FOCUSED_UI_ELEMENT, ctypes.byref(val)) == 0 and val.value:
                elem_ref = val
            win_val = ctypes.c_void_p()
            if _app_services.AXUIElementCopyAttributeValue(app_elem, _ATTR_FOCUSED_WINDOW, ctypes.byref(win_val)) == 0 and win_val.value:
                win_ref = win_val
            return {"pid": pid, "bundle_id": bundle_id, "element": elem_ref, "window": win_ref,
                    "defer_stream_until_final": defer_stream}
        finally:
            _cf.CFRelease(app_elem)

    def is_focus_anchor_matched(self, anchor: Optional[Dict[str, Any]]) -> bool:
        """检查当前焦点是否与录音开始时的锚点保持一致。

        部分应用（微信等）从不暴露焦点控件，锚点只有 pid/window；
        这种情况退化为只核对前台应用，仍然拒绝把语音写进别的程序。
        """
        if not self.is_available():
            return False
        if not anchor or not anchor.get("pid"):
            return False
        with self._focus_anchor_lock:
            return self._is_focus_anchor_matched_locked(anchor)

    def _is_focus_anchor_matched_locked(self, anchor):
        if not anchor or not anchor.get("pid"):
            return False
        current = self.capture_focus_anchor()
        if not current:
            return False
        try:
            if current.get("pid") != anchor.get("pid"):
                return False
            c_elem = current.get("element")
            a_elem = anchor.get("element")
            c_win = current.get("window")
            a_win = anchor.get("window")
            if a_elem:
                # 录音开始时能核对到具体控件，就必须继续核对到同一个控件；
                # 读不到不等于“同一个”，因此这里不放宽。
                if not c_elem or not _cf.CFEqual(c_elem, a_elem):
                    return False
            if a_win:
                if not c_win or not _cf.CFEqual(c_win, a_win):
                    return False
            # 应用本身不暴露控件：同应用即可，跨应用仍拒绝。
            return True
        finally:
            self.release_focus_anchor(current)

    def release_focus_anchor(self, anchor: Optional[Dict[str, Any]]):
        """释放焦点锚点占用的底层引用"""
        with self._focus_anchor_lock:
            if anchor:
                for k in ("element", "window"):
                    ref = anchor.get(k)
                    if ref and isinstance(ref, ctypes.c_void_p) and ref.value:
                        try:
                            _cf.CFRelease(ref)
                        except Exception:
                            pass
                anchor.clear()

    def _read_ax_text_strict(self, elem):
        val = ctypes.c_void_p()
        try:
            if _app_services.AXUIElementCopyAttributeValue(elem, _ATTR_VALUE, ctypes.byref(val)) != 0 or not val.value:
                return None
            if _cf.CFGetTypeID(val.value) != _cf.CFStringGetTypeID():
                return None
            size = _cf.CFStringGetLength(val.value) * 4 + 1
            buf = ctypes.create_string_buffer(size)
            if not _cf.CFStringGetCString(val.value, buf, size, kCFStringEncodingUTF8):
                return None
            text = buf.value.decode('utf-8', errors='strict')
            return text if _utf16_len(text) == _cf.CFStringGetLength(val.value) else None
        except Exception:
            return None
        finally:
            if val.value:
                _cf.CFRelease(val)

    def read_verified_cursor(self, anchor):
        """Return the collapsed UTF-16 caret only when the anchored target is readable."""
        if not self.is_available():
            return None
        # Per-thread, per-injector fixed codes; never retain text or positions.
        diag = self.__dict__.setdefault('_cursor_diagnostic_local', __import__('threading').local())
        diag.cursor_reason = 'exception'
        try:
            if not self.is_focus_anchor_matched(anchor):
                diag.cursor_reason = 'focus_initial'
                return None
            elem = anchor['element']
            if self._get_string_attribute(elem, _ATTR_SUBROLE) == 'AXSecureTextField':
                diag.cursor_reason = 'secure'
                return None
            r = self._get_range_attribute(elem, _ATTR_SELECTED_TEXT_RANGE)
            text = self._read_ax_text_strict(elem)
            if text is None or r is None or r.length != 0 or r.location < 0 or r.location > _utf16_len(text):
                # Selection safety takes precedence over text readability. A
                # text_unreadable result therefore guarantees a known collapsed
                # nonnegative range, not an unreadable or selected range.
                if r is None:
                    diag.cursor_reason = 'range_unreadable'
                elif r.length != 0:
                    diag.cursor_reason = 'selection'
                elif r.location < 0:
                    diag.cursor_reason = 'bounds'
                elif text is None:
                    diag.cursor_reason = 'text_unreadable'
                else:
                    diag.cursor_reason = 'bounds'
                return None
            if not self.is_focus_anchor_matched(anchor):
                diag.cursor_reason = 'focus_final'
                return None
            # Reject positions in the middle of a surrogate pair.
            try:
                text.encode('utf-16-le')[:r.location * 2].decode('utf-16-le')
            except UnicodeDecodeError:
                diag.cursor_reason = 'surrogate'
                return None
            diag.cursor_reason = 'ok'
            return r.location
        except Exception:
            diag.cursor_reason = 'exception'
            return None

    def voice_delete_context_matches(self, anchor, cursor, expected, before_select=False, target=None):
        """只读核对近期灵动文字归属；不修改焦点、光标、选区或正文。"""
        if not self.is_available():
            return False
        try:
            if type(cursor) is not int or cursor < 0 or not isinstance(expected, str) or not expected:
                return False
            with self._focus_anchor_lock:
                if (not isinstance(anchor, dict)
                        or not all(anchor.get(k) for k in ('pid', 'element', 'window'))
                        or not self._is_focus_anchor_matched_locked(anchor)):
                    return False
                if target is not None:
                    if (target.get('pid') != anchor['pid']
                            or not target.get('element') or not target.get('window')
                            or not _cf.CFEqual(target['element'], anchor['element'])
                            or not _cf.CFEqual(target['window'], anchor['window'])):
                        return False
                elem = anchor['element']
                if self._get_string_attribute(elem, _ATTR_SUBROLE) == 'AXSecureTextField':
                    return False
                value = self._read_ax_text_strict(elem)
                selected = self._get_range_attribute(elem, _ATTR_SELECTED_TEXT_RANGE)
                if value is None or selected is None:
                    return False
                encoded = value.encode('utf-16-le')
                needle = expected.encode('utf-16-le')
                start, end = cursor * 2 - len(needle), cursor * 2
                if start < 0 or end > len(encoded) or encoded[start:end] != needle:
                    return False
                encoded[:start].decode('utf-16-le')
                encoded[:end].decode('utf-16-le')
                snapshot = (selected.location, selected.length)
                if before_select:
                    if snapshot != (cursor, 0):
                        return False
                elif snapshot != (0, _utf16_len(value)):
                    return False  # 仅原控件真正全选，不把旧时间戳当当前选区。
                # 锚点引用由同一锁保护；查询期间的正文/选区/secure/焦点变化均拒绝。
                if self._read_ax_text_strict(elem) != value:
                    return False
                again = self._get_range_attribute(elem, _ATTR_SELECTED_TEXT_RANGE)
                return bool(again and (again.location, again.length) == snapshot
                            and self._get_string_attribute(elem, _ATTR_SUBROLE) != 'AXSecureTextField'
                            and self._is_focus_anchor_matched_locked(anchor))
        except Exception:
            return False

    def supports_verified_draft_replacement(self, anchor):
        """Read-only capability preflight; a readable caret alone is insufficient."""
        if not self.is_available():
            return None
        try:
            with self._focus_anchor_lock:
                if (not isinstance(anchor, dict)
                        or not all(anchor.get(k) for k in ('pid', 'element', 'window'))
                        or not self._is_focus_anchor_matched_locked(anchor)):
                    return None
                elem = anchor['element']
                if self._get_string_attribute(elem, _ATTR_SUBROLE) == 'AXSecureTextField':
                    return None
                supported = (self._is_attribute_settable(elem, _ATTR_SELECTED_TEXT_RANGE)
                             and self._is_attribute_settable(elem, _ATTR_SELECTED_TEXT))
                if (not self._is_focus_anchor_matched_locked(anchor)
                        or self._get_string_attribute(elem, _ATTR_SUBROLE) == 'AXSecureTextField'):
                    return None
                return bool(supported)
        except Exception:
            return None

    def replace_verified_text(self, anchor, cursor, expected, replacement):
        """Best-effort guarded AX replace; AX offers no atomic compare-and-swap."""
        if not self.is_available():
            return False
        selection_attempted = False
        replaced = False
        # [DEBUG-HERMES] Fixed codes only; never retain text or exceptions.
        diag = self.__dict__.setdefault('_cursor_diagnostic_local', __import__('threading').local())
        diag.replace_reason = self._replace_debug_reason = 'replace_failed'
        try:
            if not expected or not isinstance(cursor, int) or cursor < 0:
                return False
            diag.cursor_reason = 'unavailable'
            current_cursor = self.read_verified_cursor(anchor)
            if current_cursor != cursor:
                self._replace_debug_reason = 'replace_cursor_mismatch'
                reason = diag.cursor_reason if current_cursor is None else 'position_mismatch'
                if reason not in {'focus_initial', 'secure', 'range_unreadable', 'text_unreadable',
                                  'selection', 'bounds', 'focus_final', 'surrogate', 'exception'}:
                    reason = 'unavailable' if current_cursor is None else 'position_mismatch'
                diag.replace_reason = 'replace_cursor_1_' + reason
                return False
            elem = anchor['element']
            value = self._read_ax_text_strict(elem)
            if value is None:
                diag.replace_reason = self._replace_debug_reason = 'replace_content_unreadable'
                return False
            encoded = value.encode('utf-16-le')
            needle = expected.encode('utf-16-le')
            start = cursor * 2 - len(needle)
            if start < 0 or encoded[start:cursor * 2] != needle:
                diag.replace_reason = self._replace_debug_reason = 'replace_content_mismatch'
                return False
            encoded[:start].decode('utf-16-le')
            if not self._is_attribute_settable(elem, _ATTR_SELECTED_TEXT_RANGE) or not self._is_attribute_settable(elem, _ATTR_SELECTED_TEXT):
                diag.replace_reason = self._replace_debug_reason = 'replace_ax_not_settable'
                return False
            diag.cursor_reason = 'unavailable'
            current_cursor = self.read_verified_cursor(anchor)
            if current_cursor != cursor:
                self._replace_debug_reason = 'replace_cursor_mismatch'
                reason = diag.cursor_reason if current_cursor is None else 'position_mismatch'
                if reason not in {'focus_initial', 'secure', 'range_unreadable', 'text_unreadable',
                                  'selection', 'bounds', 'focus_final', 'surrogate', 'exception'}:
                    reason = 'unavailable' if current_cursor is None else 'position_mismatch'
                diag.replace_reason = 'replace_cursor_2_' + reason
                return False
            selection_attempted = True
            if self._set_range_attribute(elem, _ATTR_SELECTED_TEXT_RANGE, CFRange(start // 2, len(needle) // 2)) != 0:
                diag.replace_reason = self._replace_debug_reason = 'replace_selection_set_failed'
                return False
            selected = self._get_range_attribute(elem, _ATTR_SELECTED_TEXT_RANGE)
            if (not selected or selected.location != start // 2 or selected.length != len(needle) // 2
                    or not self.is_focus_anchor_matched(anchor)
                    or self._read_ax_text_strict(elem) != value):
                diag.replace_reason = self._replace_debug_reason = 'replace_selection_verify_failed'
                return False
            cf_text = _cfstr(replacement)
            if not cf_text:
                diag.replace_reason = self._replace_debug_reason = 'replace_write_failed'
                return False
            try:
                replaced = _app_services.AXUIElementSetAttributeValue(elem, _ATTR_SELECTED_TEXT, cf_text) == 0
                if not replaced:
                    diag.replace_reason = self._replace_debug_reason = 'replace_write_failed'
                return replaced
            finally:
                _cf.CFRelease(cf_text)
        except Exception:
            return False
        finally:
            if selection_attempted and not replaced:
                try:
                    # AX has no atomic compare-and-set: never restore without a
                    # readable matching range and the original focused target.
                    if self.is_focus_anchor_matched(anchor):
                        selected = self._get_range_attribute(elem, _ATTR_SELECTED_TEXT_RANGE)
                        if (selected and selected.location == start // 2
                                and selected.length == len(needle) // 2
                                and self.is_focus_anchor_matched(anchor)):
                            self._set_range_attribute(elem, _ATTR_SELECTED_TEXT_RANGE, CFRange(cursor, 0))
                except Exception:
                    pass

    def insert_text(self, text: str, focus_anchor=None) -> bool:
        """A-1：跨输入法语音定稿的 AX 直写（对照微信输入法 insertTextAtSelection）。

        仅在宿主没有灵动输入控制器时由上层调用：不走输入法协议，直接把定稿写入
        当前焦点元素。先试 AXSelectedText（等价「在光标处插入」），不可写时退到
        读整段 AXValue + 选区 → 拼入文本 → 整体写回。返回 False 时上层再降级粘贴。
        """
        if not text:
            return False
        if not self.is_available():
            return False
        if focus_anchor is not None and not self.is_focus_anchor_matched(focus_anchor):
            return False
        elem = None
        try:
            elem = self._get_focused_element(force_refresh=True)
            if not elem:
                return False
            if self._get_string_attribute(elem, _ATTR_SUBROLE) == 'AXSecureTextField':
                return False
            cf_text = _cfstr(text)
            if not cf_text:
                return False
            try:
                if self._is_attribute_settable(elem, _ATTR_SELECTED_TEXT):
                    if _app_services.AXUIElementSetAttributeValue(elem, _ATTR_SELECTED_TEXT, cf_text) == 0:
                        self.stats["direct_insert_success"] += 1
                        return True
                current_value = self._read_ax_text_strict(elem)
                if current_value is None:
                    return False
                sel = self._get_range_attribute(elem, _ATTR_SELECTED_TEXT_RANGE)
                if sel is None or sel.location < 0 or sel.length < 0:
                    return False
                encoded = current_value.encode('utf-16-le')
                start = sel.location * 2
                end = (sel.location + sel.length) * 2
                if start > len(encoded) or end > len(encoded):
                    return False
                before = encoded[:start].decode('utf-16-le')
                after = encoded[end:].decode('utf-16-le')
                if not self._is_attribute_settable(elem, _ATTR_VALUE):
                    return False
                merged = _cfstr(before + text + after)
                if not merged:
                    return False
                try:
                    if _app_services.AXUIElementSetAttributeValue(elem, _ATTR_VALUE, merged) != 0:
                        return False
                finally:
                    _cf.CFRelease(merged)
                self._set_range_attribute(elem, _ATTR_SELECTED_TEXT_RANGE,
                                          CFRange(_utf16_len(before) + _utf16_len(text), 0))
                self.stats["direct_insert_success"] += 1
                return True
            finally:
                _cf.CFRelease(cf_text)
        except Exception:
            return False
        finally:
            if elem:
                try:
                    _cf.CFRelease(elem)
                except Exception:
                    pass

    def _focused_is_secure_field(self) -> bool:
        """焦点元素是否为密码框（AXSecureTextField）。跨输入法旁路写入前统一用它拦截。"""
        elem = None
        try:
            elem = self._get_focused_element(force_refresh=True)
            if not elem:
                return False
            return self._get_string_attribute(elem, _ATTR_SUBROLE) == 'AXSecureTextField'
        except Exception:
            return False
        finally:
            if elem:
                try:
                    _cf.CFRelease(elem)
                except Exception:
                    pass

    @staticmethod
    def _snapshot_pasteboard_items(pb) -> list:
        """把剪贴板每个 item 的花样与字节读成纯数据。

        NSPasteboardItem 对象绑定在写出它的剪贴板上，清空后回写同一对象会抛
        NSInvalidArgumentException（It is already associated with another pasteboard），
        所以必须读成字节，还原时新建 NSPasteboardItem 再写回。
        """
        snapshot = []
        try:
            items = pb.pasteboardItems() or []
        except Exception:
            return snapshot
        for item in items:
            pairs = []
            try:
                types = list(item.types() or [])
            except Exception:
                types = []
            for t in types:
                try:
                    data = item.dataForType_(t)
                except Exception:
                    data = None
                if data is not None:
                    try:
                        pairs.append((t, bytes(data)))
                    except Exception:
                        pass
            if pairs:
                snapshot.append(pairs)
        return snapshot

    @staticmethod
    def _restore_pasteboard_items(pb, snapshot) -> None:
        pb.clearContents()
        for pairs in snapshot:
            try:
                item = AppKit.NSPasteboardItem.alloc().init()
            except Exception:
                continue
            wrote = False
            for t, data in pairs:
                try:
                    nsdata = AppKit.NSData.dataWithBytes_length_(data, len(data))
                    if item.setData_forType_(nsdata, t):
                        wrote = True
                except Exception:
                    pass
            if wrote:
                try:
                    pb.writeObjects_([item])
                except Exception:
                    pass

    def insert_text_via_paste(self, text: str, focus_anchor=None) -> bool:
        """A-1 降级：剪贴板 + 合成 ⌘V（对照微信输入法「复制粘贴」路径），随后尽力还原剪贴板。"""
        if not text or not self.is_available():
            return False
        if focus_anchor is not None and not self.is_focus_anchor_matched(focus_anchor):
            return False
        if self._focused_is_secure_field():
            return False
        try:
            pb = AppKit.NSPasteboard.generalPasteboard()
            saved_snapshot = self._snapshot_pasteboard_items(pb)
            pb.clearContents()
            pb.setString_forType_(text, AppKit.NSPasteboardTypeString)
            front = AppKit.NSWorkspace.sharedWorkspace().frontmostApplication()
            pid = front.processIdentifier() if front else 0
            posted = False
            for down in (True, False):
                ev = _cg.CGEventCreateKeyboardEvent(None, _KVK_ANSI_V, down)
                if not ev:
                    continue
                try:
                    _cg.CGEventSetFlags(ev, _CMD_FLAG)
                    if pid > 0:
                        _cg.CGEventPostToPid(pid, ev)
                    else:
                        _cg.CGEventPost(0, ev)
                    posted = True
                finally:
                    _cf.CFRelease(ev)
                time.sleep(0.02)
            time.sleep(0.15)
            try:
                self._restore_pasteboard_items(pb, saved_snapshot)
            except Exception:
                pass
            if posted:
                self.stats["fallback_count"] += 1
            return posted
        except Exception:
            return False

    def replace_draft(self, num_backspaces: int, new_text: str) -> bool:
        """Legacy unanchored injection is disabled; fail closed."""
        return False

    def get_focused_context(self, max_chars: int = 120, force_refresh: bool = False) -> Optional[Dict[str, Any]]:
        """
        获取当前前台应用焦点输入框上下文（读屏补全与环境感知）。
        force_refresh=True 时绕过 0.8s 进程级焦点元素缓存，用于密码框与定稿前安全复核。
        """
        if not self.is_available():
            return None
        front_app = AppKit.NSWorkspace.sharedWorkspace().frontmostApplication()
        app_name = front_app.localizedName() if front_app else ""
        bundle_id = front_app.bundleIdentifier() if front_app else ""

        elem = self._get_focused_element(force_refresh=force_refresh)
        if not elem:
            return {
                "app_name": app_name,
                "bundle_id": bundle_id,
                "role": "",
                "text_before": "",
                "selected_text": "",
                "text_after": "",
                "is_secure": False,
            }

        try:
            role = self._get_string_attribute(elem, _ATTR_ROLE)
            subrole = self._get_string_attribute(elem, _ATTR_SUBROLE)
            is_secure = (subrole == "AXSecureTextField")

            if is_secure:
                return {
                    "app_name": app_name,
                    "bundle_id": bundle_id,
                    "role": role,
                    "text_before": "",
                    "selected_text": "",
                    "text_after": "",
                    "is_secure": True,
                }

            full_val = self._get_string_attribute(elem, _ATTR_VALUE)
            sel_range = self._get_range_attribute(elem, _ATTR_SELECTED_TEXT_RANGE)
            selected_text = self._get_string_attribute(elem, _ATTR_SELECTED_TEXT)

            text_before = ""
            text_after = ""
            if full_val and sel_range is not None:
                loc_py = _utf16_offset_to_py_index(full_val, sel_range.location)
                end_loc_py = _utf16_offset_to_py_index(full_val, sel_range.location + sel_range.length)
                # UTF-16 映射换算后字符安全切片 (完美兼容 Emoji、生僻字与多字节码点)
                start_idx = max(0, loc_py - max_chars)
                text_before = full_val[start_idx:loc_py]
                end_idx = min(len(full_val), end_loc_py + max_chars)
                text_after = full_val[end_loc_py:end_idx]

            return {
                "app_name": app_name,
                "bundle_id": bundle_id,
                "role": role,
                "text_before": text_before,
                "selected_text": selected_text,
                "text_after": text_after,
                "is_secure": False,
            }
        finally:
            _cf.CFRelease(elem)

    def _primary_screen_height(self) -> float:
        screens = AppKit.NSScreen.screens() or []
        for scr in screens:
            f = scr.frame()
            if abs(f.origin.x) < 0.5 and abs(f.origin.y) < 0.5:
                return float(f.size.height)
        if screens:
            return float(screens[0].frame().size.height)
        main_scr = AppKit.NSScreen.mainScreen()
        return float(main_scr.frame().size.height) if main_scr else 1440.0

    @staticmethod
    def _is_valid_ax_caret(r: CGRect) -> bool:
        return (
            2.0 < r.size.height <= 40.0
            and abs(r.origin.y) < 16000.0
            and (r.origin.x != 0.0 or r.origin.y != 0.0)
        )

    def _bounds_for_cf_range(self, elem, cf_range: CFRange) -> Optional[CGRect]:
        if not elem or cf_range.location < 0 or cf_range.length < 0:
            return None
        ax_val = _app_services.AXValueCreate(kAXValueCFRangeType, ctypes.byref(cf_range))
        if not ax_val:
            return None
        b_val = ctypes.c_void_p()
        try:
            err = _app_services.AXUIElementCopyParameterizedAttributeValue(
                elem, _ATTR_BOUNDS_FOR_RANGE, ax_val, ctypes.byref(b_val)
            )
            if err == 0 and b_val.value:
                r = CGRect()
                ok = _app_services.AXValueGetValue(b_val.value, kAXValueCGRectType, ctypes.byref(r))
                if ok and self._is_valid_ax_caret(r):
                    return r
        finally:
            if b_val.value:
                _cf.CFRelease(b_val.value)
            _cf.CFRelease(ax_val)
        return None

    def _probe_focused_element_bounds(
        self, focused, scr_h: float
    ) -> Tuple[Optional[Tuple[float, float, float, float]], str, bool]:
        """探测单个焦点元素的光标矩形（caret）或整框几何（box）。"""
        res = None
        source = "none"
        has_sel = False

        # 1a. TextMarker 协议（WebKit / Safari / 部分 Electron）
        m_val = ctypes.c_void_p()
        if _app_services.AXUIElementCopyAttributeValue(focused, _ATTR_SELECTED_TEXT_MARKER_RANGE, ctypes.byref(m_val)) == 0:
            if m_val.value:
                has_sel = True
                b_val = ctypes.c_void_p()
                try:
                    if _app_services.AXUIElementCopyParameterizedAttributeValue(
                        focused, _ATTR_BOUNDS_FOR_TEXT_MARKER_RANGE, m_val.value, ctypes.byref(b_val)
                    ) == 0 and b_val.value:
                        r = CGRect()
                        ok = _app_services.AXValueGetValue(b_val.value, kAXValueCGRectType, ctypes.byref(r))
                        if ok and self._is_valid_ax_caret(r):
                            res = (r.origin.x, scr_h - r.origin.y - r.size.height, r.size.width, r.size.height)
                            source = "caret"
                finally:
                    if b_val.value:
                        _cf.CFRelease(b_val.value)
                    _cf.CFRelease(m_val.value)

        # 1b. SelectedTextRange + AXBoundsForRange（含 0 长度失败时的单字符回退）
        if res is None:
            r_val = ctypes.c_void_p()
            if _app_services.AXUIElementCopyAttributeValue(focused, _ATTR_SELECTED_TEXT_RANGE, ctypes.byref(r_val)) == 0:
                if r_val.value:
                    has_sel = True
                    b_val = ctypes.c_void_p()
                    try:
                        if _app_services.AXUIElementCopyParameterizedAttributeValue(
                            focused, _ATTR_BOUNDS_FOR_RANGE, r_val.value, ctypes.byref(b_val)
                        ) == 0 and b_val.value:
                            r = CGRect()
                            ok = _app_services.AXValueGetValue(b_val.value, kAXValueCGRectType, ctypes.byref(r))
                            if ok and self._is_valid_ax_caret(r):
                                res = (r.origin.x, scr_h - r.origin.y - r.size.height, r.size.width, r.size.height)
                                source = "caret"
                        if res is None:
                            sel_range = CFRange()
                            if _app_services.AXValueGetValue(r_val.value, kAXValueCFRangeType, ctypes.byref(sel_range)) and sel_range.location >= 0:
                                if sel_range.length == 0:
                                    if sel_range.location > 0:
                                        cr = self._bounds_for_cf_range(focused, CFRange(sel_range.location - 1, 1))
                                        if cr is not None:
                                            res = (cr.origin.x + cr.size.width, scr_h - cr.origin.y - cr.size.height, 2.0, cr.size.height)
                                            source = "caret"
                                    if res is None:
                                        cr = self._bounds_for_cf_range(focused, CFRange(sel_range.location, 1))
                                        if cr is not None:
                                            res = (cr.origin.x, scr_h - cr.origin.y - cr.size.height, 2.0, cr.size.height)
                                            source = "caret"
                                elif sel_range.length > 0:
                                    cr = self._bounds_for_cf_range(focused, CFRange(sel_range.location, 1))
                                    if cr is not None:
                                        res = (cr.origin.x, scr_h - cr.origin.y - cr.size.height, 2.0, cr.size.height)
                                        source = "caret"
                    finally:
                        if b_val.value:
                            _cf.CFRelease(b_val.value)
                        _cf.CFRelease(r_val.value)

        # 2. 兜底获取输入框 (Element) 控件整框几何
        if res is None:
            pos_val = ctypes.c_void_p()
            size_val = ctypes.c_void_p()
            pt = CGPoint()
            sz = CGSize()
            got_p = False
            got_s = False
            if _app_services.AXUIElementCopyAttributeValue(focused, _ATTR_POSITION, ctypes.byref(pos_val)) == 0:
                if pos_val.value:
                    got_p = _app_services.AXValueGetValue(pos_val.value, kAXValueCGPointType, ctypes.byref(pt))
                    _cf.CFRelease(pos_val.value)
            if _app_services.AXUIElementCopyAttributeValue(focused, _ATTR_SIZE, ctypes.byref(size_val)) == 0:
                if size_val.value:
                    got_s = _app_services.AXValueGetValue(size_val.value, kAXValueCGSizeType, ctypes.byref(sz))
                    _cf.CFRelease(size_val.value)
            if got_p and got_s and sz.width > 5.0 and sz.height > 5.0:
                res = (pt.x, scr_h - pt.y - sz.height, sz.width, sz.height)
                source = "box"

        return res, source, has_sel

    def get_focused_input_bounds(self, target_pid: Optional[int] = None) -> Optional[Tuple[float, float, float, float]]:
        """
        获取当前前台激活输入框或光标的屏幕绝对包围盒 (x, y, width, height)。
        完全线程独立，不复用且不污染文本直写的 _cached_elem，杜绝并发释放导致的 SIGTRAP 闪退。
        支持 Application + SystemWide 双通道，以及 TextMarker / Range / 单字符回退。
        """
        if not self.is_available():
            return None
        own_pid = os.getpid()
        focused_app = ctypes.c_void_p()
        focused_sys = ctypes.c_void_p()
        try:
            pid = None
            if target_pid is not None and int(target_pid) != own_pid:
                pid = int(target_pid)
            else:
                front_app = AppKit.NSWorkspace.sharedWorkspace().frontmostApplication()
                if front_app:
                    f_pid = int(front_app.processIdentifier())
                    if f_pid != own_pid:
                        pid = f_pid

            if pid:
                app_elem = _app_services.AXUIElementCreateApplication(pid)
                if app_elem:
                    try:
                        _app_services.AXUIElementCopyAttributeValue(
                            app_elem, _ATTR_FOCUSED_UI_ELEMENT, ctypes.byref(focused_app)
                        )
                    finally:
                        _cf.CFRelease(app_elem)

            scr_h = self._primary_screen_height()
            best_elem = None
            best_res = None
            best_source = "none"
            best_has_sel = False

            if focused_app.value:
                best_elem = focused_app.value
                best_res, best_source, best_has_sel = self._probe_focused_element_bounds(focused_app.value, scr_h)

            if best_source != "caret":
                sys_wide = _app_services.AXUIElementCreateSystemWide()
                if sys_wide:
                    try:
                        _app_services.AXUIElementCopyAttributeValue(
                            sys_wide, _ATTR_FOCUSED_UI_ELEMENT, ctypes.byref(focused_sys)
                        )
                    finally:
                        _cf.CFRelease(sys_wide)
                if focused_sys.value:
                    sys_pid = ctypes.c_int(-1)
                    _app_services.AXUIElementGetPid(focused_sys.value, ctypes.byref(sys_pid))
                    same_as_app = bool(focused_app.value and _cf.CFEqual(focused_app.value, focused_sys.value))
                    if sys_pid.value != own_pid and not same_as_app:
                        sys_res, sys_source, sys_has_sel = self._probe_focused_element_bounds(focused_sys.value, scr_h)
                        rank = {"none": 0, "box": 1, "caret": 2}
                        if rank.get(sys_source, 0) > rank.get(best_source, 0) or best_elem is None:
                            best_elem = focused_sys.value
                            best_res, best_source, best_has_sel = sys_res, sys_source, sys_has_sel

            if best_elem is not None:
                try:
                    self._log_bounds_once(best_elem, best_has_sel, best_source, best_res)
                except Exception:
                    pass
            return best_res
        except Exception:
            return None
        finally:
            if focused_app.value:
                _cf.CFRelease(focused_app.value)
            if focused_sys.value:
                _cf.CFRelease(focused_sys.value)
