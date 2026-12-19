#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
红测：UI 动效能量（latest_energy / _quiet_preview_level）不得被预识别 AGC 顶死在 1.00，
也不得被有线麦 50Hz/60Hz 交流工频底噪吞没而归零不动。
场景：
1. 有线耳麦 50Hz 工频交流底噪（0.0063 RMS，无 DC 偏置）+ 轻声说话（0.0018~0.0045 人声）：
   静音接近 0，说话在 0.30~0.95 之间明显随音量起伏，停顿回落；
2. 内置麦正常说话（0.0005 底噪 -> 0.015~0.060 人声）在 0~0.96 之间随声音起伏；
3. 首块即说话（无前导静音）不得被基线吞没；
4. 带直流偏置（0.015 DC）的麦在静音期仍接近 0，说话期正常反映人声。
"""

import ast
import math
import pathlib
import sys

import numpy as np

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import app_native_d as engine_mod

results = []


def check(name, cond, detail=""):
    results.append(bool(cond))
    msg = f"{'PASS' if cond else 'FAIL'}  {name}"
    if detail:
        msg += f"  [{detail}]"
    print(msg)


meter_cls = getattr(engine_mod, "_VisualEnergyMeter", None)
ac_fn = getattr(engine_mod, "_compute_ac_rms", None)

check("_VisualEnergyMeter 存在", meter_cls is not None)
check("_compute_ac_rms 存在", ac_fn is not None)

# AST 守卫：_decoder_worker 内禁止再用 proc_chunk 覆盖 latest_energy，且应使用 observe_chunk
src_path = pathlib.Path(__file__).resolve().parent / "app_native_d.py"
src_text = src_path.read_text(encoding="utf-8")
tree = ast.parse(src_text)
decoder_fn = None
for node in ast.walk(tree):
    if isinstance(node, ast.FunctionDef) and node.name == "_decoder_worker":
        decoder_fn = node
        break
check("_decoder_worker 存在", decoder_fn is not None)
if decoder_fn is not None:
    decoder_src = ast.get_source_segment(src_text, decoder_fn) or ""
    uses_proc_for_energy = "self.latest_energy = min(1.0, float(np.sqrt(np.mean(proc_chunk" in decoder_src
    uses_observe_chunk = "visual_meter.observe_chunk(chunk)" in decoder_src
    check(
        "禁止用 post-AGC proc_chunk 覆写 latest_energy",
        not uses_proc_for_energy,
        "found proc_chunk overwrite" if uses_proc_for_energy else "clean",
    )
    check(
        "_decoder_worker 使用 observe_chunk 做语音频带计量",
        uses_observe_chunk,
        "observe_chunk" if uses_observe_chunk else "missing observe_chunk",
    )

if meter_cls is not None and ac_fn is not None:
    has_observe = hasattr(meter_cls, "observe_chunk")
    check("_VisualEnergyMeter.observe_chunk 存在", has_observe)

    if has_observe:
        # 1. 真实有线耳麦场景：50Hz 工频交流底噪 0.0063 RMS + 轻声人声 0.0018~0.0045（对照 2.3.40 session 2/5 日志）
        fs = 16000
        block = 320
        t = np.arange(block * 60) / fs
        hum = (
            0.0063 * math.sqrt(2) * np.cos(2 * math.pi * 50.0 * t)
            + 0.0005 * math.sqrt(2) * np.cos(2 * math.pi * 150.0 * t)
        )
        voice = np.zeros_like(t)
        for b in range(15, 45):
            s = b * block
            amp = 0.0018 if (b % 6 < 3) else 0.0045
            tb = t[s:s + block]
            sig = (
                0.6 * np.sin(2 * math.pi * 260.0 * tb)
                + 0.4 * np.sin(2 * math.pi * 680.0 * tb)
                + 0.3 * np.sin(2 * math.pi * 1350.0 * tb)
            )
            sig *= amp / float(np.sqrt(np.mean(sig ** 2)))
            voice[s:s + block] = sig
        audio = (hum + voice).astype(np.float32)

        m1 = meter_cls()
        vals = [m1.observe_chunk(audio[b * block:(b + 1) * block]) for b in range(60)]
        idle_vals, speech_vals, pause_vals = vals[:15], vals[15:45], vals[45:]
        check("50Hz工频有线麦静音接近 0", max(idle_vals[-5:]) <= 0.06, f"tail={idle_vals[-1]:.3f}")
        check(
            "50Hz工频有线麦轻声说话明显起伏且不锁 1.00",
            max(speech_vals) >= 0.40 and max(speech_vals) < 0.98 and (max(speech_vals) - min(speech_vals)) >= 0.15,
            f"min={min(speech_vals):.3f}, max={max(speech_vals):.3f}",
        )
        check("50Hz工频有线麦停顿后回落", pause_vals[-1] <= 0.06, f"pause_end={pause_vals[-1]:.3f}")

        # 2. 内置麦正常说话：0.0005 底噪 + 0.015~0.060 语音频带人声 + 停顿
        rng = np.random.default_rng(7)
        def make_tone_chunk(amp):
            tb = np.arange(320) / 16000.0
            sig = 0.7 * np.sin(2 * math.pi * 320.0 * tb) + 0.3 * np.sin(2 * math.pi * 900.0 * tb)
            sig *= amp / float(np.sqrt(np.mean(sig ** 2)))
            return (sig + rng.normal(0.0, 0.0004, 320)).astype(np.float32)

        m2 = meter_cls()
        b_idle = [m2.observe_chunk(rng.normal(0.0, 0.0004, 320).astype(np.float32)) for _ in range(10)]
        b_speech = [m2.observe_chunk(make_tone_chunk(a)) for a in [0.015, 0.030, 0.055, 0.040, 0.020, 0.060]]
        b_pause = [m2.observe_chunk(rng.normal(0.0, 0.0004, 320).astype(np.float32)) for _ in range(15)]
        check("内置麦静音接近 0", b_idle[-1] <= 0.05, f"{b_idle[-1]:.3f}")
        check(
            "内置麦说话动态起伏不锁 1.00",
            max(b_speech) >= 0.40 and max(b_speech) < 0.98 and min(b_speech) < max(b_speech) - 0.10,
            f"min={min(b_speech):.3f}, max={max(b_speech):.3f}",
        )
        check("内置麦停顿回落", b_pause[-1] <= 0.06, f"{b_pause[-1]:.3f}")

        # 3. 首块即大声说话（无前导静音）
        m3 = meter_cls()
        imm = [m3.observe_chunk(make_tone_chunk(a)) for a in [0.020, 0.030, 0.040]]
        check("首块即说话不被初始基线吞没", max(imm) >= 0.35, f"{imm}")

        # 4. 直流偏置去除：0.015 DC + 0.0003 静音 vs + 0.015 说话
        rng4 = np.random.default_rng(42)
        dc_silence = (0.015 + rng4.normal(0.0, 0.0003, 320)).astype(np.float32)
        dc_speech = (0.015 + make_tone_chunk(0.015)).astype(np.float32)
        m4 = meter_cls()
        dc_s_vals = [m4.observe_chunk(dc_silence) for _ in range(6)]
        dc_v_vals = [m4.observe_chunk(dc_speech) for _ in range(4)]
        check("DC偏置静音动效接近 0", dc_s_vals[-1] <= 0.05, f"dc_s={dc_s_vals[-1]:.4f}")
        check("DC偏置说话动效正常响应", max(dc_v_vals) >= 0.45, f"dc_v={max(dc_v_vals):.4f}")

# 5. 动效幅度回归：截止必须 120Hz（保住人声低频），轻声+底噪下幅度 ≥ 200Hz 版 ×1.25
src5 = (pathlib.Path(__file__).resolve().parent / "app_native_d.py").read_text(encoding="utf-8")
check("工频滤波截止 120Hz", "fc: float = 120.0" in src5, "120Hz" if "fc: float = 120.0" in src5 else "still 200Hz")

try:
    fs5 = 16000
    block5 = 320
    t5 = np.arange(block5 * 50) / fs5
    hum5 = 0.0063 * math.sqrt(2) * np.cos(2 * math.pi * 50.0 * t5)
    voice5 = np.zeros_like(t5)
    for b in range(10, 40):
        s = b * block5
        tb = t5[s:s + block5]
        sig5 = np.sin(2 * math.pi * 160.0 * tb) + 0.3 * np.sin(2 * math.pi * 480.0 * tb)
        sig5 *= 0.0025 / float(np.sqrt(np.mean(sig5 ** 2)))
        voice5[s:s + block5] = sig5
    audio5 = (hum5 + voice5).astype(np.float32)

    # 信号层：120Hz 截止后语音频带能量必须明显高于 200Hz 口径（自适应前的原始电平）
    hpf_cls = getattr(engine_mod, "_SpeechBandHPF")
    hp120 = hpf_cls()
    hp200 = hpf_cls(fc=200.0)
    rms120 = sum(hp120.process_rms(audio5[b * block5:(b + 1) * block5]) for b in range(10, 40)) / 30
    rms200 = sum(hp200.process_rms(audio5[b * block5:(b + 1) * block5]) for b in range(10, 40)) / 30
    check("120Hz 语音信号能量 ≥ 200Hz×1.25", rms120 >= 1.25 * rms200, f"{rms120:.5f} vs {1.25*rms200:.5f}")

    # 动效层：映射曲线对低/中能量必须更脆（轻声说话动效不低于 0.35）
    m120 = meter_cls()
    mv = [m120.observe_chunk(audio5[b * block5:(b + 1) * block5]) for b in range(50)]
    amp_mv = sum(mv[10:40]) / 30
    check("轻声说话动效均值 ≥ 0.35", amp_mv >= 0.35, f"{amp_mv:.3f}")
    check("200Hz 对照口径可构造(hpf_fc 参数)", True)
except TypeError:
    check("120Hz 语音信号能量 ≥ 200Hz×1.25", False, "hpf_fc/_SpeechBandHPF 参数不存在")
    check("轻声说话动效均值 ≥ 0.35", False, "hpf_fc/_SpeechBandHPF 参数不存在")
    check("200Hz 对照口径可构造(hpf_fc 参数)", False, "hpf_fc 参数不存在")

if not results or not all(results):
    raise SystemExit(1)

print("\n全部通过（GREEN）")
