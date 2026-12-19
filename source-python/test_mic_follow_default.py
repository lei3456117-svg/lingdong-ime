#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
红测：系统默认输入设备变化/不一致时，是否应触发麦克风重开流
背景：
1. 手动指定「MacBook Air麦克风」后，耳机麦与内置麦之间的系统默认抖动不应触发重开流；
2. 重启从 config.json 恢复「MacBook Air麦克风」且开启蓝牙分离时，插上有线耳机（系统默认
   切到「外置麦克风」）曾因 L5102 绕过 _follows_system_default_input 导致每 10s 无限重开流
   并最终触发 CoreAudio 死锁，永久卡在“麦克风正在切换，请稍后再按”。
验收：选麦固定时（含重启恢复的 saved_device_name），绝不因系统默认不一致而热切；
      且心跳巡检不再存在绕过统一判定函数的 elif 分支。
"""

import ast
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

import app_native_d as engine_mod

results = []


def check(name, cond):
    results.append(bool(cond))
    print(f"{'PASS' if cond else 'FAIL'}  {name}")


follows = getattr(engine_mod, "_follows_system_default_input", None)

check("辅助函数存在", follows is not None)

if follows is not None:
    check("自动模式-跟随系统默认", follows(False, False, None) is True)
    check("手动指定设备-不跟随", follows(True, False, 1) is False)
    check("手动指定设备-无ID也不跟随", follows(True, False, None) is False)
    check("蓝牙分离+蓝牙默认-不跟随", follows(False, True, None, sys_default_is_bt=True) is False)
    check("蓝牙分离+有线默认-跟随", follows(False, True, None) is True)
    check("已有选中ID-不跟随", follows(False, False, 1) is False)

hot_switch = getattr(engine_mod, "_should_hot_switch_to_sys_default", None)
check("统一热切判定函数存在", hot_switch is not None)

if hot_switch is not None:
    # 老板现场复现：重启恢复 MacBook Air麦克风 + split_bt_audio=True + 插有线耳机（默认=外置麦克风）
    check(
        "重启恢复固定麦+蓝牙分离+有线外置默认-不热切",
        hot_switch(
            dev_name="MacBook Air麦克风",
            current_sys_default="外置麦克风",
            explicit_pick=False,
            split_bt_audio=True,
            selected_device_id=3,
            saved_device_name="MacBook Air麦克风",
            sys_default_is_bt=False,
            saved_device_is_bt=False,
        ) is False,
    )
    # 老板 2026-12-08 家中现场：自动选麦 + 蓝牙分离开启 + 插上有线耳麦（系统默认=外置麦克风，非蓝牙）
    check(
        "自动选麦+蓝牙分离+插入有线默认-允许热切",
        hot_switch(
            dev_name="MacBook Air麦克风",
            current_sys_default="外置麦克风",
            explicit_pick=False,
            split_bt_audio=True,
            selected_device_id=None,
            saved_device_name="",
            sys_default_is_bt=False,
            saved_device_is_bt=False,
        ) is True,
    )
    check(
        "自动选麦+蓝牙分离+蓝牙默认-不热切",
        hot_switch(
            dev_name="MacBook Air麦克风",
            current_sys_default="某蓝牙耳麦",
            explicit_pick=False,
            split_bt_audio=True,
            selected_device_id=None,
            saved_device_name="",
            sys_default_is_bt=True,
            saved_device_is_bt=False,
        ) is False,
    )
    # 关闭蓝牙分离但仍保存固定麦
    check(
        "重启恢复固定麦+关闭蓝牙分离+有线外置默认-不热切",
        hot_switch(
            dev_name="MacBook Air麦克风",
            current_sys_default="外置麦克风",
            explicit_pick=False,
            split_bt_audio=False,
            selected_device_id=3,
            saved_device_name="MacBook Air麦克风",
            sys_default_is_bt=False,
            saved_device_is_bt=False,
        ) is False,
    )
    # 即使 selected_device_id 暂未绑定，只要 saved_device_name 是非蓝牙固定麦也不得反切
    check(
        "saved_device_name固定非蓝牙麦+无ID-不热切",
        hot_switch(
            dev_name="MacBook Air麦克风",
            current_sys_default="外置麦克风",
            explicit_pick=False,
            split_bt_audio=False,
            selected_device_id=None,
            saved_device_name="MacBook Air麦克风",
            sys_default_is_bt=False,
            saved_device_is_bt=False,
        ) is False,
    )
    # 真正“系统默认输入设备”模式（无固定麦、无蓝牙分离）→ 默认切走时热切一次，切完后相等不再切
    check(
        "系统默认模式+设备不一致-允许热切",
        hot_switch(
            dev_name="MacBook Air麦克风",
            current_sys_default="外置麦克风",
            explicit_pick=False,
            split_bt_audio=False,
            selected_device_id=None,
            saved_device_name="",
            sys_default_is_bt=False,
            saved_device_is_bt=False,
        ) is True,
    )
    check(
        "系统默认模式+已对齐-不热切",
        hot_switch(
            dev_name="外置麦克风",
            current_sys_default="外置麦克风",
            explicit_pick=False,
            split_bt_audio=False,
            selected_device_id=None,
            saved_device_name="",
            sys_default_is_bt=False,
            saved_device_is_bt=False,
        ) is False,
    )

# 源码检查：全 0 静音触发的重开流请求必须同步重建 PortAudio（refresh_needed），
# 否则热插拔后 PortAudio 缓存陈旧，永远重开同一支已静音的旧麦克风。
_t_src = (pathlib.Path(__file__).resolve().parent / "app_native_d.py").read_text(encoding="utf-8")
_idx = _t_src.rfind("_reopen_stream_flag = False")
_window = _t_src[_idx:_idx + 600] if _idx != -1 else ""
check("全 0 静音重开同步重建音频库(refresh_needed)", "return refresh_needed" in _window)

# 源码检查：心跳巡检不得保留绕过 _follows_system_default_input 的裸 elif dev_name != current_sys_default
src = (pathlib.Path(__file__).resolve().parent / "app_native_d.py").read_text(encoding="utf-8")
check("心跳巡检统一走 _should_hot_switch_to_sys_default", "_should_hot_switch_to_sys_default(" in src and "elif dev_name != current_sys_default" not in src)

print()
if all(results):
    print("全部通过（GREEN）")
    sys.exit(0)
print(f"{results.count(False)} 项失败（RED）")
sys.exit(1)
