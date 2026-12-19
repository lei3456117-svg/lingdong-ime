#!/usr/bin/env python3
"""声纹前处理（电平归一 / 谱减降噪 / 三版取最高）离线单测。

不碰麦克风、不启动 daemon；用合成信号断言数值行为，跑的就是要打进 .so 的源码。

跑法：
  "/Library/Input Methods/LingdongInputMethod.app/Contents/Resources/python-isolated/bin/python3.12" \
      -B tools/test_voiceprint_denoise.py
"""
import pathlib
import sys

import numpy as np

REPO = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "source-python"))
import speaker_guard as sg  # noqa: E402

SR = sg.SAMPLE_RATE
rng = np.random.default_rng(20261124)
checks = []


def check(name, ok, detail):
    checks.append((name, bool(ok), detail))


def rms(x):
    return float(np.sqrt(np.mean(np.asarray(x, dtype=np.float64) ** 2)))


# ---------- 1. 电平归一 ----------
quiet = (0.01 * rng.normal(size=SR * 2)).astype(np.float32)
norm = sg.level_normalize(quiet)
check("小声(0.01)归一化后接近目标 0.08",
      0.05 <= rms(norm) <= 0.10, f"归一后 rms={rms(norm):.4f}")
check("归一化不改变长度、不超幅",
      norm.size == quiet.size and float(np.max(np.abs(norm))) <= 0.951,
      f"len={norm.size}/{quiet.size} peak={float(np.max(np.abs(norm))):.3f}")

loud = (0.12 * rng.normal(size=SR)).astype(np.float32)
check("已经够响的音频不被改动", np.allclose(sg.level_normalize(loud), loud - np.mean(loud), atol=1e-6),
      f"loud rms={rms(loud):.3f}")

# ---------- 2. 谱减降噪 ----------
# 仿真实说话：3 段 220Hz 人声（0.45s）+ 中间 0.25s 停顿，全程叠底噪
noise_lvl = 0.008
t = np.arange(int(0.45 * SR)) / SR
burst = (0.02 * np.sin(2 * np.pi * 220 * t) + 0.012 * np.sin(2 * np.pi * 660 * t)).astype(np.float32)
gap = np.zeros(int(0.25 * SR), dtype=np.float32)
speech = np.concatenate([burst, gap, burst, gap, burst]).astype(np.float32)
speech = (speech + noise_lvl * rng.normal(size=speech.size)).astype(np.float32)
den = sg.spectral_denoise(speech)

check("降噪输出长度一致且全为有限值",
      den.size == speech.size and bool(np.isfinite(den).all()), f"len={den.size}")
check("降噪不制造爆点（不高于输入峰值 1.5×）",
      float(np.max(np.abs(den))) <= 1.5 * float(np.max(np.abs(speech))),
      f"in_peak={float(np.max(np.abs(speech))):.3f} out_peak={float(np.max(np.abs(den))):.3f}")

burst_slice = slice(int(0.10 * SR), int(0.40 * SR))       # 第一段人声的稳定区
gap_slice = slice(int(0.50 * SR), int(0.65 * SR))         # 第一个停顿
keep = rms(den[burst_slice]) / max(1e-9, rms(speech[burst_slice]))
drop_db = 20 * np.log10(max(1e-12, rms(den[gap_slice])) / max(1e-12, rms(speech[gap_slice])))
check("人声段保留 ≥ 60%", keep >= 0.6, f"保留比例={keep:.3f}")
check("停顿段（纯底噪）压低 ≥ 6dB", drop_db <= -6.0, f"{drop_db:.1f} dB")

short = (0.02 * rng.normal(size=600)).astype(np.float32)
check("过短音频原样返回（不炸）", np.array_equal(sg.spectral_denoise(short), short), f"len={short.size}")

# ---------- 3. 三版取最高 ----------
variants = dict(sg.verify_variants(quiet))
check("三版齐全：raw/norm/dn", set(variants) == {"raw", "norm", "dn"}, f"{sorted(variants)}")
check("raw 与输入完全一致", np.array_equal(variants["raw"], quiet), "逐样本相等")
check("norm 电平高于 raw", rms(variants["norm"]) > rms(variants["raw"]),
      f"raw={rms(variants['raw']):.4f} → norm={rms(variants['norm']):.4f}")
check("三版长度一致", len({v.size for v in variants.values()}) == 1,
      f"{[v.size for v in variants.values()]}")

fail = 0
for name, ok, detail in checks:
    print(f"{'PASS' if ok else 'FAIL'}  {name}  [{detail}]")
    fail += 0 if ok else 1
print()
print(f"VOICEPRINT_DENOISE_FAIL 失败 {fail} 项" if fail else
      f"VOICEPRINT_DENOISE_OK 全部 {len(checks)} 项通过")
sys.exit(1 if fail else 0)
