r"""灵动输入法 · 语音守护进程（TSF 的后台引擎）

TSF DLL 负责界面与上屏，本进程负责音频采集 + sherpa-onnx 识别 + 流式字幕。
识别链路完全复用 win_host.py 的 Asr / Talk / polish_voice / text_refiner。

传输（施工单 §7）
  主  ：命名管道  \\.\pipe\lingdong_voice_v1
  兜底：TCP     127.0.0.1:47821

协议：JSON Lines（一行一个 JSON，UTF-8）
  DLL -> 服务: {"t":"hello","v":1} / start / stop / cancel / ping / bye / ack
  服务 -> DLL: {"t":"ready"} / {"t":"partial","text":"..."} /
               {"t":"final","text":"..."} / {"t":"level","v":0.42} /
               {"t":"revise","old":"...","new":"..."} /
               {"t":"error","msg":"..."} / {"t":"pong"}
  revise（2.7.3 两段式上屏）：长句松手先上屏流式结果，SenseVoice 定稿
  完成后发修订；DLL 只在组字原位文字未被改动时替换，绝不二次插入。

向后兼容：老客户端发 START/STOP/PING/BYE 纯文本行时，服务自动按旧格式回复。
"""
import ctypes
from ctypes import wintypes
import json
import os
import queue
import socket
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
PRODUCT = os.path.abspath(sys.argv[1] if len(sys.argv) > 1 else os.environ.get(
    "LINGDONG_ROOT", r"D:\Program Files\lingdong"))
PKGS = os.path.join(PRODUCT, "pkgs")
sys.path.insert(0, PKGS)
sys.path.insert(0, HERE)

import win_host as wh  # noqa: E402
_orig_root = wh.ROOT

PIPE_NAME = r"\\.\pipe\lingdong_voice_v1"
PORT = 47821

# ==========================================================================
# 2.7.3 完整接线（原代码功能补全，不动 win_host.py / text_refiner.py 原件）：
#   A1 双通道中英融合   A2 语音指令(撤回/改词)   A3 声纹闸门
#   A4 Qwen 润色        A5 读屏上下文            A6 Silero VAD
#   A7 提炼要点
# ==========================================================================
import re as _re
import numpy as _np  # noqa: E402  (产品已带 numpy，服务进程常驻可用)

RT_DIR = os.path.join(os.environ.get("LOCALAPPDATA", ""), "LingDongTSF")
LVL_PATH = os.path.join(RT_DIR, "viz_level.txt")   # 常驻粒子的音量输入
_LVL_TS = 0.0
VOICEPRINT_PATH = os.path.join(RT_DIR, "voiceprint.json")   # A3 声纹档案
ENROLL_FLAG = os.path.join(RT_DIR, "enroll_request")       # A3 注册标记：内容=剩余句数
VP_THRESHOLD = 0.65   # 同说话人实测 cos≈0.83–0.92，别人≈0.2–0.5；0.55 太松会放进别人

_SUMMARY_RE = _re.compile(r"^[，,。？！\s]*(?:提炼要点|总结一下|要点总结|帮我总结)[，,。？！\s]*$")


_VP_NOTICE_TS = 0.0


def _vp_reject_notice(best, th):
    """声纹拦截提示：60 秒内最多弹一次，避免每说一句都抢焦点。"""
    global _VP_NOTICE_TS
    now = time.monotonic()
    if now - _VP_NOTICE_TS < 60.0:
        return
    _VP_NOTICE_TS = now
    _msgbox("声纹拦截",
            f"这句话没通过声纹校验（相似度 {best:.2f}，阈值 {th:.2f}），没有上屏。\n\n"
            "换过麦克风/耳麦后相似度会掉，需要按新设备重录：\n"
            "设置 → 注册声纹…（说 3 句）。\n\n"
            "不想用声纹校验：设置 → 声纹校验 → 清除。")


def _msgbox(title, text):
    """在服务进程里弹一个置顶提示框（注册进度用）。放到后台线程，别卡住音频流水线。"""
    def _run():
        try:
            import ctypes
            MB_OK = 0x0
            MB_ICONINFORMATION = 0x40
            MB_TOPMOST = 0x40000
            MB_SETFOREGROUND = 0x10000
            ctypes.windll.user32.MessageBoxW(
                None, text, title,
                MB_OK | MB_ICONINFORMATION | MB_TOPMOST | MB_SETFOREGROUND)
        except Exception as e:
            print("msgbox error:", e, flush=True)
    threading.Thread(target=_run, daemon=True).start()


def _parse_command(text):
    """A2/A7 语音指令检测。撤回/改词复用原版 parse_voice_command；「提炼要点」为新增触发词。"""
    s = (text or "").strip()
    if not s:
        return None
    if _SUMMARY_RE.match(s):
        return ("summary", "", "")
    try:
        from text_refiner import parse_voice_command
        return parse_voice_command(s)
    except Exception:
        return None


# ---- A1 双通道中英融合：SenseVoice ZH 定稿 + EN 通道 → fuse_bilingual_results ----
_EN = {"rec": None, "failed": False}
_EN_LOCK = threading.Lock()
_SENSE_LOCK = threading.Lock()
_END_PUNCT = set("，。？！；：、,.?!;:")

def _en_sense():
    if _EN["rec"] is not None or _EN["failed"]:
        return _EN["rec"]
    with _EN_LOCK:
        if _EN["rec"] is not None or _EN["failed"]:
            return _EN["rec"]
        try:
            import sherpa_onnx
            _nt = max(2, min(8, (os.cpu_count() or 4) // 3))
            _EN["rec"] = sherpa_onnx.OfflineRecognizer.from_sense_voice(
                model=os.path.join(wh.SENSE_DIR, "model.int8.onnx"),
                tokens=os.path.join(wh.SENSE_DIR, "tokens.txt"),
                num_threads=_nt, use_itn=True, language="en")
            print(f"EN channel ready (A1 双通道融合, threads={_nt})", flush=True)
        except Exception as e:
            print("EN channel failed:", e, flush=True)
            _EN["failed"] = True
    return _EN["rec"]


def _join_segments(parts):
    """拼接分段预识别的 SenseVoice 原始文本，处理中英文边界与缺标点衔接。"""
    out = ""
    for raw in parts:
        seg = (raw or "").strip()
        if not seg:
            continue
        if not out:
            out = seg
            continue
        a, b = out[-1], seg[0]
        if a.isascii() and a.isalnum() and b.isascii() and b.isalnum():
            out = out + " " + seg
        elif a not in _END_PUNCT and _is_cjk(a) and _is_cjk(b):
            out = out + "，" + seg
        else:
            out = out + seg
    return out


def _finalize_fused(asr, chunks, hint=""):
    """A1：ZH 定稿照旧；EN 通道解码整句，fuse_bilingual_results 把撕裂的英文词嫁接完整。

    性能：先判断是否含拉丁字母再按需获取 EN 通道，纯中文绝不触发 EN 模型加载或解码。
    """
    with _SENSE_LOCK:
        zh = asr.finalize(chunks)
    if not zh:
        return zh
    if not (_re.search(r"[A-Za-z]", zh) or _re.search(r"[A-Za-z]", hint or "")):
        print("  EN 跳过（整句无英文，省掉第二遍 ASR）", flush=True)
        return zh
    rec = _en_sense()
    if rec is None:
        return zh
    try:
        audio = _np.concatenate([_np.asarray(c, dtype=_np.float32).reshape(-1) for c in chunks])
        with _SENSE_LOCK:
            st = rec.create_stream()
            st.accept_waveform(16000, audio)
            rec.decode_stream(st)
        en = wh.clean_text(st.result)
        if not en or en == zh:
            return zh
        from text_refiner import fuse_bilingual_results
        out = fuse_bilingual_results(zh, en)
        if out != zh:
            print(f"  fuse: zh={zh!r} en={en!r} -> {out!r}", flush=True)
        return out
    except Exception as e:
        print("fuse error:", e, flush=True)
        return zh


# ---- A6 Silero VAD：官方 v4 模型（产品自带 v5 实测 0 检出，保留 v5 文件不删） ----
_VAD = {"vad": None, "failed": False}

def _vad():
    if _VAD["vad"] is not None or _VAD["failed"]:
        return _VAD["vad"]
    try:
        import sherpa_onnx
        model = os.path.join(wh.ROOT, "models", "silero_vad_v4.onnx")
        if not os.path.exists(model):
            model = os.path.join(wh.ROOT, "models", "silero_vad.onnx")
        sc = sherpa_onnx.SileroVadModelConfig(model=model)
        sc.window_size = 512
        _VAD["vad"] = sherpa_onnx.VoiceActivityDetector(
            config=sherpa_onnx.VadModelConfig(silero_vad=sc, sample_rate=16000),
            buffer_size_in_seconds=30)
        print("VAD ready:", os.path.basename(model), flush=True)
    except Exception as e:
        print("VAD load failed (RMS 兜底):", e, flush=True)
        _VAD["failed"] = True
    return _VAD["vad"]


def _vad_speech(state, chunk):
    """A6：512 样本窗口喂 silero；返回当前是否语音。state 缓冲非整窗余量。"""
    vad = _vad()
    if vad is None:
        return False
    try:
        x = state.get("buf")
        x = chunk if x is None else _np.concatenate([x, chunk])
        n512 = (x.size // 512) * 512
        if n512:
            for i in range(0, n512, 512):
                vad.accept_waveform(x[i:i + 512])
        state["buf"] = x[n512:] if n512 else x
        while not vad.empty():      # 段积满会丢数据（sherpa 已知问题），取走即可
            vad.pop()
        return bool(vad.is_speech_detected())
    except Exception:
        return False


# ---- A3 声纹：CAM++ 提取 + 注册标记 + 余弦闸门（先上屏后撤回，Depp 已拍板） ----
_VP_EX = {"ex": None, "failed": False}

def _vp_extractor():
    if _VP_EX["ex"] is not None or _VP_EX["failed"]:
        return _VP_EX["ex"]
    try:
        import sherpa_onnx
        path = os.path.join(wh.ROOT, "models", "voiceprint", "campplus-zh-en.onnx")
        _VP_EX["ex"] = sherpa_onnx.SpeakerEmbeddingExtractor(
            sherpa_onnx.SpeakerEmbeddingExtractorConfig(model=path))
        print(f"voiceprint extractor ready dim={_VP_EX['ex'].dim}", flush=True)
    except Exception as e:
        print("voiceprint extractor load failed:", e, flush=True)
        _VP_EX["failed"] = True
    return _VP_EX["ex"]


def _vp_embed(chunks):
    ex = _vp_extractor()
    if ex is None:
        return None
    try:
        audio = _np.concatenate([_np.asarray(c, dtype=_np.float32).reshape(-1) for c in chunks])
        if audio.size < 1600:
            return None
        st = ex.create_stream()
        st.accept_waveform(16000, audio)
        r = ex.compute(st)
        return _np.asarray(r, dtype=_np.float32).reshape(-1) if r else None
    except Exception as e:
        print("vp embed error:", e, flush=True)
        return None


def _vp_profile():
    """读声纹档案，并剔除「离群样本」。
    为什么要剔：校验是「和任一存档样本取最高分」，只要混进一句别人的声音，
    那个人之后再说话就会命中这一条（实测档案里第 3 条与其余仅 0.49–0.60，
    而同一人正常 ≥0.75），声纹闸门形同虚设。"""
    try:
        with open(VOICEPRINT_PATH, "r", encoding="utf-8") as f:
            d = json.load(f)
        embs = d.get("embeddings") or []
        if not embs:
            return None
        # 阈值迁移：老档案写的是 0.55（太松，别人 0.5+ 就能过），统一抬到当前值
        if float(d.get("threshold", 0) or 0) < VP_THRESHOLD:
            d["threshold"] = VP_THRESHOLD
            try:
                with open(VOICEPRINT_PATH, "w", encoding="utf-8") as f:
                    json.dump(d, f, ensure_ascii=False)
                print(f"voiceprint 阈值 0.55 -> {VP_THRESHOLD}（已写回档案）", flush=True)
            except Exception:
                pass
        if len(embs) >= 3:
            arr = [_np.asarray(e, dtype=_np.float32).reshape(-1) for e in embs]
            arr = [a / (_np.linalg.norm(a) + 1e-9) for a in arr]
            n = len(arr)
            keep = []
            for i in range(n):
                sims = [float(_np.dot(arr[i], arr[j])) for j in range(n) if j != i]
                if float(_np.mean(sims)) >= 0.65:      # 与他人平均相似度过低的剔除
                    keep.append(embs[i])
            if keep and len(keep) < n:
                print(f"voiceprint 剔除离群样本 {n - len(keep)} 条（原本 {n} 条）", flush=True)
                d["embeddings"] = keep
                try:
                    with open(VOICEPRINT_PATH, "w", encoding="utf-8") as f:
                        json.dump(d, f, ensure_ascii=False)
                except Exception:
                    pass
        return d
    except Exception:
        pass
    return None


def _enroll_pending():
    try:
        if not os.path.exists(ENROLL_FLAG):
            return 0
        with open(ENROLL_FLAG, "r", encoding="utf-8") as f:
            return max(0, int((f.read() or "0").strip() or "0"))
    except Exception:
        return 0


def _enroll_add(emb):
    n = _enroll_pending()
    prof = _vp_profile() or {"ver": 1, "threshold": VP_THRESHOLD, "embeddings": []}
    # 注册质量门：和已有样本差太多 → 大概率是别人/杂音，宁可不存也不能污染档案
    if prof["embeddings"]:
        prev = [_np.asarray(e, dtype=_np.float32).reshape(-1) for e in prof["embeddings"]]
        prev = [p / (_np.linalg.norm(p) + 1e-9) for p in prev]
        cur = emb / (_np.linalg.norm(emb) + 1e-9)
        best = max(float(_np.dot(cur, p)) for p in prev)
        if best < 0.62:
            print(f"voiceprint 注册拒收：与已有样本相似度仅 {best:.3f}", flush=True)
            _msgbox("这句不像你，没有录入",
                    f"这句和已录入声音的相似度只有 {best:.2f}（要求 ≥0.62）。\n"
                    f"可能是旁边有人说话或环境太吵。\n\n请把这一句重说一次。")
            return
    prof["embeddings"].append([float(v) for v in emb])
    prof["embeddings"] = prof["embeddings"][-5:]
    n -= 1
    total = len(prof["embeddings"])
    with open(VOICEPRINT_PATH, "w", encoding="utf-8") as f:
        json.dump(prof, f, ensure_ascii=False)
    if n <= 0:
        try:
            os.remove(ENROLL_FLAG)
        except OSError:
            pass
        print(f"voiceprint 注册完成，样本数={total} "
              f"threshold={prof['threshold']}，闸门已生效", flush=True)
        _msgbox("声纹注册完成",
                f"已录入 {total} 个样本，声纹闸门已生效。\n\n"
                f"从现在起，只有你本人的声音会上屏；别人说的话会被直接丢弃。\n"
                f"（想重录：托盘右键 → 声纹注册）")
    else:
        with open(ENROLL_FLAG, "w", encoding="utf-8") as f:
            f.write(str(n))
        print(f"voiceprint 注册样本 +1（还剩 {n} 句，正常说话即可）", flush=True)
        _msgbox("声纹录入中",
                f"已录入第 {total} 个样本，还需要 {n} 句。\n\n"
                f"请像平常一样按住右 Alt 说一句完整的话。")


# ---- A4/A5 Qwen 思维润色 + 读屏上下文 + 纠错回写 ----
_QWEN_READY = [False]

def _init_qwen():
    try:
        from text_refiner import init_qwen_engine
        _QWEN_READY[0] = bool(init_qwen_engine())
    except Exception as e:
        print("qwen init fail:", e, flush=True)
    print("qwen engine ready:", _QWEN_READY[0], flush=True)


_INJ = {"obj": None}

def _screen_context():
    """A5：UIA 读焦点框前文（最后 ~120 字），供 Qwen 纠错的语境。失败返回空。"""
    try:
        if _INJ["obj"] is None:
            from platform_adapter.windows import WindowsPlatformInjector
            _INJ["obj"] = WindowsPlatformInjector()
        ctx = _INJ["obj"].get_focused_context(max_chars=120)
        if ctx:
            return (ctx.get("text_before") or "")[-120:]
    except Exception:
        _INJ["obj"] = None
    return ""


_CHAR_PY_MAP = None

def _norm_py(py):
    p = py.lower().strip()
    if p.startswith(('zh', 'ch', 'sh')):
        p = p[0] + p[2:]
    elif p.startswith('l'):
        p = 'n' + p[1:]
    elif p.startswith('f'):
        p = 'h' + p[1:]
    for src, dst in (('iang', 'ian'), ('uang', 'uan'), ('ang', 'an'), ('eng', 'en'), ('ing', 'in')):
        if p.endswith(src):
            p = p[:-len(src)] + dst
            break
    return p

def _get_char_py_map():
    global _CHAR_PY_MAP
    if _CHAR_PY_MAP is not None:
        return _CHAR_PY_MAP
    mp = {}
    path = os.path.join(PRODUCT, 'rime-data', 'luna_pinyin.dict.yaml')
    try:
        with open(path, 'r', encoding='utf-8-sig', errors='ignore') as f:
            for line in f:
                parts = line.split('\t')
                if len(parts) >= 2 and len(parts[0]) == 1 and '\u4e00' <= parts[0] <= '\u9fff':
                    mp.setdefault(parts[0], set()).add(_norm_py(parts[1]))
    except Exception:
        pass
    _CHAR_PY_MAP = mp
    return _CHAR_PY_MAP

def _is_cjk(ch):
    return '\u4e00' <= ch <= '\u9fff'

def _polish_suspicious(old, new):
    """润色结果可疑就别采纳（宁可保留原句）。
    判据：① 变长超过 30%+4 字；② new 里出现 ≥2 次的 n-gram（n=4..12）在 old 里未重复；
    ③ 中文正文发生非同音字替换或擅自增删中文词（拦住 0.5B 模型幻觉如'一下'->'立项'）。"""
    try:
        import difflib
        o = "".join(ch for ch in old if not ch.isspace())
        n = "".join(ch for ch in new if not ch.isspace())
        if not o or not n:
            return True
        if len(n) > len(o) * 1.3 + 4:
            return True
        for L in range(4, min(13, len(n) // 2 + 1)):
            seen = {}
            for i in range(len(n) - L + 1):
                g = n[i:i + L]
                if g.strip():
                    seen[g] = seen.get(g, 0) + 1
            for g, c in seen.items():
                if c >= 2 and o.count(g) <= 1:
                    return True
        # 去标点/空白比较正文，纯标点修正直接放行
        o_body = "".join(ch for ch in old if ch.isalnum())
        n_body = "".join(ch for ch in new if ch.isalnum())
        if o_body != n_body:
            py_map = _get_char_py_map()
            if py_map:
                sm = difflib.SequenceMatcher(None, o_body, n_body)
                for tag, i1, i2, j1, j2 in sm.get_opcodes():
                    if tag == 'equal':
                        continue
                    osub, nsub = o_body[i1:i2], n_body[j1:j2]
                    if tag == 'replace' and len(osub) == len(nsub):
                        for c1, c2 in zip(osub, nsub):
                            if _is_cjk(c1) and _is_cjk(c2):
                                s1, s2 = py_map.get(c1), py_map.get(c2)
                                if s1 and s2 and s1.isdisjoint(s2):
                                    return True
                    else:
                        # 擅自增删或不等长改写纯中文词，直接拦截
                        changed = osub + nsub
                        if changed and all(_is_cjk(c) for c in changed):
                            return True
    except Exception:
        return False
    return False


def _qwen_polish(text):
    """A4：Qwen2.5-0.5B 同音字/标点纠错（含读屏语境 + 场景口吻）。失败原样返回。"""
    try:
        from text_refiner import llm_thinking_polish, detect_app_context
        cat = detect_app_context(_foreground_app_name())
        res = llm_thinking_polish(text, context_category=cat,
                                  screen_context=_screen_context()) or text
        if res != text and _polish_suspicious(text, res):
            print(f"  qwen polish 丢弃可疑结果: {text!r} -> {res!r}", flush=True)
            return text
        return res
    except Exception:
        return text


def _learn_correction(old, new):
    """A4：Qwen 改了什么就学什么——公共前后缀裁剪出变化词对，回写 custom_dict。"""
    try:
        from text_refiner import record_learned_correction
        i = 0
        while i < min(len(old), len(new)) and old[i] == new[i]:
            i += 1
        j = 0
        while j < min(len(old), len(new)) - i and old[len(old) - 1 - j] == new[len(new) - 1 - j]:
            j += 1
        wrong, correct = old[i:len(old) - j], new[i:len(new) - j]
        if wrong and correct:
            record_learned_correction(wrong, correct)
    except Exception:
        pass



# --------------------------------------------------------------------------
# 全局热键（施工单 §6）：右 Alt 按住说话、松开定稿
# Alt 走系统键路径，TSF 的 key sink 收不到，所以用 WH_KEYBOARD_LL 只监听不拦截。
# --------------------------------------------------------------------------
_SESSIONS = {}          # client_pid -> VoiceSession
_LOCK = threading.Lock()
_ALT = {"down": False, "sess": None}

WH_KEYBOARD_LL = 13
WM_KEYDOWN = 0x0100
WM_SYSKEYDOWN = 0x0104
WM_KEYUP = 0x0101
WM_SYSKEYUP = 0x0105
VK_RMENU = 0xA5
VK_LMENU = 0xA4   # 左 Alt（远控软件常把右 Alt 规范化成左 Alt）
VK_MENU  = 0x12   # 通用 Alt：部分远控/输入法只发这个码
VK_RCTRL = 0xA3
VK_LCTRL = 0xA2
VK_RSHIFT = 0xA1
VK_LSHIFT = 0xA0
VK_LWIN  = 0x5B
VK_RWIN  = 0x5C
LLKHF_INJECTED = 0x10

_CFG_PATH = os.path.join(RT_DIR, "config.json")
_REC_FLAG = os.path.join(RT_DIR, "recording_key")


def _is_key_recording():
    """设置窗正在「录制语音按键」时暂停全局热键；超 60 秒视为陈旧标记自动忽略。"""
    try:
        st = os.stat(_REC_FLAG)
        return (time.time() - st.st_mtime) < 60.0
    except OSError:
        return False

# ---- 语音按键：用户自定义，支持组合键 ----
# config.json 的 voice_key 形如 "ralt" / "f9" / "ctrl+shift+f9" / "alt+space"
_MAIN_NAMES = {
    "ralt": VK_RMENU, "lalt": VK_LMENU, "alt": VK_MENU,
    "rctrl": VK_RCTRL, "lctrl": VK_LCTRL, "ctrl": 0x11,
    "rshift": VK_RSHIFT, "lshift": VK_LSHIFT, "shift": 0x10,
    "lwin": VK_LWIN, "rwin": VK_RWIN, "win": VK_LWIN,
    "space": 0x20, "tab": 0x09, "enter": 0x0D, "return": 0x0D,
    "backspace": 0x08, "insert": 0x2D, "delete": 0x2E,
    "home": 0x24, "end": 0x23, "pageup": 0x21, "pagedown": 0x22,
    "up": 0x26, "down": 0x28, "left": 0x25, "right": 0x27,
    "backtick": 0xC0, "grave": 0xC0, "minus": 0xBD, "equal": 0xBB,
    "lbracket": 0xDB, "rbracket": 0xDD, "backslash": 0xDC,
    "semicolon": 0xBA, "quote": 0xDE, "comma": 0xBC, "period": 0xBE, "slash": 0xBF,
}
for _i in range(1, 25):                       # VK_F1 = 0x70
    _MAIN_NAMES["f%d" % _i] = 0x6F + _i
for _c in "abcdefghijklmnopqrstuvwxyz":
    _MAIN_NAMES[_c] = ord(_c.upper())
for _d in "0123456789":
    _MAIN_NAMES[_d] = ord(_d)

# 修饰键：spec = 指定哪一侧；gen = 左右任一
_MOD_SPEC = {
    "lctrl": (0x01, VK_LCTRL), "rctrl": (0x02, VK_RCTRL),
    "lalt": (0x04, VK_LMENU), "ralt": (0x08, VK_RMENU),
    "lshift": (0x10, VK_LSHIFT), "rshift": (0x20, VK_RSHIFT),
    "lwin": (0x40, VK_LWIN), "rwin": (0x80, VK_RWIN),
}
_MOD_GEN = {"ctrl": 0x01, "alt": 0x02, "shift": 0x04, "win": 0x08}
_GEN_VKS = {0x01: (VK_LCTRL, VK_RCTRL),
            0x02: (VK_LMENU, VK_RMENU, VK_MENU),
            0x04: (VK_LSHIFT, VK_RSHIFT),
            0x08: (VK_LWIN, VK_RWIN)}
DEFAULT_KEY = "ralt"
# 右 Alt 的兼容别名：远控软件会把右 Alt 规范化成左 Alt / 通用 Alt
_MAIN_ALIASES = {VK_RMENU: (VK_LMENU, VK_MENU)}


def _parse_voice_key(spec):
    """'ctrl+alt' / 'alt+q' / 'ctrl+shift+f9' / 'ralt' -> (main_vk, spec, gen, pure)。
    pure=True 表示「纯修饰键组合」：所有键都按住即触发，任一松开即结束。"""
    toks = [t.strip().lower() for t in str(spec or DEFAULT_KEY).split("+") if t.strip()]
    if not toks:
        toks = [DEFAULT_KEY]

    def _masks(names):
        sm = gm = 0
        for m in names:
            if m in _MOD_SPEC:
                sm |= _MOD_SPEC[m][0]
            elif m in _MOD_GEN:
                gm |= _MOD_GEN[m]
            else:
                return None
        return (sm, gm)

    all_mods = all((m in _MOD_SPEC) or (m in _MOD_GEN) for m in toks)
    if all_mods:
        if len(toks) == 1 and toks[0] in _MOD_SPEC:
            return (_MOD_SPEC[toks[0]][1], 0, 0, False)    # 具体某一侧的单键（ralt/lalt…）
        r = _masks(toks)
        if r is None:
            return (VK_RMENU, 0, 0, False)
        return (0, r[0], r[1], True)                        # 纯修饰键组合
    main = toks[-1]
    if main not in _MAIN_NAMES:
        return (VK_RMENU, 0, 0, False)
    if len(toks) == 1:
        return (_MAIN_NAMES[main], 0, 0, False)
    r = _masks(toks[:-1])
    if r is None:
        return (VK_RMENU, 0, 0, False)
    return (_MAIN_NAMES[main], r[0], r[1], False)


def _release_vks(spec_mask, gen_mask):
    """按住说话期间，松开这些键中的任意一个都算结束。"""
    vks = set()
    for bit, vk in _MOD_SPEC.values():
        if spec_mask & bit:
            vks.add(vk)
    for bit, group in _GEN_VKS.items():
        if gen_mask & bit:
            vks.update(group)
    return vks


_CUR = {"name": DEFAULT_KEY, "spec": _parse_voice_key(DEFAULT_KEY), "enabled": True}


def _mods_down(spec_mask, gen_mask):
    u32 = ctypes.windll.user32
    for bit, vk in _MOD_SPEC.values():
        if spec_mask & bit and not (u32.GetAsyncKeyState(vk) & 0x8000):
            return False
    for bit, group in _GEN_VKS.items():
        if gen_mask & bit and not any(u32.GetAsyncKeyState(v) & 0x8000 for v in group):
            return False
    return True


def _load_voice_cfg():
    try:
        with open(_CFG_PATH, "r", encoding="utf-8") as f:
            cfg = json.load(f)
        s = str(cfg.get("voice_key") or DEFAULT_KEY).strip().lower() or DEFAULT_KEY
        en = bool(int(cfg.get("voice_enabled", 1)))
        return s, en
    except Exception:
        return DEFAULT_KEY, True


def _key_watch():
    while True:
        name, en = _load_voice_cfg()
        spec = _parse_voice_key(name)
        changed = (name != _CUR["name"] or spec != _CUR["spec"] or en != _CUR["enabled"])
        if changed:
            _CUR["name"] = name
            _CUR["spec"] = spec
            _CUR["enabled"] = en
            # 换键或关闭语音时复位挂起的按住状态，防止 _ALT["down"] 永久卡死
            if _ALT["down"]:
                sess = _ALT["sess"]
                _ALT["down"] = False
                _ALT["sess"] = None
                if sess is not None:
                    threading.Thread(target=sess.stop, daemon=True).start()
            print("hotkey: 语音键 -> %s enabled=%s (main=0x%X spec=0x%X gen=0x%X pure=%s)"
                  % (name, en, spec[0], spec[1], spec[2], spec[3]), flush=True)
        time.sleep(2)


class KBDLLHOOKSTRUCT(ctypes.Structure):
    _fields_ = [("vkCode", wintypes.DWORD),
                ("scanCode", wintypes.DWORD),
                ("flags", wintypes.DWORD),
                ("time", wintypes.DWORD),
                ("dwExtraInfo", ctypes.c_size_t)]


def _session_for_foreground():
    """热键只对「当前前台窗口所属进程」生效，否则语音会跑到别的程序里去。"""
    import ctypes
    from ctypes import wintypes
    u32 = ctypes.windll.user32
    hwnd = u32.GetForegroundWindow()
    fg_pid = 0
    if hwnd:
        pid = wintypes.DWORD(0)
        u32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        fg_pid = int(pid.value)
    with _LOCK:
        if fg_pid and fg_pid in _SESSIONS:
            return _SESSIONS[fg_pid]
        # 前台进程没有连（还没触发过输入法激活）：
        # 只有"全桌面上只有一个会话"时才兜底，否则宁可不响应，
        # 也绝不把语音投到别的程序里去。
        if len(_SESSIONS) == 1:
            return next(iter(_SESSIONS.values()))
        return None


_HK_Q = queue.Queue(maxsize=1024)


def _hk_handle(wParam, vk):
    """在 worker 线程里处理按键。
    绝不能在钩子回调里做这件事：WH_KEYBOARD_LL 回调超过 LowLevelHooksTimeout（默认 300ms）
    会被 Windows 静默摘掉，表现就是「热键一开始能用、后来彻底没反应」。"""
    try:
        main_vk, spec_mask, gen_mask, pure = _CUR["spec"]
        main_set = (main_vk,) + _MAIN_ALIASES.get(main_vk, ())
        req = _release_vks(spec_mask, gen_mask)
        down = wParam in (WM_KEYDOWN, WM_SYSKEYDOWN)
        up = wParam in (WM_KEYUP, WM_SYSKEYUP)
        if down:
            if not _CUR.get("enabled", True) or _is_key_recording():
                return
            # 纯修饰键组合：按到组合里任一键且全部按住；普通组合：按到主键且修饰键齐
            if pure:
                if vk not in req:
                    return
            elif vk not in main_set:
                return
            if _ALT["down"]:
                return
            if not _mods_down(spec_mask, gen_mask):
                return
            sess = _session_for_foreground()
            if sess is None:
                print("hotkey: 按下但前台没有可绑定的会话"
                      "（前台不是文本框 / 该程序没加载输入法）", flush=True)
                return
            _ALT["down"] = True
            _ALT["sess"] = sess
            print(f"hotkey: 按下（{_CUR['name']}）-> start pid={sess.client_pid}", flush=True)

            def _go(s=sess):
                try:
                    r = s.start()
                except Exception as e:
                    r = f"异常 {e}"
                print(f"hotkey start -> {r} pid={s.client_pid}", flush=True)

            threading.Thread(target=_go, daemon=True).start()
        elif up:
            if not _ALT["down"]:
                return
            # 主键松开，或组合里的任一修饰键先松开，都算「说话结束」
            if vk not in main_set and vk not in req:
                return
            sess = _ALT["sess"]
            _ALT["down"] = False
            _ALT["sess"] = None
            print(f"hotkey: 松开 -> stop pid={getattr(sess, 'client_pid', 0)}", flush=True)
            if sess is not None:
                def _stop(s=sess):
                    try:
                        s.stop()
                    except Exception as e:
                        print("hotkey stop 异常:", e, flush=True)

                threading.Thread(target=_stop, daemon=True).start()
    except Exception as exc:
        print("hotkey handle error:", exc, flush=True)


def _hk_worker():
    while True:
        try:
            wParam, vk = _HK_Q.get()
        except Exception:
            time.sleep(0.05)
            continue
        _hk_handle(wParam, vk)


def start_hotkey_thread():
    import ctypes
    from ctypes import wintypes
    user32 = ctypes.WinDLL("user32", use_last_error=True)

    HOOKPROC = ctypes.WINFUNCTYPE(ctypes.c_ssize_t, ctypes.c_int,
                                  ctypes.c_size_t, ctypes.c_ssize_t)

    def handler(nCode, wParam, lParam):
        # 回调里只做一件事：把事件塞进队列。代码越多越可能超时被摘钩子。
        # 组合键需要修饰键的松开事件，所以这里不过滤键，交给 worker 判。
        try:
            if nCode == 0:
                kb = ctypes.cast(lParam, ctypes.POINTER(KBDLLHOOKSTRUCT)).contents
                if not (os.environ.get("LINGDONG_IGNORE_INJECTED") == "1"
                        and (kb.flags & LLKHF_INJECTED)):
                    try:
                        _HK_Q.put_nowait((int(wParam), int(kb.vkCode)))
                    except Exception:
                        pass
        except Exception:
            pass
        return user32.CallNextHookEx(None, nCode, wParam, lParam)

    proc = HOOKPROC(handler)
    threading.Thread(target=_hk_worker, name="ld-hotkey-worker", daemon=True).start()
    threading.Thread(target=_key_watch, name="ld-hotkey-config", daemon=True).start()

    def run():
        # WH_KEYBOARD_LL: 回调在本进程内执行，hMod 传 NULL、dwThreadId 传 0（全桌面）
        user32.SetWindowsHookExW.restype = ctypes.c_void_p
        user32.SetWindowsHookExW.argtypes = [ctypes.c_int, HOOKPROC, ctypes.c_void_p, wintypes.DWORD]
        user32.CallNextHookEx.restype = ctypes.c_ssize_t
        user32.CallNextHookEx.argtypes = [ctypes.c_void_p, ctypes.c_int,
                                          ctypes.c_size_t, ctypes.c_ssize_t]
        user32.UnhookWindowsHookEx.argtypes = [ctypes.c_void_p]
        user32.MsgWaitForMultipleObjectsEx.restype = wintypes.DWORD
        user32.MsgWaitForMultipleObjectsEx.argtypes = [wintypes.DWORD, ctypes.c_void_p,
                                                       wintypes.DWORD, wintypes.DWORD, wintypes.DWORD]
        h = user32.SetWindowsHookExW(WH_KEYBOARD_LL, proc, None, 0)
        if not h:
            print("SetWindowsHookEx failed err=", ctypes.get_last_error(), flush=True)
            return
        print("hotkey hook installed (%s = hold to talk)" % _CUR["name"], flush=True)
        msg = wintypes.MSG()
        while True:
            # 20 秒自愈：钩子万一被系统摘掉，重装即可恢复，不必重启服务
            r = user32.MsgWaitForMultipleObjectsEx(0, None, 20000, 0x04FF, 0x0004)
            if r == 0:
                while user32.PeekMessageW(ctypes.byref(msg), None, 0, 0, 1) > 0:
                    user32.TranslateMessage(ctypes.byref(msg))
                    user32.DispatchMessageW(ctypes.byref(msg))
                continue
            try:
                if h:
                    user32.UnhookWindowsHookEx(ctypes.c_void_p(h))
                h = user32.SetWindowsHookExW(WH_KEYBOARD_LL, proc, None, 0)
                if not h:
                    print("hotkey hook refresh FAILED err=", ctypes.get_last_error(), flush=True)
            except Exception as e:
                print("hotkey hook refresh 异常:", e, flush=True)

    threading.Thread(target=run, name="ld-hotkey-hook", daemon=True).start()

_CTX_READY = False


def _install_windows_context_map():
    """text_refiner 的场景表是 Mac 的（search 只认 Spotlight/Alfred）。
    Windows 上搜索场景是浏览器，这里补一层映射，不改原文件。"""
    global _CTX_READY
    if _CTX_READY:
        return
    try:
        from text_refiner import APP_CONTEXT_PROFILES as P
        P.setdefault("search", {"apps": []})["apps"] += [
            "chrome", "msedge", "firefox", "brave", "opera", "vivaldi",
            "searchui", "searchapp", "everything",
        ]
        P.setdefault("document", {"apps": []})["apps"] += [
            "notepad", "wps", "writer", "acrobat", "foxit", "onenote",
        ]
        P.setdefault("developer", {"apps": []})["apps"] += [
            "windowsterminal", "cmd.exe", "powershell", "pwsh", "devenv",
            "goland", "clion", "rider", "sublime_text",
        ]
        P.setdefault("social", {"apps": []})["apps"] += [
            "weixin", "tim", "feishu", "yy",
        ]
        _CTX_READY = True
    except Exception:
        pass


def _foreground_app_name() -> str:
    try:
        import ctypes
        from ctypes import wintypes
        u32 = ctypes.windll.user32
        k32 = ctypes.windll.kernel32
        hwnd = u32.GetForegroundWindow()
        if not hwnd:
            return ""
        pid = wintypes.DWORD()
        u32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        h = k32.OpenProcess(0x1000, False, pid.value)
        if not h:
            return ""
        buf = ctypes.create_unicode_buffer(1024)
        size = wintypes.DWORD(1024)
        name = ""
        if k32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(size)):
            name = os.path.basename(buf.value)
        k32.CloseHandle(h)
        return name
    except Exception:
        return ""


def _polish_for_context(text: str) -> str:
    """B2/B5/B6：场景适配 + 可选本地润色。任一步失败都退回原文。"""
    if not text:
        return text
    out = text
    _install_windows_context_map()
    try:
        from text_refiner import detect_app_context, adapt_text_for_context
        out = adapt_text_for_context(out, detect_app_context(_foreground_app_name()))
    except Exception:
        pass
    if os.environ.get("LINGDONG_LLM", "0") == "1":
        try:
            from text_refiner import llm_thinking_polish
            polished = llm_thinking_polish(out)
            if polished:
                out = polished
        except Exception:
            pass
    return out


class Sink:
    def __init__(self, emit):
        self.emit = emit
        self.last_final = ""

    def _push(self, text):
        text = _polish_for_context(text)
        self.last_final = text
        self.emit({"t": "final", "text": text, "id": f"c-{int(time.time() * 1000)}"})
        return True

    def replace_typed(self, anchor, old, new):
        return self._push(new)

    def insert_text(self, text):
        return self._push(text)

    def capture_focus_anchor(self):
        return {"hwnd": 0, "pid": 0}

    def is_focus_anchor_matched(self, anchor):
        return True


class VoiceSession:
    def __init__(self, asr, emit):
        self.client_pid = 0
        self.asr = asr
        self.emit = emit
        self.talk = None
        self.stream = None
        self.gen = 0
        self.audio_q = queue.Queue()
        self.lock = threading.Lock()
        self.pump = None
        self.running = False
        self.cancelled = False
        self.stop_requested_at = 0.0   # 快速点按 Alt：stop 可能先于 start 完成
        # 2.7.3 接线新增状态
        self.last_committed = ""       # 语音指令 / 声纹撤回用：最近一次上屏的语音文本
        self.prev_committed = ""       # 上上句（两段式误上屏指令字样时恢复用）
        self._vad_saw_speech = False   # A6：本句 VAD 是否检出过语音
        self._vad_state = {"buf": None}  # A6：VAD 512 样本窗缓冲余量
        # 分段预识别状态（长句停顿期间后台提前跑 SenseVoice，松手只算尾段）
        self._pre_lock = threading.Lock()
        self._pre_texts = []
        self._seg_idx = 0
        self._last_speech_idx = 0
        self._last_speech_t = 0.0
        self._pre_thread = None
        self._pre_shown_idx = 0

    def start(self):
        _tb = time.monotonic()
        with self.lock:
            if self.running:
                return "already"
            if self.asr.online is None:
                self.emit({"t": "error", "msg": self.asr.error or "流式模型未就绪"})
                return "error"
            self.cancelled = False
            self.gen += 1
            gen = self.gen
            self._vad_saw_speech = False
            self._vad_state = {"buf": None}
            with self._pre_lock:
                self._pre_texts = []
            self._seg_idx = 0
            self._last_speech_idx = 0
            self._last_speech_t = 0.0
            self._pre_thread = None
            self._pre_shown_idx = 0
            if _VAD["vad"] is not None:
                try:
                    _VAD["vad"].reset()
                except Exception:
                    pass
            self.talk = wh.Talk(self.asr, Sink(self.emit), {"hwnd": 0, "pid": 0})
            self.audio_q = queue.Queue()

            def on_audio(indata, frames, time_info, status_info):
                if self.running and self.gen == gen:
                    self.audio_q.put((gen, indata.copy()))

            try:
                import sounddevice as sd
                self.stream = sd.InputStream(
                    samplerate=16000, channels=1, dtype="float32",
                    blocksize=1280, callback=on_audio,
                )
                self.stream.start()
            except Exception as exc:
                self.emit({"t": "error", "msg": f"麦克风打不开 {exc}"})
                self.stream = None
                self.talk = None
                return "error"

            self.running = True
            self.pump = threading.Thread(target=self._pump, args=(gen,), daemon=True)
            self.pump.start()
            raced = self.stop_requested_at >= _tb
        if raced:
            # stop 在 start 完成前就到（用户快速点按热键）：立即停，别把麦克风留开
            print("start: stop 先到（快速点按），立即停止", flush=True)
            self.stop()
            return "stopped(race)"
        return "started"

    def _pump(self, gen):
        import numpy as _np
        last_partial = ""
        last_level = 0.0
        while True:
            with self.lock:
                alive = self.running and self.gen == gen
                talk = self.talk
            if not alive or talk is None:
                break
            drained = False
            while True:
                try:
                    cg, chunk = self.audio_q.get_nowait()
                except queue.Empty:
                    break
                drained = True
                if cg == gen:
                    # 2.7.3 自动增益：很多耳机麦/默认麦电平过低（实测峰值仅 0.05，
                    # 正常应 0.3~0.8），轻声开头会被底噪淹没导致丢字、流式检测迟钝。
                    # 用缓慢衰减的峰值估计把信号抬到 ~0.5，只放大不衰减，静音不放大。
                    try:
                        import numpy as _np2
                        _c = _np2.asarray(chunk, dtype=_np2.float32).reshape(-1)
                        _pk = float(_np2.max(_np2.abs(_c))) if _c.size else 0.0
                        self._agc_peak = max(_pk, getattr(self, "_agc_peak", 0.0) * 0.995)
                        _gain = min(20.0, max(1.0, 0.5 / max(self._agc_peak, 1e-4)))
                        if _gain > 1.01:
                            chunk = _np2.clip(_c * _gain, -1.0, 1.0)
                    except Exception:
                        pass
                    try:
                        rms = float(_np.sqrt(_np.mean(
                            _np.asarray(chunk, dtype=_np.float32).astype(_np.float64) ** 2)))
                        talk.level = min(1.0, max(0.0, (rms - 0.002) / 0.08))
                    except Exception:
                        talk.level = 0.0
                    _vad_hit = _vad_speech(self._vad_state, chunk)   # A6：silero 检出语音
                    if _vad_hit:
                        self._vad_saw_speech = True
                        talk.heard = True
                    _now_c = time.monotonic()
                    talk.push(chunk, _now_c)   # Talk.push 阈值单位是秒（SILENCE_SEC=0.24），勿传毫秒
                    if _vad_hit or (_VAD["vad"] is None and getattr(talk, "level", 0.0) > 0.05):
                        self._last_speech_idx = len(talk.chunks)
                        self._last_speech_t = _now_c
            now_t = time.monotonic()
            # 长句中途停顿 ≥0.42s 且已累积 ≥2.56s 音频：后台预识别这一段，松手只算尾段
            _cur_n = len(talk.chunks)
            _pre_busy = self._pre_thread is not None and self._pre_thread.is_alive()
            if (not _pre_busy
                    and self.asr.sense is not None
                    and self._last_speech_t > 0.0
                    and (now_t - self._last_speech_t) >= self.PRE_PAUSE_SEC
                    and (_cur_n - self._seg_idx) >= self.PRE_MIN_CHUNKS
                    and (self._last_speech_idx - self._seg_idx) >= self.PRE_MIN_SPEECH):
                _seg_chunks = list(talk.chunks[self._seg_idx:_cur_n])
                _seg_hint = (talk.shown or "")[self._pre_shown_idx:]
                self._pre_shown_idx = len(talk.shown or "")
                self._seg_idx = max(self._seg_idx, _cur_n - self.PRE_OVERLAP)
                self._pre_thread = threading.Thread(
                    target=self._run_pre_seg,
                    args=(gen, _seg_chunks, _seg_hint),
                    name="ld-pre-sense", daemon=True,
                )
                self._pre_thread.start()
            if now_t - last_level >= 0.033:
                last_level = now_t
                _lv = round(float(getattr(talk, "level", 0.0) or 0.0), 3)
                self.emit({"t": "level", "v": _lv})
                # v2.9.3 桌面常驻粒子（LingDongDock.ps1）读这个文件取音量；
                # 只在按住说话时写，松手后文件不再更新，dock 判定超过 500ms 即回落待机。
                global _LVL_TS
                if now_t - _LVL_TS >= 0.066:
                    _LVL_TS = now_t
                    try:
                        with open(LVL_PATH, "w", encoding="ascii") as _f:
                            _f.write(str(_lv))
                    except Exception:
                        pass
            if talk.shown and talk.shown != last_partial:
                last_partial = talk.shown
                self.emit({"t": "partial", "text": talk.shown})
            if not drained:
                time.sleep(0.005)

    def _run_pre_seg(self, gen, seg_chunks, seg_hint):
        try:
            _tp0 = time.monotonic()
            _txt = _finalize_fused(self.asr, seg_chunks, seg_hint)
            _pms = (time.monotonic() - _tp0) * 1000
            with self._pre_lock:
                if self.gen == gen and _txt:
                    self._pre_texts.append(_txt)
            print(f"  pre-sense: {len(seg_chunks)*0.08:.1f}s -> {len(_txt)}字 ({_pms:.0f}ms)",
                  flush=True)
        except Exception as exc:
            print("  pre-sense error:", exc, flush=True)

    def stop(self):
        _t0 = time.monotonic()
        with self.lock:
            self.stop_requested_at = _t0
            if not self.running:
                return
            self.running = False
            talk = self.talk
            stream = self.stream
            gen = self.gen
            self.stream = None
        _t1 = time.monotonic()
        if stream is not None:
            # on_audio 已在 running=False 后立即停入队，stop+close 全部扔后台，省掉 30~80ms
            threading.Thread(target=self._close_stream, args=(stream,),
                             name="ld-stream-close", daemon=True).start()
        _t2 = time.monotonic()
        if self.pump is not None:
            self.pump.join(timeout=2)
            self.pump = None
        _t3 = time.monotonic()
        if talk is None:
            return
        while True:
            try:
                cg, chunk = self.audio_q.get_nowait()
            except queue.Empty:
                break
            if cg == gen:
                talk.push(chunk, time.monotonic())   # Talk.push 阈值单位是秒（SILENCE_SEC=0.24），勿传毫秒
        if self.cancelled:
            self.emit({"t": "final", "text": "", "id": f"c-{int(time.time() * 1000)}"})
            return
        try:
            _nch = len(getattr(talk, "chunks", None) or [])
            _shown = getattr(talk, "shown", "") or ""
            print(f"  stop: chunks={_nch} heard={talk.heard} shown={_shown!r}", flush=True)
        except Exception:
            pass
        heard = bool(getattr(talk, "heard", False))
        if heard and _VAD["vad"] is not None and not self._vad_saw_speech \
                and not getattr(talk, "shown", ""):
            # A6：VAD 在线且整句未检出语音、且流式也零转写——才按噪声/键盘误触丢弃。
            # 只要流式已出字（talk.shown 非空）就证明确有语音，VAD 实时漏检不得吞句
            # （实测「今天天气不错」被误判静音，尾字丢失）。防幻觉只对纯噪声生效。
            heard = False
            print("vad veto: 整句未检出语音，按静音丢弃", flush=True)
        if not heard:
            self.emit({"t": "final", "text": "", "id": f"c-{int(time.time() * 1000)}"})
            return
        _t4 = time.monotonic()
        if talk.chunks:
            self._finalize_two_stage(talk, _t0, _t1, _t2, _t3, _t4)
        else:
            # 补帧时静音断句已经把最后一小句定稿了（Sink.last_final 已发）
            sink = getattr(talk, "injector", None)
            if not talk.shown and not (sink is not None and getattr(sink, "last_final", "")):
                self.emit({"t": "final", "text": "", "id": f"c-{int(time.time() * 1000)}"})

    @staticmethod
    def _close_stream(stream):
        try:
            stream.stop()
        except Exception:
            pass
        try:
            stream.close()
        except Exception:
            pass

    # ------------------------------------------------------------------
    # 2.7.3 接线新增：上屏跟踪 / 语音指令 / 声纹闸门 / Qwen+声纹收尾链
    # ------------------------------------------------------------------
    def _commit(self, text):
        """语音上屏（final）。同时维护 last/prev，供语音指令与声纹撤回使用。"""
        text = text or ""
        if self.last_committed and self.last_committed != text:
            self.prev_committed = self.last_committed
        print(f"  commit: {text!r} (len={len(text)})", flush=True)
        self.emit({"t": "final", "text": text, "id": f"c-{int(time.time() * 1000)}"})
        self.last_committed = text

    def _handle_command(self, cmd, junk_committed=""):
        """A2/A7 语音指令执行：撤回上一句 / 把X改成Y / 提炼要点。返回 True=已处理。"""
        if cmd is None:
            return False
        kind, a, b = cmd
        if junk_committed:
            # 两段式下指令字样可能已随流式误上屏：原位清掉，不留在正文里
            self.emit({"t": "revise", "old": junk_committed, "new": ""})
            self.last_committed = ""
            print(f"  voicecmd: 清除误上屏的指令字样 {junk_committed!r}", flush=True)
        if kind == "summary":
            prev = self.last_committed or self.prev_committed
            if not prev:
                print("  voicecmd: 提炼要点——没有上一句可总结", flush=True)
                return True
            try:
                from text_refiner import extract_bullets
                bullets = extract_bullets(prev)
            except Exception:
                bullets = []
            if bullets:
                self._commit("\n".join(bullets))
                print(f"  voicecmd: 提炼要点 -> {len(bullets)} 条", flush=True)
            return True
        prev = self.last_committed
        if not prev:
            print("  voicecmd: 没有上一句可操作", flush=True)
            return True
        if kind == "undo":
            self.emit({"t": "revise", "old": prev, "new": ""})
            self.last_committed = ""
            print(f"  voicecmd: 撤回上一句（{len(prev)} 字）", flush=True)
        elif kind == "replace":
            new = prev.replace(a, b)
            if new != prev:
                self.emit({"t": "revise", "old": prev, "new": new})
                self.last_committed = new
                print(f"  voicecmd: {a!r} -> {b!r}", flush=True)
            else:
                print(f"  voicecmd: 上一句中没有「{a}」，忽略", flush=True)
        return True

    def _vp_gate_before_commit(self, chunks, text):
        """v2.9.4 上屏前声纹判定（替代「先上屏再撤回」）。
        原因：Electron 宿主（Hermes/WorkBuddy）不渲染上屏后的原位修订，
        撤回发过去也没用，用户看到的就是「声纹没生效」。
        返回 True=放行 / False=拒绝 / None=无档案或判不了（放行）。"""
        try:
            if not text:
                return None
            if _enroll_pending() > 0:
                return None                     # 注册期间不拦，否则录不进去
            prof = _vp_profile()
            if prof is None:
                return None
            emb = _vp_embed(chunks)
            if emb is None:
                print("  voiceprint 无法提取声纹（音频太短/太轻），本句放行", flush=True)
                return None
            best = 0.0
            for e in prof.get("embeddings", []):
                v = _np.asarray(e, dtype=_np.float32).reshape(-1)
                if v.size == emb.size and float(_np.linalg.norm(v)) > 0:
                    best = max(best, float(_np.dot(emb, v) /
                                           (_np.linalg.norm(emb) * _np.linalg.norm(v) + 1e-9)))
            th = float(prof.get("threshold", VP_THRESHOLD))
            print(f"  voiceprint 上屏前判定 sim={best:.3f} (阈值 {th:.2f}) -> "
                  f"{'放行' if best >= th else '拒绝'}", flush=True)
            if best < th:
                _vp_reject_notice(best, th)
            return best >= th
        except Exception as e:
            print("voiceprint 上屏前判定出错:", e, flush=True)
            return None

    def _voiceprint_gate(self, chunks, committed):
        """A3 声纹闸门（Depp 拍板：先上屏，非本人 ~0.3s 后自动撤回）。
        注册标记优先；无档案=放行，绝不锁死。"""
        try:
            if not committed:
                return
            enroll_n = _enroll_pending()
            prof = _vp_profile()
            if prof is None and enroll_n <= 0:
                return
            emb = _vp_embed(chunks)
            if emb is None:
                return
            if enroll_n > 0:
                _enroll_add(emb)
                return
            if prof is None:
                return
            best = 0.0
            for e in prof.get("embeddings", []):
                v = _np.asarray(e, dtype=_np.float32).reshape(-1)
                if v.size == emb.size and float(_np.linalg.norm(v)) > 0:
                    best = max(best, float(_np.dot(emb, v) /
                                            (_np.linalg.norm(emb) * _np.linalg.norm(v) + 1e-9)))
            if best < float(prof.get("threshold", VP_THRESHOLD)):
                time.sleep(0.25)   # 让先上屏的字可见一瞬，再撤
                cur = self.last_committed
                if cur == committed:   # 用户还没继续输入/说话，才撤
                    self.emit({"t": "revise", "old": cur, "new": ""})
                    self.last_committed = ""
                    print(f"voiceprint REJECT sim={best:.3f} < threshold -> 已撤回 {cur!r}",
                          flush=True)
                else:
                    print(f"voiceprint REJECT sim={best:.3f}，但正文已变化，不撤回", flush=True)
            else:
                print(f"voiceprint pass sim={best:.3f}", flush=True)
        except Exception as e:
            print("voiceprint gate error:", e, flush=True)

    def _post_chain(self, committed, chunks):
        """A4 Qwen 第三段润色 + A3 声纹闸门（异步收尾，不影响松手即上屏的延迟）。"""
        try:
            if _QWEN_READY[0] and committed:
                _t = time.monotonic()
                polished = _qwen_polish(committed)
                _ms = int((time.monotonic() - _t) * 1000)
                if polished and polished != committed and self.last_committed == committed:
                    self.emit({"t": "revise", "old": committed, "new": polished})
                    self.last_committed = polished
                    # 不再用 Qwen 输出自动回写 custom_dict，防止 0.5B 幻觉污染词库
                    print(f"  qwen revise: {committed!r} -> {polished!r} ({_ms}ms)", flush=True)
                    committed = polished
                else:
                    print(f"  qwen polish: 无改动 ({_ms}ms)", flush=True)
            self._voiceprint_gate(chunks, committed)
        except Exception as e:
            print("post chain error:", e, flush=True)

    def _revise_stage(self, ev, box, stream_text, chunks):
        """两段式第二段：SenseVoice 定稿修订 → Qwen 第三段 → 声纹闸门。"""
        ev.wait(15)
        s = box.get("text", "")
        if s:
            cmd = _parse_command(s)
            if cmd:
                # 流式没听清、定稿才发现是指令：先清误上屏字样再执行
                self._handle_command(cmd, junk_committed=stream_text)
                return
            if s != stream_text:
                self.emit({"t": "revise", "old": stream_text, "new": s})
                self.last_committed = s
                print(f"  revise: 流式 {len(stream_text)} 字 -> 定稿 {len(s)} 字", flush=True)
        self._post_chain(self.last_committed or stream_text, chunks)

    # 2.7.3 两段式上屏。策略：
    #   · 定稿能在 SENSE_WAIT_SEC 内跑完（短句）→ 直接上屏完整定稿，单段无改写；
    #   · 跑不完（长句）→ 立刻上屏流式结果，定稿完成后发 revise，
    #     DLL 校验原位文字未变才替换。
    # 关键修正（尾字丢失）：热键 handler 早已把 stop() 丢到工作线程（见 _stop），
    # 钩子回调立即 CallNextHookEx 返回，stop() 阻塞不在钩子线程——旧注释「钩子阻塞
    # 上限 ≈ SENSE_WAIT_SEC」已过时。因此可安全调大等待。Electron 宿主（Hermes/
    # WorkBuddy）不渲染「上屏后再编辑」的 revise，两段式先上屏的流式缺尾字会永久丢失；
    # 单段彻底绕开 revise。
    # ev.wait 定稿一就绪即返回，延迟=实际定稿耗时（非等满预算），短句依旧快。
    # v2.8.1：0.5→2.0。实测定稿速率≈123ms/s 音频（16s 句≈1.98s），0.5s 预算只覆盖
    # ≤4s 短句；稍长的句子全部走两段式→上屏的是无标点流式文本，定稿修订 2-6s 后才到，
    # 用户早已发送/宿主不渲染→「整段话没有标点、没有断句」。2.0s 覆盖≤16s 句（绝大多数），
    # 定稿一就绪即提交带标点的 SenseVoice 文本；等待期间浮层保留处理态动画（见 voice.cpp）。
    # v2.9.0：预算改为「按音频长度自适应」，默认 0.5s + 0.10s/秒音频，上限 8s。
    # 实测定稿速率 ≈ 75–125ms/s 音频（27s 句 1.55s；41s 句 2.58s；68s 句 5.17s），
    # 固定 2.0s 让 >16s 的句子全走两段式：先上屏的是「流式模型」的文本，而流式
    # （zipformer 2023）与定稿（SenseVoice）差距很大——同一句 27s 录音实测
    # 「探讨一下微信输入法的支付」vs 定稿「参考一下微信输入法的字库」，长度少 25~32%。
    # 用户感知就是「长句先上错的字，一两秒后又整段改一遍」。
    # 所以长句一律等定稿、单段上屏：等待期间浮层显示处理态，文字只在定稿时落一次。
    SENSE_WAIT_SEC = 2.0        # 短句保底
    SENSE_WAIT_MAX = 8.0        # 长句上限（超过就退回两段式）
    SENSE_WAIT_PER_SEC = 0.10   # 每秒音频追加的等待预算
    PRE_MIN_CHUNKS = 32         # 至少累积 ~2.56s 才切一段后台预识别
    PRE_MIN_SPEECH = 12         # 段内至少 ~1.0s 有效语音
    PRE_PAUSE_SEC  = 0.42       # 停顿 ≥0.42s 触发预识别
    PRE_OVERLAP    = 2          # 留 2 帧(160ms)静音余量给下一段开头

    def _finalize_two_stage(self, talk, _t0, _t1, _t2, _t3, _t4):
        asr = self.asr
        chunks = talk.chunks
        talk.chunks = []
        pre_thread = self._pre_thread
        seg_idx = self._seg_idx
        last_sp_idx = self._last_speech_idx
        pre_shown_idx = self._pre_shown_idx
        shown_all = getattr(talk, "shown", "") or ""
        # 诊断：设 LINGDONG_DUMP_WAV=1 时把本句音频存成 WAV，便于在真实音频上量化识别率
        if chunks and os.environ.get("LINGDONG_DUMP_WAV") == "1":
            try:
                import wave as _w
                import numpy as _np
                _audio = _np.concatenate([_np.asarray(c, dtype=_np.float32).reshape(-1) for c in chunks])
                _path = os.path.join(os.environ.get("TEMP", "."),
                                     f"ld_utt_{int(time.time() * 1000)}.wav")
                with _w.open(_path, "wb") as _f:
                    _f.setnchannels(1)
                    _f.setsampwidth(2)
                    _f.setframerate(16000)
                    _f.writeframes((_np.clip(_audio, -1.0, 1.0) * 32767.0).astype(_np.int16).tobytes())
                print(f"DUMP_WAV {_path} audio={len(_audio)/16000:.2f}s rms={float(_np.sqrt(_np.mean(_audio.astype(_np.float64)**2))):.4f}", flush=True)
            except Exception as _e:
                print("dump wav err:", _e, flush=True)
        # 先立刻启动 _sense 后台定稿，再并行整理 stream_text（不让 regex/前景窗检测卡在定稿前）
        box = {}
        ev = threading.Event()

        def _sense():
            try:
                ta = time.monotonic()
                _seg_note = ""
                if seg_idx > 0:
                    if pre_thread is not None and pre_thread.is_alive():
                        pre_thread.join(timeout=6.0)
                    with self._pre_lock:
                        parts = list(self._pre_texts)
                    tail_chunks = chunks[seg_idx:]
                    tail_has_speech = last_sp_idx > seg_idx + 1
                    if not tail_has_speech and len(tail_chunks) >= 4:
                        try:
                            _ta = _np.concatenate([_np.asarray(c, dtype=_np.float32).reshape(-1) for c in tail_chunks])
                            tail_has_speech = float(_np.sqrt(_np.mean(_ta.astype(_np.float64) ** 2))) > 0.006
                        except Exception:
                            tail_has_speech = True
                    if tail_has_speech:
                        tail_hint = shown_all[pre_shown_idx:]
                        tail_txt = _finalize_fused(asr, tail_chunks, tail_hint)
                        if tail_txt:
                            parts.append(tail_txt)
                    raw = _join_segments(parts)
                    if not raw and chunks:
                        raw = _finalize_fused(asr, chunks, shown_all)
                    _tsec = (sum(len(c) for c in tail_chunks) / 16000.0) if tail_has_speech else 0.0
                    _seg_note = f" [分段:{len(parts)}段 尾{_tsec:.1f}s]"
                else:
                    raw = _finalize_fused(asr, chunks, shown_all)   # A1：ZH 定稿 +（有英文才跑）EN 通道融合
                _ms = (time.monotonic() - ta) * 1000
                _sec = sum(len(c) for c in chunks) / 16000.0
                tb = time.monotonic()
                txt = _polish_for_context(wh.polish_voice(raw))
                _pms = (time.monotonic() - tb) * 1000
                print(f"  finish_clause: 音频 {_sec:.1f}s  ASR+EN融合 {_ms:.0f}ms  润色 {_pms:.0f}ms{_seg_note}",
                      flush=True)
                box["text"] = txt
            except Exception as exc:
                print("finalize error:", exc, flush=True)
                box["text"] = ""
            finally:
                ev.set()

        threading.Thread(target=_sense, name="ld-sense-final", daemon=True).start()
        stream_text = _polish_for_context(wh.polish_voice(shown_all))
        elapsed = time.monotonic() - _t0
        cmd_stream = _parse_command(stream_text)
        _audio_sec = sum(len(c) for c in chunks) / 16000.0
        _budget = min(self.SENSE_WAIT_MAX,
                      0.5 + self.SENSE_WAIT_PER_SEC * _audio_sec)
        if _budget < self.SENSE_WAIT_SEC:
            _budget = self.SENSE_WAIT_SEC
        print(f"  wait budget {_budget:.2f}s (audio {_audio_sec:.1f}s, 已过 {elapsed*1000:.0f}ms)",
              flush=True)
        got = ev.wait(max(0.0, _budget - elapsed))
        if cmd_stream:
            # A2/A7：这句本身就是语音指令——不上屏指令字样。
            # 先发空 final 清掉按住期间显示的字，等定稿拿准确指令文本再执行。
            ev.wait(1.0)
            cmd_text = box.get("text", "") or stream_text
            self.emit({"t": "final", "text": "", "id": f"c-{int(time.time() * 1000)}"})
            self._handle_command(_parse_command(cmd_text) or cmd_stream)
            mode = "command"
        elif stream_text:
            if got and box.get("text"):
                if _parse_command(box["text"]):
                    self.emit({"t": "final", "text": "", "id": f"c-{int(time.time() * 1000)}"})
                    self._handle_command(_parse_command(box["text"]))
                    mode = "command"
                else:
                    _vp_ok = self._vp_gate_before_commit(chunks, box["text"])
                    if _vp_ok is False:
                        # 非本人：整句不上屏，按住期间的流式字幕也清掉
                        self.emit({"t": "final", "text": "",
                                   "id": f"c-{int(time.time() * 1000)}"})
                        mode = "rejected"
                    else:
                        self._commit(box["text"])
                        threading.Thread(target=self._post_chain,
                                         args=(box["text"], chunks), daemon=True).start()
                        mode = "single"
            else:
                # v2.9.4 两段式也要先判声纹：这里流式文本马上就要落屏，
                # 一旦落屏 Electron 就改不回来了（只能靠 revise，而它不渲染）。
                _vp_ok = self._vp_gate_before_commit(chunks, stream_text)
                if _vp_ok is False:
                    self.emit({"t": "final", "text": "",
                               "id": f"c-{int(time.time() * 1000)}"})
                    mode = "rejected"
                else:
                    self._commit(stream_text)
                    threading.Thread(target=self._revise_stage,
                                     args=(ev, box, stream_text, chunks),
                                     name="ld-revise", daemon=True).start()
                    mode = "two-stage"
        else:
            # 流式没出字（极短音频）：等定稿，行为同旧版
            ev.wait(1.0)
            txt = box.get("text", "")
            if txt and _parse_command(txt):
                self.emit({"t": "final", "text": "", "id": f"c-{int(time.time() * 1000)}"})
                self._handle_command(_parse_command(txt))
            else:
                if txt and _parse_command(txt) is None and \
                        self._vp_gate_before_commit(chunks, txt) is False:
                    self.emit({"t": "final", "text": "",
                               "id": f"c-{int(time.time() * 1000)}"})
                    mode = "rejected"
                else:
                    self._commit(txt)
                    if txt:
                        threading.Thread(target=self._post_chain,
                                         args=(txt, chunks), daemon=True).start()
                    mode = "sense-only"
        _t5 = time.monotonic()
        print(f"stop 计时: 关流 {(_t2-_t1)*1000:.0f}ms  等泵 {(_t3-_t2)*1000:.0f}ms  "
              f"补帧 {(_t4-_t3)*1000:.0f}ms  定稿+润色 {(_t5-_t4)*1000:.0f}ms  "
              f"合计 {(_t5-_t0)*1000:.0f}ms ({mode})", flush=True)


class PipeConn:
    def __init__(self, handle):
        self.h = handle
        # 关键：会话必须按「真实 PID」登记，否则所有连接都挤在 key=0，
        # 前台程序查不到自己的会话，语音就跑到"最后连接的那个程序"去了。
        self.client_pid = 0
        try:
            import ctypes
            from ctypes import wintypes
            k32 = ctypes.windll.kernel32
            pid = wintypes.ULONG(0)
            if k32.GetNamedPipeClientProcessId(ctypes.c_void_p(handle), ctypes.byref(pid)):
                self.client_pid = int(pid.value)
        except Exception:
            self.client_pid = 0

    def send_bytes(self, payload: bytes) -> bool:
        import ctypes
        from ctypes import wintypes
        k32 = ctypes.windll.kernel32
        written = wintypes.DWORD(0)
        return bool(k32.WriteFile(self.h, payload, len(payload), ctypes.byref(written), None))

    def recv_bytes(self):
        """同步管道上阻塞 ReadFile 会串行化同句柄的 Write，导致推流卡死。
        先 Peek，有数据才读；没有就返回 None（不是断开）。"""
        import ctypes
        from ctypes import wintypes
        k32 = ctypes.windll.kernel32
        avail = wintypes.DWORD(0)
        if not k32.PeekNamedPipe(self.h, None, 0, None, ctypes.byref(avail), None):
            return b""                      # 真的断了
        if avail.value == 0:
            return None                     # 暂时没数据
        buf = ctypes.create_string_buffer(8192)
        got = wintypes.DWORD(0)
        if not k32.ReadFile(self.h, buf, 8192, ctypes.byref(got), None):
            return b""
        return buf.raw[:got.value]

    def close(self):
        import ctypes
        try:
            ctypes.windll.kernel32.CloseHandle(self.h)
        except Exception:
            pass


class TcpConn:
    def __init__(self, sock):
        self.s = sock
        self.client_pid = 0

    def send_bytes(self, payload: bytes) -> bool:
        try:
            self.s.sendall(payload)
            return True
        except Exception:
            return False

    def recv_bytes(self):
        try:
            self.s.settimeout(0.05)
            return self.s.recv(8192)
        except socket.timeout:
            return None
        except Exception:
            return b""

    def close(self):
        try:
            self.s.close()
        except Exception:
            pass


def _handle(conn, asr):
    send_lock = threading.Lock()
    mode = {"json": False}

    def send_obj(obj):
        t = obj.get("t")
        if mode["json"]:
            payload = (json.dumps(obj, ensure_ascii=False) + "\n").encode("utf-8")
        elif t == "ready":
            payload = b"READY\n"
        elif t == "partial":
            payload = f"PARTIAL:{obj.get('text', '')}\n".encode("utf-8")
        elif t == "final":
            payload = f"FINAL:{obj.get('text', '')}\n".encode("utf-8")
        elif t == "level":
            payload = f"LEVEL:{float(obj.get('v', 0.0)):.3f}\n".encode("utf-8")
        elif t == "error":
            payload = f"ERROR:{obj.get('msg', '')}\n".encode("utf-8")
        elif t == "pong":
            payload = b"PONG\n"
        else:
            payload = b""
        if payload:
            with send_lock:
                _ok = conn.send_bytes(payload)
            # 以前这里把返回值丢了：连接已断/管道写失败都静默吞掉，
            # 现象就是「日志显示定稿成功，但屏幕上没有字」。
            if not _ok and t in ("partial", "final", "revise", "level", "error"):
                print(f"  !! 发给 pid={pid} 的 {t} 写失败（连接已断）payload={payload[:60]!r}",
                      flush=True)
            elif t == "final":
                print(f"  -> final 已送达 pid={pid}: {obj.get('text', '')!r}", flush=True)

    session = VoiceSession(asr, send_obj)
    pid = getattr(conn, "client_pid", 0)
    session.client_pid = pid
    with _LOCK:
        _SESSIONS[pid] = session
    print(f"session registered pid={pid} (共 {len(_SESSIONS)} 个)", flush=True)
    send_obj({"t": "ready"})
    buf = b""
    try:
        while True:
            data = conn.recv_bytes()
            if data is None:
                continue
            if not data:
                break
            buf += data
            while b"\n" in buf:
                raw, buf = buf.split(b"\n", 1)
                line = raw.decode("utf-8", "ignore").strip()
                if not line:
                    continue
                if line.startswith("{"):
                    mode["json"] = True
                    try:
                        msg = json.loads(line)
                    except Exception:
                        continue
                    cmd = (msg.get("t") or "").lower()
                else:
                    cmd = line.lower()
                    msg = {}
                if cmd == "hello":
                    # DLL 连上报 PID：{"t":"hello","pid":1234}
                    try:
                        new_pid = int(msg.get("pid") or 0)
                    except Exception:
                        new_pid = 0
                    if new_pid and new_pid != pid:
                        with _LOCK:
                            if _SESSIONS.get(pid) is session:
                                _SESSIONS.pop(pid, None)
                            pid = new_pid
                            session.client_pid = pid
                            _SESSIONS[pid] = session
                        print(f"session pid -> {pid}", flush=True)
                elif cmd.startswith("hello"):
                    # DLL 连上后报自己的 PID：HELLO <pid>
                    parts = line.split()
                    if len(parts) >= 2 and parts[1].isdigit():
                        new_pid = int(parts[1])
                        if new_pid and new_pid != pid:
                            with _LOCK:
                                if _SESSIONS.get(pid) is session:
                                    _SESSIONS.pop(pid, None)
                                pid = new_pid
                                _SESSIONS[pid] = session
                            print(f"session pid -> {pid}", flush=True)
                elif cmd == "ack":
                    pass
                elif cmd == "ping":
                    send_obj({"t": "pong"})
                elif cmd == "start":
                    session.start()
                elif cmd == "stop":
                    session.stop()
                elif cmd == "cancel":
                    session.cancelled = True
                    session.stop()
                elif cmd == "selftest2":
                    # 2.7.3 两段式上屏 e2e：喂 wav 走与 stop() 相同的定稿路径。
                    # {"t":"selftest2","wav":"...","pid":N}；时间戳冻结，
                    # 整段音频按一个长句处理（不触发静音断句），结果可断言。
                    try:
                        _wav2 = str(msg.get("wav") or "")
                        _pid2 = int(msg.get("pid") or 0)
                    except Exception:
                        _wav2, _pid2 = "", 0

                    def _run_selftest2(path=_wav2, want_pid=_pid2):
                        try:
                            import wave as _w
                            import numpy as _np
                            target = None
                            if want_pid:
                                with _LOCK:
                                    target = _SESSIONS.get(want_pid)
                            if target is None:
                                target = _session_for_foreground()
                            if target is None:
                                target = session
                            if not path or not os.path.exists(path):
                                target.emit({"t": "error", "msg": f"wav 不存在 {path}"})
                                return
                            with _w.open(path) as f:
                                raw = f.readframes(f.getnframes())
                            x = _np.frombuffer(raw, dtype=_np.int16).astype(_np.float32) / 32768.0
                            sink = Sink(target.emit)
                            talk = wh.Talk(asr, sink, None)
                            talk.heard = True
                            ts = 1_000_000
                            for i in range(0, len(x) - 511, 512):
                                talk.push(x[i:i + 512], ts)   # 冻结时间戳=一个长句
                            # 冻结时间戳不触发 _show；手动填字幕，模拟真实按住期间已显示的
                            # 最后一帧（真实场景这步发生在说话期间，松手时 _finalize 直接 O(1) 取用）。
                            talk.shown = asr.partial(talk.stream)
                            t0 = time.monotonic()
                            target._finalize_two_stage(talk, t0, t0, t0, t0, t0)
                            print(f"selftest2: wav={os.path.basename(path)} "
                                  f"audio={len(x)/16000:.1f}s done", flush=True)
                        except Exception as exc:
                            print("selftest2 error:", exc, flush=True)
                    threading.Thread(target=_run_selftest2, daemon=True).start()
                elif cmd == "selftest_revise":
                    # 2.7.3 修订闸门 e2e：DLL 先组字 old 并上屏，再发本命令，
                    # 服务端回 revise(old->new)，验证 DLL「原位未动才替换」。
                    try:
                        _old = str(msg.get("old") or "")
                        _new = str(msg.get("new") or "")
                        _pid3 = int(msg.get("pid") or 0)
                    except Exception:
                        _old, _new, _pid3 = "", "", 0
                    target = None
                    if _pid3:
                        with _LOCK:
                            target = _SESSIONS.get(_pid3)
                    if target is None:
                        target = _session_for_foreground() or session
                    if _old and _new:
                        target.emit({"t": "revise", "old": _old, "new": _new})
                        print(f"selftest_revise: {_old!r} -> {_new!r}", flush=True)
                elif cmd.startswith("selftest"):
                    # 端到端自测：把一段 wav 当成一次语音，按指定 pid 路由投递。
                    # 用来验证"结果到底投给了谁"，不需要麦克风。
                    # 兼容 JSON {"t":"selftest","wav":...,"pid":N} 与纯文本 selftest <wav> <pid>。
                    try:
                        wav = str(msg.get("wav") or "")
                        _want_pid = int(msg.get("pid") or 0)
                    except Exception:
                        wav, _want_pid = "", 0
                    if not wav:
                        _arg = line.split(None, 1)[1].strip() if " " in line else ""
                        _parts = _arg.split()
                        wav = _parts[0] if _parts else ""
                        _want_pid = int(_parts[1]) if len(_parts) > 1 and _parts[1].isdigit() else 0

                    def _run_selftest(path=wav, want_pid=_want_pid):
                        try:
                            import wave as _w
                            import numpy as _np
                            target = None
                            if want_pid:
                                with _LOCK:
                                    target = _SESSIONS.get(want_pid)
                            if target is None:
                                target = _session_for_foreground()
                            if target is None:
                                target = session
                            if not path or not os.path.exists(path):
                                target.emit({"t": "error", "msg": f"wav 不存在 {path}"})
                                return
                            with _w.open(path) as f:
                                raw = f.readframes(f.getnframes())
                            x = _np.frombuffer(raw, dtype=_np.int16).astype(_np.float32) / 32768.0
                            txt = asr.finalize(x) or ""
                            print(f"selftest: wav={os.path.basename(path)} -> {txt!r}", flush=True)
                            if txt:
                                target.emit({"t": "partial", "text": txt})
                                time.sleep(0.05)
                                target.emit({"t": "final", "text": txt,
                                             "id": f"st-{int(time.time()*1000)}"})
                        except Exception as exc:
                            print("selftest error:", exc, flush=True)
                    threading.Thread(target=_run_selftest, daemon=True).start()
                elif cmd == "bye":
                    session.stop()
                    return
    except Exception as exc:
        print("conn error:", exc, flush=True)
    finally:
        try:
            session.stop()
        except Exception:
            pass
        with _LOCK:
            if _SESSIONS.get(pid) is session:
                _SESSIONS.pop(pid, None)
        conn.close()


PIPE_ACCESS_DUPLEX = 0x00000003
PIPE_TYPE_BYTE = 0x00000000
PIPE_READMODE_BYTE = 0x00000000
PIPE_WAIT = 0x00000000
PIPE_UNLIMITED_INSTANCES = 255
ERROR_PIPE_CONNECTED = 535


def _make_security_attr():
    """只允许 当前用户 / SYSTEM / Administrators 连接。"""
    try:
        import ctypes
        from ctypes import wintypes
        adv = ctypes.windll.advapi32
        sddl = "D:(A;;GA;;;SY)(A;;GA;;;BA)(A;;GA;;;OW)"
        sd = ctypes.c_void_p()
        if not adv.ConvertStringSecurityDescriptorToSecurityDescriptorW(
                sddl, 1, ctypes.byref(sd), None):
            return None

        class SA(ctypes.Structure):
            _fields_ = [("nLength", wintypes.DWORD),
                        ("lpSecurityDescriptor", ctypes.c_void_p),
                        ("bInheritHandle", wintypes.BOOL)]

        sa = SA(ctypes.sizeof(SA), sd, 0)
        sa._keep_sd = sd
        return sa
    except Exception:
        return None


def serve_pipe(asr):
    import ctypes
    from ctypes import wintypes
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateNamedPipeW.restype = wintypes.HANDLE
    k32.CreateNamedPipeW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                                     wintypes.DWORD, wintypes.DWORD, wintypes.DWORD,
                                     wintypes.DWORD, ctypes.c_void_p]
    k32.ConnectNamedPipe.argtypes = [wintypes.HANDLE, ctypes.c_void_p]
    k32.ConnectNamedPipe.restype = wintypes.BOOL

    sa = _make_security_attr()
    sa_ptr = ctypes.byref(sa) if sa is not None else None
    print(f"named pipe listening on {PIPE_NAME}", flush=True)
    while True:
        h = k32.CreateNamedPipeW(PIPE_NAME,
                                 PIPE_ACCESS_DUPLEX,
                                 PIPE_TYPE_BYTE | PIPE_READMODE_BYTE | PIPE_WAIT,
                                 PIPE_UNLIMITED_INSTANCES,
                                 65536, 65536, 0, sa_ptr)
        if not h or h == ctypes.c_void_p(-1).value:
            print("CreateNamedPipe failed err=", ctypes.get_last_error(), flush=True)
            time.sleep(1)
            continue
        ok = k32.ConnectNamedPipe(h, None)
        err = ctypes.get_last_error()
        if not ok and err != ERROR_PIPE_CONNECTED:
            k32.CloseHandle(h)
            continue
        threading.Thread(target=_handle, args=(PipeConn(h), asr), daemon=True).start()


def serve_tcp(asr):
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("127.0.0.1", PORT))
    srv.listen(4)
    print(f"tcp fallback listening on 127.0.0.1:{PORT}", flush=True)
    while True:
        conn, _ = srv.accept()
        threading.Thread(target=_handle, args=(TcpConn(conn), asr), daemon=True).start()


def _single_instance_guard():
    """同一桌面只允许一个语音服务。

    没有这个守卫时，DLL 每次连不上就再拉起一个进程，
    实测叠到 17 个，每个都在加载近 1GB 模型 —— 内存直接被打爆。
    """
    import ctypes
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateMutexW.restype = ctypes.c_void_p
    k32.CreateMutexW.argtypes = [ctypes.c_void_p, ctypes.c_bool, ctypes.c_wchar_p]
    h = k32.CreateMutexW(None, False, "Local\\LingDongVoiceServerSingleton")
    if ctypes.get_last_error() == 183:      # ERROR_ALREADY_EXISTS
        print("already running, exit", flush=True)
        return None
    return h


def _attach_logfile():
    """把 stdout/stderr 接到日志文件：服务是隐藏窗口启动的，print 本来等于丢弃，
    出问题时完全没有线索（右 Alt 到底启没启动、绑到了哪个会话都看不到）。"""
    try:
        path = os.path.join(os.environ.get("TEMP", ""), "ld_voice_server.log")
        try:
            if os.path.getsize(path) > 4 * 1024 * 1024:
                os.replace(path, path + ".old")
        except OSError:
            pass
        f = open(path, "a", encoding="utf-8", buffering=1)
        f.write("\n===== %s 启动 pid=%d =====\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), os.getpid()))
        os.dup2(f.fileno(), 1)
        os.dup2(f.fileno(), 2)
        sys.stdout = sys.stderr = f
    except Exception:
        pass


def main():
    _attach_logfile()
    _mutex = _single_instance_guard()
    if _mutex is None:
        return
    wh.ROOT = _orig_root
    print("loading ASR models...", flush=True)
    asr = wh.Asr()
    print(f"asr ready online={asr.online is not None} sense={asr.sense is not None}", flush=True)
    def _warmup_models():
        try:
            wh.polish_voice("预热")
        except Exception:
            pass
        try:
            if asr.sense is not None:
                with _SENSE_LOCK:
                    asr.finalize([_np.zeros(16000, dtype=_np.float32)])
                print("SenseVoice warmed up", flush=True)
        except Exception:
            pass
        try:
            _vad()
        except Exception:
            pass
        try:
            _en_sense()
        except Exception:
            pass
    threading.Thread(target=_warmup_models, name="ld-warmup", daemon=True).start()
    threading.Thread(target=_init_qwen, name="ld-qwen-init", daemon=True).start()   # A4
    start_hotkey_thread()
    threading.Thread(target=serve_tcp, args=(asr,), daemon=True).start()
    serve_pipe(asr)


if __name__ == "__main__":
    main()
