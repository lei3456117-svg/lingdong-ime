"""包内加密载荷声纹三态离线验证（arm64 原生）。

从目标 app 的加密 .so 解密载入 speaker_guard（内存载荷，磁盘无明文），
用构造向量验证：accepted/uncertain 放行、rejected 硬拦，
以及 allows_write 闸门随每段判定复位（两道闸门中的第二道）。
第一道闸门（app_native_d L5428 早退分支）由 inspect_payload 的
code-object 级 MATCH 证明源码一致。

不碰麦克风、不联网、不启动界面；HOME/TMPDIR 必须指向隔离沙箱。
用法: <包内python3.12> -IB verify_three_states.py <app路径>
"""
import os
import sys
import tempfile
from pathlib import Path

app = Path(sys.argv[1]).resolve()
res = app / 'Contents/Resources'
daemon = res / 'daemon'
if (not sys.flags.isolated or not sys.dont_write_bytecode
        or Path(sys.executable).resolve() != res / 'python-isolated/bin/python3.12'
        or os.uname().machine != 'arm64'):
    raise SystemExit('需要包内 arm64 python3.12 -IB')
if (daemon / 'speaker_guard.py').exists():
    raise SystemExit('daemon 含明文 speaker_guard.py —— 不是加密包')
sys.path.insert(0, str(daemon))
import lingdong_runtime
expected = daemon / 'lingdong_runtime.cpython-312-darwin.so'
if Path(lingdong_runtime.__file__).resolve() != expected:
    raise SystemExit('载入的不是目标包 .so')
os.environ['LINGDONG_DRY_RUN_VERIFY'] = '1'
lingdong_runtime.run(str(daemon))  # dry-run：解密执行全部模块，不启动服务
sg = sys.modules['speaker_guard']
if Path(sg.__file__).exists():
    raise SystemExit('speaker_guard 不是内存载荷')
print('载荷来源:', expected)
print('speaker_guard 内存模块:', sg.__file__, '(磁盘不存在 ✓)')
print(f'阈值: REJECT={sg.REJECT} ACCEPT={sg.ACCEPT} DIM={sg.DIM}')

import numpy as np

DIM = sg.DIM
e0 = np.zeros(DIM); e0[0] = 1.0
e1 = np.zeros(DIM); e1[1] = 1.0


class FakeBackend:
    """只返回构造向量，不调用真实 CAM++ 模型。"""
    model_sha = sg.MODEL_SHA256
    vec = None

    def embeddings(self, audio, split_windows=True):
        return [self.vec]


sg.quality = lambda *a, **k: True  # 跳过音质闸门，只测分数判定
backend = FakeBackend()
ctl = sg.Controller(directory=Path(tempfile.mkdtemp(prefix='vp3s-')), backend=backend)
ctl.profile = sg.Profile(sg.MODEL_SHA256, [e0])  # 锚点=e0，centroid=e0
assert ctl.enable() == 'enabled'
token = object()
sess = ctl.open_session(1, token)
assert sess is not None
dummy = np.zeros(16000, dtype=np.float32)

# 边界用 ±1e-9 偏移：unit() 归一化有 ~1e-16 浮点噪声，
# 精确 0.55/0.25 会随机落错侧；偏移后稳定验证 >=ACCEPT / >=REJECT 的含边界语义。
EPS = 1e-9
cases = [
    (0.80,        'accepted',  True),
    (0.55 + EPS,  'accepted',  True),   # ACCEPT 边界含
    (0.55 - EPS,  'uncertain', True),
    (0.40,        'uncertain', True),
    (0.328,       'uncertain', True),   # 本人实测下沿漂移值
    (0.25 + EPS,  'uncertain', True),   # REJECT 边界含
    (0.25 - EPS,  'rejected',  False),
    (0.10,        'rejected',  False),
]
fails = 0
print('\n分数      期望判定    实际判定    allows_write  结果')
for score, expect, write_expect in cases:
    backend.vec = score * e0 + float(np.sqrt(max(0.0, 1.0 - score * score))) * e1
    got = sess.process(dummy, False, token)
    w = sess.allows_write(1)
    ok = (got == expect and w is write_expect)
    fails += (not ok)
    print(f'{score:<9.4f} {expect:<11} {got:<11} {str(w):<13} {"PASS" if ok else "FAIL"}')

# 复位验证：accepted 之后紧跟 rejected，闸门必须立即关闭（防上一段放行泄漏到下一段）
backend.vec = 0.9 * e0 + float(np.sqrt(1 - 0.81)) * e1
assert sess.process(dummy, False, token) == 'accepted' and sess.allows_write(1)
backend.vec = 0.05 * e0 + float(np.sqrt(1 - 0.0025)) * e1
r = sess.process(dummy, False, token)
w = sess.allows_write(1)
ok = (r == 'rejected' and w is False)
fails += (not ok)
print(f'复位序列 accepted→rejected: {r}, allows_write={w}  {"PASS" if ok else "FAIL"}')

# 异 session_id 不得放行
w2 = sess.allows_write(2)
ok = w2 is False
fails += (not ok)
print(f'异 session_id 闸门: allows_write(2)={w2}  {"PASS" if ok else "FAIL"}')

print('\n' + ('THREE_STATES_OK' if fails == 0 else f'THREE_STATES_FAIL ({fails})'))
sys.exit(0 if fails == 0 else 1)