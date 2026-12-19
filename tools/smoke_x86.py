#!/usr/bin/env python3
"""Intel(x86_64) 包内运行时冒烟：识别（流式+定稿）、VAD、润色、声纹提取。

只读包内资源，不启动界面、不碰麦克风、不写用户目录。
必须用目标 app 内的 python3.12 -IB 运行（Rosetta 下 x86_64）。
与 smoke_arm64.py 的差别：架构断言为 x86_64，其余用例与对照文本保持一致。
"""
import os
import sys
import time
import wave

import numpy as np
import sherpa_onnx

from pathlib import Path
import subprocess
import tempfile

ROOT = Path(__file__).resolve().parents[1]
APP = Path(sys.argv[1]).resolve() if len(sys.argv) > 1 else ROOT / 'stage/LingdongInputMethod.app'
RES = APP / 'Contents/Resources'
MODELS = RES / 'models'
AUDIO = ROOT / 'evidence/audio'
if (Path(sys.executable).resolve() != RES / 'python-isolated/bin/python3.12'
        or os.uname().machine != 'x86_64'
        or not sys.flags.isolated or not sys.dont_write_bytecode):
    raise SystemExit('请用目标 app 内的 python3.12 -IB 在 Rosetta 下运行（x86_64）')
FAIL = 0


def check(name, ok, detail=""):
    global FAIL
    print(f"{'PASS' if ok else 'FAIL'}  {name}  {detail}")
    if not ok:
        FAIL += 1


print("=== 运行时 ===")
print("python", sys.version.split()[0], "|", os.uname().machine, "| sherpa", sherpa_onnx.__version__)

stream_dir = os.path.join(MODELS, "sherpa-onnx-streaming-zipformer-bilingual-zh-en-2023-02-20")
sense_dir = os.path.join(MODELS, "sense-voice-zh-en-ja-ko-yue")
t = time.time()
rec = sherpa_onnx.OnlineRecognizer.from_transducer(
    tokens=os.path.join(stream_dir, "tokens.txt"),
    encoder=os.path.join(stream_dir, "encoder-epoch-99-avg-1.int8.onnx"),
    decoder=os.path.join(stream_dir, "decoder-epoch-99-avg-1.onnx"),
    joiner=os.path.join(stream_dir, "joiner-epoch-99-avg-1.int8.onnx"),
    num_threads=4, sample_rate=16000, feature_dim=80,
    enable_endpoint_detection=True, rule1_min_trailing_silence=1.8,
    rule2_min_trailing_silence=1.15, rule3_min_utterance_length=25.0)
sv = sherpa_onnx.OfflineRecognizer.from_sense_voice(
    model=os.path.join(sense_dir, "model.int8.onnx"),
    tokens=os.path.join(sense_dir, "tokens.txt"),
    num_threads=4, use_itn=True, language="zh")
print(f"模型加载 {time.time() - t:.1f}s")

expect_stream = {1: "我们明天上午十点开会", 2: "人工智能正在改变输入法", 3: "把这句话改成明天下午三点"}
expect_final = {1: "我们明天上午10点开会。", 2: "人工智能正在改变输入法。", 3: "把这句话改成明天下午3点。"}
for i in (1, 2, 3):
    path = os.path.join(AUDIO, f"p{i}.wav")
    if not os.path.exists(path):
        AUDIO.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=AUDIO) as tmp:
            aif = str(Path(tmp) / 'voice.aiff')
            wav = str(Path(tmp) / 'voice.wav')
            subprocess.run(['/usr/bin/say', '-v', 'Tingting', '-o', aif, expect_stream[i]], check=True)
            subprocess.run(['/usr/bin/afconvert', '-f', 'WAVE', '-d', 'LEI16@16000', '-c', '1', aif, wav], check=True)
            os.replace(wav, path)
    w = wave.open(path)
    if (w.getframerate(), w.getnchannels(), w.getsampwidth()) != (16000, 1, 2):
        raise ValueError(path)
    pcm = np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16).astype(np.float32) / 32768.0
    w.close()
    st = rec.create_stream()
    st.accept_waveform(16000, pcm)
    st.accept_waveform(16000, np.zeros(8000, dtype=np.float32))
    while rec.is_ready(st):
        rec.decode_stream(st)
    stream_text = rec.get_result(st)
    stream_text = stream_text if not hasattr(stream_text, "text") else stream_text.text
    o = sv.create_stream()
    o.accept_waveform(16000, pcm)
    sv.decode_stream(o)
    final = o.result.text if hasattr(o.result, "text") else str(o.result)
    check(f"p{i} 流式(逐字对齐 arm64)", stream_text == expect_stream[i], repr(stream_text))
    check(f"p{i} 定稿(逐字对齐 arm64)", final == expect_final[i], repr(final))

try:
    cfg = sherpa_onnx.VadModelConfig()
    cfg.silero_vad.model = os.path.join(MODELS, "silero_vad.onnx")
    cfg.silero_vad.min_speech_duration = 0.15
    cfg.silero_vad.min_silence_duration = 0.25
    cfg.silero_vad.threshold = 0.40
    cfg.sample_rate = 16000
    vad = sherpa_onnx.VoiceActivityDetector(cfg, buffer_size_in_seconds=30)
    check("VAD 构造", True, type(vad).__name__)
except Exception as exc:
    check("VAD 构造", False, repr(exc))

try:
    subprocess.run([sys.executable, '-IB', str(ROOT / 'tools/speaker_probe_x86.py'), str(APP), str(AUDIO / 'p1.wav')], check=True)
    check('包内声纹提取', True)
except Exception as exc:
    check("声纹提取", False, repr(exc))

try:
    from llama_cpp import Llama
    t = time.time()
    llm = Llama(model_path=os.path.join(MODELS, "qwen", "qwen2.5-0.5b-instruct-q4_k_m.gguf"),
                n_ctx=512, n_threads=4, n_gpu_layers=-1, verbose=False)
    load = time.time() - t
    t = time.time()
    out = llm.create_chat_completion(
        messages=[{"role": "user", "content": "把这句话整理通顺，只输出整理后的句子：嗯那个我们今天就是说先开个会"}],
        max_tokens=64, temperature=0.1)
    txt = out["choices"][0]["message"]["content"].strip()
    check("千问润色", "开个会" in txt, f"load {load:.1f}s gen {time.time() - t:.1f}s -> {txt[:40]!r}")
except Exception as exc:
    check("千问润色", False, repr(exc))

print(f"\n{'SMOKE_OK' if FAIL == 0 else 'SMOKE_FAIL'}  (失败 {FAIL} 项)")
sys.exit(0 if FAIL == 0 else 1)
