"""
本地流体式输入法 (Two-Pass 真流式跟字 + SenseVoiceSmall 原生标点定稿 + 蓝牙耳机轻声感知)
1. 真正实现“字幕跟着语音走”：
   - 说话过程中：流式 Transducer 引擎每 80ms 刷新文字，字跟着嘴巴实时跳出来
   - 停顿 240ms 瞬间：阿里 SenseVoiceSmall 在 25ms 内无感完成整句标点定稿与同音纠错
2. 蓝牙耳机深度支持：
   - 优先绑定用户蓝牙耳机 (如 soundcore C50i / AirPods)
   - 专为安静办公室轻声细语调优拾音门限，小声说话即敏锐感知
   - 锁定 language="zh"，防静音虚假识别，绝不乱跳日文/英文
3. 错了秒改（零挫败感修改体系）：
   - 对着麦克风说「删掉上一句 / 撤回」或「把XX改成YY」，自动退格秒改
   - 快捷键【Option + Z】一键撤回刚定稿的整句话
4. 零冲突全局热键与原生流体球：
   - 连按两下 Option (⌥ ⌥) 开启/停止；Esc 强制退出录音；右键圆球退出程序
"""

import sys
import os
import subprocess

# 确保 venv 依赖包路径始终在 sys.path 首位 (无论通过 ./venv/bin/python 还是 Lingdong Bundle 启动)
_SITE_PACKAGES = os.path.join(os.path.dirname(os.path.abspath(__file__)), "venv/lib/python3.12/site-packages")
if os.path.exists(_SITE_PACKAGES) and _SITE_PACKAGES not in sys.path:
    sys.path.insert(0, _SITE_PACKAGES)

# macOS 26/27 MenuBarAgent 要求宿主具备独立 .app Bundle 才允许在顶部菜单栏显示 (防止 raw python 二进制被归入 Disallowed)
_BUNDLE_EXEC = os.path.join(os.path.dirname(os.path.abspath(__file__)), "venv/Lingdong.app/Contents/MacOS/Lingdong")
if os.path.exists(_BUNDLE_EXEC) and os.path.basename(sys.executable) != "Lingdong":
    os.environ["PYTHONPATH"] = _SITE_PACKAGES
    os.execv(_BUNDLE_EXEC, [_BUNDLE_EXEC] + sys.argv)

import re
import json
import time
import math
import queue
import collections
import ctypes
import ctypes.util
import threading
import tempfile
import objc
import numpy as np
import sounddevice as sd
import sherpa_onnx
import webview
import AppKit
import Quartz
import Foundation

# ⚡️ 商业级规范：后台守护进程强制采用 Accessory 模式（彻底隐藏 macOS Dock 栏图标，仅驻留菜单栏与悬浮窗）
try:
    _cur_app = AppKit.NSApplication.sharedApplication()
    _cur_app.setActivationPolicy_(AppKit.NSApplicationActivationPolicyAccessory)
except Exception:
    pass

from platform_adapter import get_platform_injector
from ipc.lingdong_ipc_client import LingdongIPCClient, ensure_lingdong_ime_selected

# 光标 JSON 的唯一判定规则（纯函数，无 GUI 依赖）；打包进 daemon 时退化为包内相对导入
try:
    from caret_policy import (
        is_fresh as caret_is_fresh,
        is_recent as caret_is_recent,
        appkit_point,
        centered_x,
        anchor_is_usable,
        bundle_matches,
        select_anchor_source,
    )
except ImportError:  # pragma: no cover - 仅包内导入路径
    from .caret_policy import (
        is_fresh as caret_is_fresh,
        is_recent as caret_is_recent,
        appkit_point,
        centered_x,
        anchor_is_usable,
        bundle_matches,
        select_anchor_source,
    )

APP_BRAND_NAME = "灵动输入法"
APP_VERSION = "2.3.84"

# ---- 语音键单击/双击/长按语义（纯函数，便于离线单测） ----

def _diag_text(stage, session_id, text, screen_ctx=""):
    """Opt-in diagnostic: records stage text locally only when LINGDONG_STAGE_TEXT_LOG=1."""
    if os.environ.get("LINGDONG_STAGE_TEXT_LOG") != "1":
        return
    try:
        import json as _json, time as _time
        with open("/tmp/lingdong_stage_text.log", "a", encoding="utf-8") as f:
            f.write(_json.dumps({
                "t": _time.strftime("%Y-%m-%dT%H:%M:%S"),
                "session": session_id, "stage": stage,
                "screen_has_lixiang": "立项" in (screen_ctx or ""),
                "screen_tail": (screen_ctx or "")[-40:],
                "text": text,
            }, ensure_ascii=False) + "\n")
    except Exception:
        pass

HOTKEY_HOLD_SECONDS = 0.20   # 按住超过这么久 = 长按即按即说（松开即停、定稿）
HOTKEY_TAP_WINDOW = 0.35     # 单击松开后等第二击的时间窗；等不到就按误触丢弃


def decide_hotkey_release(press_duration, other_key=False, is_hold=False, tap_age=None,
                          was_recording=False, unresolved_tap=False,
                          hold_seconds=HOTKEY_HOLD_SECONDS,
                          tap_window=HOTKEY_TAP_WINDOW):
    """把一次“松开语音键”判成一个唯一动作。

    combo_cancel   这次按压夹带了别的键（组合快捷键）→ 取消，不录音不上屏
    hold_commit    长按松开 → 停止并定稿（即按即停）
    free_talk_stop 已经在录音时的单击 → 立刻停止常开录音
    double_tap_on  双击窗口内的第二击 → 自由畅谈常开
    tap_wait       单击第一下 → 挂起等第二击，超时丢弃这段录音

    unresolved_tap：上一次单击已过窗口、但它的超时还没跑（超时线程被拖延）。
    这种录音来源是误触，不能因为“正在录音”就按停止定稿处理。
    """
    if other_key:
        return 'combo_cancel'
    if is_hold or press_duration >= hold_seconds:
        return 'hold_commit'
    if tap_age is not None and 0.0 <= tap_age <= tap_window:
        return 'double_tap_on'
    if unresolved_tap:
        return 'tap_wait'
    if was_recording:
        return 'free_talk_stop'
    return 'tap_wait'


# ---- CoreAudio 设备连接方式识别（内置 / 蓝牙 / 有线），按设备名缓存，首次约 50ms ----
class _AOPA(ctypes.Structure):
    _fields_ = [("sel", ctypes.c_uint32), ("scope", ctypes.c_uint32), ("elem", ctypes.c_uint32)]


_DEVICE_TYPE_CACHE = {}


def _fcc(s: str) -> int:
    return int.from_bytes(s.encode("ascii"), "big")


def _coreaudio_transports() -> dict:
    """返回 {设备名: 连接方式四字码}，如 'blue' 蓝牙、'bltn' 内置、'usb ' USB"""
    out = {}
    try:
        ca = ctypes.cdll.LoadLibrary("/System/Library/Frameworks/CoreAudio.framework/CoreAudio")
        cf = ctypes.cdll.LoadLibrary("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")
        ca.AudioObjectGetPropertyDataSize.argtypes = [ctypes.c_uint32, ctypes.POINTER(_AOPA), ctypes.c_uint32, ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint32)]
        ca.AudioObjectGetPropertyData.argtypes = [ctypes.c_uint32, ctypes.POINTER(_AOPA), ctypes.c_uint32, ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint32), ctypes.c_void_p]
        cf.CFStringGetCString.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_long, ctypes.c_uint32]
        cf.CFRelease.argtypes = [ctypes.c_void_p]
        addr = _AOPA(_fcc("dev#"), _fcc("glob"), 0)
        size = ctypes.c_uint32(0)
        if ca.AudioObjectGetPropertyDataSize(1, ctypes.byref(addr), 0, None, ctypes.byref(size)):
            return out
        ids = (ctypes.c_uint32 * (size.value // 4))()
        if ca.AudioObjectGetPropertyData(1, ctypes.byref(addr), 0, None, ctypes.byref(size), ids):
            return out
        for did in ids:
            ref = ctypes.c_void_p()
            sz = ctypes.c_uint32(ctypes.sizeof(ref))
            a = _AOPA(_fcc("lnam"), _fcc("glob"), 0)
            if ca.AudioObjectGetPropertyData(did, ctypes.byref(a), 0, None, ctypes.byref(sz), ctypes.byref(ref)) or not ref.value:
                continue
            buf = ctypes.create_string_buffer(512)
            cf.CFStringGetCString(ref, buf, 512, 0x08000100)  # kCFStringEncodingUTF8
            cf.CFRelease(ref)
            t = ctypes.c_uint32(0)
            sz = ctypes.c_uint32(4)
            a = _AOPA(_fcc("tran"), _fcc("glob"), 0)
            ca.AudioObjectGetPropertyData(did, ctypes.byref(a), 0, None, ctypes.byref(sz), ctypes.byref(t))
            out[buf.value.decode("utf-8", "ignore")] = t.value.to_bytes(4, "big").decode("ascii", "ignore")
    except Exception as e:
        print(f"[CoreAudio] 读取设备连接方式失败: [详情已隐藏]", flush=True)
    return out


def _get_coreaudio_default_input_name() -> str:
    """返回当前系统默认音频输入的名称（直接实时查询 CoreAudio，不受 PortAudio 缓存影响）"""
    try:
        ca = ctypes.cdll.LoadLibrary("/System/Library/Frameworks/CoreAudio.framework/CoreAudio")
        cf = ctypes.cdll.LoadLibrary("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")
        ca.AudioObjectGetPropertyData.argtypes = [ctypes.c_uint32, ctypes.POINTER(_AOPA), ctypes.c_uint32, ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint32), ctypes.c_void_p]
        cf.CFStringGetCString.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_long, ctypes.c_uint32]
        cf.CFRelease.argtypes = [ctypes.c_void_p]

        addr = _AOPA(_fcc("dIn "), _fcc("glob"), 0)
        did = ctypes.c_uint32(0)
        sz = ctypes.c_uint32(4)
        if ca.AudioObjectGetPropertyData(1, ctypes.byref(addr), 0, None, ctypes.byref(sz), ctypes.byref(did)):
            return ""
        ref = ctypes.c_void_p()
        sz = ctypes.c_uint32(ctypes.sizeof(ref))
        a = _AOPA(_fcc("lnam"), _fcc("glob"), 0)
        if ca.AudioObjectGetPropertyData(did.value, ctypes.byref(a), 0, None, ctypes.byref(sz), ctypes.byref(ref)) or not ref.value:
            return ""
        buf = ctypes.create_string_buffer(512)
        cf.CFStringGetCString(ref, buf, 512, 0x08000100)
        cf.CFRelease(ref)
        return buf.value.decode("utf-8", "ignore")
    except Exception:
        return ""


def _follows_system_default_input(explicit_pick: bool, split_bt_audio: bool, selected_device_id, sys_default_is_bt: bool = False) -> bool:
    """系统默认输入设备变化时，当前收音目标是否需要跟着变（触发重开流）。

    手动指定了麦克风、或已有选中设备 ID 时，目标麦克风不随系统默认变化。
    开启蓝牙分离时只有新默认仍是蓝牙输入才不跟随；新默认是有线/USB/内置麦时照常跟随，
    否则插上有线耳麦后永远收不到新设备（耳机麦与内置麦之间的默认抖动同理不触发）。
    目标设备被拔掉的情况由“已保存设备不在设备列表”那条检查负责，不受本函数影响。
    """
    if explicit_pick or selected_device_id is not None:
        return False
    # 蓝牙分离的意图是“蓝牙默认时不跟过去收音”，不是“永远固定旧设备”：
    # 新系统默认是有线/内置麦时仍应跟随（老板 2026-12-08 家里插有线耳麦复现）。
    if split_bt_audio and sys_default_is_bt:
        return False
    return True


def _should_hot_switch_to_sys_default(
    dev_name: str,
    current_sys_default: str,
    explicit_pick: bool,
    split_bt_audio: bool,
    selected_device_id,
    saved_device_name: str = "",
    sys_default_is_bt: bool = False,
    saved_device_is_bt: bool = False,
) -> bool:
    """后台心跳巡检发现系统默认输入与当前收音麦不一致时，是否允许触发热切重开流。

    仅在真正处于「系统默认输入设备」自动跟随时才热切；
    任何固定麦（手动指定 / 已有选中设备 ID / 有效的 saved_device_name）
    或蓝牙分离拦截到蓝牙默认设备时，绝不因系统默认不一致而反切重开流。
    """
    if not current_sys_default or dev_name == current_sys_default:
        return False
    if not _follows_system_default_input(explicit_pick, split_bt_audio, selected_device_id, sys_default_is_bt):
        return False
    effective_saved = bool(saved_device_name) and not (
        split_bt_audio and saved_device_is_bt and not explicit_pick
    )
    if effective_saved:
        return False
    return True


def _compute_ac_rms(chunk) -> float:
    """去除直流偏置后的交流 RMS，仅用于 UI 动效电平计量，不改变识别/VAD 音频。"""
    if chunk is None or len(chunk) == 0:
        return 0.0
    arr = np.asarray(chunk, dtype=np.float32)
    if arr.size == 0:
        return 0.0
    ac = arr - float(np.mean(arr))
    val = float(np.sqrt(np.mean(ac * ac)))
    return val if math.isfinite(val) else 0.0


class _SpeechBandHPF:
    """二阶 Butterworth 高通滤波器 (fc=120Hz @ 16kHz)：滤除直流偏置与 50/60Hz 工频电流声，保住人声 110-200Hz 基频能量。"""

    def __init__(self, fc: float = 120.0, fs: float = 16000.0, q: float = 0.70710678):
        w0 = 2.0 * math.pi * fc / fs
        cw = math.cos(w0)
        alpha = math.sin(w0) / (2.0 * q)
        a0 = 1.0 + alpha
        self.b0 = ((1.0 + cw) * 0.5) / a0
        self.b1 = (-(1.0 + cw)) / a0
        self.b2 = ((1.0 + cw) * 0.5) / a0
        self.a1 = (-2.0 * cw) / a0
        self.a2 = (1.0 - alpha) / a0
        self._init = False
        self.x1 = self.x2 = self.y1 = self.y2 = 0.0

    def process_rms(self, chunk) -> float:
        if chunk is None or len(chunk) == 0:
            return 0.0
        arr = np.asarray(chunk, dtype=np.float32)
        if arr.size == 0:
            return 0.0
        vals = arr.tolist()
        if not self._init:
            v0 = float(vals[0])
            if math.isfinite(v0):
                self.x1 = self.x2 = v0
            self.y1 = self.y2 = 0.0
            self._init = True
            warm = min(32, len(vals) // 4)
        else:
            warm = 0
        b0, b1, b2, a1, a2 = self.b0, self.b1, self.b2, self.a1, self.a2
        x1, x2, y1, y2 = self.x1, self.x2, self.y1, self.y2
        s = 0.0
        cnt = 0
        for idx, v in enumerate(vals):
            if not math.isfinite(v):
                v = 0.0
            y = b0 * v + b1 * x1 + b2 * x2 - a1 * y1 - a2 * y2
            x2, x1 = x1, v
            y2, y1 = y1, y
            if idx >= warm:
                s += y * y
                cnt += 1
        self.x1, self.x2, self.y1, self.y2 = x1, x2, y1, y2
        if cnt == 0:
            return 0.0
        rms = math.sqrt(s / cnt)
        return rms if math.isfinite(rms) else 0.0


class _VisualEnergyMeter:
    """自适应 UI 动效电平表（120Hz 语音频带计量，滤工频但不削人声低频；hpf_fc=200 可对照旧口径）。"""

    def __init__(self, min_ref: float = 0.0015, hpf_fc: float = 120.0):
        self._min_ref = float(min_ref)
        self._floor = None
        self._peak_ref = max(self._min_ref, 0.0025)
        self._smooth = 0.0
        self._hpf = _SpeechBandHPF(fc=hpf_fc)

    def observe_chunk(self, chunk) -> float:
        return self.update(self._hpf.process_rms(chunk))

    def update(self, ac_rms: float) -> float:
        if not math.isfinite(ac_rms) or ac_rms < 0.0:
            ac_rms = 0.0
        if self._floor is None:
            # 高通后各路麦静音底噪均在 ~0.0005，限制初始基线避免首块即说话被吞没
            self._floor = min(ac_rms, 0.0015)
        elif ac_rms <= self._floor:
            self._floor = self._floor * 0.70 + ac_rms * 0.30
        elif ac_rms <= self._floor * 1.25:
            self._floor = self._floor * 0.96 + ac_rms * 0.04
        else:
            self._floor = self._floor * 0.997 + min(ac_rms, self._floor * 1.35 + 0.0003) * 0.003

        excess = max(0.0, ac_rms - self._floor * 1.25 - 0.00025)
        min_ref = max(self._min_ref, self._floor * 0.40)
        if excess > self._peak_ref:
            self._peak_ref = self._peak_ref * 0.40 + excess * 0.60
        else:
            self._peak_ref = max(min_ref, self._peak_ref * 0.992)

        ratio = min(1.2, excess / max(self._peak_ref, 1e-6))
        # 动效手感：低/中能量提高响应（0.60 次幂 + 1.05 增益），高能量仍封顶 0.96。
        # 静音不受影响——工频残余被 floor*1.25 余量吸收，excess≈0。
        target = min(0.96, (ratio ** 0.60) * 1.05) if ratio > 0.0 else 0.0
        if target >= self._smooth:
            self._smooth = self._smooth * 0.30 + target * 0.70
        else:
            self._smooth = self._smooth * 0.65 + target * 0.35
        return round(max(0.0, min(1.0, self._smooth)), 4)


def _device_transport_type(name: str) -> str:
    """按 macOS CoreAudio 官方物理传输协议判定硬件类型（100% 协议驱动，零品牌硬编码）：
    - 'bluetooth': 蓝牙协议 ('blue', 'blea')，通用全网所有品牌与自制蓝牙设备
    - 'wired': 物理有线/USB/外置声卡 ('usb ', 'pci ', 'thun', 'fire')
    - 'builtin': 苹果原生内置麦克风 ('bltn')
    - 'virtual': 虚拟声卡或 iPhone 连续互通 ('virt', 'ccwd', 'ccwl')
    """
    if name in _DEVICE_TYPE_CACHE:
        return _DEVICE_TYPE_CACHE[name]
    low = name.lower()
    code = _coreaudio_transports().get(name, "")
    if code in ("blue", "blea"):
        kind = "bluetooth"
    elif code in ("usb ", "pci ", "thun", "fire"):
        kind = "wired"
    elif code == "bltn":
        if any(k in low for k in ("外置", "耳机", "headset", "headphone", "line in", "3.5mm")):
            kind = "wired"
        else:
            kind = "builtin"
    elif code in ("virt", "ccwd", "ccwl", "airp"):
        kind = "virtual"
    else:
        # 兜底：仅当未读到 CoreAudio 属性时使用通用词根，严禁绑定任何特定商业品牌
        if any(k in low for k in ("bluetooth", "蓝牙")):
            kind = "bluetooth"
        elif any(k in low for k in ("内置", "macbook", "built-in", "internal")):
            kind = "builtin"
        else:
            kind = "wired"
    # A name-based fallback is provisional, not an observed transport. Retrying
    # after CoreAudio recovers must be able to select the correct audio profile.
    if code in {'blue', 'blea', 'usb ', 'pci ', 'thun', 'fire', 'bltn',
                'virt', 'ccwd', 'ccwl', 'airp'}:
        _DEVICE_TYPE_CACHE[name] = kind
    return kind


# 强引用保持防 GC
_GLOBAL_STATUS_ITEM = None
_GLOBAL_STATUS_MENU = None
_GLOBAL_MENU_HELPER = None


def request_accessibility_permission(prompt: bool = False):
    """检查辅助功能权限状态；默认静默检查绝不弹窗（仅当用户在菜单中主动点击请求时才弹窗引导）"""
    try:
        hs = ctypes.cdll.LoadLibrary(ctypes.util.find_library("ApplicationServices"))
        if not prompt:
            hs.AXIsProcessTrusted.restype = ctypes.c_bool
            hs.AXIsProcessTrusted.argtypes = []
            return bool(hs.AXIsProcessTrusted())
        cf = ctypes.cdll.LoadLibrary(ctypes.util.find_library("CoreFoundation"))
        cf.CFDictionaryCreate.restype = ctypes.c_void_p
        cf.CFDictionaryCreate.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_long, ctypes.c_void_p, ctypes.c_void_p]
        key = ctypes.c_void_p.in_dll(hs, "kAXTrustedCheckOptionPrompt")
        val = ctypes.c_void_p.in_dll(cf, "kCFBooleanTrue")
        keys = (ctypes.c_void_p * 1)(key.value)
        vals = (ctypes.c_void_p * 1)(val.value)
        opts = cf.CFDictionaryCreate(None, keys, vals, 1, None, None)
        hs.AXIsProcessTrustedWithOptions.argtypes = [ctypes.c_void_p]
        hs.AXIsProcessTrustedWithOptions.restype = ctypes.c_bool
        trusted = hs.AXIsProcessTrustedWithOptions(opts)
        print(f"[Permission] 辅助功能权限: {'已授权' if trusted else '未授权'}", flush=True)
        return bool(trusted)
    except Exception:
        return False


KEY_NAMES = {
    54: "外接 Alt/右 Command (54)",
    61: "右 Option 键 (61)",
    58: "左 Option 键 (58)",
    55: "左 Command 键 (55)",
    59: "左 Control 键 (59)",
    62: "右 Control 键 (62)",
    56: "左 Shift 键 (56)",
    60: "右 Shift 键 (60)",
    63: "Fn 功能键 (63)",
    42: "反斜杠 \\ (42)",
    49: "空格 Space (49)",
    36: "回车 Return (36)",
    48: "Tab 键 (48)",
    53: "Esc 键 (53)",
    51: "退格 Backspace (51)",
    96: "F5 键 (96)",
    97: "F6 键 (97)",
    98: "F7 键 (98)",
    100: "F8 键 (100)",
    101: "F9 键 (101)",
    109: "F10 键 (109)",
    103: "F11 键 (103)",
    111: "F12 键 (111)",
    50: "反引号 ` (50)",
}

# ---- 组合键自定义（⌃/⌥/⌘/⇧ + 任意字母、数字、功能键）------------------------------
# AppKit 的 NSEventModifierFlag* 与 Quartz 的 kCGEventFlagMask* 通用位相同，一套判定即可。
COMBO_MOD_ORDER = ("control", "option", "command", "shift")
COMBO_MOD_SYMBOL = {"control": "⌃", "option": "⌥", "command": "⌘", "shift": "⇧"}
COMBO_MOD_FLAG = {
    "control": 0x00040000,   # NSEventModifierFlagControl
    "option": 0x00080000,    # NSEventModifierFlagOption
    "shift": 0x00020000,     # NSEventModifierFlagShift
    "command": 0x00100000,   # NSEventModifierFlagCommand
}
COMBO_MOD_KEYCODES = {"control": (59, 62), "option": (58, 61),
                      "command": (54, 55), "shift": (56, 60)}
# 主键在界面上只显示一个短标签，不显示 raw keycode。
KEY_SHORT_LABELS = {
    0: "A", 1: "S", 2: "D", 3: "F", 4: "H", 5: "G", 6: "Z", 7: "X", 8: "C", 9: "V",
    11: "B", 12: "Q", 13: "W", 14: "E", 15: "R", 16: "Y", 17: "T",
    18: "1", 19: "2", 20: "3", 21: "4", 22: "6", 23: "5", 24: "=", 25: "9",
    26: "7", 27: "-", 28: "8", 29: "0", 30: "]", 31: "O", 32: "U", 33: "[",
    34: "I", 35: "P", 37: "L", 38: "J", 39: "'", 40: "K", 41: ";", 42: "\\",
    43: ",", 44: "/", 45: "N", 46: "M", 47: ".", 50: "`",
    36: "↩", 48: "⇥", 49: "空格", 51: "⌫", 53: "⎋",
    122: "F1", 120: "F2", 99: "F3", 118: "F4", 96: "F5", 97: "F6",
    98: "F7", 100: "F8", 101: "F9", 109: "F10", 103: "F11", 111: "F12",
    115: "Home", 116: "PageUp", 121: "PageDown", 119: "End",
    123: "←", 124: "→", 125: "↓", 126: "↑",
}


def combo_mod_for_keycode(kc):
    """修饰键 keycode → 家族名；普通键返回 None。"""
    for family, codes in COMBO_MOD_KEYCODES.items():
        if kc in codes:
            return family
    return None


# 纯修饰键组合（如 左⌘ + 左⌥）按具体键区分左右，显示名也带侧别。
MOD_KEY_SHORT = {55: "⌘左", 54: "⌘右", 58: "⌥左", 61: "⌥右",
                 59: "⌃左", 62: "⌃右", 56: "⇧左", 60: "⇧右"}


def mod_keycodes_label(kcs):
    """[55, 58] → '⌘左 + ⌥左'。"""
    parts = []
    for k in (kcs or ()):
        k = int(k)
        parts.append(MOD_KEY_SHORT.get(k) or KEY_NAMES.get(k) or f"Key{k}")
    return " + ".join(parts)


def combo_mods_from_flags(flags):
    """从当前修饰键状态取出按住的家族（固定顺序，便于比较与显示）。"""
    return [m for m in COMBO_MOD_ORDER if int(flags) & COMBO_MOD_FLAG[m]]


def combo_label(mods, kc):
    """组合键显示名：⌃ J / ⌥ ↩ / ⌘ ⇧ J。"""
    prefix = "".join(COMBO_MOD_SYMBOL[m] for m in COMBO_MOD_ORDER if m in (mods or ()))
    main = KEY_SHORT_LABELS.get(int(kc), f"Key{int(kc)}")
    return f"{prefix} {main}".strip()


def combo_flags_match(flags, mods):
    """严格匹配：声明的修饰键必须全按下，未声明的 ⌃/⌥/⌘ 一律不允许（⇧ 也须声明）。

    只放宽 Caps Lock 与 Fn —— 它们不影响字符，也不该让绑定失效。
    """
    flags = int(flags) & 0xFFFF0000  # 丢掉设备侧别位与非修饰键位，只留通用修饰键位
    wanted = {m for m in (mods or ()) if m in COMBO_MOD_FLAG}
    for family in COMBO_MOD_ORDER:
        if family in wanted:
            continue
        # 未声明的 ⇧ 不算冲突：按住 ⇧ 打字母仍是同一个键，真实场景很常见。
        if family == "shift":
            continue
        if flags & COMBO_MOD_FLAG[family]:
            return False
    for family in wanted:
        if not (flags & COMBO_MOD_FLAG[family]):
            return False
    return True


def set_macos_process_name(app_name: str):
    """在 macOS 底层 WindowServer 注册应用品牌名称，彻底将 Dock / 顶部应用栏中的 Python 替换为自定义名称"""
    try:
        app_services_path = ctypes.util.find_library("ApplicationServices")
        if app_services_path:
            app_services = ctypes.cdll.LoadLibrary(app_services_path)

            class ProcessSerialNumber(ctypes.Structure):
                _fields_ = [("highLongOfPSN", ctypes.c_uint32), ("lowLongOfPSN", ctypes.c_uint32)]

            psn = ProcessSerialNumber(0, 0)
            app_services.GetCurrentProcess(ctypes.byref(psn))
            app_services.CPSSetProcessName(ctypes.byref(psn), app_name.encode("utf-8"))
        Foundation.NSProcessInfo.processInfo().setProcessName_(app_name)
    except Exception as e:
        print(f"[Brand] 设置 macOS 进程名称提示: [详情已隐藏]", flush=True)


class CarbonHotKeyManager:
    """macOS Carbon 原生系统全局热键管理器 (免辅助功能权限 / 免沙盒拦截 / 零字符干扰)"""
    def __init__(self, on_hotkey):
        self.on_hotkey = on_hotkey
        self.registered_refs = {}
        try:
            self.carbon = ctypes.cdll.LoadLibrary("/System/Library/Frameworks/Carbon.framework/Carbon")

            class EventHotKeyID(ctypes.Structure):
                _fields_ = [("signature", ctypes.c_uint32), ("id", ctypes.c_uint32)]

            class EventTypeSpec(ctypes.Structure):
                _fields_ = [("eventClass", ctypes.c_uint32), ("eventKind", ctypes.c_uint32)]

            self.EventHotKeyID = EventHotKeyID
            self.EventTypeSpec = EventTypeSpec

            EventHandlerProc = ctypes.CFUNCTYPE(ctypes.c_int32, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p)
            self.carbon.InstallEventHandler.argtypes = [
                ctypes.c_void_p, EventHandlerProc, ctypes.c_uint32, ctypes.POINTER(EventTypeSpec), ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)
            ]
            self.carbon.InstallEventHandler.restype = ctypes.c_int32
            self.carbon.RegisterEventHotKey.argtypes = [
                ctypes.c_uint32, ctypes.c_uint32, EventHotKeyID, ctypes.c_void_p, ctypes.c_uint32, ctypes.POINTER(ctypes.c_void_p)
            ]
            self.carbon.RegisterEventHotKey.restype = ctypes.c_int32
            self.carbon.UnregisterEventHotKey.argtypes = [ctypes.c_void_p]
            self.carbon.UnregisterEventHotKey.restype = ctypes.c_int32
            self.carbon.GetApplicationEventTarget.argtypes = []
            self.carbon.GetApplicationEventTarget.restype = ctypes.c_void_p
            self.carbon.GetEventParameter.argtypes = [
                ctypes.c_void_p, ctypes.c_uint32, ctypes.c_uint32, ctypes.POINTER(ctypes.c_uint32), ctypes.c_uint32, ctypes.POINTER(ctypes.c_uint32), ctypes.c_void_p
            ]
            self.carbon.GetEventParameter.restype = ctypes.c_int32

            def _handler(call_ref, ev, user_data):
                hkid = self.EventHotKeyID()
                actual_size = ctypes.c_uint32()
                res = self.carbon.GetEventParameter(
                    ev,
                    0x2D2D2D2D,  # kEventParamDirectObject = '----'
                    0x686B6964,  # typeEventHotKeyID = 'hkid'
                    None,
                    ctypes.sizeof(self.EventHotKeyID),
                    ctypes.byref(actual_size),
                    ctypes.byref(hkid),
                )
                if res == 0:
                    self.on_hotkey(hkid.id)
                return 0

            self._c_handler = EventHandlerProc(_handler)  # hold reference to prevent GC
            spec = EventTypeSpec(0x6B626420, 1)  # 'kbd ', kEventHotKeyPressed = 1
            self._handler_ref = ctypes.c_void_p()
            err = self.carbon.InstallEventHandler(
                self.carbon.GetApplicationEventTarget(),
                self._c_handler,
                1,
                ctypes.byref(spec),
                None,
                ctypes.byref(self._handler_ref),
            )
            print(f"[CarbonHotKey] ⚡️macOS 原生 Carbon 全局快捷键引擎就绪 (免辅助功能权限): code {err}", flush=True)
        except Exception as e:
            print(f"[CarbonHotKey] ⚠️ 初始化异常: [详情已隐藏]", flush=True)

    def register(self, hkid, keycode, modifiers=0):
        try:
            if hkid in self.registered_refs:
                self.unregister(hkid)
            ref = ctypes.c_void_p()
            err = self.carbon.RegisterEventHotKey(
                keycode,
                modifiers,
                self.EventHotKeyID(0x4C444154, hkid),
                self.carbon.GetApplicationEventTarget(),
                0,
                ctypes.byref(ref),
            )
            if err == 0:
                self.registered_refs[hkid] = ref
                return True
        except Exception as e:
            print(f"[CarbonHotKey] 注册快捷键 ID {hkid} 异常: [详情已隐藏]", flush=True)
        return False

    def unregister(self, hkid):
        try:
            ref = self.registered_refs.pop(hkid, None)
            if ref:
                self.carbon.UnregisterEventHotKey(ref)
        except Exception:
            pass


from text_refiner import (
    clean_disfluency,
    correct_adjacent_latin_repeats,
    fuse_bilingual_results,
    normalize_end_punct,
    llm_thinking_polish,
    parse_voice_command,
    init_qwen_engine,
    strip_sensevoice_tags,
    is_preview_noise,
    record_learned_correction,
    extract_backspace_correction,
    detect_app_context,
    adapt_text_for_context,
    APP_CONTEXT_PROFILES,
)

if getattr(sys, "frozen", False):
    RES_DIR = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))
    BASE_DIR = os.path.expanduser("~/Library/Application Support/LingdongIME")
    os.makedirs(BASE_DIR, exist_ok=True)
elif os.environ.get("LINGDONG_RES_DIR"):
    RES_DIR = os.environ["LINGDONG_RES_DIR"]
    BASE_DIR = os.path.expanduser("~/Library/Application Support/LingdongIME")
    os.makedirs(BASE_DIR, exist_ok=True)
else:
    BASE_DIR = os.path.dirname(os.path.abspath(__file__))
    RES_DIR = BASE_DIR
STREAM_MODEL_DIR = os.path.join(
    RES_DIR, "models/sherpa-onnx-streaming-zipformer-bilingual-zh-en-2023-02-20"
)
SENSEVOICE_MODEL_DIR = os.path.join(RES_DIR, "models/sense-voice-zh-en-ja-ko-yue")


class CapsuleActionHelper(AppKit.NSObject):
    capsule = None

    def cancelClicked_(self, sender):
        if self.capsule:
            self.capsule.handle_cancel()

    def confirmClicked_(self, sender):
        if self.capsule:
            self.capsule.handle_confirm()


# /tmp/lingdong_caret.json 的坐标空间策略（判定屏幕前统一为 AppKit 左下原点）：
#   "auto"   - 用前台应用窗口矩形判定：原生 AppKit 客户端的值原样使用，
#              只有确实是「主屏左上原点、y 向下」的值才翻转一次（默认）
#   "quartz" - 无条件按主屏左上原点翻转（若某些客户端确认如此，可切到此模式）
#   "appkit" - 无条件原样使用（本次修复之前的历史行为）
CARET_COORD_SPACE = "auto"


class FloatingCapsuleBar:
    """Scheme B: 千问风格黑底紫波悬浮胶囊条 (左✕ 中流式文字滚屏 右4根紫波/整理3点 最右✓)"""

    def __init__(self, engine):
        self.engine = engine
        self.panel = None
        self.label = None
        self.effect_view = None
        self.waveform_view = None
        self.cancel_btn = None
        self.confirm_btn = None
        self.action_helper = None
        self._waveform_state = None
        self._waveform_token = None
        self._hide_timer = None
        self._is_visible = False
        self._session_id = 0
        self._session_closed = True
        self._current_text = ""
        self._anchor_origin = None
        self._status_until = 0.0
        self._scr_min_x = 16.0
        self._scr_max_x = 1904.0
        # 最后一次成功算出的锚点 (bundle, ts, x, y, h) 与重算限流时间戳：
        # 宿主给不出光标时宁可沿用这个，也不要掉到屏幕固定位。
        self._last_good_anchor = None
        self._last_anchor_recompute_ts = 0.0
        self._last_caret_src = None
        self._init_ui()

    def _init_ui(self):
        def _build():
            rect = AppKit.NSMakeRect(100, 100, 108, 44)
            mask = AppKit.NSWindowStyleMaskBorderless | AppKit.NSWindowStyleMaskNonactivatingPanel
            panel = AppKit.NSPanel.alloc().initWithContentRect_styleMask_backing_defer_(
                rect, mask, AppKit.NSBackingStoreBuffered, False
            )
            panel.setFloatingPanel_(True)
            panel.setLevel_(AppKit.NSStatusWindowLevel + 2)
            panel.setOpaque_(False)
            panel.setBackgroundColor_(AppKit.NSColor.clearColor())
            panel.setHasShadow_(True)
            panel.setIgnoresMouseEvents_(False)
            panel.setAcceptsMouseMovedEvents_(True)
            panel.setCollectionBehavior_(
                AppKit.NSWindowCollectionBehaviorCanJoinAllSpaces
                | AppKit.NSWindowCollectionBehaviorStationary
                | AppKit.NSWindowCollectionBehaviorFullScreenAuxiliary
            )

            effect = AppKit.NSVisualEffectView.alloc().initWithFrame_(rect)
            effect.setMaterial_(AppKit.NSVisualEffectMaterialDark)
            effect.setBlendingMode_(AppKit.NSVisualEffectBlendingModeBehindWindow)
            effect.setState_(AppKit.NSVisualEffectStateActive)
            effect.setWantsLayer_(True)
            effect.layer().setCornerRadius_(22.0)
            effect.layer().setMasksToBounds_(True)

            # 方案 B 极黑底板 + 柔和高光描边 (rgba(26,26,28,0.96) + 0.5pt rgba(255,255,255,0.10))
            bg_color = Quartz.CGColorCreateGenericRGB(26 / 255, 26 / 255, 28 / 255, 0.96)
            border_color = Quartz.CGColorCreateGenericRGB(1.0, 1.0, 1.0, 0.10)
            effect.layer().setBackgroundColor_(bg_color)
            effect.layer().setBorderColor_(border_color)
            effect.layer().setBorderWidth_(0.5)

            self.action_helper = CapsuleActionHelper.alloc().init()
            self.action_helper.capsule = self
            btn_font = AppKit.NSFont.systemFontOfSize_weight_(15.0, AppKit.NSFontWeightSemibold)

            # 1. 左侧 ✕ 取消按钮 (灰 #9A9AA0, 15pt semibold)
            cancel_btn = AppKit.NSButton.alloc().initWithFrame_(AppKit.NSMakeRect(14, 10, 18, 24))
            cancel_btn.setButtonType_(AppKit.NSButtonTypeMomentaryChange)
            cancel_btn.setBordered_(False)
            cancel_color = AppKit.NSColor.colorWithCalibratedRed_green_blue_alpha_(154 / 255, 154 / 255, 160 / 255, 1.0)
            cancel_attr = AppKit.NSAttributedString.alloc().initWithString_attributes_(
                "✕", {AppKit.NSFontAttributeName: btn_font, AppKit.NSForegroundColorAttributeName: cancel_color}
            )
            cancel_btn.setAttributedTitle_(cancel_attr)
            cancel_btn.setTarget_(self.action_helper)
            cancel_btn.setAction_("cancelClicked:")
            effect.addSubview_(cancel_btn)

            # 2. 中间文字标签 (白色 15pt semibold，从右往左滚，头部截断)
            label = AppKit.NSTextField.alloc().initWithFrame_(AppKit.NSMakeRect(40, 7, 0, 30))
            label.setBezeled_(False)
            label.setDrawsBackground_(False)
            label.setEditable_(False)
            label.setSelectable_(False)
            label.setUsesSingleLineMode_(True)
            label.setFont_(btn_font)
            label.setTextColor_(AppKit.NSColor.colorWithCalibratedWhite_alpha_(1.0, 1.0))
            label.setStringValue_("")
            label.setLineBreakMode_(AppKit.NSLineBreakByTruncatingHead)
            label.setHidden_(True)
            effect.addSubview_(label)

            # 3. 紫色波形 / 整理中 3 点
            waveform = AppKit.NSImageView.alloc().initWithFrame_(AppKit.NSMakeRect(40, 0, 28, 44))
            waveform.setImageScaling_(AppKit.NSImageScaleNone)
            effect.addSubview_(waveform)

            # 4. 最右侧 ✓ 确认按钮 (白色 #FFFFFF, 15pt semibold)
            confirm_btn = AppKit.NSButton.alloc().initWithFrame_(AppKit.NSMakeRect(76, 10, 18, 24))
            confirm_btn.setButtonType_(AppKit.NSButtonTypeMomentaryChange)
            confirm_btn.setBordered_(False)
            confirm_color = AppKit.NSColor.colorWithCalibratedWhite_alpha_(1.0, 1.0)
            confirm_attr = AppKit.NSAttributedString.alloc().initWithString_attributes_(
                "✓", {AppKit.NSFontAttributeName: btn_font, AppKit.NSForegroundColorAttributeName: confirm_color}
            )
            confirm_btn.setAttributedTitle_(confirm_attr)
            confirm_btn.setTarget_(self.action_helper)
            confirm_btn.setAction_("confirmClicked:")
            effect.addSubview_(confirm_btn)

            panel.setContentView_(effect)
            self.panel = panel
            self.cancel_btn = cancel_btn
            self.label = label
            self.effect_view = effect
            self.waveform_view = waveform
            self.confirm_btn = confirm_btn

        AppKit.NSOperationQueue.mainQueue().addOperationWithBlock_(_build)

    def _screen_visible_frame_for_point(self, x: float, y: float) -> AppKit.NSRect:
        screens = AppKit.NSScreen.screens() or []
        for scr in screens:
            f = scr.frame()
            if f.origin.x <= x <= f.origin.x + f.size.width and f.origin.y <= y <= f.origin.y + f.size.height:
                return scr.visibleFrame()
        main_scr = AppKit.NSScreen.mainScreen() or (screens[0] if screens else None)
        return main_scr.visibleFrame() if main_scr else AppKit.NSMakeRect(0, 0, 1920, 1080)

    @staticmethod
    def _primary_screen_height() -> float:
        """主屏（NSScreen 全局坐标原点所在屏）高度，用于两种屏幕坐标系之间的垂直翻转。

        全部运行时读取，不写死任何分辨率：MacBook 内建屏与外接屏的尺寸/位置都只作为数据。
        """
        try:
            screens = AppKit.NSScreen.screens() or []
            for scr in screens:
                f = scr.frame()
                if abs(f.origin.x) < 0.5 and abs(f.origin.y) < 0.5:
                    return float(f.size.height)
            if screens:
                return float(screens[0].frame().size.height)
        except Exception:
            pass
        return 0.0

    def _frontmost_app_window_rects_appkit(self):
        """前台外部应用（含弹窗/对话框）的普通窗口矩形，已换算成 AppKit 全局左下坐标。

        CGWindowList 的窗口矩形一律是「主屏左上原点、y 向下」，这里用主屏高度翻转一次，
        得到与 NSScreen / NSPanel 一致的坐标系；只读几何，不读窗口内容，也不需要辅助功能授权。
        """
        rects = []
        try:
            import Quartz
            front = AppKit.NSWorkspace.sharedWorkspace().frontmostApplication()
            if not front:
                return rects
            pid = int(front.processIdentifier())
            eng = getattr(self, "engine", None)
            own_pid = int(getattr(eng, "own_pid", os.getpid()))
            if pid == own_pid:
                # 小球/输入法自身可能是前台：退回追踪线程记录的真实目标应用
                target = getattr(eng, "last_target_app", None)
                if not target:
                    return rects
                pid = int(target.processIdentifier())
            ph = self._primary_screen_height()
            if ph <= 0.0:
                return rects
            infos = Quartz.CGWindowListCopyWindowInfo(
                Quartz.kCGWindowListOptionOnScreenOnly, Quartz.kCGNullWindowID) or []
            for info in infos:
                try:
                    if int(info.get("kCGWindowOwnerPID", -1) or -1) != pid:
                        continue
                    if int(info.get("kCGWindowLayer", 0) or 0) != 0:
                        continue
                    b = info.get("kCGWindowBounds") or {}
                    w = float(b.get("Width", 0) or 0)
                    h = float(b.get("Height", 0) or 0)
                    if w < 80.0 or h < 40.0:
                        continue
                    x = float(b.get("X", 0) or 0)
                    y = float(b.get("Y", 0) or 0)
                except Exception:
                    continue
                rects.append((x, ph - y - h, w, h))
        except Exception:
            return rects
        return rects

    def _appkit_caret_point(self, cx: float, cy: float, ch: float, space: str = ""):
        """把 /tmp/lingdong_caret.json 的 (cx, cy) 统一换算成 AppKit 全局左下坐标。

        同一个文件里两种坐标空间都可能出现：部分客户端（Chromium/Electron 系）按
        「主屏左上原点、y 向下」汇报 firstRect，原生 AppKit 客户端则直接给「左下原点、y 向上」。
        两者只差一次以主屏高度为基准的垂直翻转。这里不做无条件翻转（那会把本来正确的
        AppKit 坐标镜像到另一侧），而是拿「光标是否落在前台应用的窗口矩形内」做判定：
        原始值已在某个前台窗口内 → 保持原样；只有翻转后才是唯一合理解时才翻转；
        读不到窗口几何（无法判定）时同样保持原样。

        space == "appkit"（新版 Swift 明确声明左下原点）时不做任何猜测：不读窗口
        矩形、不翻转。判定规则本身在 caret_policy.appkit_point 里，这里只负责采集输入。
        """
        try:
            key = (space or "", round(float(cx), 1), round(float(cy), 1), round(float(ch), 1))
        except Exception:
            key = None
        cached = getattr(self, "_caret_space_cache", None)
        if key is not None and cached and cached[0] == key:
            return cached[1]
        if isinstance(space, str) and space.strip().lower() == "appkit":
            point = (float(cx), float(cy))
            if key is not None:
                self._caret_space_cache = (key, point)
            return point
        point = (float(cx), float(cy))
        try:
            ph = self._primary_screen_height()
            mode = globals().get("CARET_COORD_SPACE", "auto")
            inside_raw = False
            inside_flipped = False
            if ph > 0.0 and mode != "quartz":
                rects = self._frontmost_app_window_rects_appkit()
                if rects:
                    def _inside(pt):
                        return any(rx <= pt[0] <= rx + rw and ry <= pt[1] <= ry + rh
                                   for rx, ry, rw, rh in rects)
                    inside_raw = _inside(point)
                    if not inside_raw:
                        inside_flipped = _inside((float(cx), ph - float(cy) - max(float(ch), 0.0)))
            elif mode == "quartz":
                inside_raw, inside_flipped = False, True
            px, py, flipped = appkit_point(cx, cy, ch, "", ph, inside_raw, inside_flipped)
            point = (px, py)
            if flipped:
                print("[Capsule] 🔄 光标坐标按 Quartz 左上原点换算为 AppKit 左下坐标", flush=True)
        except Exception:
            point = (float(cx), float(cy))
        if key is not None:
            self._caret_space_cache = (key, point)
        return point

    def _caret_is_fresh(self, cts: float) -> bool:
        """只认本次语音会话内写进来的光标（判定规则见 caret_policy.is_fresh）。

        语音期间 Swift 会在后台队列刷新 /tmp/lingdong_caret.json；
        会话开始前留下的旧坐标（可能是上一个输入框、甚至是几小时前）会把胶囊
        钉在别处，所以旧值一律作废，交给下级兜底。没有会话起点时没有任何时间兜底。
        """
        return caret_is_fresh(cts, getattr(self, "_session_start_ts", 0.0), time.time())

    def _caret_is_recent(self, cts: float) -> bool:
        """开口前 2 分钟内刚打完字留下的光标（判定规则见 caret_policy.is_recent）。

        这种坐标不精确（人可能已经挪了光标），但比屏幕固定位强得多：
        老版本 2.3.28–2.3.34 之所以看着贴身，就是因为它读到的是打字时写下的光标。
        """
        return caret_is_recent(cts, getattr(self, "_session_start_ts", 0.0), time.time())

    def _should_recompute_anchor(self) -> bool:
        if not self._anchor_origin:
            return True
        front_bundle = self._front_bundle_id()
        if front_bundle != getattr(self, "_last_front_bundle", None):
            return True
        now = time.monotonic()
        if not getattr(self, "_anchor_is_exact", False):
            # 整框/上次已知这类不精确锚点：允许后续精确光标覆盖它，
            # 但重算要限流——每帧都问一次 AX 会在微信/Electron 上把主线程拖住。
            if now - getattr(self, "_last_anchor_recompute_ts", 0.0) < 0.5:
                return False
            return True
        try:
            if os.path.exists("/tmp/lingdong_caret.json"):
                mtime = os.path.getmtime("/tmp/lingdong_caret.json")
                if mtime > getattr(self, "_applied_caret_mtime", 0.0):
                    with open("/tmp/lingdong_caret.json", "r", encoding="utf-8") as f:
                        cdata = json.loads(f.read().strip())
                    if not bundle_matches(cdata.get("bundle", ""), front_bundle):
                        return False
                    cx = float(cdata.get("x", 0.0))
                    cy = float(cdata.get("y", 0.0))
                    ts = float(cdata.get("ts", 0.0))
                    moved = (abs(cy - getattr(self, "_applied_caret_y", -9999.0)) > 8.0
                             or abs(cx - getattr(self, "_applied_caret_x", -9999.0)) > 160.0)
                    # 陈旧文件被别的进程 touch 一下 mtime 就变，坐标差本身不足以重算
                    if moved and caret_is_fresh(ts, getattr(self, "_session_start_ts", 0.0), time.time()):
                        return True
        except Exception:
            pass
        return False

    def _front_bundle_id(self) -> str:
        """当前真正在打字的前台应用 bundleId（输入法自己是前台时退回追踪到的目标应用）。"""
        try:
            front = AppKit.NSWorkspace.sharedWorkspace().frontmostApplication()
            eng = getattr(self, "engine", None)
            own_pid = int(getattr(eng, "own_pid", os.getpid()))
            if front and int(front.processIdentifier()) != own_pid:
                return front.bundleIdentifier() or ""
            target = getattr(eng, "last_target_app", None)
            return (target.bundleIdentifier() if target else "") or ""
        except Exception:
            return ""

    def _remember_anchor(self, ax: float, ay: float, ah: float):
        """记下最后一次算得成功的锚点：宿主后面再给不出坐标时用它兜底，永不下沉到固定位。"""
        try:
            self._last_good_anchor = (
                self._front_bundle_id(), time.time(), float(ax), float(ay), float(max(ah, 18.0)),
            )
        except Exception:
            pass

    def _anchor_rect(self, ax: float, ay: float, ah: float, target_width: float) -> AppKit.NSRect:
        """按一个已知光标点算胶囊 frame（选屏 + 上下翻转 + 夹取）。"""
        height = 44.0
        scr_frame = self._screen_visible_frame_for_point(ax, ay)
        self._scr_min_x = scr_frame.origin.x + 16.0
        self._scr_max_x = scr_frame.origin.x + scr_frame.size.width - 16.0
        target_x = max(self._scr_min_x, min(self._scr_max_x - target_width, ax))
        target_y = ay + max(ah, 20.0) + 6.0
        bottom_limit = scr_frame.origin.y + 10.0
        top_limit = scr_frame.origin.y + scr_frame.size.height - 10.0
        if target_y + height > top_limit:
            target_y = ay - height - 6.0
        target_y = max(bottom_limit, min(target_y, top_limit - height))
        return AppKit.NSMakeRect(target_x, target_y, target_width, height)

    def _front_target_pid(self):
        try:
            front = AppKit.NSWorkspace.sharedWorkspace().frontmostApplication()
            eng = getattr(self, "engine", None)
            own_pid = int(getattr(eng, "own_pid", os.getpid()))
            if front and int(front.processIdentifier()) != own_pid:
                return int(front.processIdentifier())
            target = getattr(eng, "last_target_app", None)
            return int(target.processIdentifier()) if target else None
        except Exception:
            return None

    def _log_ax_none_once(self):
        if getattr(self, "_last_ax_sig", "init") != "none":
            self._last_ax_sig = "none"
            trusted = None
            try:
                pi = getattr(self.engine, "platform_injector", None)
                trusted = bool(pi.is_available()) if pi is not None else None
            except Exception:
                trusted = None
            print(f"[Capsule] ⚠️ AX 拿不到光标/输入框（trusted={trusted}），按同应用/窗口兜底", flush=True)

    def _calc_frame(self, target_width: float = 108.0) -> AppKit.NSRect:
        height = 44.0
        self._last_anchor_recompute_ts = time.monotonic()
        front_bundle = self._front_bundle_id()
        if front_bundle != getattr(self, "_last_front_bundle", None):
            self._last_front_bundle = front_bundle
            self._last_caret_src = None
            self._last_ax_sig = "init"

        caret_bundle = ""
        caret_point = None
        caret_meta = None
        exact = False
        recent = False
        try:
            if os.path.exists("/tmp/lingdong_caret.json"):
                mtime = os.path.getmtime("/tmp/lingdong_caret.json")
                with open("/tmp/lingdong_caret.json", "r", encoding="utf-8") as f:
                    cdata = json.loads(f.read().strip())
                caret_bundle = str(cdata.get("bundle", "") or "")
                cx = float(cdata.get("x", 0.0))
                cy = float(cdata.get("y", 0.0))
                ch = float(cdata.get("h", 20.0))
                cts = float(cdata.get("ts", 0.0))
                exact = self._caret_is_fresh(cts)
                recent = (not exact) and self._caret_is_recent(cts)
                if (abs(cx) > 1.0 or abs(cy) > 1.0) and (exact or recent) and bundle_matches(caret_bundle, front_bundle):
                    ax, ay = self._appkit_caret_point(cx, cy, ch, cdata.get("space", ""))
                    caret_point = (ax, ay, ch)
                    caret_meta = (mtime, cx, cy)
        except Exception:
            caret_point = None
            caret_meta = None
            exact = False
            recent = False

        bounds = None
        if not (exact and caret_point is not None):
            if hasattr(self.engine, "platform_injector") and self.engine.platform_injector:
                target_pid = self._front_target_pid()
                try:
                    bounds = self.engine.platform_injector.get_focused_input_bounds(target_pid=target_pid)
                except TypeError:
                    try:
                        bounds = self.engine.platform_injector.get_focused_input_bounds()
                    except Exception:
                        bounds = None
                except Exception:
                    bounds = None

        win_rects = []
        if not (exact and caret_point is not None) and bounds is None:
            win_rects = self._frontmost_app_window_rects_appkit()

        now_ts = time.time()
        kind, payload = select_anchor_source(
            front_bundle=front_bundle,
            caret_bundle=caret_bundle,
            caret_point=caret_point,
            caret_fresh=exact,
            caret_recent=recent,
            ax_bounds=bounds,
            cached_entry=getattr(self, "_last_good_anchor", None),
            win_rects=win_rects,
            now=now_ts,
        )

        if kind in ("session_caret", "recent_in_box", "recent_in_window"):
            if kind == "recent_in_window":
                self._log_ax_none_once()
            ax, ay, ch = payload
            src = "session" if kind == "session_caret" else "recent"
            if getattr(self, "_last_caret_src", None) != src:
                self._last_caret_src = src
                print(f"[Capsule] 📍 光标锚点来源={src} ({int(ax)},{int(ay)}) [{front_bundle}]", flush=True)
            if caret_meta is not None:
                self._applied_caret_mtime, self._applied_caret_x, self._applied_caret_y = caret_meta
            self._anchor_is_exact = (kind == "session_caret")
            self._remember_anchor(ax, ay, ch)
            return self._anchor_rect(ax, ay, ch, target_width)

        if kind in ("ax_caret", "ax_box"):
            bx, by, bw, bh = payload
            caret_like = (kind == "ax_caret")
            scr_frame = self._screen_visible_frame_for_point(bx, by)
            self._scr_min_x = scr_frame.origin.x + 16.0
            self._scr_max_x = scr_frame.origin.x + scr_frame.size.width - 16.0
            if caret_like:
                anchor_top = by + max(bh, 20.0)
                target_x = max(self._scr_min_x, min(self._scr_max_x - target_width, bx + 4.0))
            else:
                anchor_top = by + bh
                target_x = centered_x(bx, bw, target_width, self._scr_min_x, self._scr_max_x)
            bottom_limit = scr_frame.origin.y + 10.0
            top_limit = scr_frame.origin.y + scr_frame.size.height - 10.0
            target_y = anchor_top + 6.0
            if target_y + height > top_limit:
                target_y = by - height - 6.0
            target_y = max(bottom_limit, min(target_y, top_limit - height))
            self._anchor_is_exact = caret_like
            if caret_like:
                self._remember_anchor(bx, by, bh)
            else:
                self._remember_anchor(bx + bw / 2.0, by + bh, 18.0)
            sig = (round(bx, 1), round(by, 1), round(bw, 1), round(bh, 1), caret_like)
            if sig != getattr(self, "_last_ax_sig", None):
                self._last_ax_sig = sig
                print(f"[Capsule] 🎯 AX 锚点 ({int(bx)},{int(by)},{int(bw)},{int(bh)}) caret_like={caret_like} -> ({int(target_x)},{int(target_y)})", flush=True)
            return AppKit.NSMakeRect(target_x, target_y, target_width, height)

        self._log_ax_none_once()

        if kind == "cached":
            cax, cay, cah = payload
            self._anchor_is_exact = False
            if getattr(self, "_last_caret_src", None) != "cached":
                self._last_caret_src = "cached"
                print(f"[Capsule] 🧷 沿用上次已知锚点 ({int(cax)},{int(cay)}) [{front_bundle}]", flush=True)
            return self._anchor_rect(cax, cay, cah, target_width)

        if kind == "window_bottom":
            wx, wy, ww, wh = payload
            scr_frame = self._screen_visible_frame_for_point(wx + ww / 2.0, wy + wh / 2.0)
            self._scr_min_x = scr_frame.origin.x + 16.0
            self._scr_max_x = scr_frame.origin.x + scr_frame.size.width - 16.0
            target_x = centered_x(wx, ww, target_width, self._scr_min_x, self._scr_max_x)
            bottom_limit = scr_frame.origin.y + 10.0
            top_limit = scr_frame.origin.y + scr_frame.size.height - 10.0
            target_y = max(bottom_limit, min(wy + wh * 0.12, top_limit - height))
            self._anchor_is_exact = False
            if getattr(self, "_last_caret_src", None) != "window":
                self._last_caret_src = "window"
                print(f"[Capsule] 🪟 沿用前台窗口底缘 ({int(target_x)},{int(target_y)}) [{front_bundle}]", flush=True)
            return AppKit.NSMakeRect(target_x, target_y, target_width, height)

        self._anchor_is_exact = False
        scr_frame = self._screen_visible_frame_for_point(-99999.0, -99999.0)
        self._scr_min_x = scr_frame.origin.x + 16.0
        self._scr_max_x = scr_frame.origin.x + scr_frame.size.width - 16.0
        fallback_x = scr_frame.origin.x + (scr_frame.size.width - target_width) / 2.0
        fallback_y = scr_frame.origin.y + scr_frame.size.height * 0.12
        return AppKit.NSMakeRect(fallback_x, fallback_y, target_width, height)

    def _cancel_timer(self):
        if self._hide_timer:
            try:
                self._hide_timer.cancel()
            except Exception:
                pass
            self._hide_timer = None

    def _update_layout(self, text: str = "", recompute_anchor: bool = False):
        if not text:
            text_w = 0.0
            if self.label:
                self.label.setStringValue_("")
                self.label.setHidden_(True)
        else:
            if self.label:
                self.label.setStringValue_(text)
                self.label.setHidden_(False)
                try:
                    str_w = self.label.attributedStringValue().size().width
                except Exception:
                    str_w = len(text) * 14.0
                text_w = min(360.0, max(24.0, str_w + 4.0))
            else:
                text_w = 0.0

        cancel_x = 14.0
        label_x = 40.0
        label_w = text_w
        gap = 8.0 if text_w > 0 else 0.0
        wave_x = (label_x + label_w + gap) if text_w > 0 else 40.0
        confirm_x = wave_x + 28.0 + 8.0
        total_width = confirm_x + 18.0 + 14.0

        if self.cancel_btn:
            self.cancel_btn.setFrame_(AppKit.NSMakeRect(cancel_x, 10, 18, 24))
        if self.label and text_w > 0:
            self.label.setFrame_(AppKit.NSMakeRect(label_x, 7, label_w, 30))
        if self.waveform_view:
            self.waveform_view.setFrame_(AppKit.NSMakeRect(wave_x, 0, 28, 44))
        if self.confirm_btn:
            self.confirm_btn.setFrame_(AppKit.NSMakeRect(confirm_x, 10, 18, 24))
        if self.effect_view:
            self.effect_view.setFrame_(AppKit.NSMakeRect(0, 0, total_width, 44))

        if recompute_anchor or not self._anchor_origin:
            frame = self._calc_frame(total_width)
            self._anchor_origin = frame.origin
        else:
            clamped_x = max(self._scr_min_x, min(self._scr_max_x - total_width, self._anchor_origin.x))
            frame = AppKit.NSMakeRect(clamped_x, self._anchor_origin.y, total_width, 44.0)

        if self.panel:
            self.panel.setFrame_display_(frame, True)

    def _render_waveform(self, level, processing=False, phase=0, recompute_anchor=False):
        from capsule_waveform import CapsuleWaveform, primitives, make_image
        token = (self._session_id, self.engine.current_session_id)
        if self._waveform_token != token:
            self._waveform_state = CapsuleWaveform()
            self._waveform_token = token

        self._update_layout(text=self._current_text, recompute_anchor=recompute_anchor)
        heights = () if processing else self._waveform_state.heights(level, time.monotonic())
        image = make_image(AppKit, primitives(heights, processing, phase))
        if self.waveform_view:
            self.waveform_view.setImage_(image)

    def show(self):
        if not getattr(self.engine, "show_capsule", True):
            return
        self._cancel_timer()
        self._session_id += 1
        self._session_closed = False
        self._current_text = ""
        self._status_until = 0.0
        self._session_start_ts = time.time() - 0.05
        self._anchor_is_exact = False
        self._anchor_origin = None
        sid = self._session_id

        def _do_show():
            if (not self.panel or sid != self._session_id or self._session_closed
                    or not getattr(self.engine, 'show_capsule', True)
                    or getattr(self.engine, '_is_secure_session', False)):
                return
            self._render_waveform(0.0, processing=False, recompute_anchor=True)
            self.panel.setAlphaValue_(1.0)
            self.panel.orderFrontRegardless()
            self._is_visible = True

        AppKit.NSOperationQueue.mainQueue().addOperationWithBlock_(_do_show)

    def update_feedback(self, level, processing=False, session_id=None, phase=0):
        if not getattr(self.engine, 'show_capsule', True):
            return
        if session_id is not None and session_id != self.engine.current_session_id:
            return
        if self._session_closed:
            if not getattr(self.engine, 'is_recording', False):
                return
            self._session_id += 1
            self._session_closed = False
        sid = self._session_id

        def _do_feedback():
            if (not self.panel or not self.waveform_view or sid != self._session_id
                    or self._session_closed
                    or not getattr(self.engine, 'show_capsule', True)
                    or getattr(self.engine, '_is_secure_session', False)):
                return
            need_recompute = self._should_recompute_anchor()
            self._render_waveform(level, processing=processing, phase=phase,
                                  recompute_anchor=need_recompute)
            self.panel.setAlphaValue_(1.0)
            if not self._is_visible:
                self.panel.orderFrontRegardless()
                self._is_visible = True

        AppKit.NSOperationQueue.mainQueue().addOperationWithBlock_(_do_feedback)

    def update_text(self, text: str):
        if not getattr(self.engine, "show_capsule", True) or not text:
            return
        if self._session_closed:
            if not getattr(self.engine, "is_recording", False):
                return
            self._session_id += 1
            self._session_closed = False
        sid = self._session_id
        self._current_text = text
        self._status_until = 0.0

        def _do_update():
            if not self.panel or sid != self._session_id or self._session_closed:
                return
            need_recompute = self._should_recompute_anchor()
            self._update_layout(text=self._current_text, recompute_anchor=need_recompute)
            if not self._is_visible:
                self.panel.setAlphaValue_(1.0)
                self.panel.orderFrontRegardless()
                self._is_visible = True

        AppKit.NSOperationQueue.mainQueue().addOperationWithBlock_(_do_update)

    def show_voiceprint_status(self, message: str, duration: float = 3.5):
        self._cancel_timer()
        self._session_id += 1
        self._session_closed = False
        sid = self._session_id
        self._current_text = message
        self._status_until = time.monotonic() + duration

        def _do_status():
            if not self.panel:
                return
            self._update_layout(text=message, recompute_anchor=True)
            self.panel.setAlphaValue_(1.0)
            self.panel.orderFrontRegardless()
            self._is_visible = True

            def _auto_hide():
                time.sleep(duration)
                def _fade():
                    if sid != self._session_id or time.monotonic() < self._status_until:
                        return
                    self.hide_immediately(force=True)
                AppKit.NSOperationQueue.mainQueue().addOperationWithBlock_(_fade)
            threading.Thread(target=_auto_hide, daemon=True).start()

        AppKit.NSOperationQueue.mainQueue().addOperationWithBlock_(_do_status)

    def finalize_and_hide(self, final_text: str = ""):
        if not getattr(self.engine, "show_capsule", True):
            return
        if time.monotonic() < getattr(self, '_status_until', 0.0):
            return
        sid = self._session_id

        def _do_finalize():
            if not self.panel or sid != self._session_id or self._session_closed or not self._is_visible:
                return
            if final_text:
                self._current_text = final_text
                self._update_layout(text=final_text)

            def _fade():
                def _anim():
                    if sid != self._session_id:
                        return
                    AppKit.NSAnimationContext.beginGrouping()
                    AppKit.NSAnimationContext.currentContext().setDuration_(0.30)

                    def _done():
                        if sid != self._session_id:
                            return
                        if self.panel:
                            self.panel.orderOut_(None)
                            self.panel.setAlphaValue_(1.0)
                        self._is_visible = False
                        self._anchor_origin = None
                        self._current_text = ""
                        self._session_closed = True

                    AppKit.NSAnimationContext.currentContext().setCompletionHandler_(_done)
                    self.panel.animator().setAlphaValue_(0.0)
                    AppKit.NSAnimationContext.endGrouping()

                AppKit.NSOperationQueue.mainQueue().addOperationWithBlock_(_anim)

            self._cancel_timer()
            self._hide_timer = threading.Timer(0.18, _fade)
            self._hide_timer.daemon = True
            self._hide_timer.start()

        AppKit.NSOperationQueue.mainQueue().addOperationWithBlock_(_do_finalize)

    def hide_immediately(self, force: bool = False):
        if not force and time.monotonic() < getattr(self, '_status_until', 0.0):
            return
        self._cancel_timer()
        self._session_id += 1
        self._session_closed = True
        self._current_text = ""
        sid = self._session_id

        def _do_hide():
            if sid != self._session_id:
                return
            if self.panel:
                self.panel.orderOut_(None)
                self.panel.setAlphaValue_(1.0)
            self._is_visible = False
            self._anchor_origin = None

        AppKit.NSOperationQueue.mainQueue().addOperationWithBlock_(_do_hide)

    def handle_cancel(self):
        print("[CapsuleBar] ✕ 用户点击取消，本句丢弃不写入", flush=True)
        with self.engine._start_lock:
            with self.engine.typing_lock:
                session_id = self.engine.current_session_id
                self.engine._session_cancelled = True
                voiceprint = getattr(self.engine, '_voiceprint_session', None)
                if voiceprint is not None:
                    with voiceprint.controller.lock:
                        voiceprint.invalid = True
            self.hide_immediately()
        self.engine.stop_recording(expected_session_id=session_id)

    def handle_confirm(self):
        print("[CapsuleBar] ✓ 用户点击确认，立即定稿上屏", flush=True)
        self.engine.stop_recording()


class ASRDesktopEngine:
    def __init__(self):
        self.own_pid = os.getpid()
        # Explicit process-local opt-in; only the first successful recording start.
        self._fixed_phrase_probe_pending = os.environ.get('LINGDONG_FIXED_PHRASE_PROBE') == '1'
        self._fixed_phrase_probe_session = None
        self.online_recognizer = None
        self.sensevoice_recognizer = None
        self.vad = None
        self.qwen_ready = False
        self.stream = None
        self.is_recording = False
        self.window = None
        self.cocoa_win = None
        self.capsule_bar = None
        self.show_capsule = True
        self.config_path = os.path.join(BASE_DIR, "config.json")
        self.current_skin = "wave"  # 'wave': 流体声纹波浪 | 'particle': 3D粒子流体球
        self.current_language = "zh"  # 'zh': 中英双语混说 | 'en': 纯英文模式
        self.context_mode = "auto"  # 'auto' | 'social' | 'document' | 'developer' | 'search'
        self.active_app_name = ""
        self.last_external_app_name = ""
        self.orb_visible = True
        self.whisper_boost = True
        self.mic_debug = False
        self.split_bt_audio = False
        self.saved_device_name = ""
        self.selected_device_id = None
        # 用户当场在菜单里点过的设备：分离收音不覆盖这一选择。
        self._explicit_device_pick = False
        self.history_path = os.path.join(BASE_DIR, "input_history.json")
        # Lock order: typing_lock -> _history_lock; never acquire typing_lock
        # or call UI callbacks while holding the history lock.
        self._history_lock = threading.RLock()
        self.input_history = self._load_history()
        self._history_dirty = False
        self.history_submenu = None
        self.hotkey_voice = "right_option"  # 仅空格右侧键 (右 Option 61 / 右 Command 54)，坚决排除左侧 Command 55
        self.custom_voice_keycode = None
        self.custom_voice_keyname = ""
        self.custom_voice_is_modifier = True
        self.custom_voice_mods = []
        self.custom_voice_mod_keycodes = []
        self.noise_isolation = True
        self.hotkey_lang = "command_e"  # 'command_e' | 'control_e' | 'f7' | 'option_e' | 'cmd_shift_e'
        self.hotkey_undo = "control_z"  # 'control_z' | 'option_z' | 'cmd_shift_z'
        self.load_config()
        self.save_config()

        # 🚀 商业化立项第 1 项：跨平台操作系统适配器（内存级无痕直写与环境感知）
        self.platform_injector = get_platform_injector()

        # 方案 D：macOS 系统原生输入法 IPC 客户端（含零权限修饰键与按键反向直通回调）
        try:
            self.ime_client = LingdongIPCClient(event_callback=self._on_ime_ipc_event)
            self.ime_client.connect()
            print("[SchemeD] 🚀 原生输入法 IPC 客户端已连接 (含零权限修饰键直通通道)", flush=True)
        except Exception:
            print("[SchemeD] ⚠️ 原生输入法 IPC 客户端连接失败: [详情已隐藏]", flush=True)
            self.ime_client = None

        self.current_session_id = 0
        self._session_focus_anchor = None
        self._is_secure_session = False
        self.last_committed_focus_anchor = None

        self.menu_split_bt_item = None
        self.menu_helper = None
        self.menu_update_item = None      # v2.3.75：状态栏「检查更新」菜单项
        self._update_available = None     # 已发现的新版本（dict）或 None
        self.settings_window = None  # 独立设置窗口控制器（懒创建，关闭后复用）
        self.status_item = None
        self.menu_orb_item = None
        self.menu_skin_item = None
        self.menu_lang_item = None
        self.menu_boost_item = None
        self.menu_debug_item = None
        self.device_menu = None
        self.audio_queue = queue.Queue(maxsize=500)
        self.preroll_buffer = collections.deque(maxlen=25)  # 500ms 环形预录回溯缓冲区，彻底根治首字丢失
        # 采集层三项计数（只记数值，便于判定蓝牙是否真的丢数据）：
        # status_* 来自 PortAudio 回调标志，qfull 是队列满被静默丢弃的块数，
        # max_gap_ms 是相邻两次回调的最大间隔（蓝牙抖动/断流会在这里显形）。
        self._cap_stats = {'blocks': 0, 'status': 0, 'overflow': 0, 'underflow': 0,
                           'qfull': 0, 'max_gap_ms': 0}
        self._cap_last_cb = None
        self._reopen_stream_flag = False
        self.lock = threading.Lock()
        # Serializes PortAudio device enumeration against library reset/init.
        # Never held while opening or closing a stream.
        self._device_api_lock = threading.RLock()
        self._start_lock = threading.Lock()
        self._capture_state = 'switching'
        self._capture_token = None
        # Reentrant: final commit holds this across the nested live-typing call.
        self.typing_lock = threading.RLock()
        from speaker_guard import Backend, Controller
        self._voiceprint_controller = Controller(
            os.path.join(BASE_DIR, 'voiceprint'),
            Backend(os.path.join(RES_DIR, 'models', 'voiceprint', 'campplus-zh-en.onnx')))
        self._voiceprint_session = None
        self.voiceprint_menu = None
        self.menu_voiceprint_state = None
        self.menu_voiceprint_toggle = None

        if getattr(self, "voiceprint_enabled", False):
            with self._voiceprint_controller.lock:
                if self._voiceprint_controller.enable() == 'enabled':
                    print("[Voiceprint] 启动时自动恢复只听我的声音保护", flush=True)

        # 连贯标点与实时增量上屏状态追踪
        self.session_segment_count = 0
        self.last_segment_ended_with_punct = False
        self.typed_in_seg = ""
        self.last_committed_seg = ""  # 记录上一句定稿内容，支持 Option+Z 或语音指令一键撤回/改写
        self.last_committed_time = 0.0  # 记录上屏定稿时间戳
        self.last_committed_bundle = ""  # 上屏时前台应用，用于同音替换的归属校验，用于 8 秒窗口内检测 Backspace 退格自成长改词
        self.backspace_count_after_commit = 0
        self.typed_buffer_after_backspace = ""
        self._cmd_a_selected_time = 0.0  # 记录用户按下 Cmd+A 全选的时间戳（100% 保留原生全选，仅冻结语音覆写并拦截紧随其后的误触删除）
        self._seg_frozen_by_cmd_a = False  # 当用户按 Cmd+A 时冻结当前句语音退格与改写，保护选区不被冲掉
        self._confirm_delete_dialog_open = False
        self.latest_energy = 0.0
        self._prewarm_zeros = np.zeros(1440, dtype=np.float32)

        # 活跃目标应用追踪 (基于 PID 精确过滤自身进程)
        self.last_target_app = None
        self.last_target_bundle_id = None
        self.last_target_app_name = ""
        self.tracking_running = True

        # 双击修饰键快捷键、即按即停 (Hold-to-Talk) 与鼠标拖拽状态
        self.last_modifier_tap_time = 0.0
        self.last_lang_toggle_time = 0.0
        self._last_skin_toggle_time = 0.0
        self.modifier_press_start_time = 0.0
        self.modifier_was_down = False
        # 单击挂起态：首击松开后在这里等第二击（HOTKEY_TAP_WINDOW 秒）。
        # 等得到 = 双击常开；等不到 = 这段录音按误触丢弃，不送声纹也不上屏。
        self._voice_tap_pending = None
        self._voice_key_held_flag = False
        self._voice_key_code = 0
        self._was_recording_on_key_down = False
        # A queued hotkey start that has not published a session yet. A second
        # tap before it lands must be able to express "off" instead of queueing
        # another start that nobody can turn around.
        self._voice_start_pending = False
        self._voice_pending_press = None
        self.is_hold_to_talk = False
        self.other_key_pressed_during_modifier = False
        self.recording_key_bind_mode = False
        self.recording_key_bind_time = 0.0
        self.menu_record_key_item = None
        self.menu_isolation_item = None
        self.hotkey_menu = None
        self.menu_info1 = None
        self.menu_info2 = None
        self.menu_info3 = None
        self.carbon_hotkeys = None
        self.recognizer_zh = None
        self.recognizer_en = None
        self._global_flag_monitor = None
        self._global_key_monitor = None
        self._local_flag_monitor = None
        self._local_mouse_monitor = None
        self._is_mouse_down = False
        self._has_dragged = False
        self._drag_mouse_start = None
        self._drag_win_start = None
        self._single_click_timer = None
        self._toggle_lock = threading.Lock()
        self.event_source = Quartz.CGEventSourceCreate(Quartz.kCGEventSourceStateHIDSystemState)

        self.init_recognizers()
        self.start_app_tracker()
        threading.Thread(target=self._capture_worker, daemon=True).start()
        self.carbon_hotkeys = CarbonHotKeyManager(self.on_carbon_hotkey_fired)
        self.sync_carbon_hotkeys()

        def _restore_self_as_input_source():
            try:
                ensure_lingdong_ime_selected()
                print("[IME] 已在启动后设回灵动输入法", flush=True)
            except Exception:
                print("[IME] 启动后设回输入法失败，可手动切换", flush=True)

        threading.Timer(2.0, _restore_self_as_input_source).start()

    def _init_qwen_bg(self):
        self.qwen_ready = init_qwen_engine()

    def init_recognizers(self):
        # 1. 初始化流式低延迟跟字引擎（Pass 1：字跟着声音走）
        try:
            tokens_path = os.path.join(STREAM_MODEL_DIR, "tokens.txt")
            encoder_path = os.path.join(STREAM_MODEL_DIR, "encoder-epoch-99-avg-1.int8.onnx")
            decoder_path = os.path.join(STREAM_MODEL_DIR, "decoder-epoch-99-avg-1.onnx")
            joiner_path = os.path.join(STREAM_MODEL_DIR, "joiner-epoch-99-avg-1.int8.onnx")

            self.online_recognizer = sherpa_onnx.OnlineRecognizer.from_transducer(
                tokens=tokens_path,
                encoder=encoder_path,
                decoder=decoder_path,
                joiner=joiner_path,
                num_threads=4,
                sample_rate=16000,
                feature_dim=80,
                enable_endpoint_detection=True,
                rule1_min_trailing_silence=1.8,
                rule2_min_trailing_silence=1.15,
                rule3_min_utterance_length=25.0,
            )
            # 预热 Pass 1 流式 ONNX 计算图与内存池，彻底消除首次调用时的冷启动延迟
            _warm_s = self.online_recognizer.create_stream()
            _warm_s.accept_waveform(16000, np.zeros(4800, dtype=np.float32))
            while self.online_recognizer.is_ready(_warm_s):
                self.online_recognizer.decode_stream(_warm_s)
            print("[ASRDesktopEngine] 流式实时跟字预览引擎就绪 (Pass 1, 已预热)", flush=True)
        except Exception as e:
            print(f"[ASRDesktopEngine] 流式模型初始化失败: [详情已隐藏]", flush=True)

        # 2. 初始化阿里 SenseVoiceSmall 主力精修模型（Pass 2：停顿 25ms 标点定稿）
        try:
            sv_model = os.path.join(SENSEVOICE_MODEL_DIR, "model.int8.onnx")
            sv_tokens = os.path.join(SENSEVOICE_MODEL_DIR, "tokens.txt")
            if os.path.exists(sv_model) and os.path.exists(sv_tokens):
                # 预先就绪中英双通道句柄（共享 ONNX 模型权重，零重复加载，秒级瞬切）
                # 使用 language='zh' 锁定中英双语融合模式，彻底根除弱音误跳为英文句子（如 It's not your problem）等幻觉
                self.recognizer_zh = sherpa_onnx.OfflineRecognizer.from_sense_voice(
                    model=sv_model,
                    tokens=sv_tokens,
                    num_threads=4,
                    use_itn=True,
                    language="zh",
                )
                self.recognizer_en = sherpa_onnx.OfflineRecognizer.from_sense_voice(
                    model=sv_model,
                    tokens=sv_tokens,
                    num_threads=4,
                    use_itn=True,
                    language="en",
                )
                self.sensevoice_recognizer = (
                    self.recognizer_en
                    if (self.current_language == "en" and self.recognizer_en is not None)
                    else self.recognizer_zh
                )
                print("[ASRDesktopEngine] 阿里 SenseVoiceSmall (ZH/EN 双通道融合引擎) 就绪 (Pass 2)", flush=True)
        except Exception as e:
            print(f"[ASRDesktopEngine] SenseVoiceSmall 初始化失败: [详情已隐藏]", flush=True)

        # 3. 初始化 Silero VAD 语音活动检测器 (静音/环境底噪与幻觉拦截)
        try:
            vad_path = os.path.join(RES_DIR, "models/silero_vad.onnx")
            if os.path.exists(vad_path):
                vad_config = sherpa_onnx.VadModelConfig()
                vad_config.silero_vad.model = vad_path
                vad_config.silero_vad.min_speech_duration = 0.15
                vad_config.silero_vad.min_silence_duration = 0.25
                vad_config.silero_vad.threshold = 0.40
                vad_config.sample_rate = 16000
                self.vad = sherpa_onnx.VoiceActivityDetector(vad_config, buffer_size_in_seconds=30)
                print("[ASRDesktopEngine] ⚡️Silero VAD 语音活动检测器就绪 (零底噪幻觉防护)", flush=True)
            else:
                self.vad = None
        except Exception as e:
            print(f"[ASRDesktopEngine] Silero VAD 初始化失败: [详情已隐藏]", flush=True)
            self.vad = None

    def has_speech_activity(self, audio_samples: np.ndarray) -> bool:
        """判定音频中是否包含真实人类语音片段（过滤纯底噪、环境音与按键咔哒声）"""
        if audio_samples is None or len(audio_samples) < 1600:
            return False
        prof = getattr(self, "current_acoustic_profile", None) or self.get_device_acoustic_profile()
        rms = float(np.sqrt(np.mean(audio_samples ** 2)))
        max_amp = float(np.max(np.abs(audio_samples)))

        # 🎯【短语保全保底】只要存在人声脉冲 (如两字/四字短语的弱音，max_amp > 0.006 且 rms > 0.0004)，绝不误判为静音！
        if max_amp > 0.006 and rms > 0.0004:
            return True

        if getattr(self, "vad", None) is not None:
            try:
                # 依据当前声学硬件档案，精准执行前置 VAD 送检
                if 0 < max_amp < 0.20:
                    max_vad_boost = {"wired": 24.0, "bluetooth": 32.0, "builtin": 16.0}.get(prof["type"], 16.0)
                    boost_factor = min(max_vad_boost, 0.45 / max(1e-4, max_amp))
                    vad_input = np.clip(audio_samples * boost_factor, -0.98, 0.98).astype(np.float32)
                else:
                    vad_input = audio_samples
                self.vad.reset()
                self.vad.accept_waveform(vad_input)
                self.vad.flush()
                if not self.vad.empty():
                    return True
            except Exception:
                pass
        return max_amp > 0.005 and rms > 0.0003

    def safe_eval_js(self, script: str, session=None):
        """100% 异步非阻塞且在 Cocoa 主线程执行 JS，保证 WebKit libpas 内存分配器线程安全，根除死锁与崩溃。

        session 非空时，闭包只有在该会话仍是当前会话时才执行：主队列是异步的，
        一条属于上一句的提示（例如“停止录音”）可能在下一句已经开始后才轮到自己。
        """
        if not self.window:
            return
        def _do_on_main():
            try:
                if session is not None and session != self.current_session_id:
                    return
                from webview.platforms.cocoa import BrowserView
                bv = BrowserView.instances.get(self.window.uid)
                if bv and hasattr(bv, "webview") and bv.webview:
                    bv.webview.evaluateJavaScript_completionHandler_(script, None)
            except Exception:
                pass
        AppKit.NSOperationQueue.mainQueue().addOperationWithBlock_(_do_on_main)

    def load_config(self):
        """加载本地记忆配置 (皮肤偏好、语言偏好、悬浮球显示状态、麦克风设备、快捷键偏好)"""
        import threading
        if not hasattr(self, '_config_lock'):
            self._config_lock = threading.RLock()
        default_config = {
            "current_skin": "wave",
            "current_language": "zh",
            "context_mode": "auto",
            "orb_visible": True,
            "show_capsule": True,
            "whisper_boost": False,
            "noise_isolation": True,
            "split_bt_audio": False,
            "mic_debug": False,
            "selected_device_name": "",
            "hotkey_voice": "right_option",
            "custom_voice_keycode": None,
            "custom_voice_keyname": "",
            "custom_voice_is_modifier": True,
            "custom_voice_mods": [],
            "custom_voice_mod_keycodes": [],
            "hotkey_lang": "command_e",
            "hotkey_undo": "control_z",
            "voiceprint_enabled": False,
            "orb_positions": {},
            "ignored_update_version": "",
        }
        from copy import deepcopy
        from persistence_guard import read_json_file
        try:
            data = read_json_file(self.config_path, dict)
            if data is None and getattr(self, '_config_load_failed', False):
                raise ValueError('previously unreadable config disappeared')
            self._config_snapshot = deepcopy(data)
            default_config.update(data or {})
            self._config_load_failed = False
        except Exception:
            self._config_load_failed = True
        if self._config_load_failed:
            print("[Config] 读取失败，禁止覆盖原配置", flush=True)

        self.current_skin = default_config.get("current_skin", "wave")
        self.current_language = default_config.get("current_language", "zh")
        self.context_mode = default_config.get("context_mode", "auto")
        self.orb_visible = default_config.get("orb_visible", True)
        self.show_capsule = default_config.get("show_capsule", True)
        self.whisper_boost = default_config.get("whisper_boost", False)
        self.noise_isolation = default_config.get("noise_isolation", True)
        self.split_bt_audio = default_config.get("split_bt_audio", False)
        self.mic_debug = default_config.get("mic_debug", False)
        self.desktop_underneath = default_config.get("desktop_underneath", False)
        self.saved_device_name = default_config.get("selected_device_name", "")
        self.hotkey_voice = default_config.get("hotkey_voice", "right_option")
        self.custom_voice_keycode = default_config.get("custom_voice_keycode", None)
        self.custom_voice_keyname = default_config.get("custom_voice_keyname", "")
        self.custom_voice_is_modifier = default_config.get("custom_voice_is_modifier", True)
        raw_mods = default_config.get("custom_voice_mods", [])
        self.custom_voice_mods = ([m for m in COMBO_MOD_ORDER if m in raw_mods]
                                  if isinstance(raw_mods, (list, tuple)) else [])
        raw_mod_kcs = default_config.get("custom_voice_mod_keycodes", [])
        self.custom_voice_mod_keycodes = ([int(k) for k in raw_mod_kcs]
                                         if isinstance(raw_mod_kcs, (list, tuple)) else [])
        self.hotkey_lang = default_config.get("hotkey_lang", "command_e")
        self.hotkey_undo = default_config.get("hotkey_undo", "control_z")
        self.voiceprint_enabled = bool(default_config.get("voiceprint_enabled", False))
        raw_positions = default_config.get("orb_positions", {})
        self.orb_positions = raw_positions if isinstance(raw_positions, dict) else {}
        self.ignored_update_version = str(default_config.get("ignored_update_version", "") or "")

        # 匹配持久化记住的麦克风设备。本方法在采集线程启动前运行，
        # 因此这里枚举设备不需要 _device_api_lock；若将来改到启动后调用须加锁。
        if self.saved_device_name:
            try:
                matches = [idx for idx, d in enumerate(sd.query_devices())
                           if d["max_input_channels"] > 0 and d["name"] == self.saved_device_name]
                if len(matches) == 1:
                    self.selected_device_id = matches[0]
                    print(f"[Config] 恢复上次记住的麦克风设备: {self.saved_device_name} (ID: {matches[0]})", flush=True)
                else:
                    self.selected_device_id = None
            except Exception:
                pass

    def _write_json_atomic(self, path, data):
        replace_started = False
        try:
            directory = os.path.dirname(os.path.abspath(path))
            fd, temp_path = tempfile.mkstemp(prefix='.fluidvoice-', suffix='.tmp', dir=directory)
            try:
                with os.fdopen(fd, 'w', encoding='utf-8') as f:
                    json.dump(data, f, ensure_ascii=False, indent=2)
                    f.flush()
                    os.fsync(f.fileno())
                replace_started = True
                os.replace(temp_path, path)
            finally:
                if os.path.exists(temp_path):
                    os.unlink(temp_path)
        except Exception as exc:
            if not replace_started:
                failure = RuntimeError('atomic write failed before replace')
                failure._atomic_replace_not_started = True
                raise failure from exc
            raise

    def save_config(self):
        """保存当前用户设置到本地 config.json"""
        with self._config_lock:
            self._config_dirty = True
            if getattr(self, '_config_load_failed', False):
                print("[Config] 读取失败，拒绝覆盖配置文件", flush=True)
                return False
            if getattr(self, '_config_write_unknown', False):
                return False
            write_started = False
            try:
                cur_dev_name = getattr(self, "saved_device_name", "")
                data = {
                    "current_skin": self.current_skin,
                    "current_language": self.current_language,
                    "context_mode": self.context_mode,
                    "orb_visible": self.orb_visible,
                    "show_capsule": getattr(self, "show_capsule", True),
                    "whisper_boost": self.whisper_boost,
                    "noise_isolation": self.noise_isolation,
                    "split_bt_audio": getattr(self, "split_bt_audio", True),
                    "mic_debug": self.mic_debug,
                    "desktop_underneath": self.desktop_underneath,
                    "selected_device_name": cur_dev_name,
                    "hotkey_voice": self.hotkey_voice,
                    "custom_voice_keycode": self.custom_voice_keycode,
                    "custom_voice_keyname": self.custom_voice_keyname,
                    "custom_voice_is_modifier": self.custom_voice_is_modifier,
                    "custom_voice_mods": list(getattr(self, "custom_voice_mods", []) or []),
                    "custom_voice_mod_keycodes": list(getattr(self, "custom_voice_mod_keycodes", []) or []),
                    "hotkey_lang": self.hotkey_lang,
                    "hotkey_undo": self.hotkey_undo,
                    "voiceprint_enabled": getattr(self, "voiceprint_enabled", False),
                    "orb_positions": getattr(self, "orb_positions", {}),
                    "ignored_update_version": getattr(self, "ignored_update_version", ""),
                }
                from copy import deepcopy
                from persistence_guard import exclusive_json_lock, read_json_file
                with exclusive_json_lock(self.config_path):
                    current = read_json_file(self.config_path, dict)
                    if not hasattr(self, '_config_snapshot') or current != self._config_snapshot:
                        self._config_conflict = True
                        print("[Config] 文件已变化，拒绝覆盖其他实例的设置", flush=True)
                        return False
                    # Preserve keys from newer versions, not only this UI's fields.
                    data = {**(current or {}), **data}
                    write_started = True
                    self._write_json_atomic(self.config_path, data)
                    self._config_snapshot = deepcopy(data)
                    self._config_conflict = False
                    self._config_dirty = False
                    return True
            except Exception as exc:
                if write_started and not getattr(exc, '_atomic_replace_not_started', False):
                    self._config_write_unknown = True
                    print("[Config] 保存结果未知，禁止自动重试", flush=True)
                else:
                    print("[Config] 保存失败，保留设置以便重试", flush=True)
                return False

    def toggle_capsule_mode(self):
        """切换显示模式：
        1. 微信式双显 (show_capsule=True): 悬浮胶囊实时预览 + 光标实时打字
        2. 纯光标极简 (show_capsule=False): 关闭胶囊，仅在光标处实时打字
        """
        with self._config_lock:
            self.show_capsule = not getattr(self, "show_capsule", True)
            self._config_dirty = True
        self.save_config()
        if not self.show_capsule and hasattr(self, "capsule_bar") and self.capsule_bar:
            self.capsule_bar.hide_immediately()

        mode_str = "胶囊+光标双显" if self.show_capsule else "纯光标极简"
        tip = f"💊 显示模式: {mode_str}"
        print(f"[CapsuleMode] {tip}", flush=True)
        self.safe_eval_js(f"window.showHudTip('{tip}');")

        if hasattr(self, "menu_capsule_item") and self.menu_capsule_item:
            title = f"💊 悬浮胶囊文字条: {'开启 (双显模式)' if self.show_capsule else '关闭 (纯光标极简)'} (点击切换)"
            self.menu_capsule_item.setTitle_(title)
            self.menu_capsule_item.setState_(AppKit.NSControlStateValueOn if self.show_capsule else AppKit.NSControlStateValueOff)
        if getattr(self, "settings_window", None) is not None:
            self.settings_window.sync_from_engine()

    def toggle_language(self, _from_choice=False):
        """快捷切换中英双语模式 (zh) 与纯英文模式 (en) - 0毫秒内存指针切换，绝无卡顿"""
        now = time.time()
        # 严格防抖：0.55秒内禁止重复触发，杜绝快速连击
        if not _from_choice and now - self.last_lang_toggle_time < 0.55:
            return
        self.last_lang_toggle_time = now

        with self._config_lock:
            new_lang = "en" if self.current_language == "zh" else "zh"
            self.current_language = new_lang
            self._config_dirty = True
        self.sensevoice_recognizer = (
            self.recognizer_en if (new_lang == "en" and self.recognizer_en) else self.recognizer_zh
        )

        label = "纯英文模式 (EN)" if new_lang == "en" else "中英双语模式 (ZH)"
        hud_text = "EN" if new_lang == "en" else "中"
        print(f"[Language] 语种瞬间切换为: {label}", flush=True)
        self.safe_eval_js(f"window.showHudTip('{hud_text}');")
        self.safe_eval_js(f"window.setLanguageMode('{'EN' if new_lang == 'en' else 'ZH'}');")
        self.save_config()
        if self.menu_lang_item:
            def _up():
                current_label = "纯英文模式 (EN)" if self.current_language == "en" else "中英双语模式 (ZH)"
                self.menu_lang_item.setTitle_(f"当前语言: {current_label} (点击切换)")
            AppKit.NSOperationQueue.mainQueue().addOperationWithBlock_(_up)

        self._refresh_choice_menu("language")
        if getattr(self, "settings_window", None) is not None:
            self.settings_window.sync_from_engine()

    def _update_frontmost_app(self):
        """5ms 毫秒级抓取前台活跃应用名称 (Wispr Flow 核心)"""
        try:
            front_app = AppKit.NSWorkspace.sharedWorkspace().frontmostApplication()
            name = front_app.localizedName() if front_app else ""
            if name and name not in ("Lingdong", "灵动声纹", "Python"):
                self.last_external_app_name = name
                self.active_app_name = name
            elif hasattr(self, "last_external_app_name") and self.last_external_app_name:
                self.active_app_name = self.last_external_app_name
            else:
                self.active_app_name = name
        except Exception:
            pass

    def get_current_context(self) -> str:
        """获取当前生效的场景风格分类 ('social' | 'document' | 'developer' | 'search' | 'default')"""
        if self.context_mode and self.context_mode != "auto":
            return self.context_mode
        return detect_app_context(self.active_app_name)

    def toggle_context_mode(self, _choice=None):
        """循环切换场景预设模式 (Superwhisper 核心设计)"""
        modes = ["auto", "social", "document", "developer", "search"]
        try:
            idx = modes.index(self.context_mode)
            new_mode = modes[(idx + 1) % len(modes)]
        except ValueError:
            new_mode = "auto"
        if _choice is not None:
            new_mode = _choice
        with self._config_lock:
            self.context_mode = new_mode
            self._config_dirty = True
        self.save_config()

        labels = {
            "auto": "智能自适应 (自动感知)",
            "social": "轻松社交 (微信/网聊 · 去句号)",
            "document": "公文写作 (Word/邮件 · 严谨排版)",
            "developer": "程序员模式 (代码/终端 · 中英混排空格)",
            "search": "快速搜索 (浏览器 · 提炼关键词)",
        }
        lbl = labels.get(new_mode, new_mode)
        print(f"[Context] 场景模式切换为: {lbl}", flush=True)
        self.safe_eval_js(f"window.showHudTip('{new_mode[:4].upper()}');")
        if self.menu_context_item:
            def _up_ctx():
                current_label = labels.get(self.context_mode, self.context_mode)
                self.menu_context_item.setTitle_(f"🌐 场景风格: {current_label} (点击切换)")
            AppKit.NSOperationQueue.mainQueue().addOperationWithBlock_(_up_ctx)

        self._refresh_choice_menu("context")
        if getattr(self, "settings_window", None) is not None:
            self.settings_window.sync_from_engine()

    def _load_history(self) -> list:
        """加载本地记忆的最近 50 条转写文本 (防误删安全网)"""
        with self._history_lock:
            if getattr(self, '_history_merge_blocked', False):
                return list(self.input_history)
            raw_text = None
            try:
                with open(self.history_path, "r", encoding="utf-8", newline="") as f:
                    raw_text = f.read()
                data = json.loads(raw_text)
                if not isinstance(data, list) or not all(isinstance(item, str) for item in data):
                    raise ValueError("invalid history")
            except FileNotFoundError:
                if not getattr(self, '_history_load_failed', False) and not os.path.lexists(self.history_path):
                    return []
                self._history_load_failed = True
            except Exception:
                if not getattr(self, '_history_load_failed', False) and raw_text is not None:
                    import hashlib
                    self._history_failed_fingerprint = hashlib.sha256(raw_text.encode('utf-8')).digest()
                self._history_load_failed = True
            else:
                self._history_snapshot = list(data)
                # A pending item can equal an old item without being the same event.
                if getattr(self, '_history_load_failed', False) and hasattr(self, 'input_history'):
                    if getattr(self, '_history_dirty', False):
                        data = list(self.input_history) + data
                    self.input_history = data
                    if len(data) > 50:
                        self._history_merge_blocked = True
                        print("[History] 恢复超过50条，已禁止覆盖；请先保存并处理历史", flush=True)
                        return data
                    self._history_load_failed = False
                    if getattr(self, '_history_dirty', False):
                        self._save_history()
                    return data
                if len(data) > 50:
                    self._history_load_failed = True
                    print("[History] 历史超过50条，已禁止覆盖；请先保存并处理历史", flush=True)
                    return data
                self._history_load_failed = False
                return data
            print("[History] 读取失败，已禁止覆盖；请重读或清空历史", flush=True)
            return []

    def _save_history(self):
        """持久化保存最近输入历史"""
        with self._history_lock:
            self._history_dirty = True
            if not hasattr(self, "history_path"):
                return False
            if getattr(self, '_history_load_failed', False):
                print("[History] 读取失败，拒绝覆盖历史文件", flush=True)
                return False
            if getattr(self, '_history_write_unknown', False):
                return False
            if len(self.input_history) > 51:
                self._history_limit_blocked = True
                print("[History] 超过50条，已禁止覆盖；请先备份并处理历史", flush=True)
                return False
            write_started = False
            try:
                from persistence_guard import exclusive_json_lock, read_json_file
                with exclusive_json_lock(self.history_path):
                    if getattr(self, '_history_clear_requested', False):
                        if getattr(self, '_history_clear_after_load_failure', False):
                            try:
                                recovered = read_json_file(self.history_path, list)
                            except ValueError:
                                import hashlib
                                with open(self.history_path, 'r', encoding='utf-8', newline='') as stream:
                                    fingerprint = hashlib.sha256(stream.read().encode('utf-8')).digest()
                                expected = getattr(self, '_history_failed_fingerprint', None)
                                if expected is None or fingerprint != expected:
                                    print("[History] 受损文件已变化，拒绝清空", flush=True)
                                    return False
                                recovered = False  # Explicit clear of the same invalid file.
                            if recovered is not False:
                                print("[History] 文件状态已变化，请重读后再决定是否清空", flush=True)
                                return False
                        else:
                            current = read_json_file(self.history_path, list)
                            snapshot = getattr(self, '_history_snapshot', [])
                            if (current or []) != snapshot:
                                print("[History] 文件已变化，拒绝清空其他实例的新记录", flush=True)
                                return False
                        data = []  # Explicit reset; reject stale loaded snapshots.
                    else:
                        snapshot = getattr(self, '_history_snapshot', [])
                        count = len(self.input_history) - len(snapshot)
                        if count < 0 or self.input_history[count:] != snapshot:
                            self._history_merge_blocked = True
                            return False
                        current = read_json_file(self.history_path, list)
                        if current is None and snapshot:
                            # Deletion is not proof of an intentional empty history.
                            return False
                        current = current or []
                        if len(current) > 50:
                            self._history_merge_blocked = True
                            return False
                        # Merge new events only, never the stale loaded tail. No dedup.
                        data = (self.input_history[:count] + current)[:50]
                    write_started = True
                    self._write_json_atomic(self.history_path, data)
                    self.input_history = data
                    self._history_snapshot = list(data)
                    self._history_limit_blocked = False
                    self._history_dirty = False
                    return True
            except Exception as exc:
                if not write_started or getattr(exc, '_atomic_replace_not_started', False):
                    print("[History] 保存失败，保留内存以便重试", flush=True)
                else:
                    self._history_write_unknown = True
                    print("[History] 保存结果未知，已禁止自动重试", flush=True)
                return False

    def _add_to_history(self, text: str):
        """录入最新一条转写定稿文本 (最大上限 50 条)"""
        if getattr(self, "_is_secure_session", False):
            return
        if not text or not text.strip():
            return
        t = text.strip()
        with self._history_lock:
            if (getattr(self, '_history_load_failed', False)
                    and not getattr(self, '_history_write_unknown', False)
                    and not getattr(self, '_history_merge_blocked', False)):
                self._load_history()
            if not self.input_history or self.input_history[0] != t:
                self.input_history.insert(0, t)
                self._history_dirty = True
            saved = self._save_history() if getattr(self, '_history_dirty', False) else True
        if not saved:
            if getattr(self, '_history_write_unknown', False):
                self.safe_eval_js("window.showHudTip('历史保存结果未知，新记录可能未保存；请备份检查，勿退出');")
            elif getattr(self, '_history_limit_blocked', False) or getattr(self, '_history_merge_blocked', False):
                self.safe_eval_js("window.showHudTip('超过50条，未覆盖磁盘，新记录仅在内存；请备份，勿退出');")
            elif getattr(self, '_history_load_failed', False):
                self.safe_eval_js("window.showHudTip('历史读取失败，已禁止覆盖');")
            else:
                self.safe_eval_js("window.showHudTip('历史保存失败');")
        self._update_history_menu()

    def clear_history(self):
        """清空所有历史转写记录"""
        with self._history_lock:
            if getattr(self, '_history_write_unknown', False):
                self.safe_eval_js("window.showHudTip('历史写入结果未知，请先备份并检查文件');")
                return False
            previous_history = self.input_history
            previous_recovery = getattr(self, '_recovery_texts', [])
            previous_load_failed = getattr(self, '_history_load_failed', False)
            previous_dirty = getattr(self, '_history_dirty', False)
            self.input_history = []
            self._recovery_texts = []
            # Clear is the explicit destructive reset; restore the guard on failure.
            self._history_load_failed = False
            self._history_clear_requested = True
            self._history_clear_after_load_failure = previous_load_failed
            try:
                saved = self._save_history()
            finally:
                self._history_clear_requested = False
                self._history_clear_after_load_failure = False
            if not saved:
                self.input_history = previous_history
                self._recovery_texts = previous_recovery
                self._history_dirty = previous_dirty or getattr(self, '_history_write_unknown', False)
                self._history_load_failed = previous_load_failed
            else:
                self._history_merge_blocked = False
                self._history_limit_blocked = False
        if not saved:
            if getattr(self, '_history_write_unknown', False):
                self.safe_eval_js("window.showHudTip('清空结果未知，请备份并检查文件');")
            else:
                self.safe_eval_js("window.showHudTip('清空失败，历史未被清空');")
            return False
        self._update_history_menu()
        self.safe_eval_js("window.showHudTip('已清空');")
        print("[History] 输入历史记录已清空", flush=True)
        return True

    def _update_history_menu(self):
        """更新顶部状态栏最近输入历史抽屉"""
        if not hasattr(self, "history_submenu") or not self.history_submenu:
            return

        def _rebuild():
            try:
                with self._history_lock:
                    history = self.input_history[:15]
                    recovery = list(getattr(self, '_recovery_texts', []))
                self.history_submenu.removeAllItems()
                for i, text in enumerate(recovery, 1):
                    item = AppKit.NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(
                        f"⚠️ 未上屏定稿 {i}（点击复制）", "copyHistoryItem:", "")
                    item.setRepresentedObject_(text)
                    if hasattr(self, "menu_helper") and self.menu_helper:
                        item.setTarget_(self.menu_helper)
                    self.history_submenu.addItem_(item)
                if not history and not recovery and not getattr(self, '_history_load_failed', False):
                    empty_item = AppKit.NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(
                        "（暂无历史记录）", None, ""
                    )
                    empty_item.setEnabled_(False)
                    self.history_submenu.addItem_(empty_item)
                    return

                for i, text in enumerate(history, 1):
                    preview = text.replace("\n", " ").strip()
                    if len(preview) > 26:
                        preview = preview[:24] + "..."
                    item = AppKit.NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(
                        f"{i}. {preview}", "copyHistoryItem:", ""
                    )
                    item.setRepresentedObject_(text)
                    if hasattr(self, "menu_helper") and self.menu_helper:
                        item.setTarget_(self.menu_helper)
                    self.history_submenu.addItem_(item)

                self.history_submenu.addItem_(AppKit.NSMenuItem.separatorItem())
                clear_item = AppKit.NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(
                    "🧹 清空历史记录", "clearHistory:", ""
                )
                if hasattr(self, "menu_helper") and self.menu_helper:
                    clear_item.setTarget_(self.menu_helper)
                self.history_submenu.addItem_(clear_item)
            except Exception:
                print("[HistoryMenu] 重建菜单异常", flush=True)

        AppKit.NSOperationQueue.mainQueue().addOperationWithBlock_(_rebuild)

    def _build_choice_menus(self, menu, helper):
        groups = (
            ("skin", "选择皮肤", (("wave", "流体声纹波浪"), ("particle", "3D 粒子流体球"))),
            ("language", "选择语言", (("zh", "中英双语模式 (ZH)"), ("en", "纯英文模式 (EN)"))),
            ("context", "选择场景", (("auto", "智能自适应"), ("social", "轻松社交"), ("document", "公文写作"), ("developer", "程序员模式"), ("search", "快速搜索"))),
            ("level", "选择窗口层级", ((False, "全局置顶浮动"), (True, "桌面底层防误触"))),
        )
        self.menu_choice_items = {}
        for kind, title, options in groups:
            parent = AppKit.NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(title, None, "")
            submenu = AppKit.NSMenu.alloc().init()
            submenu.setAutoenablesItems_(False)
            self.menu_choice_items[kind] = {}
            for value, label in options:
                item = AppKit.NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(label, "selectMenuChoice:", "")
                item.setTarget_(helper)
                encoded = ("1" if value else "0") if kind == "level" else value
                item.setRepresentedObject_(kind + ":" + encoded)
                submenu.addItem_(item)
                self.menu_choice_items[kind][value] = item
            parent.setSubmenu_(submenu)
            menu.addItem_(parent)
            self._refresh_choice_menu(kind)

    def _refresh_choice_menu(self, kind):
        def _up():
            value = getattr(self, {"skin": "current_skin", "language": "current_language", "context": "context_mode", "level": "desktop_underneath"}[kind])
            for option, item in getattr(self, "menu_choice_items", {}).get(kind, {}).items():
                item.setState_(AppKit.NSControlStateValueOn if option == value else AppKit.NSControlStateValueOff)
        AppKit.NSOperationQueue.mainQueue().addOperationWithBlock_(_up)

    def select_menu_choice(self, kind, value):
        if kind == "skin" and value in ("wave", "particle"):
            if self.current_skin != value:
                self.toggle_skin(_from_choice=True)
            else:
                self._refresh_choice_menu(kind)
        elif kind == "language" and value in ("zh", "en"):
            if self.current_language != value:
                self.toggle_language(_from_choice=True)
            else:
                self._refresh_choice_menu(kind)
        elif kind == "context" and value in ("auto", "social", "document", "developer", "search"):
            if self.context_mode != value:
                self.toggle_context_mode(_choice=value)
            else:
                self._refresh_choice_menu(kind)
        elif kind == "level" and type(value) is bool:
            if self.desktop_underneath != value:
                self.toggle_desktop_mode()
            else:
                self._refresh_choice_menu(kind)

    def toggle_skin(self, _from_choice=False):
        """切换灵动悬浮球皮肤：流体声纹波浪 ⇄ 3D 粒子流体球（并记住用户选择）"""
        now = time.time()
        if not _from_choice and hasattr(self, "_last_skin_toggle_time") and (now - self._last_skin_toggle_time) < 0.25:
            return self.current_skin
        self._last_skin_toggle_time = now

        with self._config_lock:
            self.current_skin = "particle" if self.current_skin == "wave" else "wave"
            self._config_dirty = True
        skin_name = "3D 粒子流体球" if self.current_skin == "particle" else "流体声纹波浪"
        hud_tip = "🔮 粒子" if self.current_skin == "particle" else "🌊 波浪"
        print(f"[ASRDesktopEngine] 皮肤切换为: {skin_name}", flush=True)
        self.safe_eval_js(f"window.setSkin('{self.current_skin}');")
        self.safe_eval_js(f"window.showHudTip('{hud_tip}');")
        self.save_config()
        if self.menu_skin_item:
            def _up():
                current_name = "3D 粒子流体球" if self.current_skin == "particle" else "流体声纹波浪"
                self.menu_skin_item.setTitle_(f"当前皮肤: {current_name} (点击切换)")
            AppKit.NSOperationQueue.mainQueue().addOperationWithBlock_(_up)
        self._refresh_choice_menu("skin")
        if getattr(self, "settings_window", None) is not None:
            self.settings_window.sync_from_engine()
        return self.current_skin

    def toggle_whisper_boost(self):
        """开关轻声模式（放宽降噪）。"""
        with self._config_lock:
            self.whisper_boost = not self.whisper_boost
            self._config_dirty = True
        status = "已开启" if self.whisper_boost else "已关闭"
        print(f"[ASRDesktopEngine] 轻声模式（放宽降噪）: {status}", flush=True)
        self.save_config()
        if self.menu_boost_item:
            def _up():
                status = "已开启" if self.whisper_boost else "已关闭"
                self.menu_boost_item.setTitle_(f"轻声模式（放宽降噪）: {status}")
                self.menu_boost_item.setState_(AppKit.NSControlStateValueOn if self.whisper_boost else AppKit.NSControlStateValueOff)
            AppKit.NSOperationQueue.mainQueue().addOperationWithBlock_(_up)
        if getattr(self, "settings_window", None) is not None:
            self.settings_window.sync_from_engine()
        return self.whisper_boost

    def toggle_mic_debug(self):
        """开关麦克风实时电平调试输出模式"""
        with self._config_lock:
            self.mic_debug = not self.mic_debug
            self._config_dirty = True
        status = "已开启" if self.mic_debug else "已关闭"
        print(f"[ASRDesktopEngine] 实时麦克风电平调试输出: {status}", flush=True)
        self.save_config()
        if self.menu_debug_item:
            def _up():
                status = "已开启" if self.mic_debug else "已关闭"
                self.menu_debug_item.setTitle_(f"🔍 麦克风电平调试输出: {status}")
                self.menu_debug_item.setState_(AppKit.NSControlStateValueOn if self.mic_debug else AppKit.NSControlStateValueOff)
            AppKit.NSOperationQueue.mainQueue().addOperationWithBlock_(_up)
        if getattr(self, "settings_window", None) is not None:
            self.settings_window.sync_from_engine()
        return self.mic_debug

    def _get_screen_info(self, screen=None):
        """获取指定或当前主屏幕的分辨率标识与可见区域 (screen_key, visibleFrame)"""
        scr = screen or AppKit.NSScreen.mainScreen()
        if not scr:
            screens = AppKit.NSScreen.screens()
            scr = screens[0] if screens else None
        if not scr:
            return None, None
        sf = scr.frame()
        vf = scr.visibleFrame()
        key = f"{int(sf.size.width)}x{int(sf.size.height)}"
        return key, vf

    def _get_topology_key(self) -> str:
        """获取当前所有已连接显示器的拓扑签名（仅在显示器插拔或分辨率改变时变化）"""
        screens = AppKit.NSScreen.screens() or []
        return ",".join(f"{int(s.frame().size.width)}x{int(s.frame().size.height)}" for s in screens)

    def save_current_orb_position(self):
        """保存悬浮球在当前显示器上的相对位置（按屏幕分辨率独立记忆）"""
        if not self.cocoa_win or self.cocoa_win.className().startswith("NSStatusBarWindow"):
            return
        try:
            win_frame = self.cocoa_win.frame()
            scr = self.cocoa_win.screen() or AppKit.NSScreen.mainScreen()
            key, vf = self._get_screen_info(scr)
            if key and vf:
                rel_x = round(float(win_frame.origin.x - vf.origin.x), 1)
                rel_y = round(float(win_frame.origin.y - vf.origin.y), 1)
                with self._config_lock:
                    self.orb_positions[key] = [rel_x, rel_y]
                    self.orb_positions["last_screen"] = key
                    self._config_dirty = True
                self._last_topology_key = self._get_topology_key()
                self.save_config()
                print(f"[Window] 💾 已记忆屏幕 ({key}) 悬浮球位置: 偏移 ({rel_x}, {rel_y})", flush=True)
        except Exception as e:
            print(f"[Window] 保存位置异常: [详情已隐藏]", flush=True)

    def restore_orb_position(self):
        """恢复当前屏幕上次记忆的摆放位置；若该屏幕无记忆则默认锚定右下角"""
        if not self.cocoa_win or self.cocoa_win.className().startswith("NSStatusBarWindow"):
            return
        def _restore():
            try:
                screens = AppKit.NSScreen.screens() or []
                screen_map = {
                    f"{int(s.frame().size.width)}x{int(s.frame().size.height)}": s
                    for s in screens
                }
                last_scr_key = self.orb_positions.get("last_screen")
                target_scr = screen_map.get(last_scr_key) if isinstance(last_scr_key, str) else None
                key, vf = self._get_screen_info(target_scr)
                if not key or not vf:
                    return
                self._last_topology_key = self._get_topology_key()
                saved = self.orb_positions.get(key)
                if isinstance(saved, (list, tuple)) and len(saved) == 2:
                    raw_x = vf.origin.x + float(saved[0])
                    raw_y = vf.origin.y + float(saved[1])
                    min_x = vf.origin.x
                    max_x = max(min_x, vf.origin.x + vf.size.width - 152)
                    min_y = vf.origin.y
                    max_y = max(min_y, vf.origin.y + vf.size.height - 152)
                    target_x = min(max(raw_x, min_x), max_x)
                    target_y = min(max(raw_y, min_y), max_y)
                    self.cocoa_win.setFrameOrigin_(AppKit.NSMakePoint(target_x, target_y))
                    print(f"[Window] 📍 恢复屏幕 ({key}) 记忆位置: ({target_x:.1f}, {target_y:.1f})", flush=True)
                else:
                    target_x = vf.origin.x + vf.size.width - 152 - 32
                    target_y = vf.origin.y + 32
                    self.cocoa_win.setFrameOrigin_(AppKit.NSMakePoint(target_x, target_y))
                    print(f"[Window] 🎯 屏幕 ({key}) 首次使用，默认锚定右下角: ({target_x:.1f}, {target_y:.1f})", flush=True)
            except Exception as e:
                print(f"[Window] 恢复位置异常: [详情已隐藏]", flush=True)
        AppKit.NSOperationQueue.mainQueue().addOperationWithBlock_(_restore)

    def snap_to_bottom_right(self, target_screen=None):
        """将灵动小球物理坐标精准锚定在当前鼠标所在屏幕（或指定屏幕）的右下角并更新记忆"""
        if not self.cocoa_win or self.cocoa_win.className().startswith("NSStatusBarWindow"):
            return
        def _snap():
            try:
                scr = target_screen
                if not scr:
                    mouse_loc = AppKit.NSEvent.mouseLocation()
                    for s in (AppKit.NSScreen.screens() or []):
                        f = s.frame()
                        if f.origin.x <= mouse_loc.x <= f.origin.x + f.size.width and f.origin.y <= mouse_loc.y <= f.origin.y + f.size.height:
                            scr = s
                            break
                key, vf = self._get_screen_info(scr)
                if vf:
                    target_x = vf.origin.x + vf.size.width - 152 - 32
                    target_y = vf.origin.y + 32
                    self.cocoa_win.setFrameOrigin_(AppKit.NSMakePoint(target_x, target_y))
                    if key:
                        with self._config_lock:
                            self.orb_positions[key] = [round(float(target_x - vf.origin.x), 1), round(float(target_y - vf.origin.y), 1)]
                            self.orb_positions["last_screen"] = key
                            self._config_dirty = True
                        self._last_topology_key = self._get_topology_key()
                        self.save_config()
                    print(f"[Window] 🎯 悬浮球已物理锚定至屏幕 ({key}) 右下角: ({target_x}, {target_y})", flush=True)
            except Exception as e:
                print(f"[Window] 锚定右下角异常: [详情已隐藏]", flush=True)
        AppKit.NSOperationQueue.mainQueue().addOperationWithBlock_(_snap)

    def _apply_window_level(self):
        """应用窗口层级：桌面底层防误触 vs 全局置顶浮动"""
        if not self.cocoa_win or self.cocoa_win.className().startswith("NSStatusBarWindow"):
            return
        def _set():
            try:
                import Quartz
                if self.desktop_underneath:
                    desk_level = Quartz.CGWindowLevelForKey(Quartz.kCGDesktopIconWindowLevelKey)
                    self.cocoa_win.setLevel_(desk_level)
                    print(f"[Window] 🖥️ 小球已置于【桌面底层】(Level: {desk_level})，0 误触生效", flush=True)
                else:
                    self.cocoa_win.setLevel_(AppKit.NSStatusWindowLevel)
                    print(f"[Window] 🪟 小球已置于【全局置顶】(Level: {AppKit.NSStatusWindowLevel})", flush=True)
            except Exception as e:
                print(f"[Window] 切换窗口层级异常: [详情已隐藏]", flush=True)
        AppKit.NSOperationQueue.mainQueue().addOperationWithBlock_(_set)

    def toggle_desktop_mode(self):
        """切换桌面底层与全局置顶"""
        with self._config_lock:
            self.desktop_underneath = not self.desktop_underneath
            self._config_dirty = True
        self.save_config()
        self._apply_window_level()
        if hasattr(self, "menu_level_item") and self.menu_level_item:
            label = "🪟 窗口层级: 全局置顶浮动 (点击置底)" if not self.desktop_underneath else "🖥️ 窗口层级: 桌面底层防误触 (点击置顶)"
            def _up():
                current_label = "🪟 窗口层级: 全局置顶浮动 (点击置底)" if not self.desktop_underneath else "🖥️ 窗口层级: 桌面底层防误触 (点击置顶)"
                self.menu_level_item.setTitle_(current_label)
            AppKit.NSOperationQueue.mainQueue().addOperationWithBlock_(_up)
        self._refresh_choice_menu("level")
        if getattr(self, "settings_window", None) is not None:
            self.settings_window.sync_from_engine()
        return self.desktop_underneath

    def select_audio_device(self, dev_name):
        """按设备名称重新定位，设备缺失或重名时拒绝盲选。"""
        dev_id = None
        if dev_name is not None:
            try:
                with self._device_api_lock:
                    devices = sd.query_devices()
                matches = [i for i, d in enumerate(devices)
                           if d["max_input_channels"] > 0 and d["name"] == dev_name]
            except Exception:
                matches = []
            if len(matches) != 1:
                self.safe_eval_js("window.showHudTip('麦克风已变化或名称重复，请刷新后重试');")
                return False
            dev_id = matches[0]
        with self._config_lock:
            self.selected_device_id = dev_id
            self._reopen_stream_flag = True
            self.saved_device_name = dev_name if dev_name is not None else ""
            # 菜单点选是当场决定，分离收音不再改写它；只跟随后续 toggle。
            self._explicit_device_pick = bool(dev_name)
            self._config_dirty = True
        print(f"[ASRDesktopEngine] 麦克风设备切换为: {dev_name if dev_name is not None else '系统默认设备'} (ID: {dev_id})", flush=True)
        self.save_config()
        if hasattr(self, "device_menu") and self.device_menu and hasattr(self, "menu_helper") and self.menu_helper:
            def _up():
                self._populate_device_submenu(self.menu_helper)
            AppKit.NSOperationQueue.mainQueue().addOperationWithBlock_(_up)
        if getattr(self, "settings_window", None) is not None:
            self.settings_window.sync_from_engine()

    def voiceprint_action(self, action):
        """Explicit menu actions; never start recording or change an active utterance."""
        if type(action) is not str or action not in {'toggle','enable','disable','enroll','cancel','forget'}:
            return 'invalid_action'
        with self._start_lock:
            with self.typing_lock:
                decoder = getattr(self, 'decoder_thread', None)
                if self.is_recording or (decoder is not None and decoder.is_alive()):
                    self._voiceprint_result('busy')
                    return 'busy'
                controller = self._voiceprint_controller
                if action == 'toggle':
                    action = 'disable' if controller.mode == 'strict' or self.voiceprint_enabled else 'enable'
            if action in {'enable','enroll'}:
                try:
                    controller.backend.ensure()
                except Exception:
                    self._voiceprint_result('model_error')
                    return 'model_error'
            with self.typing_lock:
                if action == 'enable': result = controller.enable()
                elif action == 'disable': result = controller.disable()
                elif action == 'enroll': result = controller.begin_enrollment(consent=True)
                elif action == 'cancel':
                    if controller.mode != 'enroll':
                        # Nothing is mid-enrollment: saying "原声音档案保留" here would
                        # misstate which profile is in force after a committed fourth sentence.
                        result = 'enrollment_already_committed'
                    else:
                        result = controller.cancel_enrollment()
                        if self.voiceprint_enabled:
                            controller.enable()  # Restore a trusted previous profile if possible.
                else: result = controller.forget()
                self._voiceprint_session = None
                if result == 'enabled':
                    self.voiceprint_enabled = True
                elif result in {'disabled', 'profile_deleted'}:
                    self.voiceprint_enabled = False
            config_saved = self.save_config()
        if config_saved is False:
            self._voiceprint_result(result, config_saved=False)
        else:
            self._voiceprint_result(result)
        return result

    def _voiceprint_result(self, result, config_saved=True):
        """Fixed messages only; never interpolate transcripts, embeddings or errors."""
        # A committed enrollment must publish its persisted intent BEFORE any UI call:
        # a menu/capsule failure can then cost the prompt, never the intent.
        if result == 'enrolled':
            with self._config_lock:
                self.voiceprint_enabled = True
                self._config_dirty = True
            config_saved = self.save_config()
        messages = {
            'busy':'请先停止录音，等这句话处理结束后再切换',
            'enabled':'只听我的声音已开启：松键核对后输入文字',
            'disabled':'已切回普通语音输入',
            'profile_missing':'请先建立声音档案',
            'model_mismatch':'声音模型与档案不一致，请重新建立档案',
            'model_error':'声音核对暂不可用，这句未输入；可手动切回普通模式',
            'enrollment_started':'接下来按住语音键说三句话，每句2至15秒；不会输入文字',
            'enrollment_progress':'已收下一句声音，请换一句内容继续录入',
            'challenge_required':'三句已收好，请再说一句不同的话完成声音核验',
            'enrolled':'声音档案已建立并已自动开启只听我的声音',
            'enrollment_cancelled':'本次登记已取消，原声音档案保留',
            'enrollment_already_committed':'本次登记已完成，声音档案已建立；这次点击不会撤销它',
            'profile_deleted':'声音档案已删除，已切回普通输入',
            'enrollment_use_hold':'登记声音请按住语音键说话，松键结束',
            'enrollment_inconsistent':'这句声音与前面的样本不一致，请本人单独重说',
            'challenge_failed':'核验未通过，请本人换一句重试，或取消后重新登记',
            'quality_insufficient':'这句太短或声音条件不足，未输入；请重说或切普通模式',
            'rejected':'这句声音与档案不匹配，未输入',
            'uncertain':'暂不能确认这句是本人，已输入（请核对）',
            'device_changed':'录音设备变化，这句未输入；请重新录入',
            'session_invalid':'本次声音核对已失效，未输入',
            'storage_error':'声音档案未能保存或删除，原档案未替换',
            'duplicate_sample':'这次录入已处理，请开始下一次录音',
        }
        try:
            self._update_voiceprint_menu()
        except Exception:
            # Menu refresh is display only; it must not undo a published result.
            print('[Voiceprint] 菜单刷新失败，状态已发布', flush=True)
        message = messages.get(result)
        if message:
            controller = getattr(self, '_voiceprint_controller', None)
            prog = controller.progress if controller else 0
            if result == 'enrollment_progress':
                capsule_msg = f"✅ 第 {prog}/3 句已采纳！请换一句继续说"
            elif result == 'challenge_required':
                capsule_msg = "✅ 3 句已采纳！最后请再说一句完成身份核验"
            elif result == 'enrolled':
                capsule_msg = "🎉 声音档案已建立！已自动开启只听我的声音"
            elif result == 'quality_insufficient':
                if controller and controller.mode == 'enroll':
                    capsule_msg = "⚠️ 登记声音太短(需按住说话2秒以上)，请重说这句"
                else:
                    capsule_msg = "⚠️ 声音信号过轻或异常，未输入"
            elif result == 'enrollment_inconsistent':
                capsule_msg = "⚠️ 声纹匹配偏低，请本人大声清晰再说一句(文字不限)"
            elif result == 'challenge_failed':
                capsule_msg = "⚠️ 最终核验未通过，请换一句重试"
            elif result == 'enrollment_started':
                capsule_msg = "🎙️ 声纹录入：说任意话均可(文字不限)，每句2~10秒"
            else:
                capsule_msg = message

            if config_saved is False:
                if getattr(self, '_config_write_unknown', False):
                    capsule_msg += '；设置保存结果未知，当前状态已生效，重启后可能恢复旧设置'
                else:
                    capsule_msg += '；设置保存失败，当前状态已生效但未保存，重启后可能恢复旧设置'
            print(f"[Voiceprint] 提示: {capsule_msg}", flush=True)
            try:
                self.safe_eval_js("window.showHudTip('%s', 6000);" % capsule_msg)
            except Exception:
                pass
            if hasattr(self, "capsule_bar") and self.capsule_bar:
                try:
                    self.capsule_bar.show_voiceprint_status(capsule_msg, duration=4.0)
                except Exception:
                    pass

    def voiceprint_menu_state(self):
        """声音档案状态与「只听我的声音」开关：菜单与设置窗口共用一份口径。"""
        controller = getattr(self, "_voiceprint_controller", None)
        if controller is None:
            return "声音档案：未建立", False
        try:
            with controller.lock:
                mode, ready, count = controller.mode, controller.profile is not None, controller.progress
        except Exception:
            return "声音档案：未建立", False
        if mode == 'enroll':
            return '登记中：%d/3，随后独立核验' % count, bool(getattr(self, 'voiceprint_enabled', False))
        if mode != 'strict' and getattr(self, 'voiceprint_enabled', False):
            return '声音档案：恢复失败，请重新登记或关闭保护', True
        state = ('登记中：%d/3，随后独立核验' % count if mode == 'enroll'
                 else ('声音档案：已建立' if ready else '声音档案：未建立'))
        return state, mode == 'strict'

    def _update_voiceprint_menu(self):
        def apply():
            # Queued UI work must render current state, not a stale pre-queue snapshot.
            state, enabled = self.voiceprint_menu_state()
            if self.menu_voiceprint_state is not None:
                self.menu_voiceprint_state.setTitle_(state)
            if self.menu_voiceprint_toggle is not None:
                self.menu_voiceprint_toggle.setTitle_('只听我的声音：' + ('开' if enabled else '关'))
                self.menu_voiceprint_toggle.setState_(AppKit.NSControlStateValueOn if enabled else AppKit.NSControlStateValueOff)
        AppKit.NSOperationQueue.mainQueue().addOperationWithBlock_(apply)

    def _populate_voiceprint_submenu(self, helper):
        menu = self.voiceprint_menu
        self.menu_voiceprint_state = AppKit.NSMenuItem.alloc().initWithTitle_action_keyEquivalent_('声音档案：未建立', None, '')
        self.menu_voiceprint_state.setEnabled_(False)
        menu.addItem_(self.menu_voiceprint_state)
        for label, action in [('只听我的声音：关','toggle'),('建立／重新建立声音档案…','enroll'),
                              ('取消本次声音登记','cancel'),('删除声音档案…','forget')]:
            item = AppKit.NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(label, 'handleVoiceprint:', '')
            item.setRepresentedObject_(action)
            item.setTarget_(helper)
            menu.addItem_(item)
            if action == 'toggle': self.menu_voiceprint_toggle = item
        self._update_voiceprint_menu()

    def list_input_devices(self):
        """麦克风枚举的唯一口径：菜单子菜单与设置窗口下拉都从这里取。"""
        try:
            with self._device_api_lock:
                devices = sd.query_devices()
            return [(idx, dev["name"], int(dev["default_samplerate"]))
                    for idx, dev in enumerate(devices) if dev["max_input_channels"] > 0]
        except Exception as e:
            print(f"[Menu] 枚举设备异常: [详情已隐藏]", flush=True)
            return []

    def _populate_device_submenu(self, menu_helper):
        """刷新输入设备子菜单列表与勾选状态"""
        if not self.device_menu:
            return
        self.device_menu.removeAllItems()

        # 1. 系统默认项
        default_item = AppKit.NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(
            "系统默认输入设备", "selectDevice:", ""
        )
        default_item.setTag_(-1)
        default_item.setTarget_(menu_helper)
        default_item.setState_(
            AppKit.NSControlStateValueOn if self.selected_device_id is None else AppKit.NSControlStateValueOff
        )
        self.device_menu.addItem_(default_item)
        self.device_menu.addItem_(AppKit.NSMenuItem.separatorItem())

        # 2. 列出所有物理麦克风
        for idx, name, sr in self.list_input_devices():
            item = AppKit.NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(
                f"{name} ({sr}Hz)", "selectDevice:", ""
            )
            item.setTag_(idx)
            item.setRepresentedObject_(name)
            item.setTarget_(menu_helper)
            is_cur = self.selected_device_id == idx
            item.setState_(AppKit.NSControlStateValueOn if is_cur else AppKit.NSControlStateValueOff)
            self.device_menu.addItem_(item)

    # ---- 独立设置窗口（微信输入法式）的 engine 侧桥接 ----------------------
    def settings_window_snapshot(self):
        """设置窗口初始化/同步用的真值快照；全部读既有属性，不另存一份状态。"""
        return {
            "orb_visible": bool(getattr(self, "orb_visible", True)),
            "show_capsule": bool(getattr(self, "show_capsule", True)),
            "whisper_boost": bool(getattr(self, "whisper_boost", False)),
            "noise_isolation": bool(getattr(self, "noise_isolation", True)),
            "split_bt_audio": bool(getattr(self, "split_bt_audio", False)),
            "mic_debug": bool(getattr(self, "mic_debug", False)),
            "skin": getattr(self, "current_skin", "wave"),
            "language": getattr(self, "current_language", "zh"),
            "context": getattr(self, "context_mode", "auto"),
            "level": "1" if getattr(self, "desktop_underneath", False) else "0",
            "device": getattr(self, "saved_device_name", "") or "",
            "voice_key": self.get_voice_key_label() if hasattr(self, "get_voice_key_label") else "",
        }

    def apply_settings_toggle(self, key, desired):
        """设置窗口勾选框 → 既有 toggle_* 方法（先比对真值，避免重复翻转）。"""
        method = {
            "orb_visible": "toggle_orb_visibility",
            "show_capsule": "toggle_capsule_mode",
            "split_bt_audio": "toggle_split_bt_audio",
            "whisper_boost": "toggle_whisper_boost",
            "noise_isolation": "toggle_noise_isolation",
            "mic_debug": "toggle_mic_debug",
        }.get(key)
        if not method:
            return None
        current = bool(getattr(self, key, False))
        if current != bool(desired):
            getattr(self, method)()
        if getattr(self, "settings_window", None) is not None:
            self.settings_window.sync_from_engine()
        return bool(getattr(self, key, current))

    def apply_settings_popup(self, key, value):
        """设置窗口下拉框 → 既有 select_menu_choice / select_audio_device 通路。"""
        if key == "skin":
            if value not in ("wave", "particle"):
                return None
            self.select_menu_choice("skin", value)
            result = getattr(self, "current_skin", None)
        elif key == "language":
            if value not in ("zh", "en"):
                return None
            self.select_menu_choice("language", value)
            result = getattr(self, "current_language", None)
        elif key == "context":
            if value not in ("auto", "social", "document", "developer", "search"):
                return None
            self.select_menu_choice("context", value)
            result = getattr(self, "context_mode", None)
        elif key == "level":
            if value not in ("0", "1"):
                return None
            self.select_menu_choice("level", value == "1")
            result = bool(getattr(self, "desktop_underneath", False))
        elif key == "device":
            name = value if isinstance(value, str) and value else None
            self.select_audio_device(name)
            result = getattr(self, "saved_device_name", "")
        else:
            return None
        if getattr(self, "settings_window", None) is not None:
            self.settings_window.sync_from_engine()
        return result

    def open_settings_window(self):
        """打开独立原生设置窗口；同一实例复用，绝不重复创建控件。"""
        window = getattr(self, "settings_window", None)
        if window is None:
            window = SettingsWindowController(self)
            self.settings_window = window
        window.show()
        return window

    def popup_history_menu(self, item=None, view=None):
        """设置窗口里就地展开与状态栏菜单同一份「最近输入历史」。"""
        menu = getattr(self, "history_submenu", None)
        if not menu:
            return False
        try:
            self._update_history_menu()
        except Exception:
            pass
        try:
            menu.popUpMenuPositioningItem_atLocation_inView_(item, (0, 0), view)
            return True
        except Exception:
            return False

    def popup_voiceprint_menu(self, item=None, view=None):
        """设置窗口里就地展开与状态栏菜单同一份「声音档案／只听我的声音」。"""
        menu = getattr(self, "voiceprint_menu", None)
        if not menu:
            return False
        try:
            self._update_voiceprint_menu()
        except Exception:
            pass
        try:
            menu.popUpMenuPositioningItem_atLocation_inView_(item, (0, 0), view)
            return True
        except Exception:
            return False

    def popup_hotkey_menu(self, item=None, view=None):
        """设置窗口里就地展开与状态栏菜单同一份「自定义快捷键设置」。"""
        menu = getattr(self, "hotkey_menu", None)
        if not menu:
            return False
        try:
            self._populate_hotkey_submenu(getattr(self, "menu_helper", None))
        except Exception:
            pass
        try:
            menu.popUpMenuPositioningItem_atLocation_inView_(item, (0, 0), view)
            return True
        except Exception:
            return False

    def request_accessibility_permission_again(self):
        """设置窗口的「重新请求辅助功能权限」：复用菜单同一份授权通路。"""
        helper = getattr(self, "menu_helper", None)
        opener = getattr(helper, "openAccessibilitySettings_", None)
        if not callable(opener):
            return False
        try:
            opener(None)
            return True
        except Exception:
            return False

    def get_voice_key_label(self):
        if self.hotkey_voice == "custom":
            mod_kcs = list(getattr(self, "custom_voice_mod_keycodes", []) or [])
            if len(mod_kcs) >= 2:
                return mod_keycodes_label(mod_kcs)
            mods = list(getattr(self, "custom_voice_mods", []) or [])
            if mods and getattr(self, "custom_voice_keycode", None) is not None:
                return combo_label(mods, self.custom_voice_keycode)
            if self.custom_voice_keyname:
                return self.custom_voice_keyname
        labels = {
            "right_option": "空格右侧键 (右 Option / 右 Command 智能兼容)",
            "right_opt_only": "仅右 Option 键 (61)",
            "right_cmd_only": "仅右 Command 键 (54)",
            "control": "Control (⌃)",
            "command": "仅右 Command 键 (54)",
        }
        return labels.get(self.hotkey_voice, "空格右侧键 (右 Option / 右 Command 智能兼容)")

    def start_voice_key_recording(self):
        """进入按键录制模式：支持单个键，也支持 ⌃/⌥/⌘/⇧ + 任意字母、数字或功能键的组合。

        按法：想绑组合键就按住修饰键再按主键；想绑单个修饰键就按一下松开。
        """
        self.recording_key_bind_mode = True
        self.recording_key_bind_time = time.time()
        self._rec_mods = set()
        self._rec_mod_kcs = []
        self._rec_last_mod_kc = None
        self._rec_saw_key = False
        print("[KeyBind] ⚡️ 进入按键录制模式，请按下你想绑定的按键或组合键...", flush=True)
        self.safe_eval_js("window.showHudTip('⌨️ 请按快捷键（如 ⌃J）');")
        if hasattr(self, "menu_record_key_item") and self.menu_record_key_item:
            def _up():
                self.menu_record_key_item.setTitle_("⌨️ 请按下目标按键或组合键...")
            AppKit.NSOperationQueue.mainQueue().addOperationWithBlock_(_up)

        def _timeout():
            time.sleep(10.0)
            if getattr(self, "recording_key_bind_mode", False) and (time.time() - getattr(self, "recording_key_bind_time", 0.0)) >= 9.5:
                self.recording_key_bind_mode = False
                self.safe_eval_js("window.showHudTip('已取消录制');")
                self._update_record_menu_label()
        threading.Thread(target=_timeout, daemon=True).start()

    def record_key_event(self, kc, flags, is_key_down):
        """录制模式下的统一按键入口（Cocoa 监视器与 Quartz Tap 共用，重复调用无害）。

        返回 True 表示这次事件已被录制消费，调用方应吞掉它，别让组合键漏进目标窗口。
        """
        if not getattr(self, "recording_key_bind_mode", False):
            return False

        if is_key_down:
            self._rec_saw_key = True
            mods = combo_mods_from_flags(flags)
            name = combo_label(mods, kc) if mods else KEY_NAMES.get(kc, f"按键 (Code {kc})")
            self.finish_voice_key_recording(kc, is_mod=False, name=name, mods=mods)
            return True

        # 修饰键按下/松开：只累计状态，等主键或“松开时仍是净修饰键”再定案。
        family = combo_mod_for_keycode(kc)
        if family is None:
            return False
        if int(flags) & COMBO_MOD_FLAG[family]:
            self._rec_mods.add(family)
            self._rec_last_mod_kc = kc
            if kc not in self._rec_mod_kcs:
                self._rec_mod_kcs.append(kc)
            seq = mod_keycodes_label(self._rec_mod_kcs)
            self.safe_eval_js(f"window.showHudTip('{seq} … 再按主键或直接松手');")
            return True

        self._rec_mods.discard(family)
        if not self._rec_mods and not self._rec_saw_key and self._rec_mod_kcs:
            kcs = list(self._rec_mod_kcs)
            if len(kcs) >= 2:
                # 纯修饰键组合（如 左⌘ + 左⌥）：没有主键，靠修饰键这一组本身触发。
                self.finish_voice_key_recording(
                    None, is_mod=True, name=mod_keycodes_label(kcs),
                    mods=[combo_mod_for_keycode(k) for k in kcs], mod_keycodes=kcs)
            else:
                kc_mod = kcs[0]
                self.finish_voice_key_recording(
                    kc_mod, is_mod=True,
                    name=KEY_NAMES.get(kc_mod, f"修饰键 (Code {kc_mod})"), mods=[])
        return True

    def finish_voice_key_recording(self, kc, is_mod, name, mods=None, mod_keycodes=None):
        """完成按键录制并立即激活生效。

        - mods 非空 + kc 非空：修饰键家族 + 主键（如 ⌃J）
        - mod_keycodes 有 2 个以上：纯修饰键组合（如 左⌘+左⌥）
        - 其余：单个键 / 单个修饰键
        """
        mods = [m for m in COMBO_MOD_ORDER if m in (mods or ())]
        mod_keycodes = [int(k) for k in (mod_keycodes or [])]
        with self._config_lock:
            self.recording_key_bind_mode = False
            self.custom_voice_keycode = kc
            self.custom_voice_keyname = name
            self.custom_voice_is_modifier = is_mod
            self.custom_voice_mods = mods if kc is not None else []
            self.custom_voice_mod_keycodes = mod_keycodes
            self.hotkey_voice = "custom"
            self._config_dirty = True
        self._rec_mods = set()
        self._rec_mod_kcs = []
        self._rec_last_mod_kc = None
        self._rec_saw_key = False
        self._combo_press = None
        self.save_config()
        print(f"[KeyBind] ⚡️ 成功录制并绑定语音键: {name} (KeyCode {kc}, mods={mods}, modKeys={mod_keycodes})", flush=True)
        self.safe_eval_js(f"window.showHudTip('✅ 绑定 {name}');")
        self._update_record_menu_label()
        if getattr(self, "settings_window", None) is not None:
            self.settings_window.sync_from_engine()
        if hasattr(self, "menu_helper") and self.menu_helper and hasattr(self, "hotkey_menu") and self.hotkey_menu:
            def _up_menu():
                self._populate_hotkey_submenu(self.menu_helper)
            AppKit.NSOperationQueue.mainQueue().addOperationWithBlock_(_up_menu)

    def _update_record_menu_label(self):
        if hasattr(self, "menu_record_key_item") and self.menu_record_key_item:
            def _up():
                lbl = self.get_voice_key_label()
                self.menu_record_key_item.setTitle_(f"🎯 语音按键: {lbl} (点击录制新键)")
            AppKit.NSOperationQueue.mainQueue().addOperationWithBlock_(_up)

    def toggle_noise_isolation(self):
        """切换近场人声聚焦降噪开关"""
        with self._config_lock:
            self.noise_isolation = not self.noise_isolation
            self._config_dirty = True
        state = "开启" if self.noise_isolation else "关闭"
        print(f"[Noise] 近场人声聚焦降噪: {state}", flush=True)
        tip = "🛡️ 降噪开" if self.noise_isolation else "降噪关"
        self.safe_eval_js(f"window.showHudTip('{tip}');")
        self.save_config()
        if hasattr(self, "menu_isolation_item") and self.menu_isolation_item:
            def _up():
                lbl = "🛡️ 近场人声聚焦 (过滤旁人/视频音: 开)" if self.noise_isolation else "🛡️ 近场人声聚焦 (过滤旁人/视频音: 关)"
                self.menu_isolation_item.setTitle_(lbl)
                self.menu_isolation_item.setState_(AppKit.NSControlStateValueOn if self.noise_isolation else AppKit.NSControlStateValueOff)
            AppKit.NSOperationQueue.mainQueue().addOperationWithBlock_(_up)
        if getattr(self, "settings_window", None) is not None:
            self.settings_window.sync_from_engine()

    def toggle_split_bt_audio(self):
        """切换蓝牙耳机输入输出分离模式 (ToothFairy 标杆架构：戴耳机听，切电脑 48kHz 高清阵列麦录)"""
        with self._config_lock:
            self.split_bt_audio = not getattr(self, "split_bt_audio", True)
            if self.split_bt_audio:
                # 开启分离时清空手动死锁，确保底层立即无缝切至内置/有线高清麦
                self.selected_device_id = None
                # 分离重新接管：之前菜单点过的耳机麦不再例外。
                self._explicit_device_pick = False
            self._config_dirty = True
        state = "开启 (电脑麦收音/保耳机高清)" if self.split_bt_audio else "关闭 (直连耳机麦)"
        print(f"[CoreAudio] 蓝牙耳机输入输出分离: {state}", flush=True)
        tip = "🎧 蓝牙分离开" if self.split_bt_audio else "蓝牙分离关"
        self.safe_eval_js(f"window.showHudTip('{tip}');")
        self.save_config()
        if hasattr(self, "menu_split_bt_item") and self.menu_split_bt_item:
            def _up():
                self.menu_split_bt_item.setState_(
                    AppKit.NSControlStateValueOn if self.split_bt_audio else AppKit.NSControlStateValueOff
                )
            AppKit.NSOperationQueue.mainQueue().addOperationWithBlock_(_up)
        # 触发底层音频重开流以应用新麦克风拓扑
        self._reopen_stream_flag = True
        if getattr(self, "settings_window", None) is not None:
            self.settings_window.sync_from_engine()

    def get_lang_key_label(self):
        labels = {
            "command_e": "Command+E",
            "control_e": "Control+E",
            "f7": "F7",
            "option_e": "Option+E",
            "cmd_shift_e": "Cmd+Shift+E",
        }
        return labels.get(self.hotkey_lang, "Command+E")

    def get_undo_key_label(self):
        labels = {
            "control_z": "Control+Z",
            "option_z": "Option+Z",
            "cmd_shift_z": "Cmd+Shift+Z",
        }
        return labels.get(self.hotkey_undo, "Control+Z")

    def on_carbon_hotkey_fired(self, hkid):
        if hkid in (1, 2):
            print(f"[CarbonHotKey] ⚡️捕获中英瞬切快捷键 (ID: {hkid})，瞬间切换模式", flush=True)
            threading.Thread(target=self.toggle_language, daemon=True).start()
        elif hkid == 4:
            print(f"[CarbonHotKey] ⚡️捕获撤回快捷键 (ID: {hkid})，撤回上一句", flush=True)
            threading.Thread(target=self.undo_last_sentence, daemon=True).start()

    def sync_carbon_hotkeys(self):
        if not hasattr(self, "carbon_hotkeys") or not self.carbon_hotkeys:
            return
        # ID 1: 中英切换主快捷键
        if self.hotkey_lang == "command_e":
            self.carbon_hotkeys.register(1, 14, 0x0100)  # Cmd+E
        elif self.hotkey_lang == "control_e":
            self.carbon_hotkeys.register(1, 14, 0x1000)  # Ctrl+E
        elif self.hotkey_lang == "option_e":
            self.carbon_hotkeys.register(1, 14, 0x0800)  # Opt+E
        elif self.hotkey_lang == "cmd_shift_e":
            self.carbon_hotkeys.register(1, 14, 0x0100 | 0x0200)  # Cmd+Shift+E
        elif self.hotkey_lang == "f7":
            self.carbon_hotkeys.register(1, 98, 0)  # F7

        # ID 2: F7 始终直切中英（物理单键双保险）
        self.carbon_hotkeys.register(2, 98, 0)

        # ID 4: 撤回上一句快捷键
        if self.hotkey_undo == "control_z":
            self.carbon_hotkeys.register(4, 6, 0x1000)  # Ctrl+Z
        elif self.hotkey_undo == "option_z":
            self.carbon_hotkeys.register(4, 6, 0x0800)  # Opt+Z
        elif self.hotkey_undo == "cmd_shift_z":
            self.carbon_hotkeys.register(4, 6, 0x0100 | 0x0200)  # Cmd+Shift+Z

    def update_hotkey_setting(self, setting_name, value):
        with self._config_lock:
            setattr(self, setting_name, value)
            self._config_dirty = True
        print(f"[Hotkey] 自定义快捷键更新: {setting_name} -> {value}", flush=True)
        self.sync_carbon_hotkeys()
        self.save_config()
        if hasattr(self, "hotkey_menu") and self.hotkey_menu and hasattr(self, "menu_helper") and self.menu_helper:
            def _up():
                self._populate_hotkey_submenu(self.menu_helper)
                self._update_menu_info_hints()
            AppKit.NSOperationQueue.mainQueue().addOperationWithBlock_(_up)

    # ── v2.3.75 更新检查（A+B）：菜单手动检查 + 启动 15s 后静默检查、之后每 24h 一次 ──
    # 唯一联网行为：GET GitHub 公开 Releases API；不发送任何本机数据、声纹、词库。
    def _refresh_update_menu_title(self):
        """按当前状态刷新状态栏菜单项标题（主线程执行）。"""
        def _apply():
            item = getattr(self, "menu_update_item", None)
            if item is None:
                return
            try:
                tag = (self._update_available or {}).get("tag", "")
                item.setTitle_(f"🆕 发现新版本 {tag}（点击更新）" if tag else "🔄 检查更新…")
            except Exception:
                pass
        AppKit.NSOperationQueue.mainQueue().addOperationWithBlock_(_apply)

    def _update_check_loop(self, first_delay=15.0, interval=24 * 3600.0):
        """后台线程：启动后延迟查一次，之后每天查一次（失败静默）。"""
        time.sleep(first_delay)
        while True:
            try:
                self.run_update_check(manual=False)
            except Exception:
                pass
            time.sleep(interval)

    def run_update_check(self, manual=False):
        """检查 GitHub 最新 Release；manual=True 时弹窗反馈（已是最新 / 有新版本 / 失败）。"""
        from updater import check_for_update
        result = check_for_update(APP_VERSION)
        status = result.get("status")
        latest = result.get("latest") or {}
        tag = latest.get("tag", "")
        available = latest if (status == "update" and tag and (manual or tag != self.ignored_update_version)) else None
        self._update_available = available
        self._refresh_update_menu_title()
        if manual:
            self._show_update_result_dialog(status, result)
        else:
            if available:
                print(f"[Update] 🆕 发现新版本 {tag}（当前 v{APP_VERSION}）", flush=True)
            else:
                print(f"[Update] 检查完成: status={status}, latest={tag}", flush=True)
        return result

    def _show_update_result_dialog(self, status, result):
        latest = (result or {}).get("latest") or {}
        tag = latest.get("tag", "")
        url = latest.get("html_url", "")

        def _show():
            alert = AppKit.NSAlert.alloc().init()
            if status == "update":
                alert.setMessageText_(f"发现新版本 {tag}（当前 v{APP_VERSION}）")
                alert.setInformativeText_(
                    f"发布日期：{(latest.get('published_at') or '')[:10]}\n"
                    "点击「去下载」打开 GitHub Releases，下载对应芯片的 .pkg 后双击安装（需管理员授权）。\n"
                    "更新检查只访问 GitHub 公开 API，不会上传任何本机数据。"
                )
                alert.addButtonWithTitle_("去下载")
                alert.addButtonWithTitle_("稍后")
                alert.addButtonWithTitle_("忽略此版本")
                resp = alert.runModal()
                if resp == AppKit.NSAlertFirstButtonReturn:
                    try:
                        if url:
                            subprocess.run(["open", url])
                    except Exception:
                        pass
                elif resp == AppKit.NSAlertThirdButtonReturn:
                    try:
                        with self._config_lock:
                            self.ignored_update_version = tag
                        self.save_config()
                        self._update_available = None
                        self._refresh_update_menu_title()
                    except Exception:
                        pass
            elif status == "latest":
                alert.setMessageText_(f"已是最新版本 v{APP_VERSION}")
                alert.setInformativeText_("未发现比当前版本更新的发布。")
                alert.addButtonWithTitle_("好的")
                alert.runModal()
            else:
                alert.setMessageText_("检查更新失败")
                alert.setInformativeText_("暂时连不上 GitHub（可能需要网络代理），请稍后再试。")
                alert.addButtonWithTitle_("好的")
                alert.runModal()
        AppKit.NSOperationQueue.mainQueue().addOperationWithBlock_(_show)

    def hotkey_hint_texts(self):
        """快捷键说明三行统一文案（状态栏菜单与应用内设置窗口共用）。"""
        return [
            f"长按 {self.get_voice_key_label()}: 即按即说 即松即停",
            f"双击 {self.get_voice_key_label()}: 自由畅谈常开",
            f"{self.get_lang_key_label()}: 瞬切中英 (或按F7) | {self.get_undo_key_label()}: 撤回上句",
        ]

    def _update_menu_info_hints(self):
        texts = self.hotkey_hint_texts()
        for item, text in zip((getattr(self, "menu_info1", None),
                               getattr(self, "menu_info2", None),
                               getattr(self, "menu_info3", None)), texts):
            if item:
                item.setTitle_(text)

    def _populate_hotkey_submenu(self, menu_helper):
        """刷新快捷键设置子菜单勾选状态"""
        if not self.hotkey_menu:
            return
        self.hotkey_menu.removeAllItems()

        # 1. 语音唤醒控制键
        header1 = AppKit.NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(
            "--- 语音唤醒主键 (长按即说/双击常开) ---", None, ""
        )
        header1.setEnabled_(False)
        self.hotkey_menu.addItem_(header1)

        voice_opts = [
            ("空格右侧键 (推荐，右 Option / 右 Command 智能兼容)", "right_option", 1),
            ("仅右 Option 键 (与微信输入法彻底隔离)", "right_opt_only", 2),
            ("仅右 Command 键", "right_cmd_only", 3),
            ("Control 键", "control", 4),
        ]
        for title, key_val, tag in voice_opts:
            item = AppKit.NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(
                title, "setHotkeyVoice:", ""
            )
            item.setTag_(tag)
            item.setTarget_(menu_helper)
            item.setState_(AppKit.NSControlStateValueOn if self.hotkey_voice == key_val else AppKit.NSControlStateValueOff)
            self.hotkey_menu.addItem_(item)

        custom_title = f"🎯 自定义绑定键: {self.custom_voice_keyname}" if (self.custom_voice_keyname and self.hotkey_voice == "custom") else "🎯 自定义录制键盘按键 (微信输入法同款)..."
        custom_item = AppKit.NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(
            custom_title, "startVoiceKeyRecording:", ""
        )
        custom_item.setTarget_(menu_helper)
        custom_item.setState_(AppKit.NSControlStateValueOn if self.hotkey_voice == "custom" else AppKit.NSControlStateValueOff)
        self.hotkey_menu.addItem_(custom_item)

        self.hotkey_menu.addItem_(AppKit.NSMenuItem.separatorItem())

        # 2. 中英切换快捷键
        header2 = AppKit.NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(
            "--- 中英瞬切快捷键 ---", None, ""
        )
        header2.setEnabled_(False)
        self.hotkey_menu.addItem_(header2)

        lang_opts = [
            ("Command + E (推荐，系统级免权限免冲突)", "command_e", 1),
            ("F7 键 (单键直达，永不冲突)", "f7", 2),
            ("Control + E", "control_e", 3),
            ("Option + E", "option_e", 4),
            ("Command + Shift + E", "cmd_shift_e", 5),
        ]
        for title, key_val, tag in lang_opts:
            item = AppKit.NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(
                title, "setHotkeyLang:", ""
            )
            item.setTag_(tag)
            item.setTarget_(menu_helper)
            item.setState_(AppKit.NSControlStateValueOn if self.hotkey_lang == key_val else AppKit.NSControlStateValueOff)
            self.hotkey_menu.addItem_(item)

        self.hotkey_menu.addItem_(AppKit.NSMenuItem.separatorItem())

        # 3. 撤回上句快捷键
        header3 = AppKit.NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(
            "--- 撤回上句快捷键 ---", None, ""
        )
        header3.setEnabled_(False)
        self.hotkey_menu.addItem_(header3)

        undo_opts = [
            ("Control + Z (推荐)", "control_z", 1),
            ("Option + Z (旧版方案)", "option_z", 2),
            ("Command + Shift + Z", "cmd_shift_z", 3),
        ]
        for title, key_val, tag in undo_opts:
            item = AppKit.NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(
                title, "setHotkeyUndo:", ""
            )
            item.setTag_(tag)
            item.setTarget_(menu_helper)
            item.setState_(AppKit.NSControlStateValueOn if self.hotkey_undo == key_val else AppKit.NSControlStateValueOff)
            self.hotkey_menu.addItem_(item)

    def _voice_modifier_keycodes(self):
        """事件分发和长按轮询共用绑定；组合键是「具体键的集合」，不是家族。"""
        if self.hotkey_voice == "custom":
            combo_kcs = tuple(getattr(self, "custom_voice_mod_keycodes", []) or [])
            if combo_kcs:
                return combo_kcs
            if self.custom_voice_is_modifier and self.custom_voice_keycode is not None:
                return (self.custom_voice_keycode,)
            return ()
        if self.hotkey_voice in ("right_option", "right_keys", "right_opt_cmd"):
            return (61, 54)  # 仅空格右侧键：右侧 Option (61) 与 右侧 Command (54) 均兼容触发
        if self.hotkey_voice == "right_opt_only":
            return (61,)
        if self.hotkey_voice in ("right_cmd_only", "command"):
            return (54,)  # 严格防呆：无论配置如何残留，仅响应右侧 Command (54)，绝不响应左侧 (55)
        if self.hotkey_voice == "control":
            return (59, 62)
        return (61, 54)  # 默认空格右侧键 (61, 54)

    def _modifier_code_phys_down(self, code):
        """单个修饰键此刻是否物理按下（HID 与合成会话两个源都问一遍）。"""
        for state in (Quartz.kCGEventSourceStateHIDSystemState,
                      Quartz.kCGEventSourceStateCombinedSessionState):
            try:
                if Quartz.CGEventSourceKeyState(state, code):
                    return True
            except Exception:
                pass  # 读不到的状态不授予按下许可。
        return False

    def _voice_modifier_needs_all(self):
        """纯修饰键组合（≥2 个具体键）必须全部按下才算按住。"""
        return (self.hotkey_voice == "custom"
                and len(tuple(getattr(self, "custom_voice_mod_keycodes", []) or [])) >= 2)

    def is_voice_modifier_phys_down(self):
        """只查询绑定键当前状态；旧事件标志不能把已经松开的键变成按下。"""
        codes = self._voice_modifier_keycodes()
        if codes and self._voice_modifier_needs_all():
            # 组合键只要松开其中任何一个就算松开，不再用 held_flag 兜底：
            # 兜底会把「只按住 ⌘ 还没按 ⌥」误判成组合已按下。
            return all(self._modifier_code_phys_down(c) for c in codes)
        for code in codes:
            if self._modifier_code_phys_down(code):
                return True
        if getattr(self, "_voice_key_held_flag", False):
            try:
                live_flags = int(AppKit.NSEvent.modifierFlags())
                side_masks = {
                    54: (AppKit.NSEventModifierFlagCommand, 0x18, 0x10),
                    55: (AppKit.NSEventModifierFlagCommand, 0x18, 0x08),
                    58: (AppKit.NSEventModifierFlagOption, 0x60, 0x20),
                    61: (AppKit.NSEventModifierFlagOption, 0x60, 0x40),
                    59: (AppKit.NSEventModifierFlagControl, 0x2001, 0x01),
                    62: (AppKit.NSEventModifierFlagControl, 0x2001, 0x2000),
                }
                for code in self._voice_modifier_keycodes():
                    fam, both_s, side = side_masks.get(code, (0, 0, 0))
                    if fam and (live_flags & fam):
                        if not both_s or not (live_flags & both_s) or (live_flags & side):
                            return True
            except Exception:
                pass
            return True
        return False

    def toggle_orb_visibility(self):
        """显示 / 隐藏灵动悬浮球（隐藏后依然可以通过快捷键自由输入）"""
        if not self.cocoa_win:
            return
        def _do():
            if self.orb_visible:
                self.cocoa_win.orderOut_(None)
                with self._config_lock:
                    self.orb_visible = False
                    self._config_dirty = True
                if self.menu_orb_item:
                    self.menu_orb_item.setTitle_("显示灵动悬浮球")
                    self.menu_orb_item.setState_(AppKit.NSControlStateValueOff)
                print("[ASRDesktopEngine] 灵动悬浮球已隐藏 (快捷键依然生效)", flush=True)
            else:
                self.cocoa_win.makeKeyAndOrderFront_(None)
                with self._config_lock:
                    self.orb_visible = True
                    self._config_dirty = True
                if self.menu_orb_item:
                    self.menu_orb_item.setTitle_("隐藏灵动悬浮球")
                    self.menu_orb_item.setState_(AppKit.NSControlStateValueOn)
                print("[ASRDesktopEngine] 灵动悬浮球已显示", flush=True)
            self.save_config()
            if getattr(self, "settings_window", None) is not None:
                self.settings_window.sync_from_engine()
        AppKit.NSOperationQueue.mainQueue().addOperationWithBlock_(_do)

    def start_app_tracker(self):
        """持续追踪外部前台软件与显示器切换（使用 PID 精确排除自身）"""
        def tracker_loop():
            ws = AppKit.NSWorkspace.sharedWorkspace()
            tick = 0
            while self.tracking_running:
                try:
                    front = ws.frontmostApplication()
                    if front and front.processIdentifier() != self.own_pid:
                        self.last_target_app = front
                        self.last_target_bundle_id = front.bundleIdentifier() or ""
                        self.last_target_app_name = front.localizedName() or ""
                    tick += 1
                    # 每 ~1.2 秒检测一次显示器插拔/分辨率拓扑变化或悬浮球越界
                    if tick % 10 == 0 and self.cocoa_win and not getattr(self, "_is_mouse_down", False):
                        topo = self._get_topology_key()
                        last_topo = getattr(self, "_last_topology_key", None)
                        offscreen = (self.cocoa_win.screen() is None)
                        if (topo and last_topo and topo != last_topo) or offscreen:
                            self.restore_orb_position()
                except Exception:
                    pass
                time.sleep(0.12)

        threading.Thread(target=tracker_loop, daemon=True).start()

    def _orb_contains_local_point(self, point):
        """Hit only the drawn orb ring, not its transparent canvas/window margin."""
        try:
            import math
            win = self.cocoa_win
            if (win is None or not self.orb_visible or not win.isVisible()
                    or win.className().startswith("NSStatusBarWindow")):
                return False
            bounds = win.contentView().bounds()
            width, height = float(bounds.size.width), float(bounds.size.height)
            x = float(point.x) - float(bounds.origin.x) - width / 2.0
            y = float(point.y) - float(bounds.origin.y) - height / 2.0
            if not all(math.isfinite(v) for v in (width, height, x, y)) or min(width, height) <= 0:
                return False
            # Canvas: 296 backing units displayed at 148 logical points;
            # the stable visible perimeter is BASE_RADIUS(72) * 1.05.
            radius = min(148.0, width, height) * (72.0 * 1.05 / 296.0)
            return x * x + y * y <= radius * radius
        except Exception:
            return False

    def _update_orb_mouse_passthrough(self):
        """On the Cocoa main thread, let native mouse events pass outside the orb."""
        win = self.cocoa_win
        if win is None or win.className().startswith("NSStatusBarWindow"):
            return False
        try:
            local_point = win.convertPointFromScreen_(AppKit.NSEvent.mouseLocation())
            capture = (self.orb_visible and win.isVisible()
                       and (getattr(self, "_is_mouse_down", False)
                            or self._orb_contains_local_point(local_point)))
            ignore = not capture
            if bool(win.ignoresMouseEvents()) != ignore:
                win.setIgnoresMouseEvents_(ignore)
            return True
        except Exception:
            return False

    def stop_orb_mouse_tracking(self):
        """Remove only the monitors and timer owned by the orb boundary policy."""
        timer = getattr(self, "_orb_mouse_timer", None)
        self._orb_mouse_timer = None
        if timer is not None:
            try:
                timer.invalidate()
            except Exception:
                pass
        for attr in ("_orb_local_move_monitor", "_orb_global_move_monitor"):
            monitor = getattr(self, attr, None)
            setattr(self, attr, None)
            if monitor is not None:
                try:
                    AppKit.NSEvent.removeMonitor_(monitor)
                except Exception:
                    pass

    def start_orb_mouse_tracking(self):
        """Observe pointer motion only; never synthesize or replay a mouse event."""
        win = self.cocoa_win
        if win is None or win.className().startswith("NSStatusBarWindow"):
            return False
        timer = getattr(self, "_orb_mouse_timer", None)
        if timer is not None and timer.isValid():
            return self._update_orb_mouse_passthrough()
        self.stop_orb_mouse_tracking()
        self._orb_mouse_tracking_failed = False
        try:
            def refresh():
                if not self.tracking_running:
                    self.stop_orb_mouse_tracking()
                    return
                self._update_orb_mouse_passthrough()

            def local_motion(event):
                refresh()
                return event

            def global_motion(event):
                refresh()

            win.setAcceptsMouseMovedEvents_(True)
            mask = AppKit.NSEventMaskMouseMoved
            self._orb_local_move_monitor = AppKit.NSEvent.addLocalMonitorForEventsMatchingMask_handler_(
                mask, local_motion)
            self._orb_global_move_monitor = AppKit.NSEvent.addGlobalMonitorForEventsMatchingMask_handler_(
                mask, global_motion)
            if self._orb_local_move_monitor is None or self._orb_global_move_monitor is None:
                raise RuntimeError("orb movement monitor unavailable")
            # Recheck moves/resizes under a stationary pointer, including menu tracking.
            self._orb_mouse_timer = AppKit.NSTimer.timerWithTimeInterval_repeats_block_(
                0.02, True, lambda timer: refresh())
            if self._orb_mouse_timer is None:
                raise RuntimeError("orb boundary timer unavailable")
            AppKit.NSRunLoop.mainRunLoop().addTimer_forMode_(
                self._orb_mouse_timer, AppKit.NSRunLoopCommonModes)
            if not self._update_orb_mouse_passthrough():
                raise RuntimeError("orb boundary initial refresh failed")
            print("[Mouse] 球体边界与透明区域穿透策略已启用", flush=True)
            return True
        except Exception:
            self.stop_orb_mouse_tracking()
            self._orb_mouse_tracking_failed = True
            try:
                win.setIgnoresMouseEvents_(False)
            except Exception:
                pass
            print("[Mouse] 穿透策略初始化失败，仅保留球内动作校验", flush=True)
            return False

    def _on_ime_ipc_event(self, msg: dict):
        """接收来自 Swift IMKInputController / NSEvent 的零权限按键事件，确保无辅助功能权限时按右 Option 也能 100% 说话"""
        try:
            ev_type = msg.get("event")
            kc = int(msg.get("keycode", 0))
            flags = int(msg.get("flags", 0))
            if ev_type == "flags_changed":
                cb = getattr(self, "_dispatch_flags_changed_fn", None)
                if cb is not None:
                    cb(kc, flags)
            elif ev_type == "key_down":
                if self.modifier_was_down and not self.is_hold_to_talk:
                    self.other_key_pressed_during_modifier = True
                # 组合键兜底：没有 CGEventTap 权限时，Swift 侧送来的 key_down 也能开/停语音。
                combo_mods = list(getattr(self, "custom_voice_mods", []) or [])
                if (combo_mods and self.hotkey_voice == "custom"
                        and getattr(self, "custom_voice_keycode", None) is not None
                        and kc == self.custom_voice_keycode
                        and combo_flags_match(flags, combo_mods)):
                    now_c = time.time()
                    if now_c - float(getattr(self, "_combo_last_fire", 0.0) or 0.0) > 0.3:
                        self._combo_last_fire = now_c
                        with self.lock:
                            _intent = 'stop' if self.is_recording else 'start'
                            _sess = self.current_session_id
                        threading.Thread(target=self.toggle_recording,
                                         args=(_intent, _sess, object()), daemon=True).start()
                    return
                if kc == 53:
                    # Esc is a stop request for the session observed here,
                    # never a deferred toggle whose direction may change.
                    with self.lock:
                        session_id = self.current_session_id if self.is_recording else None
                    if session_id is not None:
                        def _stop_ipc_session():
                            result = self.stop_recording(expected_session_id=session_id)
                            if result.get("status") == "stopped":
                                with self._start_lock:
                                    with self.typing_lock:
                                        if session_id == self.current_session_id and not self.is_recording:
                                            self.safe_eval_js("window.setRecordingState(false);", session=session_id)
                        threading.Thread(target=_stop_ipc_session, daemon=True).start()
        except Exception:
            pass

    def register_cocoa_monitors_on_main_thread(self):
        """在 Cocoa 主线程注册：1) 自定义修饰键 (Control/Option/Command) / F8 录音 / 中英瞬切 / 撤回；2) 原生 120Hz 圆球拖拽与点击"""
        def dispatch_flags_changed(kc, flags):
            try:
                # 如果正处于按键录制模式，优先捕获修饰键
                if getattr(self, "recording_key_bind_mode", False):
                    self.record_key_event(kc, flags, is_key_down=False)
                    return

                # 仅绑定键能发起；活动按压允许其他修饰键事件帮助核对松开。
                voice_codes = self._voice_modifier_keycodes()
                if not voice_codes or (kc not in voice_codes and not self.modifier_was_down):
                    return

                # IOKit/hidsystem/IOLLEvent.h 的 NX_DEVICE*KEYMASK。
                # 有侧别位时使用这次事件的快照，避免延迟 Cocoa 事件被更晚的物理状态改写。
                sides = {
                    54: (AppKit.NSEventModifierFlagCommand, 0x18, 0x10),
                    55: (AppKit.NSEventModifierFlagCommand, 0x18, 0x08),
                    58: (AppKit.NSEventModifierFlagOption, 0x60, 0x20),
                    61: (AppKit.NSEventModifierFlagOption, 0x60, 0x40),
                    59: (AppKit.NSEventModifierFlagControl, 0x2001, 0x01),
                    62: (AppKit.NSEventModifierFlagControl, 0x2001, 0x2000),
                    56: (AppKit.NSEventModifierFlagShift, 0x06, 0x02),
                    60: (AppKit.NSEventModifierFlagShift, 0x06, 0x04),
                }
                mod_down = False
                def _code_down(code):
                    family, both_sides, side = sides.get(code, (0, 0, 0))
                    if family and not (flags & family):
                        return False
                    if both_sides and (flags & both_sides):
                        return bool(flags & side)
                    # 只有家族位时不能猜左右，也不按事件次数翻转；精确查询绑定键。
                    for state in (Quartz.kCGEventSourceStateHIDSystemState,
                                  Quartz.kCGEventSourceStateCombinedSessionState):
                        try:
                            if Quartz.CGEventSourceKeyState(state, code):
                                return True
                        except Exception:
                            pass
                    return bool(kc == code and family and (flags & family))

                if self._voice_modifier_needs_all():
                    # 组合键：缺一个就不算按住（例如只按住 ⌘ 还没按 ⌥）。
                    mod_down = all(_code_down(c) for c in voice_codes)
                else:
                    mod_down = any(_code_down(c) for c in voice_codes)

                # 防止同一状态重复触发导致抖动
                if mod_down == self.modifier_was_down:
                    return

                if mod_down:
                    self._voice_key_code = kc

                self._voice_key_held_flag = mod_down

                if mod_down and not self.modifier_was_down:
                    self.modifier_was_down = True
                    self.other_key_pressed_during_modifier = False
                    self.modifier_press_start_time = time.time()
                    # 上一次单击若还在双击窗口内，这一下就可能是第二击：先取间隔，
                    # 并让首击的超时线程失效，真正的判定留到松开那一刻。
                    tap_age = None
                    prior_tap_unresolved = False
                    with self.lock:
                        pending_tap = getattr(self, '_voice_tap_pending', None)
                        if pending_tap is not None:
                            age = self.modifier_press_start_time - float(pending_tap.get('time') or 0.0)
                            pending_tap['superseded'] = True
                            self._voice_tap_pending = None
                            if 0.0 <= age <= HOTKEY_TAP_WINDOW:
                                tap_age = age
                            else:
                                # 首击早该被超时丢弃、但超时线程还没跑到：那这段录音是误触，
                                # 不能因为“正在录音”就在这一击松开时按停止定稿。
                                prior_tap_unresolved = True
                    # Snapshot session and state under the publication lock.
                    with self.lock:
                        self._was_recording_on_key_down = self.is_recording
                        self._voice_press_session_id = self.current_session_id if self.is_recording else None
                        press_generation = self.current_session_id
                        # An earlier press may still own a queued start; then this
                        # press is a toggle of that intent, not a second start.
                        pending_before = bool(getattr(self, '_voice_start_pending', False))
                        earlier_at_down = getattr(self, '_voice_pending_press', None)
                    # A delayed hold check belongs to this press, not the next one.
                    press_token = object()
                    self._voice_hold_press_token = press_token
                    press = {'cancelled': False, 'session': self._voice_press_session_id,
                             'generation': press_generation, 'pending_before': pending_before,
                             'earlier_press': earlier_at_down, 'tap_age': tap_age,
                             'prior_tap_unresolved': prior_tap_unresolved,
                             'queued_start': False, 'stop_after_start': False}
                    self._voice_lifecycle_press = press

                    # ⚡️ 物理按下的第一毫秒 (0ms) 立即启动录音捕获，绝不丢失开头哪怕一个字！
                    if not self.is_recording:
                        with self.lock:
                            press['queued_start'] = True
                            self._voice_start_pending = True
                            # Keep the first still-pending press as the owner so a
                            # later tap can revoke exactly that start.
                            if not pending_before:
                                self._voice_pending_press = press

                        def _start_from_hotkey():
                            try:
                                result = self.start_recording(press)
                                if result.get("status") == "started":
                                    with self.lock:
                                        deferred = bool(press.get('stop_after_start'))
                                    if deferred:
                                        # 这一次按压在排队期间被撤销：丢弃本会话（不走定稿），
                                        # 只按它自己的会话号停，且不再点亮“录音中”。
                                        cancelled_now = False
                                        with self.typing_lock:
                                            if press['session'] == self.current_session_id:
                                                self._session_cancelled = True
                                                self._invalidate_voiceprint_session()
                                                self._has_uncommitted_marked_text = False
                                                cancelled_now = True
                                        if cancelled_now and hasattr(self, "ime_client") and self.ime_client:
                                            try:
                                                self.ime_client.cancel()
                                            except Exception:
                                                pass
                                        self.stop_recording(expected_session_id=press['session'])
                                        self.safe_eval_js("window.setRecordingState(false);", session=press['session'])
                                    else:
                                        # 单击/双击/长按还没确认前不点亮：单击误触的球不该闪一下。
                                        # 长按在 check_hold 确认时点亮，双击在第二击松开时点亮。
                                        pass
                            finally:
                                with self.lock:
                                    if getattr(self, '_voice_pending_press', None) is press:
                                        self._voice_pending_press = None
                                        self._voice_start_pending = False
                        threading.Thread(target=_start_from_hotkey, daemon=True).start()

                    # 启动 200ms 短按/长按判定：如果 200ms 后依然按住，确立为 Hold-to-Talk 态
                    def check_hold():
                        time.sleep(0.20)
                        if (getattr(self, '_voice_hold_press_token', None) is not press_token
                                or not self.modifier_was_down):
                            return
                        still_down = self.is_voice_modifier_phys_down()
                        if (getattr(self, '_voice_hold_press_token', None) is press_token
                                and self.modifier_was_down and still_down
                                and not self.other_key_pressed_during_modifier):
                            self.is_hold_to_talk = True
                            with self.lock:
                                light_session = press['session']
                            self.safe_eval_js("window.setRecordingState(true);", session=light_session)
                            print(f"[Hotkey] {self.get_voice_key_label()} 确认为长按即按即说模式", flush=True)

                    threading.Thread(target=check_hold, daemon=True).start()

                elif not mod_down and self.modifier_was_down:
                    self._voice_hold_press_token = None
                    self.modifier_was_down = False
                    self._voice_key_held_flag = False
                    now = time.time()
                    press_duration = now - self.modifier_press_start_time
                    press = self._voice_lifecycle_press
                    # 松开只判一次，判成唯一动作（长按定稿 / 双击常开 / 单击挂起 / 组合取消）
                    action = decide_hotkey_release(
                        press_duration,
                        other_key=self.other_key_pressed_during_modifier,
                        is_hold=self.is_hold_to_talk,
                        tap_age=(press or {}).get('tap_age'),
                        was_recording=self._was_recording_on_key_down,
                        unresolved_tap=bool((press or {}).get('prior_tap_unresolved')),
                    )
                    self.is_hold_to_talk = False
                    earlier = press.get('earlier_press') if press else None
                    if action in ('hold_commit', 'free_talk_stop'):
                        with self.lock:
                            press['cancelled'] = True

                        def stop_recording():
                            # 目标在“执行时”解析，但只认这两次按压真正拉起来的会话号：
                            # 自己已发布就用自己，否则用更早那次已发布的。解析不到就退回
                            # None → 不按执行时的当前会话裸停，UI 也只绑到同一个会话号。
                            with self.lock:
                                target = press['session'] or (earlier.get('session') if earlier is not None else None)
                            if target is not None:
                                self.stop_recording(expected_session_id=target)
                            else:
                                self.stop_recording(expected_press=press)
                            # 兜底用“按下那一刻看到的会话号”：它必然不等于后来新开的会话，
                            # 因此这条迟到的界面写不会把关掉别人正在录的指示。
                            self.safe_eval_js("window.setRecordingState(false);",
                                              session=target if target is not None else press['generation'])

                    if action == 'combo_cancel':
                        # 组合快捷键：与单击误触丢弃同语义，绝不进入定稿/上屏/声纹
                        with self.lock:
                            if press is not None:
                                press['cancelled'] = True
                                if not self._was_recording_on_key_down:
                                    press['stop_after_start'] = True
                            if (not self._was_recording_on_key_down
                                    and earlier is not None and earlier.get('session') is None):
                                earlier['cancelled'] = True
                                earlier['stop_after_start'] = True
                        if not self._was_recording_on_key_down:
                            threading.Thread(
                                target=self._discard_voice_session,
                                kwargs={'press': press, 'earlier': earlier, 'reason': '组合键取消'},
                                daemon=True,
                            ).start()
                    elif action == 'hold_commit':
                        # 1. 长按即按即说 -> 松手立刻停止录音并定稿 (即按即停！)
                        print(f"[Hotkey] {self.get_voice_key_label()} 物理松开，即按即停定稿完成！", flush=True)
                        threading.Thread(target=stop_recording, daemon=True).start()
                    elif action == 'free_talk_stop':
                        # 2a. 已经在常开录音 → 单击立刻停
                        print(f"[Hotkey] 检测到短按 {self.get_voice_key_label()} 键，停止常开录音", flush=True)
                        threading.Thread(target=stop_recording, daemon=True).start()
                    elif action == 'double_tap_on':
                        # 2b. 双击 → 自由畅谈常开（录音在首击时已开启，这里只补点亮）
                        print(f"[Hotkey] 检测到双击 {self.get_voice_key_label()} 键，自由畅谈常开", flush=True)
                        self.safe_eval_js("window.setRecordingState(true);", session=press['session'])
                    else:
                        # 2c. 单击第一下：挂起等第二击，窗口内等不到就按误触丢弃这段录音
                        pending_tap = {'time': now, 'press': press, 'superseded': False}
                        with self.lock:
                            self._voice_tap_pending = pending_tap

                        def _tap_timeout(pending=pending_tap, press=press):
                            time.sleep(HOTKEY_TAP_WINDOW)
                            with self.lock:
                                if (getattr(self, '_voice_tap_pending', None) is not pending
                                        or pending.get('superseded')):
                                    return
                                self._voice_tap_pending = None
                            self._discard_tap_session(press)

                        threading.Thread(target=_tap_timeout, daemon=True).start()
            except Exception as e:
                print(f"Flags dispatch error: {type(e).__name__}", flush=True)

        self._dispatch_flags_changed_fn = dispatch_flags_changed

        def on_flags_changed(event):
            try:
                cg_ev = event.CGEvent()
                if Quartz.CGEventGetIntegerValueField(cg_ev, Quartz.kCGEventSourceUserData) == 9999:
                    return
                flags = int(event.modifierFlags())
                kc = int(event.keyCode())
                dispatch_flags_changed(kc, flags)
            except Exception as e:
                pass

        def on_key_down(event):
            try:
                cg_ev = event.CGEvent()
                if Quartz.CGEventGetIntegerValueField(cg_ev, Quartz.kCGEventSourceUserData) == 9999:
                    return

                kc = event.keyCode()
                flags = event.modifierFlags()

                # 1. 中英切换判定 (F7 始终直接触发；或匹配自定义组合键)
                is_lang = False
                if kc == 98:  # F7 键
                    is_lang = True
                elif kc == 14:  # E 键
                    if self.hotkey_lang == "command_e":
                        is_lang = bool(flags & AppKit.NSEventModifierFlagCommand) and not bool(flags & (AppKit.NSEventModifierFlagOption | AppKit.NSEventModifierFlagControl))
                    elif self.hotkey_lang == "control_e":
                        is_lang = bool(flags & AppKit.NSEventModifierFlagControl) and not bool(flags & AppKit.NSEventModifierFlagCommand)
                    elif self.hotkey_lang == "option_e":
                        is_lang = bool(flags & AppKit.NSEventModifierFlagOption) and not bool(flags & (AppKit.NSEventModifierFlagCommand | AppKit.NSEventModifierFlagControl))
                    elif self.hotkey_lang == "cmd_shift_e":
                        is_lang = bool(flags & AppKit.NSEventModifierFlagCommand) and bool(flags & AppKit.NSEventModifierFlagShift)

                if is_lang:
                    self.other_key_pressed_during_modifier = True
                    print(f"[Hotkey] 检测到中英切换快捷键 ({self.hotkey_lang})，瞬间切换中英文模式", flush=True)
                    threading.Thread(target=self.toggle_language, daemon=True).start()
                    return

                # 2. 撤回上句判定
                is_undo = False
                if kc == 6:  # Z 键
                    if self.hotkey_undo == "control_z":
                        is_undo = bool(flags & AppKit.NSEventModifierFlagControl) and not bool(flags & AppKit.NSEventModifierFlagCommand)
                    elif self.hotkey_undo == "option_z":
                        is_undo = bool(flags & AppKit.NSEventModifierFlagOption) and not bool(flags & (AppKit.NSEventModifierFlagCommand | AppKit.NSEventModifierFlagControl))
                    elif self.hotkey_undo == "cmd_shift_z":
                        is_undo = bool(flags & AppKit.NSEventModifierFlagCommand) and bool(flags & AppKit.NSEventModifierFlagShift)

                if is_undo:
                    self.other_key_pressed_during_modifier = True
                    print(f"[Hotkey] 检测到撤回快捷键 ({self.hotkey_undo})，撤回上一句语音输入", flush=True)
                    threading.Thread(target=self.undo_last_sentence, daemon=True).start()
                    return

                # 监听 Backspace (keyCode == 51) 实现智能自动成长改词
                if kc == 51:
                    now_t = time.time()
                    if self.last_committed_seg and (now_t - self.last_committed_time) < 8.0:
                        self.backspace_count_after_commit += 1
                        # 启动自学习判定延时器（在用户退格并键入新字停顿 1.5 秒后自动萃取新旧替换词）
                        self._schedule_learning_analyzer()

                if self.modifier_was_down and not self.is_hold_to_talk:
                    self.other_key_pressed_during_modifier = True

                if kc == 97:  # F6 键
                    print("[Hotkey] 检测到 F6 键，切换动效皮肤", flush=True)
                    threading.Thread(target=self.toggle_skin, daemon=True).start()
                elif kc == 53:  # Esc 键强制退出录音态；在锁内取会话，取不到就不派发
                    with self.lock:
                        _esc_session = self.current_session_id if self.is_recording else None
                    if _esc_session is not None:
                        print("[Hotkey] 检测到 Esc 键，退出语音录音状态", flush=True)
                        threading.Thread(target=self.toggle_recording, args=('stop', _esc_session), daemon=True).start()
            except Exception:
                pass

        def local_flags_changed(event):
            on_flags_changed(event)
            return event

        def local_mouse_handler(event):
            try:
                if self.cocoa_win is None or event.window() != self.cocoa_win:
                    return event
                etype = event.type()
                if (etype in (AppKit.NSEventTypeLeftMouseDown, AppKit.NSEventTypeRightMouseDown)
                        and not self._orb_contains_local_point(event.locationInWindow())):
                    return event
                if etype == AppKit.NSEventTypeRightMouseDown:
                    self._is_mouse_down = False
                    if self._single_click_timer is not None:
                        try:
                            self._single_click_timer.cancel()
                        except Exception:
                            pass
                        self._single_click_timer = None
                    print("[Mouse] ⚡️右键点击悬浮球，打开设置窗口", flush=True)
                    try:
                        self.open_settings_window()
                    except Exception:
                        print("[Menu] 右键打开设置窗口失败: [详情已隐藏]", flush=True)
                elif etype == AppKit.NSEventTypeLeftMouseDown:
                    if self.cocoa_win is not None:
                        self._is_mouse_down = True
                        self._has_dragged = False
                        self._drag_mouse_start = AppKit.NSEvent.mouseLocation()
                        self._drag_win_start = self.cocoa_win.frame().origin
                elif etype == AppKit.NSEventTypeLeftMouseDragged:
                    if self._is_mouse_down and self.cocoa_win is not None and self._drag_mouse_start is not None:
                        curr = AppKit.NSEvent.mouseLocation()
                        dx = curr.x - self._drag_mouse_start.x
                        dy = curr.y - self._drag_mouse_start.y
                        if (dx * dx + dy * dy) > 16.0:
                            self._has_dragged = True
                        if self._has_dragged:
                            if self._single_click_timer is not None:
                                try:
                                    self._single_click_timer.cancel()
                                except Exception:
                                    pass
                                self._single_click_timer = None
                            new_pt = AppKit.NSMakePoint(
                                self._drag_win_start.x + dx, self._drag_win_start.y + dy
                            )
                            self.cocoa_win.setFrameOrigin_(new_pt)
                elif etype == AppKit.NSEventTypeLeftMouseUp:
                    if self._is_mouse_down:
                        was_dragged = self._has_dragged
                        self._is_mouse_down = False
                        self._has_dragged = False
                        if was_dragged:
                            self.save_current_orb_position()
                        else:
                            if not self._orb_contains_local_point(event.locationInWindow()):
                                return event
                            click_count = event.clickCount()
                            if click_count >= 2:
                                # ⚡️ 双击悬浮球：瞬间切换中英文模式 (中 ⇄ EN)
                                if self._single_click_timer is not None:
                                    try:
                                        self._single_click_timer.cancel()
                                    except Exception:
                                        pass
                                    self._single_click_timer = None
                                print("[Mouse] ⚡️双击灵动悬浮球，瞬间切换中英文模式 (中 ⇄ EN)", flush=True)
                                threading.Thread(target=self.toggle_language, daemon=True).start()
                            else:
                                # 单击防抖调度：等待 0.22 秒，若无连续第二次点击则执行录音切换；若双击则立刻取消，杜绝误开麦
                                if self._single_click_timer is not None:
                                    try:
                                        self._single_click_timer.cancel()
                                    except Exception:
                                        pass
                                def _do_single():
                                    print("[Mouse] 轻点灵动悬浮球，切换语音状态", flush=True)
                                    target_app = getattr(self, "last_target_app", None)
                                    if target_app:
                                        try:
                                            target_app.activateWithOptions_(AppKit.NSApplicationActivateIgnoringOtherApps)
                                        except Exception:
                                            pass
                                    self.toggle_recording()
                                self._single_click_timer = threading.Timer(0.22, _do_single)
                                self._single_click_timer.daemon = True
                                self._single_click_timer.start()
                        # 拖拽挪动悬浮球仅更新其在屏幕上的位置，绝不触发焦点转移或跨虚拟桌面(Spaces)切屏

            except Exception as e:
                print(f"Mouse monitor error: [详情已隐藏]", flush=True)
            return event

        # 2. 原生底层 Quartz CGEventTap 监听全局按键 (快捷键 / F7 / F8 / Esc / Backspace)
        # 比 NSEvent.addGlobalMonitor 更底层、不受前台应用沙盒与 Cocoa 键盘焦点拦截限制
        def quartz_key_tap_callback(proxy, event_type, event, refcon):
            try:
                if event_type in (Quartz.kCGEventTapDisabledByTimeout, Quartz.kCGEventTapDisabledByUserInput):
                    if getattr(self, "_quartz_tap", None):
                        Quartz.CGEventTapEnable(self._quartz_tap, True)
                    return event
                if Quartz.CGEventGetIntegerValueField(event, Quartz.kCGEventSourceUserData) == 9999:
                    return event

                kc = Quartz.CGEventGetIntegerValueField(event, Quartz.kCGKeyboardEventKeycode)
                flags = Quartz.CGEventGetFlags(event)

                # 0. 处于按键录制模式时：优先拦截普通按键与修饰键（含组合键）
                if getattr(self, "recording_key_bind_mode", False):
                    if event_type == Quartz.kCGEventKeyDown:
                        if self.record_key_event(kc, flags, is_key_down=True):
                            return None  # 吞掉事件，防止按键输入到目标窗口
                    elif event_type == Quartz.kCGEventFlagsChanged:
                        self.record_key_event(kc, flags, is_key_down=False)
                        return None
                    else:
                        return event

                # 0.05 自定义组合键语音（⌃/⌥/⌘/⇧ + 主键）：按下开录，按住≥200ms 松开定稿，短按常开
                combo_mods = list(getattr(self, "custom_voice_mods", []) or [])
                is_combo_key = (
                    bool(combo_mods)
                    and self.hotkey_voice == "custom"
                    and getattr(self, "custom_voice_keycode", None) is not None
                    and kc == self.custom_voice_keycode
                )
                if is_combo_key and event_type == Quartz.kCGEventKeyUp:
                    # 主键抬起就结束本次按压，不管修饰键是否还按着（先松 ⌃ 也照样收尾）。
                    press = getattr(self, "_combo_press", None)
                    self._combo_press = None
                    if press is not None:
                        held = time.time() - press["t"]
                        if press.get("was_recording") and press.get("session") is not None:
                            threading.Thread(target=self.stop_recording,
                                             kwargs={"expected_session_id": press["session"]}, daemon=True).start()
                            self.safe_eval_js("window.setRecordingState(false);", session=press["session"])
                        elif held >= HOTKEY_HOLD_SECONDS:
                            # 按住说话：音频在按下那一刻已开始录，松手定稿。
                            def _stop_combo(p=press):
                                with self.lock:
                                    if self.is_recording:
                                        sid = self.current_session_id
                                    else:
                                        p["stop_after_start"] = True
                                        return
                                self.stop_recording(expected_session_id=sid)
                                self.safe_eval_js("window.setRecordingState(false);", session=sid)
                            threading.Thread(target=_stop_combo, daemon=True).start()
                        # 短按且原本没在录：保持常开，下一次短按结束
                    self.other_key_pressed_during_modifier = True
                    return None

                if (is_combo_key and event_type == Quartz.kCGEventKeyDown
                        and combo_flags_match(flags, combo_mods)):
                    if getattr(self, "_combo_press", None) is None:
                        with self.lock:
                            press = {"t": time.time(), "was_recording": self.is_recording,
                                     "session": self.current_session_id if self.is_recording else None,
                                     "stop_after_start": False, "cancelled": False}
                        self._combo_press = press
                        self._combo_last_fire = press["t"]
                        if not press["was_recording"]:
                            def _start_from_combo(p=press):
                                res = self.start_recording()
                                if res.get("status") != "started":
                                    return
                                with self.lock:
                                    sid = self.current_session_id
                                    deferred = bool(p.get("stop_after_start"))
                                    cancelled = bool(p.get("cancelled"))
                                if deferred:
                                    if cancelled:
                                        with self.typing_lock:
                                            if sid == self.current_session_id:
                                                self._session_cancelled = True
                                                self._invalidate_voiceprint_session()
                                    self.stop_recording(expected_session_id=sid)
                                    self.safe_eval_js("window.setRecordingState(false);", session=sid)
                                else:
                                    self.safe_eval_js("window.setRecordingState(true);", session=sid)
                            threading.Thread(target=_start_from_combo, daemon=True).start()
                    self.other_key_pressed_during_modifier = True
                    return None  # 组合键不落到目标窗口

                # 0.06 组合键按住期间又按了别的键：判定为用户要打系统快捷键，取消这次录音且不上屏
                if (
                    combo_mods and getattr(self, "_combo_press", None) is not None
                    and event_type == Quartz.kCGEventKeyDown and kc != self.custom_voice_keycode
                ):
                    press = self._combo_press
                    self._combo_press = None
                    if not press.get("was_recording"):
                        with self.lock:
                            press["cancelled"] = True
                            press["stop_after_start"] = True
                        if self.is_recording:
                            def _cancel_combo(p=press):
                                with self.lock:
                                    if self.is_recording:
                                        sid = self.current_session_id
                                    else:
                                        return
                                with self.typing_lock:
                                    if sid == self.current_session_id:
                                        self._session_cancelled = True
                                        self._invalidate_voiceprint_session()
                                self.stop_recording(expected_session_id=sid)
                                self.safe_eval_js("window.setRecordingState(false);", session=sid)
                            threading.Thread(target=_cancel_combo, daemon=True).start()

                # 抬起事件只服务上面组合键的收尾；其余按键抬起原样放行，避免同一分支跑两遍
                if event_type == Quartz.kCGEventKeyUp:
                    return event

                # 0.15 底层直接分发修饰键事件，确保在任何沙盒/合盖/外接键盘状态下均 100% 触发语音
                if event_type == Quartz.kCGEventFlagsChanged:
                    dispatch_flags_changed(kc, flags)
                    # 修饰键变化不是普通字符组合键；原样放行，不走后续 keyDown 判定。
                    return event

                # 0.2 自定义非修饰键语音输入判定 (如设置了 \ 或 F8)
                if (
                    self.hotkey_voice == "custom"
                    and not getattr(self, "custom_voice_mods", [])
                    and not getattr(self, "custom_voice_is_modifier", True)
                    and getattr(self, "custom_voice_keycode", None) is not None
                    and kc == self.custom_voice_keycode
                ):
                    if event_type == Quartz.kCGEventKeyDown:
                        print(f"[Hotkey] ⚡️自定义按键 ({self.custom_voice_keyname}) 触发语音切换", flush=True)
                        claim = object()
                        with self.lock:
                            _tap_intent = 'stop' if self.is_recording else 'start'
                            _tap_session = self.current_session_id
                        threading.Thread(target=self.toggle_recording,
                                         args=(_tap_intent, _tap_session, claim), daemon=True).start()
                        return None

                # 1. 中英切换快捷键判定 (F7 键单按瞬切直达，同时兼容所选组合键)
                is_lang = False
                if kc == 98:  # F7 键
                    is_lang = True
                elif kc == 14:  # E 键
                    if self.hotkey_lang == "command_e":
                        is_lang = bool(flags & Quartz.kCGEventFlagMaskCommand) and not bool(flags & (Quartz.kCGEventFlagMaskAlternate | Quartz.kCGEventFlagMaskControl))
                    elif self.hotkey_lang == "control_e":
                        is_lang = bool(flags & Quartz.kCGEventFlagMaskControl) and not bool(flags & Quartz.kCGEventFlagMaskCommand)
                    elif self.hotkey_lang == "option_e":
                        is_lang = bool(flags & Quartz.kCGEventFlagMaskAlternate) and not bool(flags & (Quartz.kCGEventFlagMaskCommand | Quartz.kCGEventFlagMaskControl))
                    elif self.hotkey_lang == "cmd_shift_e":
                        is_lang = bool(flags & Quartz.kCGEventFlagMaskCommand) and bool(flags & Quartz.kCGEventFlagMaskShift)

                if is_lang:
                    self.other_key_pressed_during_modifier = True
                    print(f"[Hotkey] ⚡️底层 Tap 捕获中英瞬切快捷键 ({self.hotkey_lang})，瞬间切换中英文模式", flush=True)
                    threading.Thread(target=self.toggle_language, daemon=True).start()
                    return None  # 吞掉事件，防止目标软件误输入字符

                # 2. 撤回上句快捷键判定
                is_undo = False
                if kc == 6:  # Z 键
                    if self.hotkey_undo == "control_z":
                        is_undo = bool(flags & Quartz.kCGEventFlagMaskControl) and not bool(flags & Quartz.kCGEventFlagMaskCommand)
                    elif self.hotkey_undo == "option_z":
                        is_undo = bool(flags & Quartz.kCGEventFlagMaskAlternate) and not bool(flags & (Quartz.kCGEventFlagMaskCommand | Quartz.kCGEventFlagMaskControl))
                    elif self.hotkey_undo == "cmd_shift_z":
                        is_undo = bool(flags & Quartz.kCGEventFlagMaskCommand) and bool(flags & Quartz.kCGEventFlagMaskShift)

                if is_undo:
                    self.other_key_pressed_during_modifier = True
                    print(f"[Hotkey] ⚡️底层 Tap 捕获撤回快捷键 ({self.hotkey_undo})，撤回上一句语音输入", flush=True)
                    threading.Thread(target=self.undo_last_sentence, daemon=True).start()
                    return None  # 吞掉事件，防止触发软件默认的撤销冲突

                # 确认弹窗处理完前，吞掉重复删除，防止按键连发穿透。
                if (event_type == Quartz.kCGEventKeyDown and kc in (51, 117)
                        and getattr(self, "_confirm_delete_dialog_open", False)):
                    return None

                # 2.5 零副作用全选保护（100% 保留 Cmd+A 全选高亮供 Cmd+C 复制 + 冻结语音覆写 + 仅拦截全选后 Delete/Backspace 弹窗确认）
                if event_type == Quartz.kCGEventKeyDown:
                    now_t = time.time()
                    is_cmd = bool(flags & Quartz.kCGEventFlagMaskCommand)

                    if kc == 0 and is_cmd:  # 用户按下 Cmd+A 全选
                        # 无论是否属于灵动，都不再让迟到语音覆写用户全选。
                        self._seg_frozen_by_cmd_a = True
                        getattr(self, '_debug_hermes', lambda *a, **k: None)(
                            getattr(self, 'current_session_id', None), 'typing', 'cmd_a_freeze', frozen=True)
                        context = self._voice_delete_context()
                        if context is None and 0 <= now_t - getattr(self, '_cmd_a_selected_time', 0.0) < 15.0:
                            previous = getattr(self, '_cmd_a_voice_context', None)
                            if previous is not None:
                                context = self._voice_delete_context(previous=previous)
                        self._cmd_a_voice_context = context
                        self._cmd_a_selected_time = now_t if context is not None else 0.0
                        self.typed_in_seg = ""
                        self.last_committed_seg = ""
                        if context is not None:
                            print("[SafetyGuard] 已冻结灵动覆写，并限定本次灵动选区删除保护", flush=True)
                        return event  # 普通编辑/其他输入工具的原生 Cmd+A 始终放行。

                    if kc in (51, 117):  # Backspace (51) 或 Forward Delete (117)
                        selected_at = getattr(self, '_cmd_a_selected_time', 0.0)
                        previous = getattr(self, '_cmd_a_voice_context', None)
                        context = None
                        if selected_at > 0 and 0 <= now_t - selected_at < 15.0 and previous is not None:
                            context = self._voice_delete_context(previous=previous)
                        self._cmd_a_selected_time = 0.0
                        self._cmd_a_voice_context = None
                        if context is not None:
                            print("[SafetyGuard] 已核对灵动原目标与选区，拦截本次全选删除", flush=True)
                            if self._prompt_confirm_cmd_a_delete(kc, voice_context=context) is not False:
                                return None
                        # 没有灵动归属/目标已变/保护过期：只放行这颗用户原键，不补发。

                    elif not is_cmd or kc in (123, 124, 125, 126, 53):
                        self._cmd_a_selected_time = 0.0
                        self._cmd_a_voice_context = None

                # 监听 Backspace (keyCode == 51) 实现智能自动成长改词
                if kc == 51 and event_type == Quartz.kCGEventKeyDown:
                    now_t = time.time()
                    if self.last_committed_seg and (now_t - self.last_committed_time) < 8.0:
                        self.backspace_count_after_commit += 1
                        self._schedule_learning_analyzer()

                if self.modifier_was_down and not self.is_hold_to_talk:
                    self.other_key_pressed_during_modifier = True

                if kc == 97:  # F6 键
                    print("[Hotkey] ⚡️底层 Tap 捕获 F6 键，切换动效皮肤", flush=True)
                    threading.Thread(target=self.toggle_skin, daemon=True).start()
                    return None
                elif kc == 53:  # Esc 键强制退出录音态；在锁内取会话，取不到就不派发
                    with self.lock:
                        _esc_session = self.current_session_id if self.is_recording else None
                    if _esc_session is not None:
                        print("[Hotkey] ⚡️底层 Tap 捕获 Esc 键，退出语音录音状态", flush=True)
                        threading.Thread(target=self.toggle_recording, args=('stop', _esc_session), daemon=True).start()
                        return None
            except Exception as err:
                print(f"[QuartzTap] 异常: [详情已隐藏]", flush=True)
            return event

        try:
            # 仅当用户已授予辅助功能权限时才挂载 CGEventTap，杜绝未授权时触发 macOS“输入监控/辅助功能”系统弹窗
            if self.platform_injector and self.platform_injector.is_available():
                tap_mask = ((1 << Quartz.kCGEventKeyDown) | (1 << Quartz.kCGEventKeyUp)
                            | (1 << Quartz.kCGEventFlagsChanged))
                self._quartz_tap = Quartz.CGEventTapCreate(
                    Quartz.kCGSessionEventTap,
                    Quartz.kCGHeadInsertEventTap,
                    Quartz.kCGEventTapOptionDefault,
                    tap_mask,
                    quartz_key_tap_callback,
                    None,
                )
                if self._quartz_tap:
                    src = Quartz.CFMachPortCreateRunLoopSource(None, self._quartz_tap, 0)
                    loop = Quartz.CFRunLoopGetCurrent()
                    Quartz.CFRunLoopAddSource(loop, src, Quartz.kCFRunLoopCommonModes)
                    Quartz.CGEventTapEnable(self._quartz_tap, True)
                    print("[ASRDesktopEngine] ⚡️底层 Quartz CGEventTap 键盘监听器装载成功", flush=True)
            else:
                self._quartz_tap = None
                print("[ASRDesktopEngine] ⚡️ 零权限原生模式已启用 (Swift IMKInputController + NSEvent 直通)", flush=True)
        except Exception as e:
            print(f"[ASRDesktopEngine] ⚠️ CGEventTap 初始化异常: [详情已隐藏]", flush=True)

        for attr in ("_global_flag_monitor", "_global_key_monitor", "_local_flag_monitor", "_local_mouse_monitor"):
            old_mon = getattr(self, attr, None)
            if old_mon is not None:
                try:
                    AppKit.NSEvent.removeMonitor_(old_mon)
                except Exception:
                    pass
                setattr(self, attr, None)

        self._global_flag_monitor = AppKit.NSEvent.addGlobalMonitorForEventsMatchingMask_handler_(
            AppKit.NSEventMaskFlagsChanged, on_flags_changed
        )
        self._global_key_monitor = AppKit.NSEvent.addGlobalMonitorForEventsMatchingMask_handler_(
            AppKit.NSEventMaskKeyDown, on_key_down
        )
        self._local_flag_monitor = AppKit.NSEvent.addLocalMonitorForEventsMatchingMask_handler_(
            AppKit.NSEventMaskFlagsChanged, local_flags_changed
        )
        mouse_mask = (
            AppKit.NSEventMaskLeftMouseDown
            | AppKit.NSEventMaskLeftMouseDragged
            | AppKit.NSEventMaskLeftMouseUp
            | AppKit.NSEventMaskRightMouseDown
        )
        self._local_mouse_monitor = AppKit.NSEvent.addLocalMonitorForEventsMatchingMask_handler_(
            mouse_mask, local_mouse_handler
        )
        print(
            f"[ASRDesktopEngine] 双击 {self.get_voice_key_label()} 开关 | {self.get_lang_key_label()} 瞬切中英 (或F7) | {self.get_undo_key_label()} 撤回上句 | 右键球体瞬切中英 已就绪",
            flush=True,
        )

        # 通道 B（权限自愈重连）：若启动时未获辅助功能权限导致 _quartz_tap 为空，后台每 2 秒静默轮询 AXIsProcessTrusted()；
        # 一旦用户在系统设置中点完“允许”，无需重启输入法即可在主线程自动挂载 Quartz CGEventTap！
        if not getattr(self, "_quartz_tap", None) and not getattr(self, "_tap_healer_started", False):
            self._tap_healer_started = True
            def _heal_quartz_tap_loop():
                from PyObjCTools import AppHelper
                while getattr(self, "tracking_running", True) and not getattr(self, "_quartz_tap", None):
                    time.sleep(2.0)
                    try:
                        if self.platform_injector and self.platform_injector.is_available():
                            print("[ASRDesktopEngine] 🔄 检测到辅助功能权限已授予，正在自动挂载 Quartz CGEventTap...", flush=True)
                            AppHelper.callAfter(self.register_cocoa_monitors_on_main_thread)
                            break
                    except Exception:
                        pass
                self._tap_healer_started = False
            threading.Thread(target=_heal_quartz_tap_loop, daemon=True).start()

    def _invalidate_voiceprint_session(self):
        """使当前声纹会话失效（调用方已持有 typing_lock 或确认处于取消路径）。"""
        _vp = getattr(self, '_voiceprint_session', None)
        if _vp is not None:
            try:
                with _vp.controller.lock:
                    _vp.invalid = True
            except Exception:
                pass

    def _discard_voice_session(self, press, earlier=None, reason="单击未等到第二击"):
        """取消/丢弃一次尚未确认的按压录音（单击误触或组合键取消）。

        不送声纹、不上屏、不写历史；若启动线程仍在排队（target is None），
        则标记 cancelled + stop_after_start，交由启动线程发布后立刻自毁。
        """
        if press is None:
            return False
        try:
            with self.lock:
                target = press.get('session')
                if target is None and earlier is not None:
                    target = earlier.get('session')
                if target is None:
                    press['cancelled'] = True
                    press['stop_after_start'] = True
                    if earlier is not None and earlier.get('session') is None:
                        earlier['cancelled'] = True
                        earlier['stop_after_start'] = True
            if target is None:
                print(f"[Hotkey] {reason}，撤销这段尚未开始的录音", flush=True)
                return False
            with self._start_lock:
                with self.typing_lock:
                    if target != self.current_session_id or not self.is_recording:
                        print(f"[Hotkey] {reason}，会话 #{target} 已结束，无需丢弃", flush=True)
                        return False
                    self._session_cancelled = True
                    self._invalidate_voiceprint_session()
                    self._has_uncommitted_marked_text = False
                    self._current_marked_draft = ""
            if hasattr(self, "ime_client") and self.ime_client:
                try:
                    self.ime_client.cancel()
                except Exception:
                    pass
            print(f"[Hotkey] {reason}，丢弃会话 #{target}（不上屏、不送声纹）", flush=True)
            self.stop_recording(expected_session_id=target)
            self.safe_eval_js("window.setRecordingState(false);", session=target)
            return True
        except Exception:
            print(f"[Hotkey] {reason}丢弃会话异常", flush=True)
            return False

    def _discard_tap_session(self, press):
        """单击第一下在双击窗口内没等到第二击：这段录音按误触丢弃。"""
        return self._discard_voice_session(press, reason="单击未等到第二击")

    def toggle_recording(self, intent=None, session_at_receipt=None, claim=None):
        """启动/停止录音；可绑定“受理那一刻”的方向、会话与本次受理凭据。

        按键回调把动作排到线程里时，执行时刻可能已有别的入口开/停过录音。
        此时按执行时的状态重新判断方向，会让一个旧请求去关闭它没见过的新会话；
        因此排队入口必须传入受理时看到的 intent 与 session，其余调用保持默认。
        """
        with self._toggle_lock:
            if intent is None:
                intent = 'stop' if self.is_recording else 'start'
                session_at_receipt = self.current_session_id
            if intent == 'stop':
                if not self.is_recording or session_at_receipt is None:
                    return
                if session_at_receipt != self.current_session_id:
                    # 受理时的会话已经结束，这一个请求不再指向任何录音。
                    return
                self.stop_recording(expected_session_id=session_at_receipt)
                self.safe_eval_js("window.setRecordingState(false);", session=session_at_receipt)
                return
            if self.is_recording:
                # 受理时还没录音、执行时已经有会话：只有“同一个键上一次排队启动刚落地”
                # 时，这一下才等于“再按一次＝停”；别的入口开的会话一律不碰。
                with self.lock:
                    last = getattr(self, '_last_toggle_start', None)
                    current = self.current_session_id
                if claim is not None and last is not None and last[0] is not claim and last[1] == current:
                    self.stop_recording(expected_session_id=current)
                    self.safe_eval_js("window.setRecordingState(false);", session=current)
                return
            res = self.start_recording()
            if res.get("status") == "started":
                if claim is not None:
                    with self.lock:
                        self._last_toggle_start = (claim, self.current_session_id)
                self.safe_eval_js("window.setRecordingState(true);", session=self.current_session_id)

    def get_device_acoustic_profile(self, dev_id=None) -> dict:
        """
        按 macOS CoreAudio 报告的真实连接方式（内置/蓝牙/USB等）选择声学参数，不靠猜设备名：
        1. 'builtin': 内置麦克风（开启远场人声聚焦，尾音 150ms）
        2. 'bluetooth': 蓝牙耳机（自带降噪，低增益防放大底噪，尾音 260ms 吸收无线延迟）
        3. 'wired': 有线/USB/3.5mm 麦克风（高增益 + 高频预加重补偿清辅音）
        """
        try:
            if dev_id is None:
                dev_id = getattr(self, "active_capture_device_id", None)
            if dev_id is None:
                dev_id = self.selected_device_id
            dinfo = sd.query_devices(dev_id) if dev_id is not None else sd.query_devices(kind='input')
            dname = dinfo["name"] if dinfo else ""
        except Exception:
            dname = ""

        dev_type = _device_transport_type(dname)
        if dev_type == "builtin":
            return {
                "type": "builtin",
                "label": "内置麦克风",
                "tail_buffer_s": 0.16,
                "running_gain_init": 2.0,
                "max_boost_gain": 4.5,
                "target_rms": 0.080,
                "max_sv_boost": 4.5,
                "pre_emphasis": 0.0,
                "noise_isolation_enabled": True,
                "vad_min_rms": 0.0003,
                "vad_min_amp": 0.0020,
            }
        if dev_type == "bluetooth":
            return {
                "type": "bluetooth",
                "label": "蓝牙耳机",
                "tail_buffer_s": 0.28,
                "running_gain_init": 3.0,
                "max_boost_gain": 12.0,
                "target_rms": 0.088,
                "max_sv_boost": 12.0,
                "pre_emphasis": 0.0,
                "noise_isolation_enabled": True,
                "vad_min_rms": 0.0002,
                "vad_min_amp": 0.0015,
            }
        return {
            "type": "wired",
            "label": "有线/USB麦克风",
            "tail_buffer_s": 0.16,
            "running_gain_init": 3.5,
            "max_boost_gain": 18.0,
            "target_rms": 0.095,
            "max_sv_boost": 32.0,
            "pre_emphasis": 0.45,
            "noise_isolation_enabled": False,
            "vad_min_rms": 0.00012,
            "vad_min_amp": 0.0006,
        }

    def get_preferred_device(self):
        """通用智能音频输入设备决策（完全基于 macOS 硬件传输协议，零品牌硬编码）：
        1. 优先使用已连接的任意蓝牙耳机/麦克风（CoreAudio transport == 'bluetooth'）
        2. 其次使用外接有线/USB 麦克风（CoreAudio transport == 'wired'）
        3. 自动排除 iPhone 连续互通/虚拟声卡（CoreAudio transport in 'virt', 'ccwd', 'ccwl'）
        4. 兜底平滑回退至 MacBook 内置麦克风（CoreAudio transport == 'builtin'）

        调用约束：目前只由采集线程调用，与 sd._terminate() 同线程；菜单线程若调用
        必须先持有 self._device_api_lock，否则会与库重建重叠。
        """
        try:
            dev_list = sd.query_devices()
            blacklist_names = ["virtual", "oray", "iphone", "连续互通", "continuity"]
            name_counts = {}
            for d in dev_list:
                if d['max_input_channels'] > 0:
                    name_counts[d['name']] = name_counts.get(d['name'], 0) + 1

            candidates = []
            for idx, d in enumerate(dev_list):
                if d["max_input_channels"] > 0:
                    dname = d["name"]
                    if name_counts[dname] != 1 or any(bad in dname.lower() for bad in blacklist_names):
                        continue
                    k = _device_transport_type(dname)
                    if k != "virtual":
                        candidates.append((idx, dname, k))

            # 🎯 优先 1：检查当前 macOS 硬件级系统默认输入设备 (CoreAudio default input)
            sys_def_name = _get_coreaudio_default_input_name()
            if (sys_def_name and name_counts.get(sys_def_name) == 1
                    and not any(bad in sys_def_name.lower() for bad in blacklist_names)):
                for idx, d in enumerate(dev_list):
                    if d["max_input_channels"] > 0 and d["name"] == sys_def_name:
                        is_bt = _device_transport_type(sys_def_name) == "bluetooth"
                        if not (is_bt and getattr(self, "split_bt_audio", False)):
                            return idx

            # 🎯【声波传输专项 · 输入输出分离架构 (ToothFairy / CrystalClear 标杆)】
            # 当用户连接蓝牙耳机时，音频输出保持蓝牙耳机（高清立体声放音），
            # 录音输入优先锁定外接 USB 麦克风或 MacBook 内置 48kHz 影棚级阵列麦克风，
            # 彻底规避 macOS 将蓝牙耳机强切为 16kHz HFP 电话通话单声道协议！
            if getattr(self, "split_bt_audio", True):
                has_bluetooth = any(k == "bluetooth" for _, _, k in candidates)
                has_builtin = any(k == "builtin" for _, _, k in candidates)
                has_wired = any(k == "wired" for _, _, k in candidates)
                if has_bluetooth:
                    if has_wired:
                        for idx, dname, k in candidates:
                            if k == "wired":
                                return idx
                    if has_builtin:
                        for idx, dname, k in candidates:
                            if k == "builtin":
                                return idx

            # 优先级 1：任意蓝牙音频设备 (CoreAudio transport == 'bluetooth')
            for idx, dname, k in candidates:
                if k == "bluetooth":
                    return idx

            # 优先级 2：任意有线/USB 外接设备 (CoreAudio transport == 'wired')
            for idx, dname, k in candidates:
                if k == "wired":
                    return idx

            # 优先级 3：检查当前系统默认输入是否可用且不是虚拟设备
            default_in = sd.default.device[0]
            if default_in is not None and 0 <= default_in < len(dev_list):
                if dev_list[default_in]["max_input_channels"] > 0:
                    dname = dev_list[default_in]["name"]
                    if name_counts[dname] == 1 and not any(bad in dname.lower() for bad in blacklist_names):
                        return default_in

            # 优先级 4：兜底 MacBook 内置麦克风
            for idx, dname, k in candidates:
                if k == "builtin":
                    return idx

            if candidates:
                return candidates[0][0]
        except Exception:
            pass
        return None

    def _quartz_send_backspaces(self, count: int):
        if count <= 0:
            return
        # 🛡️ 商业级安全熔断锁：单次退格硬上限提升至 2000 字符（支持 100~2000 字长段落流式草稿完整退格替换，绝不截断残留无标点草稿）
        if count > 2000:
            print(f"[SafetyLock] ⚠️ 触发安全熔断锁：单次请求退格 {count} 字符超限，强制截断为 2000 字符！", flush=True)
            count = 2000
        src = self.event_source if hasattr(self, "event_source") and self.event_source else Quartz.CGEventSourceCreate(Quartz.kCGEventSourceStateHIDSystemState)
        is_large_burst = count > 25
        for i in range(count):
            ev_down = Quartz.CGEventCreateKeyboardEvent(src, 51, True)
            Quartz.CGEventSetFlags(ev_down, 0)
            Quartz.CGEventSetIntegerValueField(ev_down, Quartz.kCGEventSourceUserData, 9999)
            Quartz.CGEventPost(Quartz.kCGHIDEventTap, ev_down)

            ev_up = Quartz.CGEventCreateKeyboardEvent(src, 51, False)
            Quartz.CGEventSetFlags(ev_up, 0)
            Quartz.CGEventSetIntegerValueField(ev_up, Quartz.kCGEventSourceUserData, 9999)
            Quartz.CGEventPost(Quartz.kCGHIDEventTap, ev_up)
            # 长段落 (>25字) 退格时每键留出 1.2ms 帧缓冲，杜绝 Electron/WebKit 丢弃退格事件导致旧无标点文字残留
            if is_large_burst:
                time.sleep(0.0012)
            elif i % 3 == 2:
                time.sleep(0.001)

    def _quartz_send_unicode(self, text: str):
        voiceprint = getattr(self, '_voiceprint_session', None)
        if voiceprint is not None and not voiceprint.allows_write(self.current_session_id):
            raise RuntimeError('Voiceprint authorization expired')
        if not text:
            return
        src = self.event_source if hasattr(self, "event_source") and self.event_source else Quartz.CGEventSourceCreate(Quartz.kCGEventSourceStateHIDSystemState)

        # 🛡️ 硬件级多行原生上屏：拆分行文本与硬件级 Shift + Return（Keycode 36）
        # 100% 保持在 Quartz HID 事件流，绝不调用剪贴板 Cmd+V，彻底根除跨行打字吞字、丢字与误发消息！
        lines = text.split("\n")
        for idx, line in enumerate(lines):
            if line:
                chunk_size = 32
                for i in range(0, len(line), chunk_size):
                    sub = line[i : i + chunk_size]
                    ev_down = Quartz.CGEventCreateKeyboardEvent(src, 0, True)
                    Quartz.CGEventSetFlags(ev_down, 0)
                    Quartz.CGEventSetIntegerValueField(ev_down, Quartz.kCGEventSourceUserData, 9999)
                    Quartz.CGEventKeyboardSetUnicodeString(ev_down, len(sub), sub)
                    Quartz.CGEventPost(Quartz.kCGHIDEventTap, ev_down)

                    ev_up = Quartz.CGEventCreateKeyboardEvent(src, 0, False)
                    Quartz.CGEventSetFlags(ev_up, 0)
                    Quartz.CGEventSetIntegerValueField(ev_up, Quartz.kCGEventSourceUserData, 9999)
                    Quartz.CGEventKeyboardSetUnicodeString(ev_up, len(sub), sub)
                    Quartz.CGEventPost(Quartz.kCGHIDEventTap, ev_up)
                    if len(line) > chunk_size:
                        time.sleep(0.0015)

            if idx < len(lines) - 1:
                # 硬件级纯换行（Shift + Return，防在微信/ChatGPT/对话框中误触直接发送消息）
                time.sleep(0.002)
                ev_down = Quartz.CGEventCreateKeyboardEvent(src, 36, True)
                Quartz.CGEventSetFlags(ev_down, Quartz.kCGEventFlagMaskShift)
                Quartz.CGEventSetIntegerValueField(ev_down, Quartz.kCGEventSourceUserData, 9999)
                Quartz.CGEventPost(Quartz.kCGHIDEventTap, ev_down)

                time.sleep(0.001)
                ev_up = Quartz.CGEventCreateKeyboardEvent(src, 36, False)
                Quartz.CGEventSetFlags(ev_up, Quartz.kCGEventFlagMaskShift)
                Quartz.CGEventSetIntegerValueField(ev_up, Quartz.kCGEventSourceUserData, 9999)
                Quartz.CGEventPost(Quartz.kCGHIDEventTap, ev_up)
                time.sleep(0.004)

    def _quartz_paste_via_clipboard(self, text: str):
        """Legacy unanchored injection is disabled; fail closed."""
        return False

    def _schedule_learning_analyzer(self):
        """用户在上屏后按下 Backspace，等待 2 秒等用户键入新字后，智能比对新旧字词并记录到本地自成长词库"""
        if getattr(self, "_learning_timer", None) is not None:
            self._learning_timer.cancel()

        def _do_analyze():
            orig_seg = ""
            committed_at = 0.0
            bs_count = 0
            commit_bundle = ""
            anchor = None
            has_marked = False
            try:
                with self.typing_lock:
                    bs_count = self.backspace_count_after_commit
                    orig_seg = self.last_committed_seg
                    committed_at = self.last_committed_time
                    commit_bundle = getattr(self, 'last_committed_bundle', '') or ''
                    anchor = getattr(self, 'last_committed_focus_anchor', None)
                    has_marked = bool(getattr(self, '_has_uncommitted_marked_text', False))
                if bs_count > 0 and orig_seg:
                    clean_orig = re.sub(r"[。？！，、\s]+$", "", orig_seg)
                    n_del = min(len(clean_orig), bs_count)
                    deleted_chunk = clean_orig[-n_del:]
                    if 1 <= len(deleted_chunk) <= 8:
                        # 只报告字符数量，绝不打印用户文本
                        print(f"[SelfLearning] 检测到用户退格删除，字符数: {len(deleted_chunk)}", flush=True)
                    # 只在同应用、同输入框焦点、无选区、无未上屏组合态时锚定推断词对；
                    # 缺 bundle 或缺焦点锚点一律 fail-closed 不学。
                    pair = None
                    injector = getattr(self, 'platform_injector', None)
                    if injector is not None and commit_bundle and anchor is not None:
                        ctx = injector.get_focused_context(max_chars=80)
                        if isinstance(ctx, dict) and not ctx.get('is_secure') and not (ctx.get('selected_text') or ''):
                            ctx_bundle = ctx.get('bundle_id') or ''
                            same_bundle = bool(ctx_bundle and commit_bundle == ctx_bundle)
                            same_focus = bool(injector.is_focus_anchor_matched(anchor))
                            if same_bundle and same_focus:
                                pair = extract_backspace_correction(
                                    clean_orig,
                                    ctx.get('text_before') or '',
                                    bs_count,
                                    has_active_marked=has_marked,
                                )
                    if pair:
                        if record_learned_correction(pair[0], pair[1]):
                            print("[SelfLearning] 已记住退格纠正", flush=True)
                        else:
                            print("[SelfLearning] 记录退格纠正失败", flush=True)
            except Exception:
                print("[SelfLearning] 分析退格异常", flush=True)
            finally:
                with self.typing_lock:
                    if self.last_committed_seg == orig_seg and self.last_committed_time == committed_at:
                        self.backspace_count_after_commit = 0

        self._learning_timer = threading.Timer(2.0, _do_analyze)
        self._learning_timer.daemon = True
        self._learning_timer.start()

    def undo_last_sentence(self, session_id=None):
        """撤回仅在原控件、原光标及实际文字均能核对时执行。"""
        with self.typing_lock:
            if session_id is not None and session_id != self.current_session_id:
                return
            draft = bool(self.typed_in_seg)
            text = self.typed_in_seg if draft else self.last_committed_seg
            if not text:
                return
            anchor = getattr(self, '_session_focus_anchor', None) if draft else getattr(self, 'last_committed_focus_anchor', None)
            cursor = getattr(self, '_draft_cursor', None) if draft else getattr(self, 'last_committed_cursor', None)
            injector = getattr(self, 'platform_injector', None)
            try:
                ok = bool(injector and injector.replace_verified_text(anchor, cursor, text, ''))
            except Exception:
                ok = False
            if not ok:
                if draft:
                    self._seg_frozen_by_cmd_a = True
                if hasattr(self, 'safe_eval_js'):
                    self.safe_eval_js("window.showHudTip('无法核对输入位置和文字，已取消删除');")
                return
            if draft:
                self.typed_in_seg = ''
                self._draft_cursor = None
            else:
                self.last_committed_seg = ''
                self.last_committed_cursor = None
                if self.session_segment_count > 0:
                    self.session_segment_count -= 1

    def _handle_voice_edit_command(self, cmd_tuple, session_id=None) -> bool:
        """执行语音编辑指令（如“删掉上一句”或“把XX改成YY”）"""
        action, old_w, new_w = cmd_tuple
        if action == 'undo':
            if session_id is not None and session_id != self.current_session_id:
                return True
            if session_id is None:
                self.undo_last_sentence()
            else:
                self.undo_last_sentence(session_id=session_id)
            return True
        with self.typing_lock:
            if session_id is not None and session_id != self.current_session_id:
                return True
            if action != "replace":
                return False
            original = self.last_committed_seg
            if not original or not old_w or old_w not in original:
                return False
            # A live draft lies after the committed sentence; do not erase or
            # move it to reach the old sentence.  Refuse instead.
            updated = original.replace(old_w, new_w)
            anchor = getattr(self, 'last_committed_focus_anchor', None)
            cursor = getattr(self, 'last_committed_cursor', None)
            injector = getattr(self, 'platform_injector', None)
            try:
                ok = bool(not self.typed_in_seg
                          and not getattr(self, '_is_secure_session', False)
                          and not getattr(self, '_seg_frozen_by_cmd_a', False)
                          and not getattr(self, '_confirm_delete_dialog_open', False)
                          and injector and injector.replace_verified_text(anchor, cursor, original, updated))
            except Exception:
                ok = False
            if not ok:
                if hasattr(self, 'safe_eval_js'):
                    self.safe_eval_js("window.showHudTip('无法核对输入位置和文字，已取消替换');")
                return True
            self.last_committed_seg = updated
            self.last_committed_cursor = cursor - len(original.encode('utf-16-le')) // 2 + len(updated.encode('utf-16-le')) // 2
            record_learned_correction(old_w, new_w)
            return True

    def _restore_confirmed_delete(self, target, keycode):
        """等待原选区恢复，只向已核对的应用补发一次原删除键。"""
        workspace = AppKit.NSWorkspace.sharedWorkspace()
        front = workspace.frontmostApplication()
        if not front:
            print("[DELETE-DIAG-v1] restore=no_foreground", flush=True)
            return False
        allowed_dialog_apps = {"com.apple.systemevents", "com.apple.osascript"}
        if (front.processIdentifier() not in (target["pid"], self.own_pid)
                and front.bundleIdentifier() not in allowed_dialog_apps):
            print("[DELETE-DIAG-v1] restore=foreign_foreground", flush=True)
            return False
        activation = target["app"].activateWithOptions_(AppKit.NSApplicationActivateIgnoringOtherApps)
        deadline = time.monotonic() + 1.0
        activation_status = "accepted" if activation is True else "rejected" if activation is False else "unknown"
        print("[DELETE-DIAG-v2] activation=" + activation_status, flush=True)
        wait_reasons = {}
        if activation is False:
            request_frontmost = getattr(self.platform_injector, "_request_delete_target_frontmost", None)
            if request_frontmost is None:
                print("[DELETE-REPAIR-v1] frontmost_request=unavailable", flush=True)
            else:
                requested = request_frontmost(target, self.own_pid)
                print("[DELETE-REPAIR-v1] frontmost_request=" + ("accepted" if requested is True else "refused"), flush=True)
        while time.monotonic() < deadline:
            front = workspace.frontmostApplication()
            if not front:
                print("[DELETE-DIAG-v1] restore=no_foreground", flush=True)
                return False
            if (front.processIdentifier() not in (target["pid"], self.own_pid)
                    and front.bundleIdentifier() not in allowed_dialog_apps):
                print("[DELETE-DIAG-v1] restore=foreign_foreground", flush=True)
                return False
            diagnostic = []
            status = self.platform_injector._delete_selection_status(target, diagnostic=diagnostic)
            if status == "changed":
                print("[DELETE-DIAG-v1] restore=selection_changed", flush=True)
                return False
            if status == "ready":
                src = self.event_source or Quartz.CGEventSourceCreate(Quartz.kCGEventSourceStateHIDSystemState)
                events = [Quartz.CGEventCreateKeyboardEvent(src, keycode, down) for down in (True, False)]
                if not all(events):
                    print("[DELETE-DIAG-v1] restore=event_creation_failed", flush=True)
                    return False
                for event in events:
                    Quartz.CGEventSetFlags(event, 0)
                    Quartz.CGEventSetIntegerValueField(event, Quartz.kCGEventSourceUserData, 9999)
                    Quartz.CGEventPostToPid(target["pid"], event)
                print("[DELETE-DIAG-v1] restore=events_posted", flush=True)
                return True
            allowed_wait_reasons = {
                "foreground_wait", "no_foreground", "app_reference_unavailable",
                "focus_unavailable", "window_unavailable", "secure_field",
                "range_unavailable", "empty_selection", "text_unavailable",
                "utf16_mismatch", "owner_window_mismatch", "foreground_changed",
            }
            reason = diagnostic[-1] if diagnostic else "unclassified"
            if type(reason) is not str or reason not in allowed_wait_reasons:
                reason = "unclassified"
            wait_reasons[reason] = wait_reasons.get(reason, 0) + 1
            time.sleep(0.02)
        for reason, count in sorted(wait_reasons.items()):
            print(f"[DELETE-DIAG-v2] wait_reason={reason} polls={count}", flush=True)
        print("[DELETE-DIAG-v1] restore=timeout", flush=True)
        return False

    def _voice_delete_context(self, previous=None, target=None):
        """只给近期、原控件且仍能核对的灵动文字授予删除确认保护。"""
        try:
            if getattr(self, '_is_secure_session', False):
                return None
            sid = getattr(self, 'current_session_id', None)
            if type(sid) is not int or sid <= 0:
                return None
            now = time.time()
            context = previous
            if context is None:
                draft = getattr(self, 'typed_in_seg', '')
                decoder = getattr(self, 'decoder_thread', None)
                active = self.is_recording or bool(decoder and decoder.is_alive())
                if draft and active:
                    context = dict(session=sid, text=draft, at=now,
                                   anchor=getattr(self, '_session_focus_anchor', None),
                                   cursor=getattr(self, '_draft_cursor', None))
                else:
                    context = dict(session=sid, text=getattr(self, 'last_committed_seg', ''),
                                   at=getattr(self, 'last_committed_time', 0.0),
                                   anchor=getattr(self, 'last_committed_focus_anchor', None),
                                   cursor=getattr(self, 'last_committed_cursor', None))
            if (not isinstance(context, dict) or context.get('session') != sid
                    or not isinstance(context.get('text'), str) or not context['text']
                    or not 0 <= now - context.get('at', 0.0) < 15.0
                    or not isinstance(context.get('anchor'), dict)
                    or not context['anchor'].get('pid')):
                return None
            injector = getattr(self, 'platform_injector', None)
            cursor_rechecked = False
            if context.get('cursor') is None and previous is None and target is None:
                # Final-only delivery may have no stored caret. Re-read it only
                # before the user's Cmd+A; the original ownership verifier must
                # still prove this exact text and target before any guard arms.
                reader = getattr(injector, 'read_verified_cursor', None)
                anchor_lock = getattr(injector, '_focus_anchor_lock', None)
                if reader is not None and anchor_lock is not None:
                    # The anchor owns borrowed AX references; protect them with the
                    # adapter's existing reentrant lifetime lock during this read.
                    with anchor_lock:
                        cursor = reader(context['anchor'])
                    if type(cursor) is int and cursor >= 0:
                        context = dict(context, cursor=cursor)
                        cursor_rechecked = True
                # 读不到光标不在这里放弃：留给下面的应用级退化判断。
            strict = False
            if type(context.get('cursor')) is int and context['cursor'] >= 0:
                if (sid == self.current_session_id and not getattr(self, '_is_secure_session', False)
                        and 0 <= time.time() - context['at'] < 15.0):
                    verify = getattr(injector, 'voice_delete_context_matches', None)
                    if (verify and verify(context['anchor'], context['cursor'], context['text'],
                                          before_select=previous is None, target=target)
                            and sid == self.current_session_id
                            and not getattr(self, '_is_secure_session', False)
                            and 0 <= time.time() - context['at'] < 15.0):
                        strict = True
            if strict:
                if cursor_rechecked:
                    print("[DELETE-SCOPE-v2] cursor=rechecked", flush=True)
                return context
            # 部分应用（微信等）不暴露正文与选区：用户已同意退化为应用级保护。
            app_ctx = self._app_level_delete_context(previous, target)
            if app_ctx is not None:
                print("[DELETE-SCOPE-v3] app_level=context", flush=True)
                return app_ctx
        except Exception:
            pass  # 不确定归属时放行用户原删除，不新增弹窗或自动删除。
        return None

    def _app_level_delete_context(self, previous, target):
        """读不到正文/选区的应用（微信等）退化到应用级保护。

        用户明确选择放宽：15 秒内灵动刚提交过文字、前台仍是同一个应用，
        就弹确认，不再要求读到正文与选区；跨应用、密码框、超时一律不放宽。
        """
        try:
            if target is not None:
                return None
            if getattr(self, '_is_secure_session', False):
                return None
            sid = getattr(self, 'current_session_id', None)
            if type(sid) is not int or sid <= 0 or sid != self.current_session_id:
                return None
            if previous is not None:
                # Cmd+A 时已经判定为应用级；Delete 阶段要沿用同一份 context
                # 重新核对时间与应用，否则第二次复核会把它当严格路径拒掉。
                if not isinstance(previous, dict) or not previous.get('app_level'):
                    return None
                if previous.get('session') != sid:
                    return None
                text = previous.get('text')
                anchor = previous.get('anchor')
                at = previous.get('at', 0.0)
            else:
                text = getattr(self, 'last_committed_seg', '')
                anchor = getattr(self, 'last_committed_focus_anchor', None)
                at = getattr(self, 'last_committed_time', 0.0)
            if not isinstance(text, str) or not text:
                return None
            if not isinstance(anchor, dict) or not anchor.get('pid'):
                return None
            if anchor.get('element') and anchor.get('window'):
                # 该应用本来能核对控件：不退化，保持严格路径。
                return None
            if not 0 <= time.time() - at < 15.0:
                return None
            injector = getattr(self, 'platform_injector', None)
            matcher = getattr(injector, 'is_focus_anchor_matched', None)
            if not matcher or not matcher(anchor):
                return None
            return dict(session=sid, text=text, at=at, anchor=anchor,
                        cursor=None, app_level=True)
        except Exception:
            return None

    def _prompt_confirm_cmd_a_delete(self, keycode=51, voice_context=None):
        """保存本次选区；确认后恢复并核对目标，取消则不发送删除。"""
        if getattr(self, "_confirm_delete_dialog_open", False):
            return
        self._confirm_delete_dialog_open = True
        self._seg_frozen_by_cmd_a = True
        target = None
        try:
            if self.platform_injector and hasattr(self.platform_injector, "_capture_delete_selection"):
                capture_diagnostic = []
                target = self.platform_injector._capture_delete_selection(diagnostic=capture_diagnostic)
                allowed_capture_reasons = {
                    "no_foreground", "app_reference_unavailable", "focus_unavailable",
                    "window_unavailable", "secure_field", "range_unavailable", "empty_selection",
                    "text_unavailable", "utf16_mismatch", "owner_window_mismatch", "foreground_changed", "ready",
                }
                detail = capture_diagnostic[-1] if capture_diagnostic else "unclassified"
                if detail not in allowed_capture_reasons:
                    detail = "unclassified"
                print("[DELETE-DIAG-v1] capture_detail=" + detail, flush=True)
            print("[DELETE-DIAG-v1] capture=" + ("ready" if target is not None else "unavailable"), flush=True)
        except Exception as e:
            print("[DELETE-DIAG-v1] capture=exception", flush=True)
            print(f"[SafetyGuard] 无法保存删除目标: [详情已隐藏]", flush=True)

        app_level = bool((voice_context or {}).get('app_level'))
        if voice_context is not None and not app_level and (
                target is None or self._voice_delete_context(previous=voice_context, target=target) is None):
            try:
                if target:
                    self.platform_injector._release_delete_selection(target)
            except Exception:
                print("[SafetyGuard] 删除保护已取消，目标引用释放失败", flush=True)
            finally:
                self._confirm_delete_dialog_open = False
                self._cmd_a_selected_time = 0.0
                self._cmd_a_voice_context = None
            return False  # 归属复核失败，调用方放行原用户删除键，不开确认框。

        def _show_dialog():
            try:
                confirmed_holder = [False]
                done_ev = threading.Event()

                def _present_native_alert():
                    try:
                        AppKit.NSApplication.sharedApplication().activateIgnoringOtherApps_(True)
                        alert = AppKit.NSAlert.alloc().init()
                        alert.setMessageText_("灵动声纹 - 全选防误删保护")
                        alert.setInformativeText_(
                            "⚠️ 检测到全选删除操作！\n\n当前处于语音输入保护期，已为您拦截删除键，防止整篇输入被冲掉。\n\n是否确认清空全文？"
                        )
                        alert.setAlertStyle_(AppKit.NSAlertStyleWarning)
                        alert.addButtonWithTitle_("取消（保留全文）")
                        alert.addButtonWithTitle_("确认清空")
                        resp = alert.runModal()
                        confirmed_holder[0] = (resp == AppKit.NSAlertSecondButtonReturn)
                    except Exception:
                        confirmed_holder[0] = False
                    finally:
                        done_ev.set()

                AppKit.NSOperationQueue.mainQueue().addOperationWithBlock_(_present_native_alert)
                done_ev.wait(timeout=30.0)
                if confirmed_holder[0]:
                    if app_level:
                        if self._app_level_confirmed_delete((voice_context or {}).get('anchor') or {}, keycode):
                            self.safe_eval_js("window.showHudTip('已确认，删除键已发送');")
                            print("[SafetyGuard] 应用级保护：已向原应用发送一次确认删除", flush=True)
                        else:
                            self.safe_eval_js("window.showHudTip('已确认，但没有回到原应用，未执行删除');")
                            print("[SafetyGuard] 应用级保护：原应用不是前台，未执行删除", flush=True)
                    elif target is None or not self._restore_confirmed_delete(target, keycode):
                        self.safe_eval_js("window.showHudTip('输入位置已变化，未执行删除');")
                        print("[SafetyGuard] 输入位置已变化，未执行删除", flush=True)
                    else:
                        print("[SafetyGuard] 已向原输入框发送一次确认删除", flush=True)
                else:
                    print("[SafetyGuard] 用户取消或关闭弹窗，全文已保留", flush=True)
            except Exception as e:
                print(f"[SafetyGuard] 确认删除未执行: [详情已隐藏]", flush=True)
                self.safe_eval_js("window.showHudTip('删除未执行，请重试');")
            finally:
                try:
                    if target:
                        self.platform_injector._release_delete_selection(target)
                finally:
                    self._cmd_a_selected_time = 0.0
                    self._confirm_delete_dialog_open = False

        try:
            threading.Thread(target=_show_dialog, daemon=True).start()
        except Exception:
            try:
                if target:
                    self.platform_injector._release_delete_selection(target)
            except Exception:
                print("[SafetyGuard] 删除确认未启动，目标引用释放失败", flush=True)
            finally:
                self._cmd_a_selected_time = 0.0
                self._cmd_a_voice_context = None
                self._confirm_delete_dialog_open = False
            raise

    def _app_level_confirmed_delete(self, anchor, keycode):
        """应用级保护：确认后只在原应用仍是前台时补发一次删除键。"""
        try:
            pid = (anchor or {}).get('pid')
            if type(pid) is not int or pid <= 0:
                return False
            workspace = AppKit.NSWorkspace.sharedWorkspace()
            allowed_dialog_apps = {"com.apple.systemevents", "com.apple.osascript"}
            front = workspace.frontmostApplication()
            if (front and front.processIdentifier() not in (pid, self.own_pid)
                    and front.bundleIdentifier() not in allowed_dialog_apps):
                print("[DELETE-APP-v1] restore=foreign_foreground", flush=True)
                return False
            app = (anchor or {}).get('app')
            if app is None:
                # 锚点里通常不带应用对象：确认后必须主动把原应用切回前台，
                # 否则弹窗（System Events）仍是前台，删除键永远不会发出。
                try:
                    app = AppKit.NSRunningApplication.runningApplicationWithProcessIdentifier_(pid)
                except Exception:
                    app = None
            bundle = None
            if app is not None:
                try:
                    bundle = app.bundleIdentifier()
                except Exception:
                    bundle = None
            # 严禁调用 osascript 触发 macOS 自动化 (Automation) “允许”弹窗；优先使用原生 NSRunningApplication.activate 与 open -b
            activated = False
            if app is not None:
                try:
                    activated = bool(app.activateWithOptions_(AppKit.NSApplicationActivateIgnoringOtherApps))
                except Exception:
                    activated = False
            if not activated:
                attempts = []
                if bundle:
                    attempts.append(['/usr/bin/open', '-b', bundle])
                else:
                    attempts.append(['/usr/bin/open', '-a', 'WeChat'])
                for argv in attempts:
                    try:
                        if subprocess.run(argv, capture_output=True, text=True, timeout=5).returncode == 0:
                            activated = True
                            break
                    except Exception:
                        continue
            print("[DELETE-APP-v3] activation=" + ("open" if activated else "fallback"), flush=True)
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline:
                front = workspace.frontmostApplication()
                if front and front.processIdentifier() == pid:
                    src = self.event_source or Quartz.CGEventSourceCreate(Quartz.kCGEventSourceStateHIDSystemState)
                    # 确认弹窗会打断原来的 Cmd+A 选区，这里重新全选一次再删，
                    # 否则键发出去了选中的是空位置，看起来“没删掉”。
                    for down in (True, False):
                        ev = Quartz.CGEventCreateKeyboardEvent(src, 0, down)
                        Quartz.CGEventSetFlags(ev, Quartz.kCGEventFlagMaskCommand)
                        Quartz.CGEventSetIntegerValueField(ev, Quartz.kCGEventSourceUserData, 9999)
                        Quartz.CGEventPost(Quartz.kCGHIDEventTap, ev)
                    time.sleep(0.12)
                    for down in (True, False):
                        ev = Quartz.CGEventCreateKeyboardEvent(src, keycode, down)
                        Quartz.CGEventSetFlags(ev, 0)
                        Quartz.CGEventSetIntegerValueField(ev, Quartz.kCGEventSourceUserData, 9999)
                        Quartz.CGEventPost(Quartz.kCGHIDEventTap, ev)
                    print("[DELETE-APP-v1] confirmed=posted", flush=True)
                    return True
                time.sleep(0.02)
            print("[DELETE-APP-v1] restore=timeout", flush=True)
            return False
        except Exception:
            return False

    def _capture_frontmost_bundle(self) -> str:
        try:
            fa = AppKit.NSWorkspace.sharedWorkspace().frontmostApplication()
            return (fa.bundleIdentifier() or "") if fa else ""
        except Exception:
            return ""

    def _check_commit_target_valid(self, session_id=None):
        """定稿前核对焦点锚点与密码框状态（绕过 0.8s 缓存），防止跨窗/密码框误写入。

        返回 (ok: bool, reason: str)，reason 为 'ok' / 'secure_field' / 'focus_mismatch'。
        """
        injector = getattr(self, "platform_injector", None)
        if injector is not None:
            try:
                fresh_ctx = injector.get_focused_context(max_chars=1, force_refresh=True)
            except Exception:
                # 读不到焦点时按密码框处理：不能证明当前不是密码框，禁止写入
                return False, "secure_field"
            if not fresh_ctx:
                return False, "secure_field"
            if fresh_ctx.get("is_secure", False):
                return False, "secure_field"
            anchor = getattr(self, "_session_focus_anchor", None)
            if anchor and anchor.get("pid"):
                try:
                    if injector.is_available() and not injector.is_focus_anchor_matched(anchor):
                        return False, "focus_mismatch"
                except Exception:
                    return False, "focus_mismatch"
        target_bundle = getattr(self, "_session_target_bundle", "") or ""
        if target_bundle:
            live_bundle = self._capture_frontmost_bundle()
            if live_bundle and live_bundle != target_bundle:
                return False, "focus_mismatch"
        return True, "ok"

    def _sync_live_typing(
        self,
        raw_seg: str,
        is_final: bool = False,
        is_session_end: bool = False,
        use_llm: bool = False,
        already_cleaned: bool = False,
        session_id: int = None,
    ):
        """流式增量比对打字上屏引擎（支持实时预览与 SenseVoice 标点定稿覆盖）"""
        with self.typing_lock:
            if session_id is not None and session_id != self.current_session_id:
                return
            if getattr(self, "_is_secure_session", False):
                # 🛡️ 密码框隐私安全硬保护：严禁向密码框打入流式与定稿文字
                return
            if (getattr(self, "_seg_frozen_by_cmd_a", False)
                    or getattr(self, "_confirm_delete_dialog_open", False)):
                # 用户在本句期间按下了 Cmd+A 全选，冻结本句一切退格与新字上屏，防止冲掉用户全选的全文
                getattr(self, '_debug_hermes', lambda *a, **k: None)(session_id, 'typing', 'already_frozen',
                    frozen=bool(getattr(self, '_seg_frozen_by_cmd_a', False)),
                    dialog=bool(getattr(self, '_confirm_delete_dialog_open', False)))
                return
            # 方案 D 核心机制：
            # 1. 说话中（未定稿）：流式增量直接推给 macOS 原生输入法组合态，光标处实时渲染系统级蓝色下划线
            if not is_final:
                # 声纹未核验时，目标框（下划线）一个字都不能碰；但胶囊是我们自己的
                # 悬浮条，可以实时滚动预览，等松手核验通过再整段写入目标。
                voiceprint_guard = getattr(self, '_voiceprint_session', None) is not None
                if already_cleaned:
                    clean_seg = raw_seg
                else:
                    ctx = self.get_current_context()
                    clean_seg = clean_disfluency(
                        raw_seg,
                        add_end_punct=False,
                        is_final=False,
                        is_session_end=False,
                        context_category=ctx,
                    )
                # 句首微弱辅音会被流式模型识成 the/it/in 这类短英文碎片，定稿会重新识别；
                # 纯英文模式下这些是正常输入，不做抑制。
                preview_is_noise = (
                    getattr(self, "current_language", "zh") != "en"
                    and is_preview_noise(clean_seg)
                )
                ime_client = getattr(self, "ime_client", None)
                send_marked = bool(clean_seg and ime_client and not voiceprint_guard and not preview_is_noise)
                is_first_mark = send_marked and not getattr(self, "_has_uncommitted_marked_text", False)
                if send_marked:
                    self._has_uncommitted_marked_text = True
                    self._current_marked_draft = clean_seg
                    if is_first_mark and hasattr(self, "capsule_bar") and self.capsule_bar:
                        self.capsule_bar._session_start_ts = time.time() - 0.02
                        self.capsule_bar._anchor_is_exact = False
                capsule_bar = getattr(self, "capsule_bar", None)
                vp_controller = getattr(self, '_voiceprint_controller', None)
            else:
                # 2. 定稿时（松手）：若开启声纹保护，严格校验说话人是否通过声纹核验；非本人绝不上屏打字
                voiceprint = getattr(self, '_voiceprint_session', None)
                if voiceprint is not None and not voiceprint.allows_write(session_id):
                    ime_to_cancel = getattr(self, "ime_client", None)
                    self._has_uncommitted_marked_text = False
                    self._current_marked_draft = ""
                    if hasattr(self, "capsule_bar") and self.capsule_bar:
                        self.capsule_bar.hide_immediately()
                    cancel_only = True
                else:
                    cancel_only = False
                    if already_cleaned:
                        clean_seg = raw_seg
                    else:
                        ctx = self.get_current_context()
                        clean_seg = clean_disfluency(
                            raw_seg,
                            add_end_punct=False,
                            is_final=True,
                            is_session_end=is_session_end,
                            context_category=ctx,
                        )
                    if not clean_seg:
                        ime_to_cancel = getattr(self, "ime_client", None)
                        self._has_uncommitted_marked_text = False
                        self._current_marked_draft = ""
                        cancel_only = True
                    else:
                        ime_to_cancel = None
                        target_str = clean_seg
                        target_bundle = getattr(self, "_session_target_bundle", "") or ""
                        ime_client = getattr(self, "ime_client", None)

        # ---- 释放 typing_lock 后执行 IPC 通信，避免慢连接/等待 ACK 长时间锁死按键与状态线程 ----
        if not is_final:
            if send_marked and ime_client is not None:
                try:
                    ime_client.update_marked_text(clean_seg)
                except Exception:
                    pass
            if clean_seg and capsule_bar:
                if vp_controller and vp_controller.mode == 'enroll':
                    prog = vp_controller.progress
                    prefix = f"🎙️ 录入中 ({prog + 1}/3): " if prog < 3 else "🎯 验证中: "
                    capsule_bar.update_text(prefix + clean_seg)
                elif not preview_is_noise:
                    capsule_bar.update_text(clean_seg)
            return

        if cancel_only:
            if ime_to_cancel is not None:
                try:
                    ime_to_cancel.cancel()
                except Exception:
                    pass
            return

        # 🚀 方案 D 原生输入法原子替换定稿：单次将组合态草稿升级为正式文字，绝无退格与回滚
        # 超时覆盖 Swift 侧的“弹跳重绑 + 三次递增重试”（约 1.55s），超时时向 Swift 查证结果，绝不盲目兜底
        committed_via_ime = False
        commit_status = "no_client"
        if ime_client is not None:
            target_ok, target_reason = self._check_commit_target_valid(session_id=session_id)
            if not target_ok:
                try:
                    ime_client.cancel()
                except Exception:
                    pass
                self._has_uncommitted_marked_text = False
                self._current_marked_draft = ""
                if target_reason == "secure_field":
                    self._is_secure_session = True
                    print("[SchemeD] 🔒 发送定稿前复核发现密码框或焦点不可读，丢弃定稿", flush=True)
                else:
                    print("[SchemeD] ⚠️ 发送定稿前焦点已离开起始窗口，取消上屏", flush=True)
                return
            if hasattr(ime_client, "commit_text_result"):
                committed_via_ime, commit_status = ime_client.commit_text_result(
                    target_str, timeout=2.2, session_id=session_id, target_bundle=target_bundle
                )
            else:
                committed_via_ime = ime_client.commit_text(
                    target_str, timeout=2.2, session_id=session_id, target_bundle=target_bundle
                )
                commit_status = getattr(ime_client, "last_commit_status", "ok" if committed_via_ime else "unknown")

        with self.typing_lock:
            self._last_commit_status = commit_status
            if session_id is not None and session_id != self.current_session_id:
                return
            if getattr(self, "_is_secure_session", False) or getattr(self, "_session_cancelled", False):
                return
            if committed_via_ime:
                self._has_uncommitted_marked_text = False
                self._current_marked_draft = ""
                print("[SchemeD] ✅ 原生输入法原子定稿成功", flush=True)

            # 只有 Swift 明确确认未上屏（no_focus / not_found / not_connected / no_client）时才允许 AX/粘贴兜底；
            # timeout / unknown / send_error 属于「结果未知」，绝不兜底粘贴（防止重复上屏），交由恢复区提示核对。
            allow_fallback = commit_status in ("no_focus", "not_found", "not_connected", "no_client")
            if not committed_via_ime and allow_fallback:
                target_ok, target_reason = self._check_commit_target_valid(session_id=session_id)
                if not target_ok:
                    if target_reason == "secure_field":
                        self._is_secure_session = True
                    print(f"[SchemeD] ⚠️ 兜底前焦点核验未通过 ({target_reason})，禁止 AX/粘贴跨窗写入", flush=True)
                else:
                    injector = getattr(self, "platform_injector", None)
                    anchor = getattr(self, "_session_focus_anchor", None)
                    if injector is not None:
                        try:
                            if injector.is_available():
                                if injector.insert_text(target_str, focus_anchor=anchor):
                                    committed_via_ime = True
                                    print("[SchemeD] ✅ 跨输入法 AX 直写定稿成功", flush=True)
                                elif injector.insert_text_via_paste(target_str, focus_anchor=anchor):
                                    committed_via_ime = True
                                    print("[SchemeD] ✅ 跨输入法定稿成功（剪贴板粘贴降级）", flush=True)
                            else:
                                print("[SchemeD] ⚠️ 跨输入法上屏需要辅助功能权限，当前未授权", flush=True)
                                if not getattr(self, "_ax_perm_prompted", False):
                                    self._ax_perm_prompted = True
                                    try:
                                        request_accessibility_permission(prompt=True)
                                    except Exception:
                                        pass
                        except Exception:
                            pass
            elif not committed_via_ime and commit_status in ("timeout", "unknown", "send_error"):
                print(f"[SchemeD] ⚠️ 定稿回执超时/结果未知 ({commit_status})，不执行 AX/粘贴兜底以防重复上屏，转入恢复区", flush=True)

            if not committed_via_ime:
                # Swift 侧已完成弹跳重绑与递增重试，或回执结果未知：
                # 绝不盲打直打，如实提示，不记录为已提交（由外层转入恢复区）。
                self._has_uncommitted_marked_text = False
                self._current_marked_draft = ""
                if commit_status in ("timeout", "unknown", "send_error"):
                    tip = "定稿回执超时，请先核对屏幕是否已上屏；未上屏可在历史菜单恢复"
                else:
                    print("[SchemeD] ⚠️ 输入框未就绪，本次未上屏（已重绑重试，未盲打）", flush=True)
                    tip = "输入框未就绪，这次没上屏：请先点一下输入框，再按语音"
                try:
                    if hasattr(self, "safe_eval_js"):
                        self.safe_eval_js(f"window.showHudTip('{tip}');")
                except Exception:
                    pass
                if hasattr(self, "capsule_bar") and self.capsule_bar:
                    self.capsule_bar.update_text(target_str)
                return

            if hasattr(self, "capsule_bar") and self.capsule_bar:
                self.capsule_bar.update_text(target_str)

            self._committed_in_session = True
            self.typed_in_seg = target_str
            self.last_committed_seg = target_str
            self.last_committed_time = time.time()
            try:
                _fa = AppKit.NSWorkspace.sharedWorkspace().frontmostApplication()
                self.last_committed_bundle = (_fa.bundleIdentifier() or "") if _fa else ""
            except Exception:
                self.last_committed_bundle = ""
            self._draft_cursor = None

    def _transcribe_with_sensevoice(self, audio_samples: np.ndarray, streaming_hint: str = "") -> str:
        """SenseVoice 整句定稿。混说时再跑一遍英文通道，只修正连着多写的字母。"""
        if self.sensevoice_recognizer is None or len(audio_samples) < 2000:
            return ""
        try:
            s = self.sensevoice_recognizer.create_stream()
            s.accept_waveform(16000, audio_samples)
            self.sensevoice_recognizer.decode_stream(s)
            res = s.result.text if hasattr(s.result, "text") else str(s.result)
            primary_text = strip_sensevoice_tags(res)

            # 纯英文模式本身就在走 recognizer_en，不再跑第二遍。
            # 英文通道只替换「多出来的字全是相邻重复字母」的片段，不用它覆盖中文。
            en_recognizer = getattr(self, "recognizer_en", None)
            if (en_recognizer is not None
                    and en_recognizer is not self.sensevoice_recognizer
                    and getattr(self, "current_language", "zh") != "en"):
                try:
                    en_stream = en_recognizer.create_stream()
                    en_stream.accept_waveform(16000, audio_samples)
                    en_recognizer.decode_stream(en_stream)
                    en_raw = en_stream.result.text if hasattr(en_stream.result, "text") else str(en_stream.result)
                    primary_text = correct_adjacent_latin_repeats(
                        primary_text, strip_sensevoice_tags(en_raw)
                    )
                except Exception:
                    print("[SenseVoice] 英文通道字母复核异常: [详情已隐藏]", flush=True)
            return primary_text
        except Exception as e:
            print(f"[SenseVoice] 识别异常: [详情已隐藏]", flush=True)
            return ""

    def start_recording(self, press=None):
        with self._start_lock:
            if press is not None:
                with self.lock:
                    if press['cancelled'] or press['generation'] != self.current_session_id:
                        return {"status": "cancelled"}
            if self.is_recording:
                return {"status": "already_recording"}
            if self.voiceprint_enabled:
                controller = self._voiceprint_controller
                if controller.mode not in {'strict', 'enroll'}:
                    message = '声音档案恢复失败，请重新登记或手动关闭只听我的声音'
                    self.safe_eval_js(f"window.showHudTip('{message}', 6000);")
                    return {'status': 'voiceprint_unavailable', 'message': message}
                try:
                    controller.backend.ensure()
                except Exception:
                    message = '声音模型不可用，请重新登记或手动关闭只听我的声音'
                    self.safe_eval_js(f"window.showHudTip('{message}', 6000);")
                    return {'status': 'voiceprint_unavailable', 'message': message}
            with self.lock:
                capture_state = getattr(self, '_capture_state', 'unavailable')
            if capture_state != 'ready':
                message = ('麦克风正在切换，请稍后再按' if capture_state == 'switching'
                           else '麦克风不可用，请检查设备后重试')
                self.safe_eval_js(f"window.showHudTip('{message}');")
                return {"status": "microphone_not_ready", "message": message}
            if not self.online_recognizer and not self.sensevoice_recognizer:
                return {"status": "error", "message": "引擎未初始化"}

            # Never supersede an unfinished decoder: it still owns the last
            # utterance and its focus anchor. Reject immediately; the user retries.
            if getattr(self, "decoder_thread", None) and self.decoder_thread.is_alive():
                message = "上一段仍在定稿，请稍后重试"
                self.safe_eval_js("window.showHudTip('定稿中，请重试', 2500);")
                return {"status": "finalizing", "message": message}

            # 🛡️ 密码框隐私安全硬保护：若当前焦点位于密码输入框 (AXSecureTextField)，强制拒绝录音
            if hasattr(self, "platform_injector") and self.platform_injector:
                try:
                    init_ctx = self.platform_injector.get_focused_context(max_chars=1, force_refresh=True)
                    if init_ctx and init_ctx.get("is_secure", False):
                        self._is_secure_session = True
                        print("[ASRDesktopEngine] 🔒 隐私安全防护：当前焦点为密码框 (AXSecureTextField)，强制拒绝录音", flush=True)
                        self.safe_eval_js("window.showHudTip('🔒 密码框受保护，禁止语音录入');")
                        return {"status": "error", "message": "密码输入框受保护，禁止语音输入"}
                except Exception as e:
                    print(f"[ASRDesktopEngine] 焦点安全检查异常: [详情已隐藏]", flush=True)

            # 方案 D：在前置安全与状态检查全部通过后，确保当前窗口无感激活灵动输入法（4ms极速切换，0弹窗）
            try:
                from ipc.lingdong_ipc_client import ensure_lingdong_ime_selected
                ensure_lingdong_ime_selected()
                if hasattr(self, "ime_client") and self.ime_client:
                    # 先清掉上一句残留的组合态，再进入语音会话；
                    # 顺序反过来会让 cancel 把 isVoiceSessionActive 重置为 false，语音期光标探测全部失效。
                    self.ime_client.cancel()
                    self.ime_client.prepare_session()
            except Exception:
                pass

            # Prepare the recognizer before publishing a recording session.
            stream = None
            if self.online_recognizer:
                stream = self.online_recognizer.create_stream()
                stream.accept_waveform(16000, self._prewarm_zeros)

            # 🛡️ 捕获当前前台焦点控件轻量锚点与目标应用 bundle（用于防跨窗口/跨控件误上屏与误删）
            if hasattr(self, "platform_injector") and self.platform_injector:
                self.platform_injector.release_focus_anchor(getattr(self, "_session_focus_anchor", None))
                self._session_focus_anchor = self.platform_injector.capture_focus_anchor()
            _anchor_bundle = (
                self._session_focus_anchor.get("bundle_id", "")
                if isinstance(getattr(self, "_session_focus_anchor", None), dict)
                else ""
            )
            self._session_target_bundle = _anchor_bundle or self._capture_frontmost_bundle()

            # Recheck after slow model/focus preparation, atomically with session
            # publication. A device transition uses this same lock.
            with self.lock:
                capture_ready = self._capture_state == 'ready'
                if capture_ready:
                    # 递增单调会话 ID 只发生在确认就绪之后：被拒绝的按键若推进了
                    # 会话号，上一句仍在定稿的解码线程会把自己的结果当成过期丢掉。
                    self.current_session_id += 1
                    session_id = self.current_session_id
                    if press is not None:
                        press['session'] = session_id
                    self._session_cancelled = False
                    self._current_marked_draft = ""
                    self._decoder_failed_session = None
                    controller = getattr(self, '_voiceprint_controller', None)
                    self._voiceprint_session = (controller.open_session(session_id, self._capture_token)
                                               if controller is not None else None)
                    if self._voiceprint_session is not None:
                        self._voiceprint_session.device_check = lambda: self._capture_token
                    if controller is not None and controller.mode == 'enroll':
                        prog = controller.progress
                        stage_tip = f"🎙️ 录入声纹 ({prog + 1}/3 句): 请长按说话 2~15秒" if prog < 3 else "🎯 最终核验: 请再说一句完成绑定"
                        if hasattr(self, 'capsule_bar') and self.capsule_bar:
                            self.capsule_bar.show_voiceprint_status(stage_tip, duration=4.0)
                    # This optional UI policy belongs to this accepted session only.
                    # 方案 D 原生输入法架构：胶囊与光标处蓝色下划线同步实时展示滚动字幕，不再被 quiet_preview 进度条覆盖
                    self._quiet_preview_session = session_id
                    self._quiet_preview_active = False
                    self._quiet_preview_latched = False
                    self._quiet_preview_mode = 'normal'
                    self._quiet_preview_level = 0.0
                    self._quiet_preview_done_session = None
                    self._fixed_phrase_probe_session = (
                        session_id if getattr(self, '_fixed_phrase_probe_pending', False) is True else None)
                    self._fixed_phrase_probe_pending = False
                    self._is_secure_session = False
                    self.audio_queue = queue.Queue(maxsize=500)
                    # 本会话开始时清零，避免上一句的数字串到这一句。
                    self._cap_stats = {'blocks': 0, 'status': 0, 'overflow': 0,
                                       'underflow': 0, 'qfull': 0, 'max_gap_ms': 0}
                    self._cap_last_cb = None
                    self.stream = stream
                    preroll_snapshot = list(self.preroll_buffer)
                    self.preroll_buffer.clear()
                    for captured_at, pre_chunk in preroll_snapshot:
                        # The deque's size limits audio duration, not wall-clock age.
                        # A stalled/reopened stream can leave old chunks indefinitely.
                        if not 0 <= time.monotonic() - captured_at <= 0.5:
                            continue
                        try:
                            self.audio_queue.put_nowait(pre_chunk)
                        except queue.Full:
                            break
                    self.is_recording = True

            if not capture_ready:
                if hasattr(self, "ime_client") and self.ime_client:
                    self.ime_client.cancel()
                if getattr(self, 'platform_injector', None):
                    self.platform_injector.release_focus_anchor(getattr(self, '_session_focus_anchor', None))
                    self._session_focus_anchor = None
                message = '麦克风尚未就绪，请稍后再按'
                self.safe_eval_js(f"window.showHudTip('{message}');")
                return {"status": "microphone_not_ready", "message": message}

            # 前端小球颜色只看自己的变量，启动时默认“中文”；重启后必须按
            # 真实识别语言再同步一次，否则会出现“球显示中文、实际英文识别”。
            try:
                self.safe_eval_js("window.setLanguageMode('%s');"
                                  % ('EN' if self.current_language == 'en' else 'ZH'))
            except Exception:
                pass

            # 异步非阻塞感知前台应用与屏幕上下文（携带 session_id 防旧结果跨会话覆盖）
            self._focused_screen_text = ""
            def _fetch_screen_context_async(sid):
                self._update_frontmost_app()
                if hasattr(self, "platform_injector") and self.platform_injector:
                    try:
                        screen_ctx = self.platform_injector.get_focused_context(max_chars=120)
                        if screen_ctx and screen_ctx.get("is_secure", False):
                            with self.typing_lock:
                                if sid != self.current_session_id or not self.is_recording:
                                    return
                                self._is_secure_session = True
                            print("[ASRDesktopEngine] 🔒 录音中途检测到密码输入框，强制终止并清空草稿", flush=True)
                            self.stop_recording(expected_session_id=sid)
                            return
                        if screen_ctx and not screen_ctx.get("is_secure", False):
                            if sid == self.current_session_id:
                                self._focused_screen_text = screen_ctx.get("text_before", "") or ""
                    except Exception:
                        if sid == self.current_session_id:
                            self._focused_screen_text = ""
                if sid == self.current_session_id:
                    ctx = self.get_current_context()
                    print(f"[ASRDesktopEngine] 开始倾听 (会话 #{sid} | 前台: '{self.active_app_name}' | 场景: '{ctx}')", flush=True)

            threading.Thread(target=_fetch_screen_context_async, args=(session_id,), daemon=True).start()

            self.session_segment_count = 0
            self.last_segment_ended_with_punct = False
            self.typed_in_seg = ''
            self._stream_suppressed = False
            self._deferred_initial_cursor = None
            self._draft_kept_over_final = False
            self._append_only_typing = False
            self._seg_frozen_by_cmd_a = False
            self._stream_recovery_blocked = False
            self._confirm_delete_dialog_open = False
            self._committed_in_session = False
            self._has_uncommitted_marked_text = False
            self.latest_energy = 0.0

            if hasattr(self, "capsule_bar") and self.capsule_bar:
                self.capsule_bar.show()

            if hasattr(self, "platform_injector") and self.platform_injector:
                self.platform_injector.clear_cache()

            # Report decoder failure without exposing exception contents.
            def _debug_decoder(sid):
                try:
                    self._decoder_worker(sid)
                except Exception:
                    getattr(self, '_debug_hermes', lambda *a, **k: None)(sid, 'decoder', 'exception')
                    raise RuntimeError('Decoder failed; details suppressed') from None
                finally:
                    # Covers success, audio veto, focus recovery and exceptions.
                    if getattr(self, '_quiet_preview_active', False):
                        with self.typing_lock:
                            if (sid == self.current_session_id
                                    and getattr(self, 'capsule_bar', None)):
                                self._quiet_preview_done_session = sid
                                self.capsule_bar.hide_immediately()
                    if sid == self.current_session_id and not self.is_recording:
                        if getattr(self, '_has_uncommitted_marked_text', False) or not getattr(self, '_committed_in_session', False):
                            if hasattr(self, "ime_client") and self.ime_client:
                                self.ime_client.cancel()
                            self._has_uncommitted_marked_text = False
                        if getattr(self, "config", {}).get("auto_restore_prev_ime", False):
                            time.sleep(0.03)
                            try:
                                from ipc.lingdong_ipc_client import restore_previous_ime
                                restore_previous_ime()
                            except Exception:
                                pass
            self.decoder_thread = threading.Thread(target=_debug_decoder, args=(session_id,), daemon=True)
            self.decoder_thread.start()
            self._update_menubar_wave(0.0)
            threading.Thread(target=self._ui_energy_worker, args=(session_id,), daemon=True).start()
            return {"status": "started"}

    def _menubar_icon_image(self, recording):
        """状态栏图像：优先模板图（系统按深浅色自动着色），缺失时退回旧彩色图。

        优先级：
          1. 待机态 -> assets/menubar_template.png（有 @2x 时手动挂上 36px 代表图）
             或只有 assets/menubar_template@2x.png 时直接用；尺寸 18pt、
             setTemplate_(True)：macOS 只读 alpha 通道，浅色模式画黑、深色模式画白。
          2. 录音态 -> 仍用彩色 assets/menubar_icon@2x.png 并叠加红点：模板图只有
             alpha 通道，画不出红色；18pt 满幅柱体也没有空间容纳角标红点。
          3. 模板图缺失 -> 与改造前完全一致（彩色 20pt、非模板、无红点）。
        仅主线程调用。
        """
        key = '_menubar_recording_image' if recording else '_menubar_idle_image'
        cached = getattr(self, key, None)
        if cached is not None:
            return cached

        assets = os.path.join(RES_DIR, 'assets')
        tpl_1x = os.path.join(assets, 'menubar_template.png')
        tpl_2x = os.path.join(assets, 'menubar_template@2x.png')

        def _open(path):
            if not os.path.isfile(path):
                return None
            return AppKit.NSImage.alloc().initWithContentsOfFile_(path)

        def _open_template():
            """模板图：18pt、单色、setTemplate_(True)，并配齐 1x/2x 代表图。"""
            if os.path.isfile(tpl_1x):
                primary = tpl_1x
            elif os.path.isfile(tpl_2x):
                primary = tpl_2x
            else:
                return None
            image = _open(primary)
            if image is None:
                return None
            # initWithContentsOfFile_ 不配对 @2x（实测只得到 1 个 18px 代表图）：
            # 手动挂 36px 代表图并声明为 18pt，Retina 菜单栏才会 1:1 取像素，
            # 否则系统把 18px 放大 2 倍，边缘发虚。
            if primary == tpl_1x and os.path.isfile(tpl_2x):
                rep = None
                try:
                    rep = AppKit.NSImageRep.imageRepWithContentsOfFile_(tpl_2x)
                except Exception:
                    rep = None
                if rep is not None:
                    try:
                        rep.setSize_(AppKit.NSMakeSize(18.0, 18.0))
                        image.addRepresentation_(rep)
                    except Exception:
                        pass
            image.setSize_(AppKit.NSMakeSize(18.0, 18.0))
            image.setTemplate_(True)    # 单色模板：由系统反色，禁止彩色渲染
            return image

        if not recording:
            img = _open_template()
            if img is not None:
                setattr(self, key, img)
                return img

        # 录音态（或模板图缺失）：彩色旧图 20pt，录音时叠加红点
        img = _open(os.path.join(assets, 'menubar_icon@2x.png'))
        if img is not None:
            img.setSize_(AppKit.NSMakeSize(20.0, 20.0))
            img.setTemplate_(False)     # 原图是彩色图，不作为单色模板反转
            if recording:
                img.lockFocus()
                try:
                    AppKit.NSColor.colorWithSRGBRed_green_blue_alpha_(1.0, 0.16, 0.16, 1.0).setFill()
                    AppKit.NSBezierPath.bezierPathWithOvalInRect_(AppKit.NSMakeRect(14.0, 1.0, 5.0, 5.0)).fill()
                finally:
                    img.unlockFocus()
            setattr(self, key, img)
            return img

        # 连彩色旧图都没有：录音态退到模板图（单色、无红点），总比退成文字好
        img = _open_template()
        if img is None:
            print('[Menu] 未找到状态栏图标，使用文字后备', flush=True)
            return None
        setattr(self, key, img)
        return img

    def _set_menubar_icon(self, recording):
        if not self.status_item:
            return
        btn = self.status_item.button()
        if not btn:
            return
        image = self._menubar_icon_image(recording)
        if image is None:
            btn.setImage_(None)
            btn.setImagePosition_(AppKit.NSNoImage)
            btn.setTitle_('🔴灵动' if recording else '🎙️灵动')
            return
        btn.setTitle_('')
        btn.setImagePosition_(AppKit.NSImageOnly)
        btn.setImage_(image)

    def _update_menubar_wave(self, energy: float):
        # 保留原有录音更新入口；用标识上的红点表达录音状态。
        if not self.status_item:
            return
        def _apply():
            try:
                if self.is_recording:
                    self._set_menubar_icon(True)
            except Exception:
                print('[Menu] 更新录音图标失败', flush=True)
        AppKit.NSOperationQueue.mainQueue().addOperationWithBlock_(_apply)

    def _reset_menubar_icon(self):
        if not self.status_item:
            return
        def _reset():
            try:
                if not self.is_recording:
                    self._set_menubar_icon(False)
                if hasattr(self, 'status_menu') and self.status_menu and self.status_item.menu() != self.status_menu:
                    self.status_item.setMenu_(self.status_menu)
            except Exception:
                print('[Menu] 恢复状态栏图标失败', flush=True)
        AppKit.NSOperationQueue.mainQueue().addOperationWithBlock_(_reset)

    def _ui_energy_worker(self, session_id=None):
        sid = self.current_session_id if session_id is None else session_id
        last_sent = -1.0
        last_bar_time = 0.0
        processing_since = None
        while sid == self.current_session_id:
            if getattr(self, '_quiet_preview_done_session', None) == sid:
                break
            if getattr(self, '_is_secure_session', False):
                break
            quiet = (getattr(self, '_quiet_preview_session', None) == sid
                     and getattr(self, '_quiet_preview_active', False))
            if not self.is_recording:
                decoder = getattr(self, 'decoder_thread', None)
                if not quiet or not decoder or not decoder.is_alive():
                    break
                if processing_since is None:
                    processing_since = time.monotonic()
                if time.monotonic() - processing_since >= 15.0:
                    break
            bar = getattr(self, 'capsule_bar', None)
            if bar:
                level = getattr(self, '_quiet_preview_level', 0.0) if quiet else float(self.latest_energy)
                bar.update_feedback(level,
                                    processing=not self.is_recording, session_id=sid,
                                    phase=int(time.monotonic() / .30))
            curr = round(self.latest_energy, 2)
            if abs(curr - last_sent) >= 0.02 or (curr > 0.05 and abs(curr - last_sent) >= 0.01):
                last_sent = curr
                self.safe_eval_js(f"window.updateAudioEnergy({curr:.2f});")
            now = time.time()
            if now - last_bar_time > 0.05:
                last_bar_time = now
                self._update_menubar_wave(curr)
            time.sleep(0.03)
        if sid == self.current_session_id:
            if (getattr(self, '_quiet_preview_session', None) == sid
                    and getattr(self, '_quiet_preview_active', False)
                    and getattr(self, 'capsule_bar', None)):
                self.capsule_bar.hide_immediately()
            self._reset_menubar_icon()

    def _capture_worker(self):
        # Readiness and token ownership use the PCM lock; no lock spans native
        # stream open/close. A blocked device cannot queue a late recording start.
        with self.lock:
            self._capture_state = 'switching'
            self._capture_token = None

        retry_preferred_after = 0.0
        # Outcome sentinel: leave the stream so the catalogue can be rebuilt.
        refresh_needed = object()
        # A rebuild that does not surface the saved device must slow down.
        refresh_backoff = [10.0]
        # Consecutive failures opening the saved device: after a hot-plug the AUHAL
        # keeps a stale format and only a library rebuild makes it openable again.
        preferred_open_failures = [0]
        # A different headset can arrive while the old preference is absent.
        # Refresh an unseen Bluetooth topology once; output-only devices must
        # not cause a reset loop when they still expose no input after refresh.
        refreshed_bluetooth_topology = [None]

        def _open_and_loop(dev):
            token = object()
            opening_at = time.monotonic()
            opened = [False]
            ready_logged = [False]
            last_audio = [None]
            last_callback_time = [time.time()]
            with self.lock:
                self._capture_state = 'switching'
                self._capture_token = token
                self.preroll_buffer.clear()

            def invalidate():
                with self.lock:
                    opened[0] = False
                    if self._capture_token is token:
                        self._capture_token = None
                        self._capture_state = 'unavailable'
                        self.preroll_buffer.clear()

            def audio_callback(indata, frames, time_info, status):
                captured_at = time.monotonic()
                callback_time = time.time()
                pcm_float = np.frombuffer(indata, dtype=np.int16).astype(np.float32) / 32768.0
                with self.lock:
                    if self._capture_token is not token or not self.tracking_running:
                        return
                    last_callback_time[0] = callback_time
                    # 三项计数：PortAudio 状态标志 / 队列满丢弃 / 回调间隔
                    stats = self._cap_stats
                    stats['blocks'] += 1
                    if status:
                        stats['status'] += 1
                        if getattr(status, 'input_overflow', False):
                            stats['overflow'] += 1
                        if getattr(status, 'input_underflow', False):
                            stats['underflow'] += 1
                    prev_cb = self._cap_last_cb
                    self._cap_last_cb = captured_at
                    if prev_cb is not None:
                        gap_ms = int((captured_at - prev_cb) * 1000.0)
                        if gap_ms > stats['max_gap_ms']:
                            stats['max_gap_ms'] = gap_ms
                    if frames > 0 and len(pcm_float) and not status:
                        last_audio[0] = captured_at
                        if opened[0] and 0 <= time.monotonic() - captured_at <= 0.5:
                            self._capture_state = 'ready'
                            if not ready_logged[0]:
                                ready_logged[0] = True
                                print(f"[CoreAudio] ✅ 麦克风已就绪并收到音频: {dev_name}", flush=True)
                    if not self.is_recording:
                        self.preroll_buffer.append((captured_at, pcm_float))
                        return
                    try:
                        self.audio_queue.put_nowait(pcm_float)
                    except queue.Full:
                        stats['qfull'] += 1

            try:
                self.active_capture_device_id = dev
                prof = self.get_device_acoustic_profile(dev)
                self.current_acoustic_profile = prof
                with self._device_api_lock:
                    dev_name = sd.query_devices(dev)["name"] if dev is not None else "系统默认"
                print(f"[ASRDesktopEngine] 正在打开麦克风: {dev_name}", flush=True)
                stream_cm = sd.RawInputStream(
                    samplerate=16000, blocksize=320, dtype="int16", channels=1,
                    device=dev, callback=audio_callback,
                )
                try:
                    stream = stream_cm.__enter__()
                except BaseException:
                    # __enter__ starts the native stream; if that fails, __exit__ is
                    # never called, so the allocated stream must be closed here or
                    # every failed open in this retry loop leaks one.
                    closer = getattr(stream_cm, 'close', None)
                    if closer is not None:
                        try:
                            closer()
                        except Exception:
                            pass
                    raise
                try:
                    try:
                        active = stream.active
                        with self.lock:
                            opened[0] = bool(active)
                            if (active and self.tracking_running and last_audio[0] is not None
                                    and 0 <= time.monotonic() - last_audio[0] <= 0.5):
                                self._capture_state = 'ready'
                        if not active:
                            return False
                        if dev_name == getattr(self, 'saved_device_name', ''):
                            refresh_backoff[0] = 10.0
                            preferred_open_failures[0] = 0
                        check_tick = 0
                        while self.tracking_running and stream.active:
                            time.sleep(0.05)
                            check_tick += 1
                            if (time.time() - last_callback_time[0] > 1.5
                                    or time.monotonic() - (last_audio[0] if last_audio[0] is not None else opening_at) > 1.5):
                                print("[CoreAudio] 音频回调超时，麦克风暂不可用", flush=True)
                                return False
                            with self.lock:
                                if self._reopen_stream_flag and not self.is_recording:
                                    self._reopen_stream_flag = False
                                    self._capture_state = 'switching'
                                    self._capture_token = None
                                    # 只重开同一支流解决不了热插拔后的陈旧设备表：
                                    # 退出流并返回 refresh_needed，让外层重建 PortAudio
                                    # 后按新系统默认（如刚插上的有线耳麦）重选麦克风。
                                    return refresh_needed
                            if (check_tick % 20 == 0 and not self.is_recording
                                    and time.monotonic() >= refresh_cached_after):
                                # The OS may list the saved microphone while PortAudio's
                                # catalogue is stale (the real reconnect failure). Leave
                                # the stream first; the library is rebuilt between opens.
                                try:
                                    transports = _coreaudio_transports() or {}
                                except NameError:
                                    transports = {}
                                except Exception:
                                    transports = {}
                                current_saved = getattr(self, 'saved_device_name', '')
                                needs_refresh = False
                                new_bluetooth_topology = None

                                # 🎧 实时检测 macOS CoreAudio 系统默认输入设备变化（有线耳机/外置麦克风/蓝牙热插拔）
                                current_sys_default = _get_coreaudio_default_input_name()
                                last_sys_default = getattr(self, '_last_detected_sys_default', None)
                                if current_sys_default:
                                    if last_sys_default is None:
                                        self._last_detected_sys_default = current_sys_default
                                    elif current_sys_default != last_sys_default:
                                        print(f"[CoreAudio] 🎧 检测到音频输入硬件切换: '{last_sys_default}' -> '{current_sys_default}'", flush=True)
                                        self._last_detected_sys_default = current_sys_default
                                    # 统一判定：选麦固定（含重启恢复的 saved_device_name / selected_device_id）
                                    # 或蓝牙分离时，绝不因系统默认不一致反切重开流，避免触发 CoreAudio 死锁与切换提示。
                                    current_saved_is_bt = bool(
                                        current_saved and _device_transport_type(current_saved) == "bluetooth"
                                    )
                                    sys_def_is_bt = _device_transport_type(current_sys_default) == "bluetooth"
                                    if _should_hot_switch_to_sys_default(
                                            dev_name=dev_name,
                                            current_sys_default=current_sys_default,
                                            explicit_pick=getattr(self, '_explicit_device_pick', False),
                                            split_bt_audio=getattr(self, 'split_bt_audio', False),
                                            selected_device_id=getattr(self, 'selected_device_id', None),
                                            saved_device_name=current_saved,
                                            sys_default_is_bt=sys_def_is_bt,
                                            saved_device_is_bt=current_saved_is_bt):
                                        print(f"[CoreAudio] 🎧 当前打开麦克风 '{dev_name}' 与系统默认 '{current_sys_default}' 不一致，触发热切", flush=True)
                                        needs_refresh = True
                                if current_saved and current_saved in transports:
                                    try:
                                        with self._device_api_lock:
                                            listed = [d['name'] for d in sd.query_devices()]
                                    except Exception:
                                        listed = []
                                    needs_refresh = needs_refresh or current_saved not in listed
                                if (not needs_refresh and transports
                                        and not getattr(self, 'split_bt_audio', False)
                                        and not getattr(self, '_explicit_device_pick', False)
                                        and self.selected_device_id is None):
                                    # Do not limit discovery to the remembered name:
                                    # a replacement headset may be missing from this
                                    # process's catalogue while the OS already sees it.
                                    try:
                                        with self._device_api_lock:
                                            inputs = [d['name'] for d in sd.query_devices()
                                                      if d['max_input_channels'] > 0]
                                    except Exception:
                                        # An uncertain catalogue is not a topology change.
                                        # Leave the healthy stream alone and retry later.
                                        continue
                                    bluetooth_names = tuple(sorted(
                                        name for name, code in transports.items()
                                        if code in ('blue', 'blea')
                                        and not any(bad in name.lower() for bad in
                                                    ('virtual', 'oray', 'iphone', '连续互通', 'continuity'))))
                                    if not bluetooth_names:
                                        refreshed_bluetooth_topology[0] = None
                                    elif (current_saved not in inputs
                                          and not any(name in inputs for name in bluetooth_names)
                                          and bluetooth_names != refreshed_bluetooth_topology[0]):
                                        needs_refresh = True
                                        new_bluetooth_topology = bluetooth_names
                                if needs_refresh:
                                    with self.lock:
                                        # A recording can start while querying the OS.
                                        # Claim the switch before closing, never interrupt it.
                                        if self.is_recording:
                                            continue
                                        self._capture_state = 'switching'
                                        self._capture_token = None
                                        if new_bluetooth_topology is not None:
                                            refreshed_bluetooth_topology[0] = new_bluetooth_topology
                                    return refresh_needed
                            if (check_tick % 20 == 0 and not self.is_recording
                                    and time.monotonic() >= retry_preferred_after):
                                if self.selected_device_id is None:
                                    try:
                                        saved_name = getattr(self, 'saved_device_name', '')
                                        if (saved_name and getattr(self, 'split_bt_audio', False)
                                                and not getattr(self, '_explicit_device_pick', False)):
                                            # 分离收音优先：同上，不让已保存的蓝牙耳机麦把正在
                                            # 跑的电脑麦/有线麦流切回去。偏好本身保留。
                                            try:
                                                if _device_transport_type(saved_name) == 'bluetooth':
                                                    saved_name = ''
                                            except Exception:
                                                pass
                                        if saved_name:
                                            with self._device_api_lock:
                                                devices = sd.query_devices()
                                            matches = [i for i, d in enumerate(devices)
                                                       if d['max_input_channels'] > 0 and d['name'] == saved_name]
                                            pref = matches[0] if len(matches) == 1 else None
                                            if not matches:
                                                # The remembered headset may have been replaced.
                                                # Apply the same automatic fallback as before open;
                                                # keep the persisted preference and reject ambiguity.
                                                pref = self.get_preferred_device()
                                        else:
                                            pref = self.get_preferred_device()
                                        if pref is not None:
                                            with self._device_api_lock:
                                                preferred_name = sd.query_devices(pref)['name']
                                            if pref != dev or preferred_name != dev_name:
                                                with self.lock:
                                                    if self.is_recording:
                                                        continue
                                                    self._capture_state = 'switching'
                                                    self._capture_token = None
                                                print("[CoreAudio] 自动收音设备已变化，正在切换麦克风", flush=True)
                                                break
                                    except Exception:
                                        pass
                    finally:
                        # Invalidated BEFORE native close, including errors and stop.
                        invalidate()
                finally:
                    # stop()+close() the native stream exactly once after enter succeeded.
                    try:
                        stream_cm.__exit__(None, None, None)
                    except Exception:
                        # stop() raises when the device vanished mid-stream, and sounddevice's
                        # __exit__ does stop() then close(): the exception skips close(), the
                        # AUHAL stays bound to the device, and reopening it fails (-10851).
                        closer = getattr(stream_cm, 'close', None)
                        if closer is not None:
                            try:
                                closer()
                            except Exception:
                                pass
                        print("[CoreAudio] 流停止失败，已强制关闭句柄以释放设备", flush=True)
            finally:
                # Also covers constructor/enter failures before the inner finally.
                invalidate()

        # 🛡️ 硬件热插拔与设备断开自愈循环（AirPods 入盒断开自动秒级无缝回退 MacBook 内置麦）
        refresh_cached_after = 0.0
        while self.tracking_running:
            failed_preferred = False
            try:
                target_device = self.selected_device_id
                with self._device_api_lock:
                    dev_list = sd.query_devices()
                saved_name = getattr(self, 'saved_device_name', '')
                matches = []
                if (saved_name and getattr(self, 'split_bt_audio', False)
                        and not getattr(self, '_explicit_device_pick', False)):
                    # 🎧 分离收音优先：已保存的是蓝牙耳机麦时，本循环不按它选设备，
                    # 交给 get_preferred_device 的分离分支（有线优先、其次内置）。
                    # 这里只跳过“使用”，不删偏好——关掉分离后仍按它回连。
                    try:
                        if _device_transport_type(saved_name) == 'bluetooth':
                            saved_name = ''
                    except Exception:
                        pass
                if saved_name:
                    matches = [i for i, dev in enumerate(dev_list)
                               if dev["max_input_channels"] > 0 and dev["name"] == saved_name]
                    target_device = matches[0] if len(matches) == 1 else None
                    self.selected_device_id = target_device
                if target_device is not None:
                    if target_device >= len(dev_list) or dev_list[target_device]["max_input_channels"] <= 0:
                        print("[CoreAudio] ⚠️ 检测到麦克风离线/断开，秒级自动回退内置麦克风", flush=True)
                        target_device = None
                        self.selected_device_id = None
                if (target_device is not None and getattr(self, 'split_bt_audio', False)
                        and not getattr(self, '_explicit_device_pick', False)):
                    # 🎧 分离收音优先：启动恢复的或历史留下的选择若是蓝牙耳机麦，一律不用它收音，
                    # 交给 get_preferred_device 的分离分支（有线优先、其次内置）。
                    # 只有用户当场在菜单点过（_explicit_device_pick）才尊重蓝牙麦。
                    try:
                        is_bluetooth_target = (_device_transport_type(dev_list[target_device]['name'])
                                               == 'bluetooth')
                    except Exception:
                        is_bluetooth_target = False
                    if is_bluetooth_target:
                        print("[CoreAudio] 🎧 分离收音生效：忽略已保存的蓝牙耳机麦，改用电脑麦/有线麦（偏好保留）", flush=True)
                        target_device = None
                        self.selected_device_id = None

                if saved_name and matches and time.monotonic() < retry_preferred_after:
                    # A present-but-silent preferred device is not a usable fallback.
                    builtins = [i for i, d in enumerate(dev_list)
                                if d['max_input_channels'] > 0
                                and _device_transport_type(d['name']) == 'builtin']
                    if len(builtins) != 1:
                        with self.lock:
                            self._capture_state = 'unavailable'
                        time.sleep(0.25)
                        continue
                    target_device = builtins[0]
                    self.selected_device_id = None
                if target_device is None:
                    target_device = self.get_preferred_device()
                if target_device is None:
                    # None opens an uncontrolled system default, not “no device”.
                    with self.lock:
                        self._capture_state = 'unavailable'
                    time.sleep(0.25)
                    continue

                failed_preferred = bool(saved_name and target_device is not None
                    and 0 <= target_device < len(dev_list)
                    and dev_list[target_device]['name'] == saved_name)
                outcome = _open_and_loop(target_device)
                if outcome is refresh_needed:
                    print("[CoreAudio] 系统已有目标麦克风但音频库列表陈旧，重建一次设备列表", flush=True)
                    with self._device_api_lock:
                        try:
                            sd._terminate()
                            sd._initialize()
                        except Exception:
                            pass
                    refresh_cached_after = time.monotonic() + refresh_backoff[0]
                    refresh_backoff[0] = min(120.0, refresh_backoff[0] * 3)
                    if self.tracking_running:
                        time.sleep(0.25)
                elif outcome is False:
                    if saved_name:
                        retry_preferred_after = time.monotonic() + 5.0
                    if self.tracking_running:
                        time.sleep(0.25)
            except Exception as first_err:
                if not self.tracking_running:
                    break
                if failed_preferred:
                    preferred_open_failures[0] += 1
                if failed_preferred and preferred_open_failures[0] >= 2:
                    # Opening the saved device failed twice in a row while it is still
                    # listed: rebuild the library in-process instead of retrying forever.
                    print("[CoreAudio] 目标麦克风连续两次打不开，重建音频库后重试", flush=True)
                    with self._device_api_lock:
                        try:
                            sd._terminate()
                            sd._initialize()
                        except Exception:
                            pass
                    preferred_open_failures[0] = 0
                    refresh_cached_after = time.monotonic() + refresh_backoff[0]
                    refresh_backoff[0] = min(120.0, refresh_backoff[0] * 3)
                    with self.lock:
                        self._capture_state = 'unavailable'
                    time.sleep(0.25)
                    continue
                if failed_preferred or time.monotonic() < retry_preferred_after:
                    # Try the unique built-in input, retaining the saved preference.
                    if failed_preferred:
                        retry_preferred_after = time.monotonic() + 5.0
                    with self.lock:
                        self._capture_state = 'unavailable'
                    time.sleep(0.25)
                    continue
                print(f"[CoreAudio] ⚡️麦克风热插拔自愈 ([详情已隐藏])，正在重置并无缝回退内置麦...", flush=True)
                try:
                    with self._device_api_lock:
                        sd._terminate()
                    # A failed initialize has no matching terminate (PortAudio API).
                    # Retry it here, before querying or opening another device.
                    while self.tracking_running:
                        try:
                            with self._device_api_lock:
                                sd._initialize()
                            break
                        except Exception:
                            print("[CoreAudio] 音频初始化重试: [详情已隐藏]", flush=True)
                            time.sleep(0.25)
                    if not self.tracking_running:
                        break
                    self.selected_device_id = None
                    fallback_dev = self.get_preferred_device()
                    if fallback_dev is None:
                        with self.lock:
                            self._capture_state = 'unavailable'
                        time.sleep(0.25)
                        continue
                    outcome = _open_and_loop(fallback_dev)
                    if outcome is refresh_needed and self.tracking_running:
                        # Recovery streams can discover a stale catalogue too.
                        # They have already closed before requesting this reset;
                        # do not consume the topology marker without rebuilding.
                        print("[CoreAudio] 系统已有目标麦克风但音频库列表陈旧，重建一次设备列表", flush=True)
                        with self._device_api_lock:
                            sd._terminate()
                        # Match exceptional recovery's initialize accounting:
                        # a failed initialize has no instance to terminate again.
                        while self.tracking_running:
                            try:
                                with self._device_api_lock:
                                    sd._initialize()
                                break
                            except Exception:
                                print("[CoreAudio] 音频初始化重试: [详情已隐藏]", flush=True)
                                time.sleep(0.25)
                        refresh_cached_after = time.monotonic() + refresh_backoff[0]
                        refresh_backoff[0] = min(120.0, refresh_backoff[0] * 3)
                        if self.tracking_running:
                            time.sleep(0.25)
                except Exception as e:
                    print(f"[CoreAudio] 麦克风自愈重试: [详情已隐藏]", flush=True)
                    time.sleep(0.25)

    def _erase_live_draft(self, session_id=None):
        """Discard only a verifiably unchanged draft owned by this session."""
        with self.typing_lock:
            if session_id is not None and session_id != self.current_session_id:
                return False
            if not self.typed_in_seg:
                return True
            injector = getattr(self, 'platform_injector', None)
            try:
                ok = (not getattr(self, '_is_secure_session', False)
                      and not getattr(self, '_seg_frozen_by_cmd_a', False)
                      and not getattr(self, '_confirm_delete_dialog_open', False)
                      and injector and injector.replace_verified_text(
                          getattr(self, '_session_focus_anchor', None),
                          getattr(self, '_draft_cursor', None), self.typed_in_seg, ''))
            except Exception:
                ok = False
            if not ok:
                self._seg_frozen_by_cmd_a = True
                if hasattr(self, 'safe_eval_js'):
                    self.safe_eval_js("window.showHudTip('无法核对输入位置和文字，已取消删除');")
                return False
            self.typed_in_seg = ''
            self._draft_cursor = None
            return True

    # [DEBUG-HERMES] Temporary, fixed-field, content-free diagnostics.
    def _debug_hermes(self, session_id, stage, reason, **fields):
        try:
            allowed = {"samples", "duration_ms", "below_threshold", "stream_len", "final_len", "fallback", "focus", "commit", "recovery", "frozen", "dialog", "draft_matches"}
            stages = {"audio", "recognition", "focus", "commit", "decoder", "typing", "finalize"}
            reasons = {"too_short", "low_energy", "noise_gate", "accepted", "result", "checked", "secure", "unknown", "committed", "recovery", "exception", "no_speech", "already_frozen", "cursor_failed", "cursor_exception", "replace_failed", "replace_exception", "replace_cursor_mismatch", "replace_content_unreadable", "replace_content_mismatch", "replace_ax_not_settable", "replace_selection_set_failed", "replace_selection_verify_failed", "replace_write_failed"}
            reasons.add('stream_deferred_target_policy')
            reasons |= {'stream_deferred_unverifiable', 'append_only_correction',
                        'stream_deferred_capability', 'deferred_caret_rejected', 'cmd_a_freeze',
                        'final_short_fallback', 'draft_kept_over_final'}
            reasons |= {'empty_text', 'nonlexical_text', 'weak_single_char', 'no_voice_activity', 'empty_commit'}
            reasons |= {f'replace_cursor_{stage}_{detail}' for stage in (1, 2)
                        for detail in ('focus_initial', 'secure', 'range_unreadable', 'text_unreadable',
                                       'selection', 'bounds', 'focus_final', 'surrogate', 'exception',
                                       'unavailable', 'position_mismatch')}
            if type(session_id) is not int or stage not in stages or reason not in reasons:
                return
            safe = []
            for key in sorted(fields):
                value = fields[key]
                if key in {'frozen', 'dialog', 'draft_matches'} and type(value) is not bool:
                    continue
                if key in allowed and type(value) in (int, bool):
                    safe.append(f"{key}={int(value)}")
            print(f"[DEBUG-HERMES] session={session_id} stage={stage} reason={reason} " + " ".join(safe), flush=True)
        except Exception:
            pass

    def _debug_fixed_phrase_stage(self, session_id, stage, text, previous=None,
                                  is_session_end=False, ran=True):
        """Opt-in fixed-phrase comparison: numeric outcomes only, never content."""
        try:
            with self.typing_lock:
                if (type(session_id) is not int
                        or type(getattr(self, '_fixed_phrase_probe_session', None)) is not int
                        or type(getattr(self, 'current_session_id', None)) is not int
                        or session_id != self._fixed_phrase_probe_session
                        or session_id != self.current_session_id
                        or getattr(self, '_is_secure_session', False)):
                    return
                if (type(stage) is not str or stage not in {'recognition', 'rules', 'polish', 'send'}
                        or type(text) is not str or len(text) > 512
                        or type(is_session_end) is not bool or type(ran) is not bool
                        or (previous is not None and (type(previous) is not str or len(previous) > 512))):
                    return
                segment = getattr(self, 'session_segment_count', 0)
                if type(segment) is not int or not 0 <= segment <= 1000:
                    return
                # Ignore punctuation/spacing only; retain all letters, digits and emoji.
                body = re.sub(r'[\s，,。．.！？!?；;：:、]+', '', text)
                expected = '测试一下语音输入是否正常看看长句子会不会丢字'
                changed, delta = -1, 0
                if previous is not None:
                    before = re.sub(r'[\s，,。．.！？!?；;：:、]+', '', previous)
                    changed, delta = int(body != before), len(body) - len(before)
                print(f'[FIXED-PHRASE-PROBE] session={session_id} segment={segment} '
                      f'stage={stage} end={int(is_session_end)} ran={int(ran)} '
                      f'body_len={len(body)} match={int(body == expected)} '
                      f'changed={changed} delta={delta}', flush=True)
        except Exception:
            # Diagnostics cannot expose exception text or alter input/recovery behavior.
            pass

    def _preserve_unfinalized_draft(
        self,
        session_id=None,
        fallback_text: str = "",
        reason: str = "unfinalized",
        tip: str = "草稿未完成定稿，已暂存到历史菜单，需要时可手动恢复",
        freeze_segment: bool = True,
    ) -> bool:
        """清理未提交的下划线草稿，并将当前可见草稿（typed_in_seg 或流式 marked draft 或 fallback）保留到恢复区。"""
        ime_to_cancel = None
        saved_draft = False
        with self.typing_lock:
            if ((session_id is not None and session_id != self.current_session_id)
                    or getattr(self, '_is_secure_session', False)
                    or getattr(self, '_session_cancelled', False)):
                return False
            had_marked = bool(getattr(self, '_has_uncommitted_marked_text', False))
            marked_draft = getattr(self, '_current_marked_draft', '') or ''
            draft = (self.typed_in_seg or marked_draft or (fallback_text or '')).strip()
            self.typed_in_seg = ''
            self._current_marked_draft = ''
            self._has_uncommitted_marked_text = False
            self._draft_cursor = None
            if had_marked or marked_draft:
                ime_to_cancel = getattr(self, "ime_client", None)
            if draft:
                with self._history_lock:
                    if not hasattr(self, '_recovery_texts'):
                        self._recovery_texts = []
                    if not self._recovery_texts or self._recovery_texts[0] != draft:
                        self._recovery_texts.insert(0, draft)
                if freeze_segment:
                    self._stream_recovery_blocked = True
                    self._seg_frozen_by_cmd_a = True
                saved_draft = True
                getattr(self, '_debug_hermes', lambda *a, **k: None)(
                    session_id, 'commit', 'recovery', commit=False, recovery=True,
                    frozen=bool(freeze_segment),
                    dialog=bool(getattr(self, '_confirm_delete_dialog_open', False)),
                    draft_matches=False, reason=reason,
                )
                try:
                    self._update_history_menu()
                except Exception:
                    pass
                try:
                    if hasattr(self, 'safe_eval_js') and tip:
                        self.safe_eval_js(f"window.showHudTip('{tip}', 5000);")
                except Exception:
                    pass
                if hasattr(self, 'capsule_bar') and self.capsule_bar:
                    try:
                        self.capsule_bar.hide_immediately()
                    except Exception:
                        pass
        if ime_to_cancel is not None:
            try:
                ime_to_cancel.cancel()
            except Exception:
                pass
        return saved_draft

    def _finalize_speech_segment(
        self, full_audio: np.ndarray, fallback: str = "", is_session_end: bool = False, session_id: int = None
    ):
        """Pass 2：停顿换气或录音结束时，使用 SenseVoiceSmall 完成标点定稿与同音校正并替换流式草稿"""
        voiceprint = getattr(self, '_voiceprint_session', None)
        try:
            if session_id is not None and session_id != self.current_session_id:
                print(f"[ASR定稿] 丢弃已过期会话定稿 (session #{session_id} != 当前 #{self.current_session_id})", flush=True)
                return

            if getattr(self, '_session_cancelled', False):
                print(f"[ASR定稿] 会话 #{session_id} 已被用户取消，丢弃定稿", flush=True)
                return

            # 🛡️ 密码框隐私安全硬保护：若当前位于密码框，严禁定稿、严禁上屏、严禁写历史与终端日志
            if getattr(self, "_is_secure_session", False):
                print("[ASR定稿] 🔒 密码框保护：丢弃定稿，不写入历史与日志", flush=True)
                return

            if hasattr(self, "platform_injector") and self.platform_injector:
                try:
                    curr_ctx = self.platform_injector.get_focused_context(max_chars=1, force_refresh=True)
                    if curr_ctx and curr_ctx.get("is_secure", False):
                        with self.typing_lock:
                            if session_id is not None and session_id != self.current_session_id:
                                return
                            self._is_secure_session = True
                            print("[ASR定稿] 🔒 密码框保护：当前焦点位于密码框，丢弃定稿，严禁上屏及写入历史", flush=True)
                            if self.typed_in_seg:
                                self._erase_live_draft(session_id=session_id)
                        return
                except Exception:
                    pass

            if voiceprint is not None:
                if (type(session_id) is not int or session_id != voiceprint.session_id
                        or getattr(self, '_seg_frozen_by_cmd_a', False)
                        or getattr(self, '_confirm_delete_dialog_open', False)):
                    return
                result = voiceprint.process(full_audio, is_session_end, self._capture_token)
                # The fourth enrollment sentence is only staged inside process(); it is
                # not visible on disk until the publication section below commits it.
                staged = result == 'enrollment_ready'
                # Native/model calls can yield; never publish an old device/session decision.
                if (session_id != self.current_session_id
                        or getattr(self, '_is_secure_session', False)
                        or getattr(self, '_seg_frozen_by_cmd_a', False)
                        or getattr(self, '_confirm_delete_dialog_open', False)):
                    # Dropping the decision must also drop the staged profile file:
                    # it holds biometric anchors and is never published from here.
                    if staged:
                        try: voiceprint.discard_enrollment()
                        except Exception: pass
                    return
                if self._capture_token is not voiceprint.device_token:
                    voiceprint.invalid = True
                    result = 'device_changed'
                allowed = {'accepted', 'rejected', 'uncertain', 'quality_insufficient',
                           'model_error', 'device_changed', 'session_invalid',
                           'enrollment_use_hold', 'enrollment_inconsistent', 'challenge_failed',
                           'enrollment_progress', 'challenge_required', 'enrolled',
                           'enrollment_ready', 'storage_error', 'duplicate_sample'}
                if type(result) is not str or result not in allowed:
                    result = 'model_error'
                if staged and result != 'enrollment_ready':
                    # Decision dropped the staged profile: never leave it on disk.
                    try: voiceprint.discard_enrollment()
                    except Exception: pass
                    staged = False
                # Serialize publication with cancel/start, not with model inference.
                # Cancellation takes _start_lock before typing_lock; keep that order.
                with self._start_lock:
                    with self.typing_lock:
                        if (session_id != self.current_session_id
                                or self._session_cancelled
                                or self._voiceprint_session is not voiceprint
                                or getattr(self, '_is_secure_session', False)):
                            if staged:
                                try: voiceprint.discard_enrollment()
                                except Exception: pass
                            return
                        if staged:
                            # Enrollment commits here or not at all: a cancel either took
                            # this section first (old profile kept) or waits for the result.
                            try:
                                result = voiceprint.commit_enrollment()
                            except Exception:
                                result = 'storage_error'
                            finally:
                                if result != 'enrolled':
                                    try: voiceprint.discard_enrollment()
                                    except Exception: pass
                    print(f'[VOICEPRINT] session={session_id} result={result}', flush=True)
                    self._voiceprint_result(result)
                if result not in ('accepted', 'uncertain'):
                    with self.typing_lock:
                        if hasattr(self, "ime_client") and self.ime_client:
                            self.ime_client.cancel()
                        self._has_uncommitted_marked_text = False
                        self.typed_in_seg = ''
                        self._draft_cursor = None
                    return

            # [DEBUG-HERMES] No waveforms or text are logged.
            debug = getattr(self, '_debug_hermes', lambda *a, **k: None)

            def preserve_rejected_draft():
                # An audio veto is not a successful finalization. Preserve visible draft
                # (including streaming marked text) and cancel any dangling underline.
                self._preserve_unfinalized_draft(
                    session_id=session_id,
                    fallback_text="",
                    reason="rejected_draft",
                    tip="草稿未完成定稿，请核对屏幕文字；需要时从历史菜单恢复",
                    freeze_segment=True,
                )

            if len(full_audio) < 1800:
                debug(session_id, 'audio', 'too_short', samples=len(full_audio), duration_ms=len(full_audio)*1000//16000)
                preserve_rejected_draft()
                return
            rms = float(np.sqrt(np.mean(full_audio ** 2)))
            max_amp = float(np.max(np.abs(full_audio)))

            prof = getattr(self, "current_acoustic_profile", None) or self.get_device_acoustic_profile()

            if max_amp < prof["vad_min_amp"] or rms < prof["vad_min_rms"]:
                debug(session_id, 'audio', 'low_energy', samples=len(full_audio), duration_ms=len(full_audio)*1000//16000, below_threshold=True)
                preserve_rejected_draft()
                return
            debug(session_id, 'audio', 'accepted', samples=len(full_audio), duration_ms=len(full_audio)*1000//16000, below_threshold=False)

            # 🛡️ 纯静音底噪过滤（绝不误杀两字/四字短语，只要峰值振幅 >= 0.006 均放行）
            if self.noise_isolation and prof["noise_isolation_enabled"] and not self.whisper_boost:
                if rms < 0.0006 and max_amp < 0.006:
                    print(f"[ASR定稿] 🛡️ 近场人声聚焦：已过滤纯静音底噪 (rms={rms:.5f}, amp={max_amp:.4f})", flush=True)
                    debug(session_id, 'audio', 'noise_gate', samples=len(full_audio), duration_ms=len(full_audio)*1000//16000, below_threshold=True)
                    preserve_rejected_draft()
                    return

            # Explicit local diagnostic consent: one complete bound test session only.
            # Disabled unless the process was started with an exact output directory.
            import os
            probe_audio_original = None
            probe_audio_dir = os.environ.get('LINGDONG_FIXED_PHRASE_AUDIO_DIR', '')
            if (probe_audio_dir and type(session_id) is int and session_id > 0
                    and getattr(self, '_fixed_phrase_probe_session', None) == session_id
                    and is_session_end is True
                    and getattr(self, 'session_segment_count', -1) == 0
                    and not getattr(self, '_fixed_phrase_audio_attempted', False)):
                self._fixed_phrase_audio_attempted = True
                if len(full_audio) <= 20 * 16000:
                    probe_audio_original = full_audio.copy()
                else:
                    print(f"[FIXED-PHRASE-AUDIO] status=skipped_duration session={session_id}", flush=True)
            probe_audio_attempt = 1

            # 智能声学前端增强：
            # 1. 去除直流偏置（保留 100% 原始人声波形与元音基频，杜绝任何滑动滤波对声音基频的损耗）
            full_audio = full_audio - float(np.mean(full_audio))
            # 2. 仅对有线麦做高频预加重 α=0.45；蓝牙耳机(如 soundcore C50i)/内置麦严禁开启预加重，防止削弱"我的"低频元音
            if prof["pre_emphasis"] > 0 and len(full_audio) > 2:
                alpha = prof["pre_emphasis"]
                emphasized = np.empty_like(full_audio)
                emphasized[0] = full_audio[0]
                emphasized[1:] = full_audio[1:] - alpha * full_audio[:-1]
                full_audio = emphasized
                rms = float(np.sqrt(np.mean(full_audio ** 2)))
                max_amp = float(np.max(np.abs(full_audio)))

            # 3. 基于当前硬件档案的平滑归一化防爆音（使用 P99 分位数抑制偶发按键/喷麦瞬态尖刺，防止整体增益被扼杀）
            target_sv_rms = prof["target_rms"]
            if rms < target_sv_rms:
                max_sv_boost = prof["max_sv_boost"]
                rms_boost = min(max_sv_boost, target_sv_rms / max(0.0001, rms))
                p99_amp = float(np.percentile(np.abs(full_audio), 99.5)) if len(full_audio) > 100 else max_amp
                effective_amp = max(0.001, max(max_amp * 0.45, p99_amp))
                peak_limit_boost = 0.92 / effective_amp
                boost = min(rms_boost, max(1.0, peak_limit_boost))
                full_audio = np.clip(full_audio * boost, -0.95, 0.95).astype(np.float32)

            probe_audio_model_input = full_audio
            sv_text = self._transcribe_with_sensevoice(full_audio, streaming_hint=fallback)
            if session_id is not None and session_id != self.current_session_id:
                return

            # 🎯【长句弱电平自适应 AGC 重试】
            # 若说话时长 >= 1.0 秒，但首轮未识别出中文（可能因蓝牙麦微型收音电平极弱），执行二次 AGC 增益重试
            if len(full_audio) >= 9600 and self.current_language == "zh" and (not sv_text or not re.search(r"[\u4e00-\u9fa5]", sv_text)):
                if prof["type"] != "builtin" or rms >= 0.003:
                    retry_boost = np.clip(full_audio * 2.0, -0.96, 0.96).astype(np.float32)
                    retry_text = self._transcribe_with_sensevoice(retry_boost, streaming_hint=fallback)
                    if session_id is not None and session_id != self.current_session_id:
                        return
                    if retry_text and re.search(r"[\u4e00-\u9fa5]", retry_text):
                        print("[SenseVoice] 🎯 弱音 AGC 增益补偿成功", flush=True)
                        sv_text = retry_text
                        probe_audio_model_input = retry_boost
                        probe_audio_attempt = 2

            if probe_audio_original is not None and not getattr(self, '_is_secure_session', False):
                try:
                    from fixed_phrase_audio_probe import save_pair
                    save_pair(probe_audio_dir, probe_audio_original, probe_audio_model_input,
                              session=session_id, segment=0, profile_type=prof.get('type', 'unknown'),
                              asr_attempt=probe_audio_attempt)
                    print(f"[FIXED-PHRASE-AUDIO] status=saved session={session_id} segment=0 samples={len(probe_audio_original)}", flush=True)
                except Exception:
                    # Do not echo paths, audio, text, or exception payloads.
                    print(f"[FIXED-PHRASE-AUDIO] status=failed session={session_id} segment=0", flush=True)

            quiet_final_only = (voiceprint is not None or (getattr(self, '_quiet_preview_session', None) == self.current_session_id
                                and getattr(self, '_quiet_preview_active', False)))
            best_text = sv_text if (sv_text and sv_text.strip()) else ('' if quiet_final_only else fallback)
            probe = getattr(self, '_debug_fixed_phrase_stage', lambda *a, **k: None)
            probe(session_id, 'recognition', best_text, is_session_end=is_session_end)
            _diag_text('recognition', session_id, best_text, getattr(self, '_focused_screen_text', ''))
            # [DEBUG-HERMES] Recognition lengths, never recognition content.
            debug(session_id, 'recognition', 'result', stream_len=len(fallback), final_len=len(sv_text or ''), fallback=not quiet_final_only and not bool(sv_text and sv_text.strip()))
            if not best_text or not best_text.strip():
                if quiet_final_only:
                    # Hidden low-quality partials are never silently promoted to final.
                    # Keep a lexical partial as unconfirmed, memory-only recovery.
                    with self.typing_lock:
                        if ((session_id is not None and session_id != self.current_session_id)
                                or getattr(self, '_is_secure_session', False)):
                            return
                        if self.typed_in_seg:
                            preserve_rejected_draft()
                        elif isinstance(fallback, str) and re.search(r'[\u4e00-\u9fa5a-zA-Z0-9]', fallback):
                            with self._history_lock:
                                if not hasattr(self, '_recovery_texts'):
                                    self._recovery_texts = []
                                if not self._recovery_texts or self._recovery_texts[0] != fallback:
                                    self._recovery_texts.insert(0, fallback)
                            self._stream_recovery_blocked = True
                            self._seg_frozen_by_cmd_a = True
                            self._update_history_menu()
                            debug(session_id, 'commit', 'recovery', commit=False, recovery=True)
                            self.safe_eval_js("window.showHudTip('这句未得到定稿，未确认草稿已放入恢复区', 5000);")
                    debug(session_id, 'finalize', 'empty_text', commit=False)
                    return
                if self.typed_in_seg:
                    self._erase_live_draft(session_id=session_id)
                    if hasattr(self, "capsule_bar") and self.capsule_bar:
                        self.capsule_bar.finalize_and_hide("")
                debug(session_id, 'finalize', 'empty_text', commit=False)
                return

            # 过滤轻微环境底噪/喷麦造成的 SenseVoice 常见无意义噪点幻觉（如 "."、"The."、"。"）
            stripped_candidate = best_text.strip()
            if not re.search(r"[\u4e00-\u9fa5a-zA-Z0-9]", stripped_candidate):
                # A rejected final does not authorize deleting an already-visible draft.
                preserve_rejected_draft()
                debug(session_id, 'finalize', 'nonlexical_text', commit=False)
                return

            # 文本长度和常见英语词不能证明是噪声；短英文和数字也可能是有效输入。
            # 继续使用前面的能量门限及下面的人声活动检测。
            # 过滤流式完全空白时的单字弱音幻觉（如 "其"、"嗯"、"啊" 等底噪突变）
            if not fallback and len(stripped_candidate) <= 1 and rms < 0.003 and not re.search(r"[a-zA-Z0-9]", stripped_candidate):
                print("[ASR定稿] 🛡️ 拦截流式无字时的单字弱音幻觉", flush=True)
                debug(session_id, 'finalize', 'weak_single_char', commit=False)
                return

            # 🛡️ 零输入幻觉拦截：若流式跟字为空且 VAD（外置麦已预置 24x 轻声增强）未检测到真实人声，严禁单字幻觉上屏
            if not fallback and not self.has_speech_activity(full_audio):
                print("[ASR定稿] 🛡️ 拦截无有效语音时的孤立词幻觉", flush=True)
                debug(session_id, 'finalize', 'no_voice_activity', commit=False)
                return

            # 用户已明确选择“宁可多字”：Pass2 常把整句截成半句，而 Pass1 流式已经
            # 拿到更完整的同一句。只有两者字符高度重合且都够长时才改用它，
            # 避免把两句互不相干的结果强行拼接。
            if (not quiet_final_only and isinstance(fallback, str) and isinstance(sv_text, str)
                    and fallback.strip() and sv_text.strip()):
                norm_stream = re.sub(r'[\s，,。．.！？!?；;：:、]+', '', fallback)
                norm_final = re.sub(r'[\s，,。．.！？!?；;：:、]+', '', sv_text)
                n_stream, n_final = len(norm_stream), len(norm_final)
                if (n_stream >= 4 and n_final >= 1 and n_stream - n_final >= 2
                        and n_final <= n_stream * 0.6):
                    shared = sum(min(norm_final.count(ch), norm_stream.count(ch)) for ch in set(norm_final))
                    # 定稿只剩 4 个字以内、流式却有 8 个字以上时，几乎一定是 Pass2 截断
                    # 或串行识别，此时不再要求两边字符重合（用户选择“宁可多字”）。
                    if shared >= max(1, int(n_final * 0.6)) or (n_stream >= 8 and n_final <= 4):
                        best_text = fallback
                        debug(session_id, 'recognition', 'final_short_fallback',
                              stream_len=n_stream, final_len=n_final)

            # 方案 B：已去除框内语音指令改写，整句直接按原意定稿处理

            # Keep references local to this call; never retain diagnostic text on self.
            probe_recognized = best_text
            # 3. 定稿前先跑规则去口癖与场景变脸，结合当前屏幕上下文做同音纠错
            ctx = self.get_current_context()
            screen_ctx_text = getattr(self, "_focused_screen_text", "")

            # 屏幕上下文只用于润色参考，不再对正文做写死的同音替换（2.3.34 移除「立项」偏置）。

            pre_clean = clean_disfluency(
                best_text, add_end_punct=False, is_final=True, is_session_end=is_session_end, context_category=ctx
            )
            best_text = pre_clean
            probe(session_id, 'rules', pre_clean, previous=probe_recognized, is_session_end=is_session_end)
            _diag_text('after_bias_and_rules', session_id, best_text, screen_ctx_text)
            probe_polish_ran = False
            if self.qwen_ready and len(pre_clean) >= 8 and re.search(r"[\u4e00-\u9fa5]", pre_clean):
                probe_polish_ran = True
                # 只有用户显式选定的“文档/搜索”场景算改写授权；auto 自动识别到同类
                # 场景仍走保字判定。用白名单而不是 != 'auto'：配置里出现 null/未知值时
                # 绝不能意外放开改写授权。
                explicit_rewrite = getattr(self, 'context_mode', 'auto') in ('document', 'search')
                polished = llm_thinking_polish(pre_clean, context_category=ctx, screen_context=screen_ctx_text,
                                              allow_shorten=explicit_rewrite)
                if session_id is not None and session_id != self.current_session_id:
                    return
                if polished:
                    polished_text = adapt_text_for_context(normalize_end_punct(polished), ctx)
                    if not explicit_rewrite:
                        # 交付前再核一次：场景适配本身也可能删字（如搜索/文档场景去前缀），
                        # 普通输入要求交付文本不比规则文本短，否则退回规则文本。
                        if (sum(1 for c in polished_text if c.isalnum())
                                < sum(1 for c in pre_clean if c.isalnum())):
                            polished_text = pre_clean
                    best_text = polished_text

            probe(session_id, 'polish', best_text, previous=pre_clean,
                  is_session_end=is_session_end, ran=probe_polish_ran)
            _diag_text('after_polish', session_id, best_text, screen_ctx_text)

            # Commit and session handover share typing_lock; model inference stays outside it.
            with self.typing_lock:
                if session_id is not None and session_id != self.current_session_id:
                    return
                if getattr(self, "_is_secure_session", False) or getattr(self, '_session_cancelled', False):
                    return
                # Rules/polish can veto all text after a visible partial was sent.
                # Preserve that draft, never an empty final or a successful history item.
                if not best_text or not best_text.strip():
                    preserve_rejected_draft()
                    debug(session_id, 'finalize', 'empty_commit', commit=False)
                    return
                # 定稿上屏前核对焦点锚点与密码框状态（绕过 0.8s 缓存），焦点已切走则转入恢复区绝不跨窗写错应用
                target_ok, target_reason = self._check_commit_target_valid(session_id=session_id)
                if not target_ok:
                    if hasattr(self, "ime_client") and self.ime_client:
                        try:
                            self.ime_client.cancel()
                        except Exception:
                            pass
                    self._has_uncommitted_marked_text = False
                    if target_reason == "secure_field":
                        self._is_secure_session = True
                        print("[ASR定稿] 🔒 定稿前复核发现焦点已切入密码框，丢弃定稿且不写入历史", flush=True)
                        return
                    print("[ASR定稿] ⚠️ 定稿前焦点已离开录音起始窗口，拦截跨窗上屏并转入恢复区", flush=True)
                    debug(session_id, 'commit', 'recovery', commit=False, recovery=True,
                          frozen=False, dialog=False, draft_matches=False, reason='focus_mismatch')
                    self._stream_recovery_blocked = True
                    self._seg_frozen_by_cmd_a = True
                    with self._history_lock:
                        if not hasattr(self, '_recovery_texts'):
                            self._recovery_texts = []
                        self._recovery_texts.insert(0, best_text)
                    self.typed_in_seg = ''
                    self._draft_cursor = None
                    self._update_history_menu()
                    self.safe_eval_js("window.showHudTip('焦点已切换，定稿已暂存到历史菜单，可手动恢复', 5000);")
                    if hasattr(self, "capsule_bar") and self.capsule_bar:
                        self.capsule_bar.hide_immediately()
                    return
                # 'send' describes the candidate before dispatch, not destination readback.
                probe(session_id, 'send', best_text, previous=best_text, is_session_end=is_session_end)

            # 释放 typing_lock 执行定稿 IPC（内部会分段加锁），防止 socket 等待锁死其他路径
            self._sync_live_typing(
                best_text, is_final=True, is_session_end=is_session_end, already_cleaned=True, session_id=session_id
            )

            with self.typing_lock:
                if session_id is not None and session_id != self.current_session_id:
                    return
                if getattr(self, "_is_secure_session", False) or getattr(self, '_session_cancelled', False):
                    return
                if (getattr(self, '_seg_frozen_by_cmd_a', False)
                        or getattr(self, '_confirm_delete_dialog_open', False)
                        or (self.typed_in_seg != best_text
                            and not (getattr(self, '_draft_kept_over_final', False) and self.typed_in_seg))):
                    # Never treat a stale partial as the final result or touch the
                    # uncertain target again. Recovery is memory-only, user-copy.
                    debug(session_id, 'commit', 'recovery', commit=False, recovery=True,
                          frozen=bool(getattr(self, '_seg_frozen_by_cmd_a', False)),
                          dialog=bool(getattr(self, '_confirm_delete_dialog_open', False)),
                          draft_matches=self.typed_in_seg == best_text)
                    self._stream_recovery_blocked = True
                    self._seg_frozen_by_cmd_a = True
                    with self._history_lock:
                        if not hasattr(self, '_recovery_texts'):
                            self._recovery_texts = []
                        self._recovery_texts.insert(0, best_text)
                    self.typed_in_seg = ''
                    self._draft_cursor = None
                    self._update_history_menu()
                    if getattr(self, '_last_commit_status', None) in ('timeout', 'unknown', 'send_error'):
                        self.safe_eval_js("window.showHudTip('定稿回执超时，请先核对屏幕；未上屏可在历史菜单恢复', 5000);")
                    else:
                        self.safe_eval_js("window.showHudTip('上屏失败，请在历史菜单恢复定稿', 5000);")
                    return
                committed = self.typed_in_seg
                if committed:
                    self.last_committed_seg = committed
                    self.last_committed_cursor = getattr(self, '_draft_cursor', None)
                    self._draft_cursor = None
                    self.last_committed_time = time.time()
                    if hasattr(self, "platform_injector") and self.platform_injector:
                        self.platform_injector.release_focus_anchor(getattr(self, "last_committed_focus_anchor", None))
                        self.last_committed_focus_anchor = self.platform_injector.capture_focus_anchor()
                        if not self.platform_injector.is_focus_anchor_matched(getattr(self, '_session_focus_anchor', None)):
                            self.last_committed_cursor = None
                    self._draft_kept_over_final = False
                    self.backspace_count_after_commit = 0
                    self.session_segment_count += 1
                    self.last_segment_ended_with_punct = committed[-1] in "。？！；，"
                    self.typed_in_seg = ""
                    debug(session_id, 'commit', 'committed', commit=True, recovery=False)
                    print(f"[ASR定稿] 上屏字符数: {len(committed)}", flush=True)
                    self._add_to_history(committed)
                    if hasattr(self, "capsule_bar") and self.capsule_bar:
                        self.capsule_bar.finalize_and_hide(committed)
                else:
                    debug(session_id, 'finalize', 'empty_commit', commit=False)

        except Exception as exc:
            print(f"[ASR定稿] ⚠️ 定稿阶段发生异常 ({type(exc).__name__})，已隔离异常并保留草稿到恢复区", flush=True)
            try:
                self._preserve_unfinalized_draft(
                    session_id=session_id,
                    fallback_text=fallback or "",
                    reason=f"finalize_error:{type(exc).__name__}",
                    tip="本句定稿遇到异常，草稿已暂存到历史菜单，可继续说话",
                    freeze_segment=False,
                )
            except Exception:
                pass
        finally:
            if voiceprint is not None:
                try:
                    voiceprint.finish_segment()
                except Exception:
                    pass

    def _decoder_worker(self, session_id: int):
        try:
            self._decoder_worker_body(session_id)
        except Exception as exc:
            print(f"[Decoder] ❌ 解码线程发生致命异常 ({type(exc).__name__})，已转入显式失败态并保留草稿", flush=True)
            self._decoder_failed_session = session_id
            stopped_now = False
            try:
                with self.typing_lock:
                    with self.lock:
                        if session_id == self.current_session_id and self.is_recording:
                            self.is_recording = False
                            self.latest_energy = 0.0
                            stopped_now = True
            except Exception:
                pass
            try:
                self._preserve_unfinalized_draft(
                    session_id=session_id,
                    fallback_text="",
                    reason=f"decoder_fatal:{type(exc).__name__}",
                    tip="语音解码异常中断，草稿已暂存到历史菜单，请重试",
                    freeze_segment=True,
                )
            except Exception:
                pass
            if stopped_now:
                try:
                    self._reset_menubar_icon()
                except Exception:
                    pass
                try:
                    self.safe_eval_js("window.setRecordingState(false);", session=session_id)
                except Exception:
                    pass
                try:
                    self.safe_eval_js("window.showHudTip('语音解码异常中断，请重试', 5000);", session=session_id)
                except Exception:
                    pass

    def _decoder_worker_body(self, session_id: int):
        """双阶段混合流式架构：
        Pass 1: Zipformer 真正 80ms 毫秒级跟字出屏（字跟着声音走，毫无卡顿）
        Pass 2: 760ms 停顿换气触发 SenseVoiceSmall 智能断句（中途分句用逗号，录音结束用句号）
        """
        speech_buffer = []
        speech_blocks = 0
        silence_consecutive_blocks = 0
        endpoint_stable_blocks = 0
        noise_floor = 0.0008
        running_gain = None
        last_partial = ""
        from quiet_preview import QuietPreviewState
        preview_policy = QuietPreviewState()
        visual_meter = _VisualEnergyMeter()
        feedback_enabled = getattr(self, '_quiet_preview_session', None) == session_id
        # 小声判定数字自证（只记数值；绝不记录音频与正文）：
        # 用来区分"用户确实说得轻"与"小声门槛对正常音量也偏高"。
        qdiag = {'session': session_id, 'blocks': 0, 'sum': 0.0, 'max': 0.0,
                 'demand_sum': 0.0, 'snr_sum': 0.0, 'quiet_blocks': 0,
                 'normal_blocks': 0, 'target_rms': 0.0, 'type': 'unknown'}
        self._quiet_diag = qdiag
        # Each worker owns the stream captured for its session; never dereference
        # the shared stream after a slow decode or finalization.
        with self.lock:
            if session_id != self.current_session_id:
                return
            stream = self.stream
            audio_queue = self.audio_queue

        while self.is_recording and session_id == self.current_session_id:
            try:
                chunk = audio_queue.get(timeout=0.02)
            except queue.Empty:
                continue
            if session_id != self.current_session_id:
                break

            # 每块都读最新设备档案：音频块只会在采集线程打开新设备、写好档案之后才到，换设备后第一句也用对参数
            prof = getattr(self, "current_acoustic_profile", None) or self.get_device_acoustic_profile()
            if running_gain is None:
                running_gain = prof["running_gain_init"]

            raw_rms = float(np.sqrt(np.mean(chunk ** 2))) if len(chunk) > 0 else 0.0
            visual_energy = visual_meter.observe_chunk(chunk)
            self.latest_energy = visual_energy

            # 动态环境底噪基准跟踪 (在录音初始或停顿期间动态校准环境底噪)
            if speech_blocks == 0 or silence_consecutive_blocks >= 6:
                noise_floor = noise_floor * 0.94 + min(0.012, raw_rms) * 0.06

            if feedback_enabled:
                _q_target = prof.get('target_rms', .088)
                _q_min = prof.get('vad_min_rms', .0002)
                # 方案 D 原生输入法架构：开启胶囊与光标处实时滚动字幕，仅在声纹录入/核验未决时保持抑制
                preview_policy.force_normal()
                # 数字统计只在与 QuietPreviewState 相同的条件下累计，便于逐句复核判定。
                if raw_rms > max(_q_min, 1e-6) and _q_target > 0 and np.isfinite(raw_rms):
                    _q_demand = _q_target / max(raw_rms, 1e-6)
                    _q_snr = raw_rms / max(noise_floor, 1e-6)
                    qdiag['blocks'] += 1
                    qdiag['sum'] += raw_rms
                    qdiag['demand_sum'] += _q_demand
                    qdiag['snr_sum'] += _q_snr
                    qdiag['max'] = max(qdiag['max'], raw_rms)
                    qdiag['target_rms'] = _q_target
                    qdiag['type'] = prof.get('type', 'unknown')
                    if _q_demand >= 6.0 and _q_snr <= 6.0:
                        qdiag['quiet_blocks'] += 1
                    else:
                        qdiag['normal_blocks'] += 1
                with self.typing_lock:
                    if session_id != self.current_session_id:
                        return
                    self._quiet_preview_active = (preview_policy.suppress or getattr(self, '_voiceprint_session', None) is not None)
                    self._quiet_preview_latched = preview_policy.mode == 'quiet'
                    if self._quiet_preview_mode != preview_policy.mode:
                        # Fixed state enumeration plus numeric levels only; never log text or audio.
                        print(f'[QUIET-PREVIEW] session={session_id} mode={preview_policy.mode} '
                              f'rms={raw_rms:.5f} noise={noise_floor:.5f} target={_q_target:.5f} '
                              f'demand={_q_target / max(raw_rms, 1e-6):.2f} '
                              f'snr={raw_rms / max(noise_floor, 1e-6):.2f} '
                              f'type={prof.get("type", "unknown")}', flush=True)
                    self._quiet_preview_mode = preview_policy.mode
                    self._quiet_preview_level = visual_energy

            # 实时自适应语音增益 (Real-Time Pre-ASR AGC)
            target_rms = prof.get("target_rms", 0.088)
            active_threshold = 0.0035 if prof["type"] == "builtin" else 0.00006

            # 近场人声聚焦降噪门限算法 (防旁边看视频/旁人说话串音，同时无损适配 40-60cm 正常办公视距)
            if self.noise_isolation and prof["noise_isolation_enabled"] and not self.whisper_boost:
                if prof["type"] == "builtin":
                    # 笔记本开放阵列麦：主讲人声门限 0.0006，信噪比 >= 1.08，保护首句/弱音流式实时出字
                    vocal_gate_threshold = max(0.0006, noise_floor * 1.08)
                    snr = raw_rms / max(1e-4, noise_floor)
                    is_active_speech = (raw_rms > vocal_gate_threshold) and (snr > 1.08)
                    if is_active_speech:
                        instant_gain = min(prof["max_boost_gain"], target_rms / max(0.001, raw_rms))
                    else:
                        instant_gain = 1.0
                else:
                    vocal_gate_threshold = max(0.0003, noise_floor * 1.05)
                    snr = raw_rms / max(1e-4, noise_floor)
                    is_active_speech = (raw_rms > vocal_gate_threshold) and (snr > 1.05)
                    if is_active_speech:
                        instant_gain = min(prof["max_boost_gain"], target_rms / max(0.0005, raw_rms))
                    else:
                        instant_gain = 1.0
            else:
                # 耳机/外置麦克风通道：快起音高灵敏线性补偿，增益上限按设备档案
                max_boost_gain = prof["max_boost_gain"]
                snr = raw_rms / max(1e-4, noise_floor)
                if (snr > 1.05 or prof["type"] != "builtin") and raw_rms > active_threshold:
                    if raw_rms < target_rms:
                        instant_gain = min(max_boost_gain, target_rms / max(0.0001, raw_rms))
                    else:
                        instant_gain = 1.0
                else:
                    instant_gain = 1.0

            # 快起音 (Fast-Attack 20ms) + 平滑释音：避免硬件降噪门开启瞬间前 200ms 音量过低导致句首误识为英文噪音
            if instant_gain > running_gain:
                running_gain = running_gain * 0.50 + instant_gain * 0.50
            else:
                running_gain = running_gain * 0.85 + instant_gain * 0.15

            # 仅对有线麦流式通道做轻度高频预加重 (α=0.32)；蓝牙/内置保持原始线性频谱（对标 WeType deliverPCM）
            if prof["pre_emphasis"] > 0 and len(chunk) > 2:
                emph_chunk = np.empty_like(chunk)
                emph_chunk[0] = chunk[0]
                emph_chunk[1:] = chunk[1:] - 0.32 * chunk[:-1]
                proc_chunk = np.clip(emph_chunk * running_gain, -0.98, 0.98).astype(np.float32)
            else:
                proc_chunk = np.clip(chunk * running_gain, -0.98, 0.98).astype(np.float32)

            # 实时麦克风电平调试输出
            if self.mic_debug:
                now_t = time.time()
                if now_t - getattr(self, "_last_mic_debug_time", 0.0) >= 0.5:
                    self._last_mic_debug_time = now_t
                    dev_name = (
                        sd.query_devices(self.selected_device_id)["name"]
                        if self.selected_device_id is not None
                        else "系统默认"
                    )
                    status_lbl = "有效识别电平" if raw_rms > active_threshold else "环境底噪"
                    print(
                        f"[MicDebug] 设备: {dev_name} | 原始RMS: {raw_rms:.5f} | 动态增益: {running_gain:.1f}x | 补偿电平: {self.latest_energy:.2f} ({status_lbl})",
                        flush=True,
                    )

            # 1. 喂入流式预览识别器（Pass 1：Zipformer 毫秒级跟字）
            curr_partial = ""
            if stream is not None:
                try:
                    stream.accept_waveform(16000, proc_chunk)
                    while self.online_recognizer.is_ready(stream):
                        self.online_recognizer.decode_stream(stream)
                    res = self.online_recognizer.get_result(stream)
                    curr_partial = res.strip() if isinstance(res, str) else str(res).strip()
                except Exception:
                    pass

            # 2. 核心流式跟字上屏：保留 100% 原始未压缩音频 chunk 给 SenseVoice 高精识别
            speech_buffer.append(chunk)

            partial_changed = bool(curr_partial and curr_partial != last_partial)
            if partial_changed:
                last_partial = curr_partial
                speech_blocks += 1
                silence_consecutive_blocks = 0
                try:
                    if not parse_voice_command(curr_partial):
                        self._sync_live_typing(curr_partial, is_final=False, session_id=session_id)
                except Exception as exc:
                    print(f"[Decoder] ⚠️ 流式预览异常 ({type(exc).__name__})，跳过本帧并保持解码运行", flush=True)
            elif curr_partial:
                speech_blocks += 1
                silence_consecutive_blocks = 0
            else:
                silence_consecutive_blocks += 1
                if silence_consecutive_blocks >= 400 and not self.is_hold_to_talk:
                    print("[ASRDesktopEngine] 连续静音超时 8 秒，自动停止以防误输入", flush=True)
                    def stop_silent_session():
                        result = self.stop_recording(expected_session_id=session_id)
                        if result.get("status") == "stopped":
                            with self._start_lock:
                                with self.typing_lock:
                                    if session_id == self.current_session_id and not self.is_recording:
                                        self.safe_eval_js("window.setRecordingState(false);")
                    threading.Thread(target=stop_silent_session, daemon=True).start()
                    break

            # 3. 神经声学语境停顿检测（Pass 2）：
            # 仅在双击常开（自由畅谈模式）下允许中途换气断句；
            # 长按 Option (Hold-to-Talk) 模式下严格保持单句完整不断句，杜绝中途切断导致句首文字在定稿时重复出现！
            # Endpoint can coexist with a cumulative, non-empty partial. Count
            # stable endpoint blocks separately; a changed partial starts anew.
            try:
                endpoint = (not self.is_hold_to_talk
                            and (getattr(self, '_voiceprint_session', None) is None
                                 or self._voiceprint_session.mode != 'enroll')
                            and not (feedback_enabled and preview_policy.suppress)
                            and stream is not None
                            and self.online_recognizer.is_endpoint(stream))
            except Exception as exc:
                print(f"[Decoder] ⚠️ 端点检测异常 ({type(exc).__name__})，忽略本次断句", flush=True)
                endpoint = False
            endpoint_stable_blocks = (endpoint_stable_blocks + 1
                                      if endpoint and not partial_changed else 0)
            should_mid_finalize = (
                endpoint
                and speech_blocks >= 20
                and len(last_partial) >= 3
                and (silence_consecutive_blocks >= 45 or endpoint_stable_blocks >= 45)
            )
            if should_mid_finalize:
                if speech_buffer and session_id == self.current_session_id:
                    full_audio = np.concatenate(speech_buffer)
                    # 中途换气分句标记：H3（切段切断字）只有这一条路径能咬人，
                    # 打出来才知道到底分没分、分在多长的音频上。只打数值。
                    print(f"[SEG-SPLIT] session={session_id} mid_finalize=1 "
                          f"samples={len(full_audio)} silence_blocks={silence_consecutive_blocks}", flush=True)
                    # 换气分句：is_session_end=False，绝不打句号
                    self._finalize_speech_segment(
                        full_audio, fallback=last_partial, is_session_end=False, session_id=session_id
                    )
                speech_buffer = []
                speech_blocks = 0
                endpoint_stable_blocks = 0
                last_partial = ""
                with self.lock:
                    if session_id != self.current_session_id:
                        return
                    self._seg_frozen_by_cmd_a = False
                    self._stream_recovery_blocked = False
                    if stream is not None:
                        try:
                            self.online_recognizer.reset(stream)
                            stream.accept_waveform(16000, self._prewarm_zeros)
                        except Exception as exc:
                            print(f"[Decoder] ⚠️ 流式状态复位异常 ({type(exc).__name__})", flush=True)

        if session_id != self.current_session_id:
            print(f"[Decoder] 会话 #{session_id} 已过期 (当前 #{self.current_session_id})，丢弃末尾定稿", flush=True)
            return

        # 4. 录音停止时，将队列中残留的最后几个音频切片迅速排空并并入 buffer
        while not audio_queue.empty():
            try:
                speech_buffer.append(audio_queue.get_nowait())
            except queue.Empty:
                break

        # 5. 用户停止录音：对末尾剩余音频执行最终定稿（is_session_end=True -> 句末打句号'。'或问号'？'）
        # 只要采集到了哪怕一个短语的音频数据 (>= 2000 samples 约 0.125 秒)，均交由阿里 SenseVoice 高精定稿，绝不丢字！
        total_samples = sum(len(c) for c in speech_buffer) if speech_buffer else 0
        # [DEBUG-HERMES] Capture segments discarded before finalization.
        if total_samples < 2000:
            getattr(self, '_debug_hermes', lambda *a, **k: None)(session_id, 'audio', 'too_short', samples=total_samples, duration_ms=total_samples*1000//16000)
        if total_samples >= 2000 and speech_buffer and session_id == self.current_session_id:
            full_audio = np.concatenate(speech_buffer)
            # 🛡️ 静音拦截：若 Pass 1 流式从未识别出任何字词，且 VAD（外置麦已含 24x 增益）判定为静音/底噪，直接跳过定稿上屏
            if speech_blocks == 0 and not last_partial and not self.has_speech_activity(full_audio):
                getattr(self, '_debug_hermes', lambda *a, **k: None)(session_id, 'audio', 'no_speech', samples=total_samples, duration_ms=total_samples*1000//16000)
                # 只打印电平数值（不含音频内容），用于区分"麦克风没声音"和"门槛太高"
                try:
                    _rms = float(np.sqrt(np.mean(full_audio ** 2)))
                    _amp = float(np.max(np.abs(full_audio)))
                    _prof = getattr(self, 'current_acoustic_profile', None) or {}
                    print(f"[ASR定稿] 🤫 判定静音: rms={_rms:.5f} peak={_amp:.4f} 门槛rms={_prof.get('vad_min_rms')} 门槛peak={_prof.get('vad_min_amp')}", flush=True)
                    if _rms < 1e-6 and _amp < 1e-6:
                        print("[CoreAudio] ⚠️ 麦克风录入音频全为 0 (底层硬件可能已静音或切到新设备)，标记重新拉取输入设备", flush=True)
                        with self.lock:
                            self._reopen_stream_flag = True
                except Exception:
                    print("[ASR定稿] 🤫 全程未检测到有效人声，已自动拦截静音底噪，跳过定稿", flush=True)
            else:
                self._finalize_speech_segment(
                    full_audio, fallback=last_partial, is_session_end=True, session_id=session_id
                )
        else:
            # The decoder's short-tail veto bypasses the finalizer.
            # Preserve visible draft (typed_in_seg or streaming marked text) and clear underline.
            self._preserve_unfinalized_draft(
                session_id=session_id,
                fallback_text="",
                reason="short_tail_veto",
                tip="草稿未完成定稿，请核对屏幕文字；需要时从历史菜单恢复",
                freeze_segment=True,
            )

    def stop_recording(self, expected_session_id=None, expected_press=None):
        with self._start_lock:
            if expected_press is not None:
                with self.lock:
                    expected_session_id = expected_press['session']
                if expected_session_id is None:
                    return {"status": "not_recording"}
            with self.typing_lock:
                if not self.is_recording or (expected_session_id is not None and expected_session_id != self.current_session_id):
                    return {"status": "not_recording"}
                stopping_session_id = self.current_session_id

        print("[ASRDesktopEngine] 停止倾听", flush=True)
        # 🛡️ 松手尾音防截断（自适应硬件延迟缓冲：蓝牙无线 260ms 吸收网络时延，有线/内置 150-160ms）
        prof = getattr(self, "current_acoustic_profile", None) or self.get_device_acoustic_profile()
        time.sleep(prof.get("tail_buffer_s", 0.16))
        with self.typing_lock:
            if stopping_session_id != self.current_session_id or not self.is_recording:
                return {"status": "not_recording"}
            with self.lock:
                self.is_recording = False
                self.latest_energy = 0.0
                # 定格本句的采集计数（此后回调只走预录分支，会继续累加）
                _cap_snapshot = dict(getattr(self, '_cap_stats', None) or {})
        self._reset_menubar_icon()
        try:
            print(f"[CAP-STATS] session={stopping_session_id} blocks={_cap_snapshot.get('blocks')} "
                  f"status={_cap_snapshot.get('status')} overflow={_cap_snapshot.get('overflow')} "
                  f"underflow={_cap_snapshot.get('underflow')} qfull={_cap_snapshot.get('qfull')} "
                  f"max_gap_ms={_cap_snapshot.get('max_gap_ms')}", flush=True)
        except Exception:
            pass
        try:
            # 本句小声判定汇总：只有数值，不含音频、正文或设备隐私。
            _q = getattr(self, '_quiet_diag', None) or {}
            if _q.get('session') == stopping_session_id and _q.get('blocks'):
                _n = _q['blocks']
                print(f"[QUIET-STATS] session={stopping_session_id} blocks={_n} "
                      f"mean_rms={_q['sum'] / _n:.5f} max_rms={_q['max']:.5f} "
                      f"mean_demand={_q['demand_sum'] / _n:.2f} mean_snr={_q['snr_sum'] / _n:.2f} "
                      f"target={_q.get('target_rms', 0.0):.5f} type={_q.get('type')} "
                      f"quiet_blocks={_q['quiet_blocks']} normal_blocks={_q['normal_blocks']}", flush=True)
        except Exception:
            pass

        # 等待后台解码线程迅速完成末句定稿与增量覆盖
        if hasattr(self, "decoder_thread") and self.decoder_thread and self.decoder_thread.is_alive():
            self.decoder_thread.join(timeout=0.45)

        with self.typing_lock:
            if stopping_session_id != self.current_session_id:
                return {"status": "stopped"}
            if hasattr(self, "platform_injector") and self.platform_injector:
                self.platform_injector.clear_cache()
                if (not (getattr(self, "decoder_thread", None) and self.decoder_thread.is_alive())
                        and getattr(self, "_session_focus_anchor", None)):
                    self.platform_injector.release_focus_anchor(self._session_focus_anchor)
                    self._session_focus_anchor = None

            # Close this session's preview even when finalization is still
            # running or the final result will be kept for manual recovery.
            if hasattr(self, "capsule_bar") and self.capsule_bar:
                if (getattr(self, '_quiet_preview_session', None) == stopping_session_id
                        and getattr(self, '_quiet_preview_active', False)
                        and getattr(self, 'decoder_thread', None) and self.decoder_thread.is_alive()
                        and not getattr(self, '_is_secure_session', False)):
                    self.capsule_bar.update_feedback(0., processing=True,
                                                     session_id=stopping_session_id, phase=0)
                else:
                    self.capsule_bar.hide_immediately()

        return {"status": "stopped"}


# ---------------------------------------------------------------------------
# 独立设置窗口（微信输入法式）：菜单只留「⚙️ 设置…」入口，分类设置搬进原生窗口。
# 窗口自身不保存任何设置状态，每个控件都直接驱动既有 engine 方法/属性，
# 因此菜单勾选、config 持久化与窗口控件天然共用同一份真值。
# ---------------------------------------------------------------------------
SETTINGS_WINDOW_TITLE = "灵动输入法 设置"
SETTINGS_WINDOW_WIDTH = 470.0
SETTINGS_ROW_HEIGHT = 28.0
SETTINGS_GROUP_HEADER = 26.0  # 组标题 + 间距的估算值，真机高度由内容撑开
SETTINGS_GROUP_SPACING = 10.0
SETTINGS_EDGE = 16.0
SETTINGS_CONTENT_WIDTH = SETTINGS_WINDOW_WIDTH - 2 * SETTINGS_EDGE
SETTINGS_LABEL_WIDTH = 96.0
SETTINGS_CONTROL_WIDTH = 236.0

# NSControl 只有 tag（没有 representedObject），用 tag 把回调映射回语义 key。
SETTINGS_TAG_ORB = 1
SETTINGS_TAG_CAPSULE = 2
SETTINGS_TAG_LEVEL = 10
SETTINGS_TAG_SKIN = 11
SETTINGS_TAG_RESET = 12
SETTINGS_TAG_LANGUAGE = 20
SETTINGS_TAG_CONTEXT = 21
SETTINGS_TAG_RECORD = 22
SETTINGS_TAG_DEVICE = 30
SETTINGS_TAG_SPLIT = 31
SETTINGS_TAG_BOOST = 32
SETTINGS_TAG_ISOLATION = 33
SETTINGS_TAG_DEBUG = 34
SETTINGS_TAG_HISTORY = 40
SETTINGS_TAG_QUIT = 41
SETTINGS_TAG_VOICEPRINT = 42
SETTINGS_TAG_HOTKEY = 43
SETTINGS_TAG_ACCESSIBILITY = 44

SETTINGS_TOGGLE_TAGS = {
    SETTINGS_TAG_ORB: "orb_visible",
    SETTINGS_TAG_CAPSULE: "show_capsule",
    SETTINGS_TAG_SPLIT: "split_bt_audio",
    SETTINGS_TAG_BOOST: "whisper_boost",
    SETTINGS_TAG_ISOLATION: "noise_isolation",
    SETTINGS_TAG_DEBUG: "mic_debug",
}
SETTINGS_POPUP_TAGS = {
    SETTINGS_TAG_LEVEL: "level",
    SETTINGS_TAG_SKIN: "skin",
    SETTINGS_TAG_LANGUAGE: "language",
    SETTINGS_TAG_CONTEXT: "context",
    SETTINGS_TAG_DEVICE: "device",
}
SETTINGS_BUTTON_TAGS = {
    SETTINGS_TAG_RESET: "reset_position",
    SETTINGS_TAG_RECORD: "record_key",
    SETTINGS_TAG_HISTORY: "history",
    SETTINGS_TAG_QUIT: "quit",
    SETTINGS_TAG_VOICEPRINT: "voiceprint",
    SETTINGS_TAG_HOTKEY: "hotkey_menu",
    SETTINGS_TAG_ACCESSIBILITY: "accessibility",
}
SETTINGS_CHECKBOX_KEYS = ("orb_visible", "show_capsule", "split_bt_audio",
                          "whisper_boost", "noise_isolation", "mic_debug")
SETTINGS_POPUP_KEYS = ("level", "skin", "language", "context")
# 快捷键说明（三行合成一个只读文字区块，不占三个控件位）
SETTINGS_HINT_KEY = "hint_block"
SETTINGS_HINT_FONT_SIZE = 11.0

SETTINGS_SKIN_OPTIONS = (("wave", "流体声纹波浪"), ("particle", "3D 粒子流体球"))
SETTINGS_LANGUAGE_OPTIONS = (("zh", "中英双语模式 (ZH)"), ("en", "纯英文模式 (EN)"))
SETTINGS_LEVEL_OPTIONS = (("0", "全局置顶浮动"), ("1", "桌面底层防误触"))
SETTINGS_CONTEXT_OPTIONS = (
    ("auto", "智能自适应"), ("social", "轻松社交"), ("document", "公文写作"),
    ("developer", "程序员模式"), ("search", "快速搜索"),
)


class SettingsActionHelper(AppKit.NSObject):
    """设置窗口所有控件的 target：只做 tag → 语义 key 的转译，逻辑全在 engine。"""
    engine = None

    def _settings_tag(self, sender):
        try:
            return int(sender.tag())
        except Exception:
            return None

    def settingToggle_(self, sender):
        key = SETTINGS_TOGGLE_TAGS.get(self._settings_tag(sender))
        if not key or self.engine is None:
            return
        try:
            desired = sender.state() == AppKit.NSControlStateValueOn
        except Exception:
            return
        self.engine.apply_settings_toggle(key, bool(desired))

    def settingPopup_(self, sender):
        key = SETTINGS_POPUP_TAGS.get(self._settings_tag(sender))
        if not key or self.engine is None:
            return
        try:
            item = sender.selectedItem()
            value = item.representedObject() if item is not None else None
        except Exception:
            return
        if value is None and key != "device":
            return
        self.engine.apply_settings_popup(key, value)

    def settingButton_(self, sender):
        key = SETTINGS_BUTTON_TAGS.get(self._settings_tag(sender))
        engine = self.engine
        if not key or engine is None:
            return
        if key == "reset_position":
            engine.snap_to_bottom_right()
        elif key == "record_key":
            engine.start_voice_key_recording()
        elif key == "history":
            engine.popup_history_menu(None, sender)
        elif key == "voiceprint":
            # 设置窗口里的「声音档案」复用原状态栏子菜单（同一份条目与勾选逻辑）
            popup = getattr(engine, "popup_voiceprint_menu", None)
            if callable(popup):
                popup(None, sender)
        elif key == "hotkey_menu":
            popup = getattr(engine, "popup_hotkey_menu", None)
            if callable(popup):
                popup(None, sender)
        elif key == "accessibility":
            request = getattr(engine, "request_accessibility_permission_again", None)
            if callable(request):
                request()
        elif key == "quit":
            helper = getattr(engine, "menu_helper", None)
            if helper is not None:
                helper.quitApp_(sender)


class SettingsWindowController:
    """独立原生设置窗口：首次打开构建，关闭后复用同一实例（不重复建控件）。

    非模态 + NSPanel + orderFrontRegardless：打开时不 activate 应用、不抢键盘焦点。
    """

    def __init__(self, engine):
        self.engine = engine
        self.panel = None
        self.root = None
        self.action_helper = None
        self.groups = []
        self.controls = {}
        self._syncing = False

    # ---- 生命周期 ---------------------------------------------------------
    def show(self):
        def _show():
            if self.panel is None and not self.build():
                return
            self.refresh_device_popup()
            self.apply_snapshot()
            try:
                # 关键：不走 makeKeyAndOrderFront，窗口出现但不激活、不打断输入
                self.panel.orderFrontRegardless()
            except Exception:
                print("[Settings] 设置窗口显示失败", flush=True)

        AppKit.NSOperationQueue.mainQueue().addOperationWithBlock_(_show)
        return True

    def build(self):
        try:
            self.controls = {}
            self.groups = []
            self.action_helper = SettingsActionHelper.alloc().init()
            self.action_helper.engine = self.engine

            self._build_orb_group()
            self._build_input_group()
            self._build_audio_group()
            self._build_hotkey_group()
            self._build_other_group()

            width = SETTINGS_WINDOW_WIDTH
            height = self._estimated_height()
            panel = AppKit.NSPanel.alloc().initWithContentRect_styleMask_backing_defer_(
                AppKit.NSMakeRect(0, 0, width, height),
                AppKit.NSWindowStyleMaskTitled
                | AppKit.NSWindowStyleMaskClosable
                | AppKit.NSWindowStyleMaskMiniaturizable,
                AppKit.NSBackingStoreBuffered, False,
            )
            panel.setTitle_(SETTINGS_WINDOW_TITLE)
            # 关闭后对象存活，再次打开复用同一窗口，杜绝重复创建控件
            panel.setReleasedWhenClosed_(False)
            panel.setFloatingPanel_(True)
            panel.setHidesOnDeactivate_(False)
            panel.setBecomesKeyOnlyIfNeeded_(True)
            panel.setLevel_(AppKit.NSFloatingWindowLevel)
            try:
                panel.setMinSize_(AppKit.NSMakeSize(width, 360))
                panel.center()
            except Exception:
                pass

            content = AppKit.NSView.alloc().initWithFrame_(
                AppKit.NSMakeRect(0, 0, width, height))
            panel.setContentView_(content)
            root = self._make_stack(vertical=True, spacing=SETTINGS_GROUP_SPACING)
            content.addSubview_(root)
            for index, entry in enumerate(self.groups):
                if index:
                    line = self._separator()
                    if line is not None:
                        root.addArrangedSubview_(line)
                root.addArrangedSubview_(entry["box"])
            # Auto Layout：根 stack 左右上贴边，高度由分组内容自然撑开
            try:
                AppKit.NSLayoutConstraint.activateConstraints_([
                    root.leadingAnchor().constraintEqualToAnchor_constant_(content.leadingAnchor(), SETTINGS_EDGE),
                    root.trailingAnchor().constraintEqualToAnchor_constant_(content.trailingAnchor(), -SETTINGS_EDGE),
                    root.topAnchor().constraintEqualToAnchor_constant_(content.topAnchor(), -SETTINGS_EDGE),
                ])
            except Exception as exc:
                print(f"[Settings] 约束装配失败，退回默认排布: {type(exc).__name__}", flush=True)
            try:
                content.layoutSubtreeIfNeeded()
                fitted = root.fittingSize().height
                if fitted and fitted > 40:
                    height = fitted + 2 * SETTINGS_EDGE
                    panel.setContentSize_(AppKit.NSMakeSize(width, height))
                    content.setFrameSize_(AppKit.NSMakeSize(width, height))
                    content.layoutSubtreeIfNeeded()
            except Exception as exc:
                print(f"[Settings] 自适应高度失败，用估算高度: {type(exc).__name__}", flush=True)
            try:
                panel.center()  # 定稿尺寸后再居中，避免高估/低估导致偏出屏幕
            except Exception:
                pass

            self.root = root
            self.panel = panel
            self.refresh_device_popup()
            self.apply_snapshot()
            print("[Settings] 独立设置窗口已构建", flush=True)
            return True
        except Exception as exc:
            # 任何 AppKit 资源缺失都只降级报错，绝不让菜单点击把主进程带崩
            print(f"[Settings] 设置窗口构建失败: {type(exc).__name__}", flush=True)
            self.panel = None
            self.root = None
            self.groups = []
            self.controls = {}
            return False

    # ---- 控件铺装 ---------------------------------------------------------
    def _make_stack(self, vertical=True, spacing=8.0):
        stack = AppKit.NSStackView.alloc().initWithFrame_(AppKit.NSMakeRect(0, 0, 100, 100))
        stack.setOrientation_(
            AppKit.NSUserInterfaceLayoutOrientationVertical if vertical
            else AppKit.NSUserInterfaceLayoutOrientationHorizontal)
        stack.setAlignment_(
            AppKit.NSLayoutAttributeLeading if vertical
            else AppKit.NSLayoutAttributeFirstBaseline)
        stack.setSpacing_(spacing)
        stack.setDetachesHiddenViews_(True)
        stack.setTranslatesAutoresizingMaskIntoConstraints_(False)
        return stack

    def _label(self, text, bold=False, size=12.0):
        try:
            label = AppKit.NSTextField.labelWithString_(text)
        except Exception:
            label = AppKit.NSTextField.alloc().initWithFrame_(AppKit.NSMakeRect(0, 0, 200, 18))
            label.setStringValue_(text)
        try:
            label.setFont_(AppKit.NSFont.systemFontOfSize_weight_(
                size, AppKit.NSFontWeightSemibold if bold else AppKit.NSFontWeightRegular))
        except Exception:
            pass
        return label

    def _pin_width(self, view, width):
        """只钉宽度：高度交给控件自身固有尺寸，避免与按钮/文本框抗压缩优先级打架。"""
        try:
            view.setTranslatesAutoresizingMaskIntoConstraints_(False)
            AppKit.NSLayoutConstraint.activateConstraints_([
                view.widthAnchor().constraintEqualToConstant_(width),
            ])
        except Exception:
            pass
        return view

    def _checkbox(self, tag, title):
        button = AppKit.NSButton.alloc().initWithFrame_(AppKit.NSMakeRect(0, 0, 414, 22))
        button.setButtonType_(AppKit.NSButtonTypeSwitch)
        button.setTitle_(title)
        button.setTag_(tag)
        button.setTarget_(self.action_helper)
        button.setAction_("settingToggle:")
        return button

    def _button(self, tag, title):
        button = AppKit.NSButton.alloc().initWithFrame_(AppKit.NSMakeRect(0, 0, 200, 26))
        button.setButtonType_(AppKit.NSButtonTypeMomentaryPushIn)
        try:
            button.setBezelStyle_(AppKit.NSBezelStyleRounded)
        except Exception:
            pass
        button.setTitle_(title)
        button.setTag_(tag)
        button.setTarget_(self.action_helper)
        button.setAction_("settingButton:")
        return button

    def _popup(self, tag, options):
        popup = AppKit.NSPopUpButton.alloc().initWithFrame_pullsDown_(
            AppKit.NSMakeRect(0, 0, SETTINGS_CONTROL_WIDTH, 24), False)
        popup.setTag_(tag)
        popup.setTarget_(self.action_helper)
        popup.setAction_("settingPopup:")
        for value, label in options:
            popup.addItemWithTitle_(label)
            item = popup.lastItem()
            if item is not None:
                item.setRepresentedObject_(value)
        self._pin_width(popup, SETTINGS_CONTROL_WIDTH)
        return popup

    def _group(self, title):
        """一组 = 加粗小标题 + 若干行，整体是一个竖向 NSStackView，高度由内容决定。"""
        group = self._make_stack(vertical=True, spacing=6.0)
        header = self._label("▎" + title, bold=True, size=13.0)
        group.addArrangedSubview_(header)
        self._pin_width(group, SETTINGS_CONTENT_WIDTH)
        entry = {"title": title, "box": group, "body": group, "rows": [], "header": header}
        self.groups.append(entry)
        return entry

    def _separator(self):
        """分组之间的细分隔线；没有 NSBox（资源缺失）时直接省略，不影响其它控件。"""
        try:
            line = AppKit.NSBox.alloc().initWithFrame_(
                AppKit.NSMakeRect(0, 0, SETTINGS_CONTENT_WIDTH, 1.0))
            line.setBoxType_(AppKit.NSBoxSeparator)
            self._pin_width(line, SETTINGS_CONTENT_WIDTH)
            return line
        except Exception:
            return None

    def _add_row(self, entry, key, control, label_text=None):
        group = entry["body"]
        if label_text is None:
            view = control
        else:
            view = self._make_stack(vertical=False, spacing=10.0)
            label = self._label(label_text)
            self._pin_width(label, SETTINGS_LABEL_WIDTH)
            view.addArrangedSubview_(label)
            view.addArrangedSubview_(control)
            self._pin_width(view, SETTINGS_CONTENT_WIDTH)
        group.addArrangedSubview_(view)
        entry["rows"].append(key)
        self.controls[key] = control
        return control

    def _estimated_height(self):
        """自适应高度拿不到时的估算值（真机走 root.fittingSize，这里只兜底）。"""
        if not self.groups:
            return 2 * SETTINGS_EDGE + 40
        total = sum(SETTINGS_GROUP_HEADER + len(entry["rows"]) * SETTINGS_ROW_HEIGHT
                    for entry in self.groups)
        total += (len(self.groups) - 1) * (SETTINGS_GROUP_SPACING + 1.0)
        return total + 2 * SETTINGS_EDGE

    # ---- 四组内容 ---------------------------------------------------------
    def _build_orb_group(self):
        group = self._group("悬浮球")
        self._add_row(group, "orb_visible",
                      self._checkbox(SETTINGS_TAG_ORB, "显示灵动悬浮球（隐藏后快捷键依然生效）"))
        self._add_row(group, "show_capsule",
                      self._checkbox(SETTINGS_TAG_CAPSULE, "悬浮胶囊文字条（双显模式）"))
        self._add_row(group, "level",
                      self._popup(SETTINGS_TAG_LEVEL, SETTINGS_LEVEL_OPTIONS), "窗口层级")
        self._add_row(group, "skin",
                      self._popup(SETTINGS_TAG_SKIN, SETTINGS_SKIN_OPTIONS), "皮肤")
        self._add_row(group, "reset_position",
                      self._button(SETTINGS_TAG_RESET, "🎯 还原小球到屏幕右下角"))

    def _build_input_group(self):
        group = self._group("输入")
        self._add_row(group, "language",
                      self._popup(SETTINGS_TAG_LANGUAGE, SETTINGS_LANGUAGE_OPTIONS), "语言")
        self._add_row(group, "context",
                      self._popup(SETTINGS_TAG_CONTEXT, SETTINGS_CONTEXT_OPTIONS), "场景风格")
        self._add_row(group, "record_key",
                      self._button(SETTINGS_TAG_RECORD, "🎯 录制语音按键…"))
        self._add_row(group, "voice_key_label", self._label("当前按键：—"))
        # 原状态栏「只听我的声音／声音档案」子菜单已从菜单移走，这里补入口 + 状态
        self._add_row(group, "voiceprint",
                      self._button(SETTINGS_TAG_VOICEPRINT, "🎙️ 声音档案（只听我的声音）…"))
        self._add_row(group, "voiceprint_state", self._label(self._voiceprint_text()))

    def _build_audio_group(self):
        group = self._group("音频")
        self._add_row(group, "device", self._popup(SETTINGS_TAG_DEVICE, ()), "麦克风设备")
        self._add_row(group, "split_bt_audio",
                      self._checkbox(SETTINGS_TAG_SPLIT, "🎧 蓝牙耳机输入输出分离"))
        boost = self._checkbox(SETTINGS_TAG_BOOST, "轻声模式（放宽降噪）")
        boost.setToolTip_("开启时绕过部分近场降噪门控，不保证提高音量或识别准确率。")
        self._add_row(group, "whisper_boost", boost)
        self._add_row(group, "noise_isolation",
                      self._checkbox(SETTINGS_TAG_ISOLATION, "🛡️ 近场人声聚焦降噪"))
        self._add_row(group, "mic_debug",
                      self._checkbox(SETTINGS_TAG_DEBUG, "🔍 麦克风电平调试输出"))

    def _build_hotkey_group(self):
        """快捷键说明文字块 + 自定义快捷键入口（原状态栏菜单条目已全部移除）。"""
        group = self._group("快捷键")
        hint = self._label("\n".join(self._hint_texts()), size=SETTINGS_HINT_FONT_SIZE)
        try:
            # 自定义按键名可能更长：允许按宽度换行，避免被截断
            hint.setMaximumNumberOfLines_(3)
            hint.setLineBreakMode_(AppKit.NSLineBreakByWordWrapping)
        except Exception:
            pass
        self._add_row(group, SETTINGS_HINT_KEY, self._pin_width(hint, SETTINGS_CONTENT_WIDTH))
        self._add_row(group, "hotkey_menu",
                      self._button(SETTINGS_TAG_HOTKEY, "⌨️ 自定义快捷键…"))

    def _build_other_group(self):
        group = self._group("其他")
        self._add_row(group, "history",
                      self._button(SETTINGS_TAG_HISTORY, "📜 最近输入历史…"))
        self._add_row(group, "accessibility",
                      self._button(SETTINGS_TAG_ACCESSIBILITY, "⚙️ 重新请求辅助功能权限（打字上屏必需）"))
        self._add_row(group, "version", self._label(f"{APP_BRAND_NAME} v{APP_VERSION}"))
        self._add_row(group, "quit",
                      self._button(SETTINGS_TAG_QUIT, f"退出{APP_BRAND_NAME}"))

    # ---- 动态文案（全部取自 engine，与状态栏菜单同一口径） -----------------
    def _hint_texts(self):
        getter = getattr(self.engine, "hotkey_hint_texts", None)
        if callable(getter):
            try:
                texts = getter()
                if isinstance(texts, (list, tuple)) and len(texts) == 3:
                    return [str(text) for text in texts]
            except Exception:
                pass
        return ["长按语音键：即按即说 即松即停",
                "双击语音键：自由畅谈常开",
                "瞬切中英 / 撤回上句：见上方自定义快捷键"]

    def _voiceprint_text(self):
        getter = getattr(self.engine, "voiceprint_menu_state", None)
        if callable(getter):
            try:
                state, enabled = getter()
                return f"{state} · 只听我的声音：{'开' if enabled else '关'}"
            except Exception:
                pass
        return "声音档案：未建立 · 只听我的声音：关"

    def _refresh_texts(self):
        """只读文字块（声音档案状态 + 快捷键说明）跟随 engine 真值刷新。"""
        pairs = [("voiceprint_state", self._voiceprint_text()),
                 (SETTINGS_HINT_KEY, "\n".join(self._hint_texts()))]
        for key, text in pairs:
            label = self.controls.get(key)
            if label is None:
                continue
            try:
                label.setStringValue_(text)
            except Exception:
                pass

    # ---- 状态同步 ---------------------------------------------------------
    def refresh_device_popup(self):
        """麦克风下拉刷新；列表口径来自 engine.list_input_devices（与菜单同一份）。"""
        popup = self.controls.get("device")
        if popup is None:
            return
        try:
            popup.removeAllItems()
            popup.addItemWithTitle_("系统默认输入设备")
            popup.lastItem().setRepresentedObject_("")
            lister = getattr(self.engine, "list_input_devices", None)
            devices = lister() if callable(lister) else []
            for device in devices or []:
                try:
                    _idx, name, rate = device
                except Exception:
                    continue
                if not name:
                    continue
                popup.addItemWithTitle_(f"{name} ({int(rate)}Hz)")
                popup.lastItem().setRepresentedObject_(name)
        except Exception:
            print("[Settings] 枚举麦克风失败", flush=True)
        snapshot = self._snapshot()
        self._select_popup_value("device", snapshot.get("device", "") or "")

    def _snapshot(self):
        getter = getattr(self.engine, "settings_window_snapshot", None)
        if not callable(getter):
            return {}
        try:
            data = getter()
        except Exception:
            print("[Settings] 读取设置快照失败", flush=True)
            return {}
        return data if isinstance(data, dict) else {}

    def _select_popup_value(self, key, value):
        popup = self.controls.get(key)
        if popup is None:
            return
        try:
            count = popup.numberOfItems()
        except Exception:
            return
        for index in range(count):
            try:
                item = popup.itemAtIndex_(index)
            except Exception:
                return
            if item is not None and item.representedObject() == value:
                popup.selectItemAtIndex_(index)
                return

    def apply_snapshot(self):
        """把控件状态拉回 engine 真值（窗口本身不存状态）。"""
        if self._syncing or not self.controls:
            return
        self._syncing = True
        try:
            snapshot = self._snapshot()
            if not snapshot:
                # 快照缺失（engine 尚未就绪/读取失败）时保持现状，绝不清空界面
                return
            for key in SETTINGS_CHECKBOX_KEYS:
                control = self.controls.get(key)
                if control is None:
                    continue
                try:
                    control.setState_(AppKit.NSControlStateValueOn
                                      if snapshot.get(key) else AppKit.NSControlStateValueOff)
                except Exception:
                    pass
            for key in SETTINGS_POPUP_KEYS:
                value = snapshot.get(key)
                if value is not None:
                    self._select_popup_value(key, value)
            self._select_popup_value("device", snapshot.get("device", "") or "")
            label = self.controls.get("voice_key_label")
            if label is not None:
                key_label = snapshot.get("voice_key") or "—"
                label.setStringValue_(f"当前按键：{key_label}")
            self._refresh_texts()
        finally:
            self._syncing = False

    def sync_from_engine(self):
        """engine（菜单/快捷键/窗口）任何变更后调用：主线程回读真值刷新控件。"""
        try:
            AppKit.NSOperationQueue.mainQueue().addOperationWithBlock_(self.apply_snapshot)
        except Exception:
            self.apply_snapshot()


class MenuHelper(AppKit.NSObject):
    engine = None

    def showSettingsWindow_(self, sender):
        if self.engine:
            self.engine._settings_opened_from_menu = True
            self.engine.open_settings_window()

    def showStatusMenu_(self, sender):
        print("[Menu] ⚡️ 状态栏图标被点击，弹出控制设置菜单...", flush=True)
        if self.engine and hasattr(self.engine, "status_item") and self.engine.status_item:
            menu = getattr(self.engine, "status_menu", None)
            if menu:
                AppKit.NSApplication.sharedApplication().activateIgnoringOtherApps_(True)
                self.engine.status_item.popUpStatusItemMenu_(menu)

    def toggleOrb_(self, sender):
        if self.engine:
            self.engine.toggle_orb_visibility()

    def selectMenuChoice_(self, sender):
        token = sender.representedObject()
        if not isinstance(token, str) or ":" not in token:
            return
        kind, value = token.split(":", 1)
        if kind == "level":
            if value not in ("0", "1"):
                return
            value = value == "1"
        self.engine.select_menu_choice(kind, value)

    def toggleSkin_(self, sender):
        if self.engine:
            self.engine.toggle_skin()

    def handleVoiceprint_(self, sender):
        if self.engine is None:
            return
        action = sender.representedObject()
        if type(action) is not str or action not in {'toggle','enroll','cancel','forget'}:
            return
        if action in {'enroll','forget'}:
            alert = AppKit.NSAlert.alloc().init()
            alert.setMessageText_('建立声音档案' if action == 'enroll' else '删除声音档案？')
            alert.setInformativeText_(
                '你主动按语音键录入三句话，再用另一句话核验。只在本机保存声音特征，不保存或上传录音；录入期间不输入文字。'
                if action == 'enroll' else '只删除本机声音特征并关闭本人声音过滤，不删除输入历史。')
            alert.addButtonWithTitle_('开始登记' if action == 'enroll' else '删除档案')
            alert.addButtonWithTitle_('取消')
            if alert.runModal() != AppKit.NSAlertFirstButtonReturn:
                return
        self.engine.voiceprint_action(action)

    def toggleCapsuleMode_(self, sender):
        if self.engine:
            self.engine.toggle_capsule_mode()

    def toggleLanguage_(self, sender):
        if self.engine:
            self.engine.toggle_language()

    def toggleContextMode_(self, sender):
        if self.engine:
            self.engine.toggle_context_mode()

    def toggleSplitBtAudio_(self, sender):
        if self.engine:
            self.engine.toggle_split_bt_audio()

    def copyHistoryItem_(self, sender):
        if self.engine:
            text = sender.representedObject()
            if text:
                try:
                    pb = AppKit.NSPasteboard.generalPasteboard()
                    pb.clearContents()
                    pb.setString_forType_(str(text), AppKit.NSPasteboardTypeString)
                    print(f"[History] 已复制到剪贴板，字符数: {len(str(text))}", flush=True)
                    self.engine.safe_eval_js("window.showHudTip('已复制');")
                except Exception:
                    print("[History] 复制异常", flush=True)

    def clearHistory_(self, sender):
        if self.engine:
            self.engine.clear_history()

    def toggleWhisperBoost_(self, sender):
        if self.engine:
            self.engine.toggle_whisper_boost()

    def toggleMicDebug_(self, sender):
        if self.engine:
            self.engine.toggle_mic_debug()

    def toggleDesktopLevel_(self, sender):
        if self.engine:
            self.engine.toggle_desktop_mode()

    def resetBallPosition_(self, sender):
        if self.engine:
            self.engine.snap_to_bottom_right()

    def checkForUpdate_(self, sender):
        """状态栏「检查更新…」：后台线程查 GitHub，不卡菜单。"""
        if self.engine:
            threading.Thread(target=self.engine.run_update_check, kwargs={"manual": True}, daemon=True).start()

    def showAboutDialog_(self, sender):
        if self.engine:
            def _show():
                alert = AppKit.NSAlert.alloc().init()
                alert.setMessageText_(f"🎙️ {APP_BRAND_NAME} v{APP_VERSION}")
                info_text = (
                    "【最新版本迭代记录】\n\n"
                    "• v1.9.5 (2026-10-28)：\n"
                    "  - 【根除中文误出英文幻觉】SenseVoice 默认锁定 zh 语言先验，彻底铲除弱音或耳语时被自动语言识别误跳出整句英文（如 It's not your problem）的严重缺陷；\n"
                    "  - 【轻声模式】开启时绕过部分近场降噪门控，不保证提高音量或识别准确率；\n"
                    "  - 【短语保全与零丢字】两字/四字短语瞬态脉冲保底放行，彻底根除短句定稿被静音门限吞字与首字辅音削弱；\n"
                    "  - 【办公室专词声学自愈】对话框、语音输入、两字四字短语、轻声说话等高频办公口误自愈率达 100%。\n\n"
                    "• v1.9.4 (2026-10-27)：\n"
                    "  - 【声波传输与蓝牙专项】输入输出分离架构（ToothFairy / CrystalClear 标杆）：戴蓝牙耳机听音乐，录音强制锁定 Mac 内置 48kHz 阵列麦，彻底消除 HFP 电话协议音质劣化；\n"
                    "  - 对标微信键盘 VoiceBluetoothSilentOutput：直连蓝牙麦克风时注入静音保活流，强行锁定双向满载，杜绝前 500ms 丢包与休眠吞字；\n"
                    "  - 500ms 环形回溯预录缓冲区与异步非阻塞开麦：0ms 响应，彻底根除首字丢失；\n"
                    "  - 英文底噪幻觉彻底拦截与自愈：SenseVoice 二次 AGC 增益重试，严禁孤立英文字母碎片残留屏幕。\n\n"
                    "• v1.9.3 (2026-10-27)：\n"
                    "  - 【商业化立项第 3 项】屏幕上下文自动感知：开麦瞬间静默抓取焦点输入框前文 120 字，动态注入 Qwen 与同音字校正链；\n"
                    "  - CoreAudio 硬件协议直连：彻底铲除品牌硬编码，100% 协议驱动任意蓝牙/外接设备热插拔；\n"
                    "  - 40cm 远场声学与双屏鼠标智能吸附：大幅提升桌面远距拾音灵敏度，小球随鼠标所在屏自动吸附；\n"
                    "  - 根除流式英文草稿乱码覆盖主模型缺陷。\n\n"
                    "• v1.9.2 (2026-10-27)：\n"
                    "  - 微信式输入框悬浮胶囊：紧贴激活输入框正下方 8px 浮动，支持双显与极简模式切换；\n"
                    "  - 沉浸黑晶高对比度：深黑磨砂底板配 15pt 半粗体纯白文字，浅色背景无遮挡；\n"
                    "  - 线程安全架构：开麦单次坐标锁定与独立无障碍句柄，彻底根治发消息闪退。\n\n"
                    "• v1.9.1 (2026-10-27)：\n"
                    "  - CoreAudio 蓝牙热插拔看门狗：耳机断开 1.5s 自动平滑回退内置麦克风；\n"
                    "  - F6 皮肤切换快捷键全局监听补齐。\n\n"
                    "• v1.9.0 (2026-10-26)：\n"
                    "  - 跨平台 Platform Adapter 与 macOS AXValue 内存级无痕直写落地。\n\n"
                    "100% 本地纯离线运行，绝对隐私无云端调用。"
                )
                alert.setInformativeText_(info_text)
                alert.addButtonWithTitle_("好的")
                alert.runModal()

            AppKit.NSOperationQueue.mainQueue().addOperationWithBlock_(_show)

    def selectDevice_(self, sender):
        if self.engine:
            tag = sender.tag()
            if tag == -1:
                self.engine.select_audio_device(None)
            else:
                name = sender.representedObject()
                if isinstance(name, str) and name:
                    self.engine.select_audio_device(name)

    def startVoiceKeyRecording_(self, sender):
        if self.engine:
            self.engine.start_voice_key_recording()

    def toggleNoiseIsolation_(self, sender):
        if self.engine:
            self.engine.toggle_noise_isolation()

    def setHotkeyVoice_(self, sender):
        if self.engine:
            tag = sender.tag()
            mapping = {1: "right_option", 2: "control", 3: "option", 4: "command", 5: "custom"}
            self.engine.update_hotkey_setting("hotkey_voice", mapping.get(tag, "right_option"))

    def setHotkeyLang_(self, sender):
        if self.engine:
            tag = sender.tag()
            mapping = {1: "command_e", 2: "f7", 3: "control_e", 4: "option_e", 5: "cmd_shift_e"}
            self.engine.update_hotkey_setting("hotkey_lang", mapping.get(tag, "command_e"))

    def setHotkeyUndo_(self, sender):
        if self.engine:
            tag = sender.tag()
            mapping = {1: "control_z", 2: "option_z", 3: "cmd_shift_z"}
            self.engine.update_hotkey_setting("hotkey_undo", mapping.get(tag, "control_z"))

    def openAccessibilitySettings_(self, sender):
        request_accessibility_permission(prompt=True)
        try:
            import subprocess
            subprocess.run(["open", "x-apple.systempreferences:com.apple.preference.security?Privacy_Accessibility"])
        except Exception:
            pass

    def quitApp_(self, sender):
        print("[Menu] 用户点击退出灵动输入法", flush=True)
        if self.engine:
            self.engine.stop_recording()
            # Serialize exit with recording starts and protected persistence.
            with self.engine._start_lock, self.engine._history_lock, self.engine._config_lock:
                decoder = getattr(self.engine, 'decoder_thread', None)
                if (getattr(self.engine, 'is_recording', False)
                        or (decoder is not None and decoder.is_alive())
                        or getattr(self.engine, '_history_dirty', False)
                        or getattr(self.engine, '_config_dirty', False)
                        or getattr(self.engine, '_history_write_unknown', False)
                        or getattr(self.engine, '_config_write_unknown', False)
                        or getattr(self.engine, '_recovery_texts', [])
                        or getattr(self.engine, 'typed_in_seg', '')):
                    print("[Menu] 还有未完成内容，已取消退出", flush=True)
                    self.engine.safe_eval_js("window.showHudTip('还有未完成或未保存内容，已取消退出');")
                    return
                try:
                    if hasattr(self.engine, "status_item") and self.engine.status_item:
                        AppKit.NSStatusBar.systemStatusBar().removeStatusItem_(self.engine.status_item)
                except Exception:
                    pass
                # 退出必须连宿主输入法进程一起结束：只杀 daemon 会被宿主 2 秒守护定时器重新拉起，
                # 菜单栏图标与输入法都退不掉。宿主是父进程，SIGTERM 让它走 applicationWillTerminate 收尾。
                try:
                    import signal as _signal
                    _ppid = os.getppid()
                    if _ppid > 1:
                        os.kill(_ppid, _signal.SIGTERM)
                except Exception:
                    pass
                os._exit(0)
            return  # Reached only when exit is substituted by a test fake.
        os._exit(0)


class JsApi:
    def __init__(self, engine):
        self._engine = engine

    def toggle_language(self):
        self._engine.toggle_language()
        return self._engine.current_language

    def toggle_skin(self):
        return self._engine.toggle_skin()

    def sync_skin(self, skin_name):
        self._engine.current_skin = skin_name
        menu_title = "流体声纹波浪" if skin_name == "wave" else "3D 粒子流体球"
        print(f"[ASRDesktopEngine] 悬浮球直接切换皮肤为: {menu_title}", flush=True)
        if self._engine.menu_skin_item:
            def _up():
                current_name = "流体声纹波浪" if self._engine.current_skin == "wave" else "3D 粒子流体球"
                self._engine.menu_skin_item.setTitle_(f"当前皮肤: {current_name} (点击切换)")
            AppKit.NSOperationQueue.mainQueue().addOperationWithBlock_(_up)
        self._engine._refresh_choice_menu("skin")

    def toggle_recording(self):
        return self._engine.toggle_recording()


HTML_CONTENT = """
<!DOCTYPE html>
<html lang="zh-CN">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>灵动声纹</title>
    <style>
        * { box-sizing: border-box; user-select: none; margin: 0; padding: 0; }
        html, body {
            background: transparent !important;
            overflow: hidden;
            width: 100%;
            height: 100%;
            display: flex;
            align-items: center;
            justify-content: center;
            font-family: -apple-system, BlinkMacSystemFont, sans-serif;
        }

        .orb-wrapper {
            position: relative;
            width: 148px;
            height: 148px;
            cursor: grab;
            display: flex;
            align-items: center;
            justify-content: center;
        }
        .orb-wrapper:active {
            cursor: grabbing;
        }
        #sphereCanvas {
            width: 148px;
            height: 148px;
            display: block;
        }
        .hud-badge {
            position: absolute;
            top: 50%;
            left: 50%;
            transform: translate(-50%, -50%) scale(0.8);
            background: rgba(16, 18, 28, 0.78);
            border: 1px solid rgba(255, 255, 255, 0.22);
            box-shadow: 0 4px 16px rgba(0, 0, 0, 0.35), inset 0 0 6px rgba(255, 255, 255, 0.12);
            color: #f1f5f9;
            font-family: -apple-system, BlinkMacSystemFont, "SF Pro Text", "PingFang SC", sans-serif;
            font-size: 11px;
            line-height: 1.25;
            font-weight: 500;
            letter-spacing: 0.2px;
            text-align: center;
            /* 长提示必须在 148px 球体内折行：nowrap 会让文字溢出球体边界 */
            white-space: normal;
            word-break: break-word;
            box-sizing: border-box;
            /* 绝对定位元素默认按「可用宽度」收缩（left:50% 只剩 74px），
               显式 max-content 才能先排成整句再被 max-width 限制为球内宽度 */
            width: -webkit-max-content;
            width: max-content;
            max-width: 130px;
            border-radius: 12px;
            padding: 4px 10px;
            pointer-events: none;
            opacity: 0;
            transition: all 0.2s cubic-bezier(0.2, 0.8, 0.25, 1);
            backdrop-filter: blur(12px);
            -webkit-backdrop-filter: blur(12px);
            z-index: 100;
            display: flex;
            align-items: center;
            justify-content: center;
        }
        .hud-badge.show {
            opacity: 1;
            transform: translate(-50%, -50%) scale(1.0);
        }
    </style>
</head>
<body>

    <div class="orb-wrapper" id="orbWrapper" title="左键单击录音 | 左键双击瞬切中英 | 右键弹出原生菜单 | 长按右Option即按即说">
        <canvas id="sphereCanvas" width="296" height="296"></canvas>
        <div id="hudBadge" class="hud-badge">中</div>
    </div>

    <script>
        const canvas = document.getElementById("sphereCanvas");
        const ctx = canvas.getContext("2d");
        const W = 296, H = 296;
        const cx = W / 2, cy = H / 2;

        let currentSkin = "__INITIAL_SKIN__"; // 启动时由本地 config.json 持久化恢复
        let isRecording = false;
        let isAnimationEnabled = true;
        let currentLang = "ZH";
        let audioEnergy = 0;
        let targetEnergy = 0;
        let activeBlend = 0;
        let rotX = 0.2, rotY = 0;
        let animTime = 0;

        // ---------------- 皮肤 1: 3D 粒子流体球 ----------------
        const PARTICLE_COUNT = 108;
        const BASE_RADIUS = 72;
        const particles = [];

        for (let i = 0; i < PARTICLE_COUNT; i++) {
            const phi = Math.acos(1 - 2 * (i + 0.5) / PARTICLE_COUNT);
            const theta = Math.PI * (1 + Math.sqrt(5)) * i;
            particles.push({
                phi: phi,
                theta: theta,
                ux: Math.sin(phi) * Math.cos(theta),
                uy: Math.sin(phi) * Math.sin(theta),
                uz: Math.cos(phi)
            });
        }

        function renderSphere() {
            ctx.clearRect(0, 0, W, H);

            audioEnergy += (targetEnergy - audioEnergy) * 0.25;
            const targetBlend = isRecording ? Math.min(1.0, 0.48 + audioEnergy * 1.4) : 0.0;
            activeBlend += (targetBlend - activeBlend) * 0.16;

            animTime += 0.022 + audioEnergy * 0.04;
            rotY += 0.0045 + audioEnergy * 0.022;
            rotX += 0.002 + audioEnergy * 0.01;

            const cosY = Math.cos(rotY), sinY = Math.sin(rotY);
            const cosX = Math.cos(rotX), sinX = Math.sin(rotX);

            const baseHue = currentLang === "EN" ? 186 : 258;
            const activeHue = currentLang === "EN" ? 218 : 338;
            const hue = baseHue + (activeHue - baseHue) * activeBlend;
            const sat = currentLang === "EN" ? (88 + 12 * activeBlend) : (82 + 18 * activeBlend);
            // 闲置待机时不冲淡发白，保持 52% 浓郁赛博紫/青蓝基底色；说话时随能量微增明度
            const baseLight = isRecording ? (56 + 14 * audioEnergy) : 52;

            // 晶核微光
            const centerAlpha = isRecording ? (0.20 + audioEnergy * 0.22) : 0.08;
            if (centerAlpha > 0.01) {
                const hitRadius = BASE_RADIUS * (0.95 + audioEnergy * 0.25);
                const coreGrad = ctx.createRadialGradient(cx, cy, 2, cx, cy, hitRadius);
                coreGrad.addColorStop(0, `hsla(${hue}, ${sat}%, 48%, ${centerAlpha})`);
                coreGrad.addColorStop(0.7, `hsla(${hue}, ${sat}%, 40%, ${centerAlpha * 0.35})`);
                coreGrad.addColorStop(1, `hsla(${hue}, ${sat}%, 30%, 0.0)`);
                ctx.fillStyle = coreGrad;
                ctx.beginPath();
                ctx.arc(cx, cy, hitRadius, 0, Math.PI * 2);
                ctx.fill();
            }

            const projected = [];
            for (let i = 0; i < PARTICLE_COUNT; i++) {
                const p = particles[i];
                const wave = Math.sin(p.phi * 3 + animTime * 2.2) * Math.cos(p.theta * 2 - animTime * 1.8);
                const displacement = 1 + (audioEnergy * 0.52) + wave * (0.025 + audioEnergy * 0.28);
                const r = BASE_RADIUS * displacement;

                const px = p.ux * r;
                const py = p.uy * r;
                const pz = p.uz * r;

                const x1 = px * cosY - pz * sinY;
                const z1 = pz * cosY + px * sinY;
                const y1 = py * cosX - z1 * sinX;
                const z2 = z1 * cosX + py * sinX;

                projected.push({ x: x1, y: y1, z: z2 });
            }

            projected.sort((a, b) => a.z - b.z);

            const fov = 260;
            for (let i = 0; i < projected.length; i++) {
                const pt = projected[i];
                const scale = fov / (fov - pt.z);
                const screenX = cx + pt.x * scale;
                const screenY = cy + pt.y * scale;

                const depthNorm = Math.max(0, Math.min(1, (pt.z + BASE_RADIUS * 1.3) / (BASE_RADIUS * 2.6)));
                // 提高默认不输入状态下的透明度，前排粒子高达 0.98，后排 0.40
                const alpha = 0.40 + Math.pow(depthNorm, 1.2) * 0.58;
                const dotRadius = (1.2 + Math.pow(depthNorm, 1.4) * 2.4) * (1 + audioEnergy * 0.35);
                // 限制明度上限至 67%，杜绝发白；在浅色/白色 APP 背景下保持鲜艳高对比
                const light = Math.min(67, baseLight + depthNorm * 15);

                ctx.fillStyle = `hsla(${hue}, ${sat}%, ${light}%, ${alpha})`;
                ctx.beginPath();
                ctx.arc(screenX, screenY, dotRadius, 0, Math.PI * 2);
                ctx.fill();
            }
        }

        // ---------------- 皮肤 2: 流体声纹波浪 (Siri Fluid Holographic Wave) ----------------
        function renderSoundwave() {
            ctx.clearRect(0, 0, W, H);

            audioEnergy += (targetEnergy - audioEnergy) * 0.28;
            const targetBlend = isRecording ? Math.min(1.0, 0.48 + audioEnergy * 1.4) : 0.0;
            activeBlend += (targetBlend - activeBlend) * 0.16;
            animTime += 0.045 + audioEnergy * 0.06;

            const baseHue = currentLang === "EN" ? 186 : 260;
            const activeHue = currentLang === "EN" ? 218 : 335;
            const hue = baseHue + (activeHue - baseHue) * activeBlend;
            const sat = currentLang === "EN" ? (88 + 12 * activeBlend) : (80 + 20 * activeBlend);

            // 1. 绘制中心声纹光晕 (Acoustic Halo)
            const haloRadius = BASE_RADIUS * (0.95 + audioEnergy * 0.35);
            const glowGrad = ctx.createRadialGradient(cx, cy, 6, cx, cy, haloRadius);
            const alphaCenter = isRecording ? (0.28 + audioEnergy * 0.32) : 0.14;
            glowGrad.addColorStop(0, `hsla(${hue}, ${sat}%, 45%, ${alphaCenter})`);
            glowGrad.addColorStop(0.65, `hsla(${hue + 20}, ${sat}%, 25%, ${alphaCenter * 0.45})`);
            glowGrad.addColorStop(1, `hsla(${hue}, ${sat}%, 15%, 0.0)`);
            ctx.fillStyle = glowGrad;
            ctx.beginPath();
            ctx.arc(cx, cy, haloRadius, 0, Math.PI * 2);
            ctx.fill();

            // 2. 绘制声场边界环 (Soundfield Perimeter)
            ctx.strokeStyle = `hsla(${hue}, ${sat}%, 70%, ${0.12 + activeBlend * 0.22})`;
            ctx.lineWidth = 1.2;
            ctx.beginPath();
            ctx.arc(cx, cy, BASE_RADIUS * 1.05, 0, Math.PI * 2);
            ctx.stroke();

            // 3. 绘制 4 层动态交织的流体声纹波浪
            // 声纹横线完全收进圆内：两端距圆心 0.82R，并裁剪到声场边界环以内，辉光也不溢出圆外
            const waveHalf = BASE_RADIUS * 0.82;
            const waveStartX = Math.round(cx - waveHalf);
            const waveEndX = Math.round(cx + waveHalf);
            const waveWidth = waveEndX - waveStartX;
            ctx.save();
            ctx.beginPath();
            ctx.arc(cx, cy, BASE_RADIUS * 1.0, 0, Math.PI * 2);
            ctx.clip();

            const waveLayers = [
                { amp: 20, freq: 0.048, speed: 1.0,  light: 56, width: 2.2, hOff: -15, alpha: 0.55 },
                { amp: 28, freq: 0.070, speed: -1.3, light: 66, width: 2.8, hOff: 0,   alpha: 0.85 },
                { amp: 17, freq: 0.096, speed: 1.6,  light: 76, width: 2.0, hOff: 25,  alpha: 0.70 },
                { amp: 11, freq: 0.124, speed: -2.1, light: 84, width: 1.4, hOff: 40,  alpha: 0.90 }
            ];

            // 声学平滑压缩器：对能量进行对数平滑柔化，防止大声说话时波浪暴冲、停顿后骤跌
            const compressedEnergy = Math.pow(Math.min(1.0, audioEnergy), 0.55) * 0.95;
            waveLayers.forEach((layer) => {
                ctx.beginPath();
                const dynAmp = layer.amp * (0.36 + compressedEnergy * 0.70 + (isRecording ? 0.06 : 0.0));
                const dynFreq = layer.freq * (1.0 + compressedEnergy * 0.25);
                const phase = animTime * layer.speed;

                for (let x = waveStartX; x <= waveEndX; x += 3) {
                    const normX = (x - waveStartX) / waveWidth;
                    const envelope = 0.5 * (1 - Math.cos(2 * Math.PI * normX));
                    const yOffset = Math.sin(x * dynFreq + phase) * Math.cos(x * 0.012 - phase * 0.5);
                    const y = cy + envelope * dynAmp * yOffset;

                    if (x === waveStartX) {
                        ctx.moveTo(x, y);
                    } else {
                        ctx.lineTo(x, y);
                    }
                }

                // 外部柔光辉光层 (GPU 零开销矢量笔触)
                ctx.strokeStyle = `hsla(${hue + layer.hOff}, ${sat}%, ${layer.light}%, ${layer.alpha * 0.35 * (0.4 + activeBlend * 0.6)})`;
                ctx.lineWidth = layer.width * (3.0 + audioEnergy * 1.5);
                ctx.lineCap = "round";
                ctx.lineJoin = "round";
                ctx.stroke();

                // 内部高亮核心层
                ctx.strokeStyle = `hsla(${hue + layer.hOff}, ${sat}%, ${layer.light + 10}%, ${layer.alpha * (0.5 + activeBlend * 0.5)})`;
                ctx.lineWidth = layer.width * (1.0 + audioEnergy * 0.4);
                ctx.stroke();
            });
            ctx.restore();
        }

        // 统一双渲染引擎主帧循环 (支持动态暂停节能)
        function renderLoop() {
            requestAnimationFrame(renderLoop);
            if (!isAnimationEnabled && !isRecording) {
                return;
            }
            if (currentSkin === "wave") {
                renderSoundwave();
            } else {
                renderSphere();
            }
        }
        renderLoop();

        window.setAnimationEnabled = function(val) {
            isAnimationEnabled = Boolean(val);
            if (!isAnimationEnabled) {
                if (currentSkin === "wave") {
                    renderSoundwave();
                } else {
                    renderSphere();
                }
            }
        };

        window.updateAudioEnergy = function(val) {
            // Ignore pre-confirmation audio and trailing updates after stop.
            if (!isRecording) return;
            targetEnergy = val;
        };

        window.setRecordingState = function(active) {
            isRecording = Boolean(active);
            if (!isRecording) {
                targetEnergy = 0;
            }
        };

        let hudTimer = null;
        window.showHudTip = function(text, duration = 850) {
            const badge = document.getElementById("hudBadge");
            if (!badge) return;
            badge.innerText = text;
            badge.classList.add("show");
            if (hudTimer) clearTimeout(hudTimer);
            hudTimer = setTimeout(() => {
                badge.classList.remove("show");
            }, duration);
            if (text === "EN" || text === "中") currentLang = (text === "EN") ? "EN" : "ZH";
        };

        window.setLanguageMode = function(lang) {
            currentLang = lang;
        };

        window.setSkin = function(skin) {
            currentSkin = skin;
            if (!isAnimationEnabled) {
                if (currentSkin === "wave") {
                    renderSoundwave();
                } else {
                    renderSphere();
                }
            }
        };
    </script>
</body>
</html>
"""


def main():
    engine = ASRDesktopEngine()
    api = JsApi(engine)

    import atexit
    def _cleanup_exit():
        try:
            if hasattr(engine, "status_item") and engine.status_item:
                AppKit.NSStatusBar.systemStatusBar().removeStatusItem_(engine.status_item)
        except Exception:
            pass
    atexit.register(_cleanup_exit)

    # 动态载入持久化记忆的动效皮肤
    resolved_html = HTML_CONTENT.replace("__INITIAL_SKIN__", engine.current_skin)

    # 计算屏幕右下角初始物理像素坐标，杜绝跟随鼠标跳动
    init_x = 1000
    init_y = 600
    try:
        screen = AppKit.NSScreen.mainScreen()
        if screen:
            vf = screen.visibleFrame()
            init_x = int(vf.origin.x + vf.size.width - 152 - 32)
            screen_h = screen.frame().size.height
            init_y = int(screen_h - (vf.origin.y + 32 + 152))
    except Exception:
        pass

    # 在创建 WebView 窗口前记录用户当前活跃应用，并将自身设为 Accessory，防止 WebView 启动抢走输入框焦点
    initial_front_app = None
    try:
        AppKit.NSApplication.sharedApplication().setActivationPolicy_(AppKit.NSApplicationActivationPolicyAccessory)
        fa = AppKit.NSWorkspace.sharedApplication().frontmostApplication()
        if fa and fa.bundleIdentifier() and fa.bundleIdentifier() != "com.lingdong.inputmethod.LingdongIME":
            initial_front_app = fa
    except Exception:
        pass

    window = webview.create_window(
        title=APP_BRAND_NAME,
        html=resolved_html,
        js_api=api,
        width=152,
        height=152,
        x=init_x,
        y=init_y,
        resizable=False,
        frameless=True,
        transparent=True,
        easy_drag=False,
        on_top=True,
    )
    engine.window = window
    app_icon_path = os.path.join(RES_DIR, "assets/icon_1024.png")

    # 优先在主线程初始化全局键盘事件监听（包括 Quartz CGEventTap 和 NSEvent 监听）
    engine.register_cocoa_monitors_on_main_thread()

    def on_window_start():
        def init_on_main_thread():
            try:
                app = AppKit.NSApplication.sharedApplication()
                app.setActivationPolicy_(AppKit.NSApplicationActivationPolicyAccessory)

                # 1. 刷新进程名称
                set_macos_process_name(APP_BRAND_NAME)

                # 2. 优先配置悬浮球窗口（过滤 NSStatusBarWindow，杜绝菜单栏窗口被误劫持定位）
                wins = app.windows()
                for win in wins:
                    if win is not None and not win.className().startswith("NSStatusBarWindow"):
                        engine.cocoa_win = win
                        engine.restore_orb_position()
                        engine._apply_window_level()
                        win.setHasShadow_(False)
                        engine.start_orb_mouse_tracking()
                        win.setCollectionBehavior_(
                            AppKit.NSWindowCollectionBehaviorCanJoinAllSpaces
                            | AppKit.NSWindowCollectionBehaviorStationary
                            | AppKit.NSWindowCollectionBehaviorFullScreenAuxiliary
                        )
                        try:
                            win.makeFirstResponder_(None)
                            win.resignKeyWindow()
                        except Exception:
                            pass
                        if not engine.orb_visible:
                            win.orderOut_(None)
                        break

                # 立即将键盘焦点归还给用户原本的前台窗口，并唤醒其原生输入法蓝色下划线通道
                try:
                    app.deactivate()
                    target_restore = initial_front_app or getattr(engine, "last_target_app", None)
                    if target_restore:
                        target_restore.activateWithOptions_(AppKit.NSApplicationActivateIgnoringOtherApps)
                    if hasattr(engine, "ime_client") and engine.ime_client:
                        engine.ime_client.wake_ime()
                except Exception:
                    pass

                # 初始化微信式磨砂毛玻璃悬浮胶囊条
                engine.capsule_bar = FloatingCapsuleBar(engine)

                # 3. 初始化 macOS 顶部状态栏常驻图标 (Status Item)
                menu_helper = MenuHelper.alloc().init()
                menu_helper.engine = engine
                engine.menu_helper = menu_helper

                status_bar = AppKit.NSStatusBar.systemStatusBar()
                status_item = status_bar.statusItemWithLength_(AppKit.NSVariableStatusItemLength)
                engine.status_item = status_item
                global _GLOBAL_STATUS_ITEM, _GLOBAL_STATUS_MENU, _GLOBAL_MENU_HELPER
                _GLOBAL_STATUS_ITEM = status_item
                _GLOBAL_MENU_HELPER = menu_helper
                try:
                    status_item.setVisible_(True)
                except Exception:
                    pass
                btn = status_item.button()

                # 顶部状态栏常驻：使用彩色灵动图标，菜单仍绑定同一状态项。
                engine._set_menubar_icon(False)

                # 状态栏菜单容器（隐藏的「条目仓」）：照旧构建全部条目并挂到
                # engine.menu_*，但绝不 setMenu_ 到状态栏。真正展示给用户的只有
                # 函数末尾那份精简菜单（设置入口 + 必要项），其余能力全在设置窗口。
                menu = AppKit.NSMenu.alloc().init()
                menu.setAutoenablesItems_(False)

                # 0. 独立设置窗口入口（微信输入法式：点开就是设置，分类设置进窗口）
                settings_item = AppKit.NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(
                    "⚙️ 设置…", "showSettingsWindow:", ""
                )
                settings_item.setTarget_(menu_helper)

                # 1. 悬浮球核心总开关 (显示 / 隐藏)
                orb_label = "隐藏灵动悬浮球" if engine.orb_visible else "显示灵动悬浮球"
                engine.menu_orb_item = AppKit.NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(
                    orb_label, "toggleOrb:", ""
                )
                engine.menu_orb_item.setTarget_(menu_helper)
                engine.menu_orb_item.setState_(AppKit.NSControlStateValueOn if engine.orb_visible else AppKit.NSControlStateValueOff)
                menu.addItem_(engine.menu_orb_item)

                # 1.1 还原小球至屏幕右下角
                snap_item = AppKit.NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(
                    "🎯 还原小球至屏幕右下角", "resetBallPosition:", ""
                )
                snap_item.setTarget_(menu_helper)
                menu.addItem_(snap_item)

                # 1.2 窗口层级切换 (桌面底层防误触 vs 全局置顶浮动)
                level_label = "🪟 窗口层级: 全局置顶浮动 (点击置底)" if not engine.desktop_underneath else "🖥️ 窗口层级: 桌面底层防误触 (点击置顶)"
                engine.menu_level_item = AppKit.NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(
                    level_label, "toggleDesktopLevel:", ""
                )
                engine.menu_level_item.setTarget_(menu_helper)
                menu.addItem_(engine.menu_level_item)

                # 2. 皮肤切换
                initial_skin_name = "流体声纹波浪" if engine.current_skin == "wave" else "3D 粒子流体球"
                engine.menu_skin_item = AppKit.NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(
                    f"当前皮肤: {initial_skin_name} (点击切换)", "toggleSkin:", ""
                )
                engine.menu_skin_item.setTarget_(menu_helper)
                menu.addItem_(engine.menu_skin_item)

                # 2.1 微信式悬浮胶囊文字条 (双显 vs 纯光标极简)
                capsule_title = f"💊 悬浮胶囊文字条: {'开启 (双显模式)' if engine.show_capsule else '关闭 (纯光标极简)'} (点击切换)"
                engine.menu_capsule_item = AppKit.NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(
                    capsule_title, "toggleCapsuleMode:", ""
                )
                engine.menu_capsule_item.setTarget_(menu_helper)
                engine.menu_capsule_item.setState_(AppKit.NSControlStateValueOn if engine.show_capsule else AppKit.NSControlStateValueOff)
                menu.addItem_(engine.menu_capsule_item)

                # 3. 语言切换
                initial_lang_name = "中英双语模式 (ZH)" if engine.current_language == "zh" else "纯英文模式 (EN)"
                engine.menu_lang_item = AppKit.NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(
                    f"当前语言: {initial_lang_name} (点击切换)", "toggleLanguage:", ""
                )
                engine.menu_lang_item.setTarget_(menu_helper)
                menu.addItem_(engine.menu_lang_item)

                # 3.0 场景自适应风格切换 (Wispr Flow / Superwhisper 核心标杆)
                labels = {
                    "auto": "智能自适应 (自动感知)",
                    "social": "轻松社交 (微信/网聊 · 去句号)",
                    "document": "公文写作 (Word/邮件 · 严谨排版)",
                    "developer": "程序员模式 (代码/终端 · 中英混排空格)",
                    "search": "快速搜索 (浏览器 · 提炼关键词)",
                }
                ctx_lbl = labels.get(engine.context_mode, "智能自适应 (自动感知)")
                engine.menu_context_item = AppKit.NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(
                    f"🌐 场景风格: {ctx_lbl} (点击切换)", "toggleContextMode:", ""
                )
                engine.menu_context_item.setTarget_(menu_helper)
                menu.addItem_(engine.menu_context_item)

                # 保留原循环入口，另提供逐项选择。
                engine._build_choice_menus(menu, menu_helper)

                # 3.1 微信输入法同款按键录制快捷入口
                key_lbl = engine.get_voice_key_label()
                engine.menu_record_key_item = AppKit.NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(
                    f"🎯 语音按键: {key_lbl} (点击录制新键)", "startVoiceKeyRecording:", ""
                )
                engine.menu_record_key_item.setTarget_(menu_helper)
                menu.addItem_(engine.menu_record_key_item)

                # 3.2 近场人声聚焦降噪开关 (防旁边看视频/旁人说话串音)
                iso_label = "🛡️ 近场人声聚焦 (过滤旁人/视频音: 开)" if engine.noise_isolation else "🛡️ 近场人声聚焦 (过滤旁人/视频音: 关)"
                engine.menu_isolation_item = AppKit.NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(
                    iso_label, "toggleNoiseIsolation:", ""
                )
                engine.menu_isolation_item.setTarget_(menu_helper)
                engine.menu_isolation_item.setState_(AppKit.NSControlStateValueOn if engine.noise_isolation else AppKit.NSControlStateValueOff)
                menu.addItem_(engine.menu_isolation_item)

                voiceprint_item = AppKit.NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(
                    '只听我的声音／声音档案', None, '')
                engine.voiceprint_menu = AppKit.NSMenu.alloc().init()
                engine.voiceprint_menu.setAutoenablesItems_(False)
                engine._populate_voiceprint_submenu(menu_helper)
                voiceprint_item.setSubmenu_(engine.voiceprint_menu)
                menu.addItem_(voiceprint_item)

                # 3.9 最近输入历史抽屉 (Superwhisper 标杆设计，防误删安全网)
                history_menu_item = AppKit.NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(
                    "📜 最近输入历史 (点击复制)", None, ""
                )
                history_submenu = AppKit.NSMenu.alloc().init()
                history_submenu.setAutoenablesItems_(False)
                engine.history_submenu = history_submenu
                history_menu_item.setSubmenu_(history_submenu)
                engine._update_history_menu()
                menu.addItem_(history_menu_item)

                menu.addItem_(AppKit.NSMenuItem.separatorItem())

                # 4. 麦克风输入设备子菜单
                device_menu_item = AppKit.NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(
                    "🎤 麦克风输入设备", None, ""
                )
                device_submenu = AppKit.NSMenu.alloc().init()
                device_submenu.setAutoenablesItems_(False)
                engine.device_menu = device_submenu
                engine._populate_device_submenu(menu_helper)
                device_menu_item.setSubmenu_(device_submenu)
                menu.addItem_(device_menu_item)

                # 4.1 蓝牙耳机输入输出分离 (ToothFairy / CrystalClear 标杆架构：戴耳机听，切电脑 48kHz 高清麦录)
                split_title = "🎧 蓝牙分离收音 (保持耳机高清立体声)"
                engine.menu_split_bt_item = AppKit.NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(
                    split_title, "toggleSplitBtAudio:", ""
                )
                engine.menu_split_bt_item.setTarget_(menu_helper)
                engine.menu_split_bt_item.setState_(
                    AppKit.NSControlStateValueOn if getattr(engine, "split_bt_audio", True) else AppKit.NSControlStateValueOff
                )
                menu.addItem_(engine.menu_split_bt_item)

                # 4.2 快捷键设置子菜单
                hotkey_menu_item = AppKit.NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(
                    "⌨️ 自定义快捷键设置", None, ""
                )
                hotkey_submenu = AppKit.NSMenu.alloc().init()
                hotkey_submenu.setAutoenablesItems_(False)
                engine.hotkey_menu = hotkey_submenu
                engine._populate_hotkey_submenu(menu_helper)
                hotkey_menu_item.setSubmenu_(hotkey_submenu)
                menu.addItem_(hotkey_menu_item)

                # 5. 轻声模式开关
                boost_status = "已开启" if engine.whisper_boost else "已关闭"
                engine.menu_boost_item = AppKit.NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(
                    f"轻声模式（放宽降噪）: {boost_status}", "toggleWhisperBoost:", ""
                )
                engine.menu_boost_item.setTarget_(menu_helper)
                engine.menu_boost_item.setState_(AppKit.NSControlStateValueOn if engine.whisper_boost else AppKit.NSControlStateValueOff)
                menu.addItem_(engine.menu_boost_item)

                # 6. 实时麦克风电平调试模式开关
                debug_status = "已开启" if engine.mic_debug else "已关闭"
                engine.menu_debug_item = AppKit.NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(
                    f"🔍 麦克风电平调试输出: {debug_status}", "toggleMicDebug:", ""
                )
                engine.menu_debug_item.setTarget_(menu_helper)
                engine.menu_debug_item.setState_(AppKit.NSControlStateValueOn if engine.mic_debug else AppKit.NSControlStateValueOff)
                menu.addItem_(engine.menu_debug_item)

                # 6.5 辅助功能一键授权诊断与唤醒
                perm_item = AppKit.NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(
                    "⚙️ 重新请求辅助功能权限 (打字上屏必需)", "openAccessibilitySettings:", ""
                )
                perm_item.setTarget_(menu_helper)
                menu.addItem_(perm_item)

                # 7. 快捷键说明 (动态响应设置；三行统一文案来自 engine.hotkey_hint_texts)
                hint1, hint2, hint3 = engine.hotkey_hint_texts()
                engine.menu_info1 = AppKit.NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(
                    hint1, None, ""
                )
                engine.menu_info1.setEnabled_(False)

                engine.menu_info2 = AppKit.NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(
                    hint2, None, ""
                )
                engine.menu_info2.setEnabled_(False)

                engine.menu_info3 = AppKit.NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(
                    hint3, None, ""
                )
                engine.menu_info3.setEnabled_(False)

                # 8. 关于版本（更新说明）
                ver_item = AppKit.NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(
                    f"{APP_BRAND_NAME} v{APP_VERSION} (查看更新说明)", "showAboutDialog:", ""
                )
                ver_item.setTarget_(menu_helper)

                # 9. 退出应用
                quit_m = AppKit.NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(
                    f"退出{APP_BRAND_NAME}", "quitApp:", "q"
                )
                quit_m.setTarget_(menu_helper)

                # 10. 真正挂到状态栏的菜单：只保留「设置…」+ 一条分隔线 + 快捷键说明
                #     + 关于版本 + 退出。其余条目（悬浮球/胶囊/层级/皮肤/语言/场景/语音键/
                #     降噪/声纹/历史/设备/蓝牙/快捷键设置/轻声增强/电平调试/权限）全部搬进
                #     设置窗口；它们的 NSMenuItem 仍在 engine.menu_* 上，标题/勾选同步照常工作。
                #     隐藏仓保留一个引用，避免条目挂在已释放的 NSMenu 上。
                engine._legacy_menu = menu
                status_menu = AppKit.NSMenu.alloc().init()
                status_menu.setAutoenablesItems_(False)
                status_menu.addItem_(settings_item)
                status_menu.addItem_(AppKit.NSMenuItem.separatorItem())
                for info_item in (engine.menu_info1, engine.menu_info2, engine.menu_info3):
                    status_menu.addItem_(info_item)
                status_menu.addItem_(ver_item)
                update_item = AppKit.NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(
                    "🔄 检查更新…", "checkForUpdate:", ""
                )
                update_item.setTarget_(menu_helper)
                engine.menu_update_item = update_item
                status_menu.addItem_(update_item)
                status_menu.addItem_(quit_m)

                engine.status_menu = status_menu
                _GLOBAL_STATUS_MENU = status_menu
                status_item.setMenu_(engine.status_menu)
                # v2.3.75：启动 15s 后静默检查更新，之后每 24h 一次（只 GET GitHub 公开 API）
                try:
                    threading.Thread(target=engine._update_check_loop, daemon=True).start()
                except Exception:
                    pass
                mb_frame = btn.window().frame() if (btn and btn.window()) else None
                print(f"[ASRDesktopEngine] ⚡️ {APP_BRAND_NAME} macOS 顶部菜单栏与状态项初始化成功！frame={mb_frame}", flush=True)

                # 4. 注册 Cocoa 事件监听器 (若尚未装载)
                if not getattr(engine, "_quartz_tap", None):
                    engine.register_cocoa_monitors_on_main_thread()

            except Exception as e:
                print(f"[ASRDesktopEngine] 顶部菜单栏与窗口初始化异常: [详情已隐藏]", flush=True)

        # 调度到主线程执行（方案 D 零权限原生架构：启动时绝不调用 request_accessibility_permission 弹窗抢焦点）
        time.sleep(0.3)
        from PyObjCTools import AppHelper
        AppHelper.callAfter(init_on_main_thread)

        threading.Thread(target=engine._init_qwen_bg, daemon=True).start()

    webview.start(on_window_start, debug=False, icon=app_icon_path)


if __name__ == "__main__":
    if os.environ.get("LINGDONG_DRY_RUN_VERIFY") == "1":
        print("ENCRYPTED_RUNTIME_SELF_TEST_OK", APP_VERSION, flush=True)
    else:
        main()
