#!/usr/bin/env python3
"""声纹抗噪打分离线单测（不碰麦克风、不启动 daemon）。

用精确余弦几何造 embedding：v = score*a + sqrt(1-score^2)*u（u 与 a 正交）。
只用 speaker_guard 自己导出的 score_voiceprint 与阈值，断言的就是打进 .so 的那份源码。

跑法（需要 numpy，用装机自带解释器）：
  "/Library/Input Methods/LingdongInputMethod.app/Contents/Resources/python-isolated/bin/python3.12" \
      -B tools/test_voiceprint_scoring.py
"""
import pathlib
import sys

import numpy as np

REPO = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "source-python"))
import speaker_guard as sg  # noqa: E402

D = sg.DIM
REJECT, ACCEPT = sg.REJECT, sg.ACCEPT

e = np.zeros((D, 3))
e[0, 0] = e[1, 1] = e[2, 2] = 1.0
A0, A1, A2 = e[:, 0], e[:, 1], e[:, 2]
ANCHORS = (tuple(A0), tuple(A1), tuple(A2))
CENTROID = np.asarray(sg.unit(tuple(A0 + A1 + A2)))
ORTH = np.zeros(D)
ORTH[5] = 1.0          # 与三个锚点、也与 centroid 全正交


def near(anchor, score, orth=None):
    """与 anchor 余弦正好等于 score 的单位向量，其余分量落在正交方向。"""
    o = ORTH if orth is None else orth
    v = score * np.asarray(anchor, dtype=float) + np.sqrt(max(0.0, 1.0 - score ** 2)) * o
    return tuple(sg.unit(v))


def score(vectors):
    return sg.score_voiceprint([tuple(v) for v in vectors], ANCHORS, tuple(CENTROID))


checks = []


def check(name, ok, detail):
    checks.append((name, bool(ok), detail))


# 1. 本人在噪声里只贴近其中一个锚点：旧算法低于 REJECT 被硬拦，新算法放行
main, cent, best_main, best_sub, eff = score([near(A0, 0.30)])
check("噪声里只贴近一个锚点：旧算法 < REJECT", cent < REJECT, f"旧算法={cent:.3f} < {REJECT}")
check("同一句：新算法 ≥ REJECT（放行/灰度）", eff >= REJECT, f"新算法={eff:.3f}（best={best_main:.3f}）")

# 2. 完全同人（方向就是三个锚点的平均）：新算法绝不能比旧算法更严
main, cent, best_main, best_sub, eff = score([tuple(CENTROID)])
check("完全同人：旧算法≈1.0", 0.99 < cent <= 1.0001, f"旧算法={cent:.3f}")
check("完全同人：新算法不小于旧算法", eff >= cent - 1e-9, f"新算法={eff:.3f} ≥ 旧算法={cent:.3f}")

# 3. 子窗口救援：整句被噪声糊住，2 秒子窗口里有干净的同人片段
main, cent, best_main, best_sub, eff = score([near(A0, 0.05), near(A0, 1.0)])
check("子窗口救援：新算法高于旧算法", eff > cent, f"新算法={eff:.3f} > 旧算法={cent:.3f}")

# 4. 旁人（方向与所有锚点、与 centroid 都正交）：仍必须被硬拦
main, cent, best_main, best_sub, eff = score([tuple(ORTH)])
check("旁人/纯噪声：新算法仍 < REJECT", eff < REJECT, f"新算法={eff:.3f} < {REJECT}")

# 5. 单调性：随机方向上，新算法永远不低于旧算法（不会让本人比以前更难通过）
rng = np.random.default_rng(20261124)
worse = 0
for _ in range(200):
    vs = []
    for _k in range(rng.integers(1, 4)):
        v = rng.normal(size=D)
        vs.append(tuple(sg.unit(v)))
    _m, c, _bm, _bs, f = score(vs)
    if f < c - 1e-9:
        worse += 1
check("单调性：200 组随机向量里新算法从不低于旧算法", worse == 0, f"更低的组数={worse}")

# 6. 只有一个 embedding 时，等价于 max(整句对 centroid, 整句对最佳锚点)
one = near(A1, 0.42)
main, cent, best_main, best_sub, eff = score([one])
check("单向量：effective = max(旧算法, 最佳锚点)",
      abs(eff - max(cent, best_main)) < 1e-9, f"eff={eff:.3f} max={max(cent, best_main):.3f}")

# 7. 阈值没被这套改动顺手改掉
check("阈值未改：REJECT=0.25 / ACCEPT=0.55", (REJECT, ACCEPT) == (0.25, 0.55), f"{REJECT}/{ACCEPT}")

print(f"speaker_guard: DIM={D} REJECT={REJECT} ACCEPT={ACCEPT}")
fail = 0
for name, ok, detail in checks:
    print(f"{'PASS' if ok else 'FAIL'}  {name}  [{detail}]")
    fail += 0 if ok else 1
print()
print(f"VOICEPRINT_SCORING_FAIL 失败 {fail} 项" if fail else
      f"VOICEPRINT_SCORING_OK 全部 {len(checks)} 项通过")
sys.exit(1 if fail else 0)
