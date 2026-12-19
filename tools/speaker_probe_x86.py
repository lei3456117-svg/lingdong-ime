"""仅在独立包内 Python 子进程内运行；不启动输入法。Intel(x86_64) 版。"""
import os, sys, wave
from pathlib import Path

def probe():
    import numpy as np
    app, audio = map(lambda s: Path(s).resolve(), sys.argv[1:])
    res = app / 'Contents/Resources'
    daemon = res / 'daemon'
    if (not sys.flags.isolated or not sys.dont_write_bytecode
            or Path(sys.executable).resolve() != res / 'python-isolated/bin/python3.12'
            or os.uname().machine != 'x86_64'):
        raise RuntimeError('需要包内 x86_64 python3.12 -IB（Rosetta 下运行）')
    if any(not Path(p).resolve().is_relative_to(res / 'python-isolated') for p in sys.path) \
            or 'speaker_guard' in sys.modules or (daemon / 'speaker_guard.py').exists():
        raise RuntimeError('环境含包外路径或已加载的声纹模块')
    sys.path.insert(0, str(daemon))
    import lingdong_runtime
    expected = daemon / 'lingdong_runtime.cpython-312-darwin.so'
    if Path(lingdong_runtime.__file__).resolve() != expected:
        raise RuntimeError('不是目标包的 .so')
    print('runtime:', expected, flush=True)
    os.environ['LINGDONG_DRY_RUN_VERIFY'] = '1'
    lingdong_runtime.run(str(daemon))
    guard = sys.modules['speaker_guard']
    if Path(guard.__file__) != daemon / 'speaker_guard.py' or Path(guard.__file__).exists():
        raise RuntimeError('不是内存载荷模块')
    print('AppKit import:', sys.modules['AppKit'].__file__)
    backend = guard.Backend(str(res / 'models/voiceprint/campplus-zh-en.onnx'))
    backend.ensure()
    with wave.open(str(audio)) as w:
        pcm = np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16).astype(np.float32) / 32768
    vectors = backend.embeddings(pcm)
    if not len(vectors) or not all(
            np.asarray(v).shape == (192,) and np.isfinite(v).all() and np.linalg.norm(v) > 0
            for v in vectors):
        raise ValueError('无有效的 192 维向量')
    print('payload speaker_guard:', len(vectors), '段 / 192 维（有限非零）')

if __name__ == '__main__':
    probe()
