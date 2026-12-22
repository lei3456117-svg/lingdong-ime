#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Text Refiner & Qwen Thinking Polish Engine (微信输入法式气口去除、改口纠偏、同音词修复与千问思维润色)
Performs:
  1. Spoken self-correction resolution (自动识别“三点不对四点”、“张三算了还是李四”等中途改口)
  2. Filler word & stutter removal (毫秒级精准消除“然后/那个/就是说/语气词/口头禅”)
  3. Native punctuation preservation & smart clause linking (完美配合 SenseVoice 原生标点)
  4. On-device Qwen-0.5B-Instruct LLM thinking polish (本地千问模型上下文同音纠错与通顺度润色)
  5. Voice editing commands parser (“删掉上一句”、“撤回”、“把XX改成YY”)
"""

import os
import json
import re
import time
import difflib
import threading
from typing import Dict, Any, List, Optional, Tuple

import sys as _sys


# ── 资源根：模型随 .app 内置（Contents/Resources/models），只读。
#    daemon 载荷位于 Contents/Resources/daemon/，资源根是它的上一级。
#    解析顺序：LINGDONG_RES_DIR > 含 models/ 的上一级 > 自身目录
def _resolve_res_dir():
    _here = os.path.dirname(os.path.abspath(__file__))
    for _c in (os.environ.get("LINGDONG_RES_DIR", "").strip(),
               os.path.dirname(_here),
               _here):
        if _c and os.path.isdir(os.path.join(_c, "models")):
            return _c
    return os.path.dirname(_here)


RES_DIR = _resolve_res_dir()

# ── 用户数据根：可写，与输入法其它数据统一在 LingdongIME（不再用旧品牌「灵动声纹」）
BASE_DIR = os.path.expanduser("~/Library/Application Support/LingdongIME")
try:
    os.makedirs(BASE_DIR, exist_ok=True)
except Exception:
    pass

_bundled_dict = os.path.join(RES_DIR, "custom_dict.json")
_user_dict = os.path.join(BASE_DIR, "custom_dict.json")

# 旧品牌数据迁移：仅当用户词库缺失时做一次，迁完不再引用旧目录
if not os.path.exists(_user_dict):
    _legacy_dict = os.path.expanduser("~/Library/Application Support/灵动声纹/custom_dict.json")
    if os.path.exists(_legacy_dict):
        try:
            import shutil as _shutil
            _shutil.copy2(_legacy_dict, _user_dict)
        except Exception:
            pass

if os.path.exists(_bundled_dict):
    if not os.path.exists(_user_dict):
        import shutil as _shutil
        _shutil.copy(_bundled_dict, _user_dict)
    else:
        # 商用升级合并：将新版内置词库自动并入老用户本地词库，同时保留用户自学词条
        try:
            with open(_bundled_dict, "r", encoding="utf-8") as _bf:
                _bdata = json.load(_bf)
            with open(_user_dict, "r", encoding="utf-8") as _uf:
                _udata = json.load(_uf)
            _changed = False
            for _sec in ("homophones", "technical_terms", "phrase_replacements"):
                _bsec = _bdata.get(_sec, {})
                _usec = _udata.setdefault(_sec, {})
                for _k, _v in _bsec.items():
                    if _usec.get(_k) != _v:
                        _usec[_k] = _v
                        _changed = True
            if _changed:
                with open(_user_dict, "w", encoding="utf-8") as _uf:
                    json.dump(_udata, _uf, ensure_ascii=False, indent=2)
        except Exception:
            pass

DICT_FILE = _user_dict
QWEN_MODEL_PATH = os.path.join(RES_DIR, "models/qwen/qwen2.5-0.5b-instruct-q4_k_m.gguf")

_CACHED_DICT: Dict[str, Any] = {}
_CACHED_DICT_MTIME: float = 0.0
_LAST_DICT_CHECK: float = 0.0

# 预编译单次扫描词库缓存（突破 Python re._MAXCACHE=512 上限，支持 10,000+ 商用词条 0.1ms 替换）
_COMPILED_ZH_HOMO_LIST: List[Tuple[str, str]] = []
_COMPILED_EN_HOMO_RE: Optional[re.Pattern] = None
_COMPILED_EN_HOMO_MAP: Dict[str, str] = {}
_COMPILED_TECH_RE: Optional[re.Pattern] = None
_COMPILED_TECH_MAP: Dict[str, str] = {}

# 本地千问思维模型单例与锁
_QWEN_LLM = None
_QWEN_LOCK = threading.Lock()
_QWEN_LOAD_Attempted = False


def _rebuild_compiled_dict(cdict: Dict[str, Any]) -> None:
    """当词库文件加载或更新时，一次性完成长度降序排列与合并正则预编译"""
    global _COMPILED_ZH_HOMO_LIST, _COMPILED_EN_HOMO_RE, _COMPILED_EN_HOMO_MAP
    global _COMPILED_TECH_RE, _COMPILED_TECH_MAP

    homophones = cdict.get("homophones", {})
    tech_terms = cdict.get("technical_terms", {})

    _COMPILED_ZH_HOMO_LIST = sorted(
        [
            (k, v)
            for k, v in homophones.items()
            if k and not re.search(r"[a-zA-Z]", k) and not _is_polluted_zh_to_pinyin_entry(k, v)
        ],
        key=lambda x: len(x[0]),
        reverse=True,
    )

    en_homo_items = sorted(
        [(k, v) for k, v in homophones.items() if k and re.search(r"[a-zA-Z]", k)],
        key=lambda x: len(x[0]),
        reverse=True,
    )
    _COMPILED_EN_HOMO_MAP = {k.lower(): v for k, v in en_homo_items}
    if en_homo_items:
        _COMPILED_EN_HOMO_RE = re.compile(
            r"(?<![a-zA-Z0-9])(?:" + "|".join(re.escape(k) for k, _ in en_homo_items) + r")(?![a-zA-Z0-9])",
            re.IGNORECASE,
        )
    else:
        _COMPILED_EN_HOMO_RE = None

    tech_items = sorted(
        [(k, v) for k, v in tech_terms.items() if k],
        key=lambda x: len(x[0]),
        reverse=True,
    )
    _COMPILED_TECH_MAP = {k.lower(): v for k, v in tech_items}
    if tech_items:
        _COMPILED_TECH_RE = re.compile(
            r"(?<![a-zA-Z0-9])(?:" + "|".join(re.escape(k) for k, _ in tech_items) + r")(?![a-zA-Z0-9])",
            re.IGNORECASE,
        )
    else:
        _COMPILED_TECH_RE = None


def load_custom_dict() -> Dict[str, Any]:
    """读取用户自定义词库与同音替换表（带 mtime 内存缓存与 2.0s 检查节流，零磁盘 I/O 延迟）"""
    global _CACHED_DICT, _CACHED_DICT_MTIME, _LAST_DICT_CHECK
    now = time.time()
    if now - _LAST_DICT_CHECK < 2.0 and _CACHED_DICT:
        return _CACHED_DICT
    _LAST_DICT_CHECK = now
    if os.path.exists(DICT_FILE):
        try:
            mtime = os.path.getmtime(DICT_FILE)
            if mtime != _CACHED_DICT_MTIME:
                with open(DICT_FILE, "r", encoding="utf-8") as f:
                    _CACHED_DICT = json.load(f)
                _CACHED_DICT_MTIME = mtime
                _rebuild_compiled_dict(_CACHED_DICT)
            return _CACHED_DICT
        except Exception:
            pass
    return _CACHED_DICT


def _is_polluted_zh_to_pinyin_entry(wrong: str, correct: Any) -> bool:
    """识别「纯中文词 -> 未上屏小写拼音片段」（如 '输入' -> 'li' / '压缩这个图片' -> 'wui' / '输li'）。"""
    if not isinstance(wrong, str) or not isinstance(correct, str):
        return False
    if re.search(r"[A-Za-z]", wrong):
        return False
    c = correct.strip()
    if not c:
        return False
    return bool(re.search(r"[a-z]", c) and not re.search(r"[A-Z0-9._+-]", c))


def is_valid_learned_correction(wrong_phrase: str, correct_phrase: str) -> bool:
    """通用入库护栏：拦截未上屏小写拼音碎片与仅偶然共用常见字的长短语错配。"""
    wrong = wrong_phrase.strip()
    correct = correct_phrase.strip()
    if not wrong or not correct or wrong == correct:
        return False
    if len(wrong) > 12 or len(correct) > 12:
        return False
    # 护栏 1：单字错形一律不学（homophones 是全局子串替换）
    if len(wrong) < 2:
        return False
    # 护栏 2：长度失衡
    if len(correct) > len(wrong) * 2 + 2:
        return False

    has_cjk_wrong = bool(re.search(r"[\u4e00-\u9fa5]", wrong))
    has_ascii_wrong = bool(re.search(r"[A-Za-z]", wrong))
    has_ascii_correct = bool(re.search(r"[A-Za-z]", correct))

    # 护栏 3A：拦截未上屏小写拼音碎片（如 '输入' -> 'li' / '输li' / '压缩这个图片' -> 'wui'），
    # 同时放行规范大小写/数字/符号的英文专名转写（如 '派森' -> 'Python', '麦克' -> 'Mac'）。
    if has_ascii_correct:
        if has_cjk_wrong and not has_ascii_wrong:
            if re.search(r"[a-z]", correct) and not re.search(r"[A-Z0-9._+-]", correct):
                return False
        elif re.fullmatch(r"[a-z]{1,4}", correct):
            if difflib.SequenceMatcher(None, wrong.lower(), correct.lower(), autojunk=False).ratio() < 0.5:
                return False
        return True

    # 护栏 3B：纯非英文（中文）自动入库 —— 全局子串替换只允许等长原位同音/近音替换，
    # 杜绝退格删字导致的全局截断（'问题'->'问', '件夹'->'件'）、插字（'饭了'->'晚饭了'）
    # 或语义换词（'明天开会'->'昨天开会', '我要再确认一下'->'不需要了'）。
    if not has_ascii_wrong:
        if len(wrong) != len(correct):
            return False
        return all(_same_or_near_sound(a, b) for a, b in zip(wrong, correct))

    return True


def extract_backspace_correction(
    clean_orig: str,
    current_before: str,
    n_deleted: int,
    has_active_marked: bool = False,
) -> Optional[Tuple[str, str]]:
    """从输入框退格重打后的上下文中精确对齐提取「旧词 → 新词」对。

    关键约束（按类消除错学）：
    1. 组合态未上屏或目标包含纯小写拼音后缀（输li / wui）→ 拒绝；
    2. 优先用 clean_orig[:p] (p>=2) 在 window 末尾附近锚定对齐，绝不从 index 0 瞎对齐；
    3. 允许被替换旧片段长度受退格次数 n_deleted 约束，杜绝 1 下退格吞整句；
    4. 仅当整词短小 (2..5 字)、退格全删且盒子几乎只有新词时才放行 p < 2 整词替换。
    """
    if not clean_orig or not current_before or n_deleted <= 0 or has_active_marked:
        return None
    window = current_before[-80:]
    max_old = min(8, n_deleted + 2)

    def _looks_like_uncommitted_pinyin(old_part: str, new_part: str) -> bool:
        if re.search(r"[\u4e00-\u9fa5]", old_part):
            if re.search(r"[a-z]", new_part) and not re.search(r"[A-Z0-9._+-]", new_part):
                return True
        return False

    max_p = min(len(clean_orig) - 1, len(window) - 1)
    for p in range(max_p, 1, -1):
        prefix_str = clean_orig[:p]
        idx = window.rfind(prefix_str)
        if idx < 0:
            continue
        old_tail = clean_orig[p:]
        new_tail = window[idx + p :]
        if 1 <= len(old_tail) <= max_old and 1 <= len(new_tail) <= 8 and old_tail != new_tail:
            if _looks_like_uncommitted_pinyin(old_tail, new_tail):
                return None
            return (old_tail, new_tail)

    if 2 <= len(clean_orig) <= 5 and n_deleted >= len(clean_orig) and 1 <= len(window) <= 6 and window != clean_orig:
        if _looks_like_uncommitted_pinyin(clean_orig, window):
            return None
        return (clean_orig, window)

    return None


def record_learned_correction(wrong_phrase: str, correct_phrase: str) -> bool:
    """自动成长：将用户通过退格修改纠正的词汇持久化到本地 custom_dict.json 中"""
    global _CACHED_DICT, _CACHED_DICT_MTIME
    wrong = wrong_phrase.strip()
    correct = correct_phrase.strip()
    if not is_valid_learned_correction(wrong, correct):
        return False

    try:
        data = {}
        if os.path.exists(DICT_FILE):
            with open(DICT_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)

        if "homophones" not in data:
            data["homophones"] = {}

        data["homophones"][wrong] = correct
        import tempfile as _tempfile
        dict_dir = os.path.dirname(os.path.abspath(DICT_FILE)) or "."
        os.makedirs(dict_dir, exist_ok=True)
        fd, tmp_path = _tempfile.mkstemp(prefix=".custom_dict.", suffix=".tmp", dir=dict_dir)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=2)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp_path, DICT_FILE)
        except Exception:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
            raise

        _CACHED_DICT = data
        _CACHED_DICT_MTIME = os.path.getmtime(DICT_FILE)
        _rebuild_compiled_dict(_CACHED_DICT)
        print(f"[SelfLearning] 🧠 智能自成长已记住纠错: '{wrong}' -> '{correct}'", flush=True)
        return True
    except Exception as e:
        print(f"[SelfLearning] 记录自学词汇异常: {e}", flush=True)
        return False


def init_qwen_engine() -> bool:
    """后台初始化本地千问 Qwen2.5-0.5B-Instruct 思维润色引擎"""
    global _QWEN_LLM, _QWEN_LOAD_Attempted
    if _QWEN_LLM is not None:
        return True
    if _QWEN_LOAD_Attempted:
        return False
    with _QWEN_LOCK:
        if _QWEN_LLM is not None:
            return True
        _QWEN_LOAD_Attempted = True
        if not os.path.exists(QWEN_MODEL_PATH):
            print(f"[QwenEngine] 未找到本地千问模型文件: {QWEN_MODEL_PATH}", flush=True)
            return False
        try:
            from llama_cpp import Llama
            _QWEN_LLM = Llama(
                model_path=QWEN_MODEL_PATH,
                n_ctx=512,
                n_threads=4,
                n_gpu_layers=-1,  # Apple Silicon Metal 全层加速
                verbose=False,
            )
            print("[QwenEngine] 本地千问思维模型 (Qwen-0.5B-Instruct Metal) 初始化就绪", flush=True)
            return True
        except Exception as e:
            print(f"[QwenEngine] 本地千问模型加载跳过 ({e})，使用规则思维引擎", flush=True)
            return False


# ----------------------------------------------------------------------
# 1. 语音编辑与撤回指令解析（支持“撤回上一句”、“把XX改成YY”）
# ----------------------------------------------------------------------
UNDO_CMD_PATTERN = re.compile(
    r"^[，,。？！\s]*(?:删掉上一句|删除上一句|撤回上一句|撤回刚才那句|撤销上一句|删掉刚才说的|全部删掉|重新输入|撤回|撤销)[，,。？！\s]*$"
)

REPLACE_CMD_PATTERN = re.compile(
    r"^[，,。？！\s]*(?:把|将)([\u4e00-\u9fa5a-zA-Z0-9]{1,12}?)(?:改成|改为|换成|替换成|替换为|修正为)([\u4e00-\u9fa5a-zA-Z0-9]{1,12}?)[，,。？！\s]*$"
)


def parse_voice_command(text: str) -> Optional[Tuple[str, str, str]]:
    """
    检测用户说的这一句话是不是修改指令：
    - 返回 ("undo", "", "") 表示撤回上一句
    - 返回 ("replace", old_word, new_word) 表示把上一句中的 old_word 改成 new_word
    - 返回 None 表示普通语音输入
    """
    if not text:
        return None
    s = text.strip()
    if UNDO_CMD_PATTERN.match(s):
        return ("undo", "", "")
    m = REPLACE_CMD_PATTERN.match(s)
    if m:
        return ("replace", m.group(1), m.group(2))
    return None


# ----------------------------------------------------------------------
# 2. 口语改口消解、语气词剥离与标点智能调优
# ----------------------------------------------------------------------
# 智能中庸去语气词与口癖消解规则（兼顾“去废话”与“不误伤正常字词”）
SELF_CORRECTION_PATTERNS = [
    # 1. 明确的时间/数字口误纠正（“三点不对是四点” -> “四点”）
    (
        re.compile(
            r"([一二三四五六七八九十0-9]{1,4}(?:点半|点钟|点|分|号|日|月|年|个|次|块|元|天|周)?)"
            r"[，,、\s]*(?:说错了|口误|不对是|不对改成|应该是)[，,、\s]*(?:是)?\s*"
            r"([一二三四五六七八九十0-9]{1,4}(?:点半|点钟|点|分|号|日|月|年|个|次|块|元|天|周)?)"
        ),
        r"\2",
    ),
    # 2. 明确的短语改口纠正（“去北京不对是去上海” -> “去上海”）
    (
        re.compile(
            r"([\u4e00-\u9fa5]{2,6})[，,、\s]*(?:说错了|口误|不对是|不对改成|算了还是)\s*([\u4e00-\u9fa5]{2,6})"
        ),
        r"\2",
    ),
]


QUESTION_PATTERNS = re.compile(
    r"(?:吗|呢|么|是吧|对吧|好吧|行吧|可以吧)[。？！，,、\s]*$|(?:为什么|怎么回事|怎么办|是不是|能不能|行不行|好不好|可以吗|对不对|有没有|多少钱)"
)

# 悬挂词/未说完连词/介词/助动词检测：检测说话中途中断时是否停在半截词上
DANGLING_END_PATTERN = re.compile(
    r"(?:"
    r"因为|所以|但是|但|虽然|即使|如果|要是|假设|由于|为了|而且|以及|并且|并|而|"
    r"把|被|在|对|对于|关于|向|往|从|自|给|由|跟|同|按|按照|根据|通过|作为|"
    r"是否|能否|可否|可|可以|能够|能|会|要|想|想要|需要|应该|必须|准备|打算|"
    r"用于|用来|基于|针对|把这个|把那个|在这个|这个|那个|分|登记|分析|记录|"
    r"[可把被在对与和同由向往从为因并而但能会要想使让用分]"
    r")[，,、\s。？！；]*$"
)

# 高性能预编译正则（避免在 20ms 流式循环中频繁编译正则产生延迟）
RE_SENSEVOICE_TAGS = re.compile(r"<\|[^|>]+\|>")
RE_REPEAT_CHAR = re.compile(r"([\u4e00-\u9fa5])\1{2,}")
RE_REPEAT_2CHAR = re.compile(r"([\u4e00-\u9fa5]{2})\1+")
RE_REPEAT_NAGE = re.compile(r"(?:那个[，,、\s]*)+那个")
RE_REPEAT_RANHOU = re.compile(r"(然后)+然后")

# 叹气词与气口垫词正则（句首、标点后、句末/字间）
RE_START_SIGHS = re.compile(r"^(?:[嗯呃啊呀哦噢哎欸哈呐哇]+[，,、\s]+|[嗯呃]{2,}[，,、\s]*)")
RE_PUNCT_SIGHS = re.compile(r"([。？！；，,、\s])[嗯呃啊呀哦噢哎欸哈呐哇]+[，,、\s]+")
RE_MID_SIGHS = re.compile(r"[，,、\s]+[嗯呃啊呀哦噢哎欸哈呐哇]+[，,、\s]+")
RE_TRAILING_SIGHS = re.compile(r"(?<=[\u4e00-\u9fa5])[嗯呃]+(?=[，,。？！；\s]|$)")
RE_INLINE_STALL = re.compile(r"(?<=[\u4e00-\u9fa5])(?:呃|嗯)+(?=[\u4e00-\u9fa5])")

# 垫话“那个”正则（句首/标点后垫话，以及后接代词/时态/连词/副词/助动词的犹豫卡顿；修饰名词如“那个方案”、“那个时候”完全保留）
RE_START_NAGE = re.compile(r"^[，,、\s]*那个[，,、\s]+")
RE_PUNCT_NAGE = re.compile(r"([。？！；，,、\s])那个[，,、\s]+")
RE_NAGE_FILLERS = re.compile(
    r"(?:^|(?<=[。？！；，,、\s]))那个(?=[我你他她它咱们大家现在今天明天昨天刚才其实就是然后如果不大约想看看说说要])"
)
RE_PAD_WORDS = re.compile(r"[，,、\s]+(?:那个(?:什么)?|怎么说呢|这个这个)[，,、\s]+")
RE_DEMONSTRATIVE_COMMA = re.compile(r"(把这个|这个|那个|用于|用来|关于|对于)[，,、\s]+")
RE_STUTTER_CHUNK = re.compile(r"([\u4e00-\u9fa5]{1,4})[，,、\s]+\1")

# ----------------------------------------------------------------------
# 汉字近音纠错（输入法语境下“焊行”、“换航” 100% 纠正为汉字“换行”，绝不自动换行）
# ----------------------------------------------------------------------
RE_HOMOPHONE_HUANHANG = re.compile(r"焊行|换航行?|换[一两12]?航")


def process_inline_newlines(text: str, is_final: bool = True) -> str:
    """
    近音词规整器（已彻底移除自动物理换行，还原纯粹流畅的文字输入体验）：
    - 仅纠正声学近音词（“焊行”、“换航” -> “换行”汉字）
    - 绝不在屏幕上插入 \n 或模拟回车按键，换行完全交由用户敲击物理键盘回车掌控
    """
    if not text:
        return ""
    return RE_HOMOPHONE_HUANHANG.sub("换行", text)

RE_ZH_SPACES = re.compile(r"(?<=[\u4e00-\u9fa5])[ \t]+(?=[\u4e00-\u9fa5])")
RE_PUNCT_COLLAPSE = re.compile(r"[。？！；][ \t]*[，,、]+")
RE_START_PUNCT = re.compile(r"^[，,、 \t。？！；]+")
RE_MULTI_COMMA = re.compile(r"[，,、]{2,}")
RE_MULTI_PERIOD = re.compile(r"[。]{2,}")
RE_MULTI_QUESTION = re.compile(r"[？]{2,}")
RE_TRAILING_ANY_PUNCT = re.compile(r"[，,、 \t。？！；]+$")
RE_TRAILING_COMMA = re.compile(r"[，,、 \t]+$")
RE_TRAILING_PERIOD_EXCLAM = re.compile(r"[。！； \t]+$")

# 中英文混排微距美化
RE_ZH_EN = re.compile(r"([\u4e00-\u9fa5])([a-zA-Z0-9])")
RE_EN_ZH = re.compile(r"([a-zA-Z0-9])([\u4e00-\u9fa5])")

# 同音高频预编译
RE_SHENSHI_PRE = re.compile(r"(大家(?:都)?|比较|挺|真|太|很|更|这样(?:比较)?|图个|为了|省心|多)审视")
RE_SHENSHI_SUF = re.compile(r"审视(儿|了|得多|得多啦|的)")
RE_SHENSHI_LOOK = re.compile(r"(?<=[都也更加很])审视(?=[，。？！\s]|$)")
RE_SHENSHI_PS = re.compile(r"审视(方案|报告|会议|流程|通过)")
RE_ASR_ACRO = re.compile(r"(?i)(?<![a-zA-Z])(?:a\s*s\s*r|ars)(?![a-zA-Z])")
RE_DMG_ACRO = re.compile(r"(?i)(?<![a-zA-Z])d\s*m\s*g(?![a-zA-Z])")
RE_MIC = re.compile(r"(迈客风|迈克风|麦客风)")
RE_CLIPBOARD = re.compile(r"(剪切板|粘贴板)")
RE_OPTION_KEY = re.compile(r"(选向键|选项建|奥普神)")
RE_TIAOYOU = re.compile(r"(?i)(?:(?<=[^\w])|^|(?<=[\u4e00-\u9fa5]))(?:[调条挑跳])\s*[uU油幽游](?![a-zA-Z0-9])")
RE_HUA_TASK = re.compile(r"(做一条|完成一条|清单[，,、\s]*然后?)画([一两12]条)")
RE_HUA_YITIAO_REPEAT = re.compile(r"(?:画一条|做一条)画一条")
RE_HUA_DIAO = re.compile(r"(任务|清单|事项|条目|这一条|一条|直接|把它|全部)画([掉去])")
RE_ZUIYOU = re.compile(r"(调到|做到|达到|优化到|最)油")
RE_HOMOPHONE_HAOYOU = re.compile(r"(会好|更好|太好|挺好|比较好|变好)[，,、\s]*(?:you|U|幽|游)\b", re.IGNORECASE)
# "Mac" 被听成 "买个/麦克/马克/买克/M克/单字母M"，以及中英混输句首 "我的" 被误判为 "what 的/waterme"：
RE_WHAT_DE_TO_WODE = re.compile(r"(?i)(?<![a-zA-Z0-9])(?:what|water|wat|whats)[\s]*的(?=[\s]*(?:[mM]|Mac|电脑|手机|耳机|程序|系统|设备|正在|在|还))")
RE_WATERME_TO_WODE_MAC = re.compile(r"(?i)(?<![a-zA-Z0-9])water\s*me(?=[\s]*(?:电脑|笔记本|系统|屏幕|设备|本身|正在|在|做|还))")
RE_LEADING_DE = re.compile(r"^[，,、\s]*的(?=[\s]*(?:Mac|[mM](?![a-zA-Z0-9])|[买卖]克|[买卖]客|电脑|手机|耳机|程序|系统|设备))")
RE_MAC_AFTER_PREP = re.compile(r"(包括|换到|切到|切换到|用|从|连到|连接)\s*买个(?=电脑|屏幕|键盘|显示器|笔记本|系统)")
RE_MAC_POSSESSIVE = re.compile(r"(我的|你的|他的|它的|我们的|这台|那台|这个|那个|一台|一部|某台|自己的|咱的|或的|的)\s*(?:买个|[买卖]克|[买卖]客|麦狗|妈个|马格|马哥)(?=[\s]*(?:电脑|笔记本|系统|屏幕|主机|设备|显示器|键盘|本身|自带|内置|端|平台|版|正在|在|做|正的|斯在))")
RE_MAC_MEIZI = re.compile(r"(我的|你的|他的|它的|这台|那台)\s*妹子(?=[\s]*(?:电脑|笔记本|系统|不持配|不是配))")
RE_MAC_PURE_MAIKE = re.compile(r"(我的|你的|他的|它的|我们的|这台|那台|这个|那个|一台|一部|自己的|用|在|从|换到|包括)\s*麦克(?![风客])")
RE_MAC_MAIKE_WORDS = re.compile(r"(?i)(?:(?<=[^\w])|^|(?<=[\u4e00-\u9fa5]))(?:[买卖]克|[买卖]客|麦狗|妈个|马格|马哥)(?=[\s]*(?:电脑|笔记本|系统|屏幕|主机|设备|显示器|键盘|本身|自带|内置|端|平台|版|正在|做))")
RE_HUODE_TO_WODE = re.compile(r"(?<![a-zA-Z0-9])或的(?=[\s]*(?:Mac|[mM](?![a-zA-Z0-9])|电脑|手机|耳机|麦克风|程序|设备))")
RE_MAC_BEFORE_SELF = re.compile(r"买个(?=(?:电脑)?(?:本身|自带|内置))")
RE_MAC_MAIKE = re.compile(r"(?i)(?:(?<=[^\w])|^|(?<=[\u4e00-\u9fa5]))(?:[mM]\s*[克客刻课科]|麦克(?=[\s]*(?:电脑|本身|系统|端|平台|正在|做))|马克(?=[\s]*(?:本身|系统|端|平台)))(?=[\s]*(?:电脑|笔记本|系统|屏幕|主机|设备|显示器|键盘|本身|自带|内置|端|平台|版|正在|做))")
RE_MAC_SINGLE_M = re.compile(r"(我的|你的|他的|它的|我们的|这台|那台|这个|那个|在|用|换到|包括)\s*[mM](?![a-zA-Z0-9])(?=[\s]*(?:电脑|笔记本|系统|屏幕|主机|设备|显示器|键盘|本身|自带|内置|端|平台|版|正在|在|上|里|做|还))")
RE_ZHENGDE = re.compile(r"(正的|斯在)(?=[\s]*(?:做|不|是|在))")
RE_SHIPE_HOMO = re.compile(r"(做|进行|完成|搞好|搞一下|需要|做点|做不同|不同的|各类|正在做|在做)(?:支配|视备|试配|是配|失配|室配|饰倍|持配)(?=[，。？！；\s]|$)")
RE_BUCHIPEI = re.compile(r"(正在|在)?(?:在)?(?:不是配|不持配)(?![置件备])(?=[，。？！；\s]|$)")


def _fix_buchipei(m):
    p = m.group(1) or ""
    return "正在做适配" if "正" in p else ("在做适配" if p else "做适配")
RE_ZUOPEI_TO_SHIPEI = re.compile(r"(正在|在|去|来|需要)做配(?=[，。？！；\s]|$)")

# ----------------------------------------------------------------------
# AI 与前沿技术专有名词高频纠错 (Claude, ChatGPT, Cursor, DeepSeek 等)
# 彻底解决 SenseVoice 词表无新词、把 Claude 听成 cloud / 云 / Cl 拉 的致命痛点
# ----------------------------------------------------------------------
AI_PHRASE_REPLACEMENTS = [
    (re.compile(r"(?<![a-zA-Z0-9])cloud\s*code\s*agent(?![a-zA-Z0-9])", re.IGNORECASE), "Claude Code Agent"),
    (re.compile(r"(?<![a-zA-Z0-9])cloud\s*codeagent(?![a-zA-Z0-9])", re.IGNORECASE), "Claude Code Agent"),
    (re.compile(r"(?<![a-zA-Z0-9])cloud\s*code(?![a-zA-Z0-9])", re.IGNORECASE), "Claude Code"),
    (re.compile(r"(?<![a-zA-Z0-9])cloud\s*agent(?![a-zA-Z0-9])", re.IGNORECASE), "Claude Agent"),
    (re.compile(r"(?<![a-zA-Z0-9])cloud\s*模型(?![a-zA-Z0-9])", re.IGNORECASE), "Claude 模型"),
    (re.compile(r"(?<![a-zA-Z0-9])cloud\s*账号(?![a-zA-Z0-9])", re.IGNORECASE), "Claude 账号"),
    (re.compile(r"(?<![a-zA-Z0-9])cloud\s*封号(?![a-zA-Z0-9])", re.IGNORECASE), "Claude 封号"),
    (re.compile(r"Cl[\s]*拉", re.IGNORECASE), "Claude"),
    (re.compile(r"克劳德", re.IGNORECASE), "Claude"),
    # Cursor 声学纠错（在课程中调用 / 科手中调用 / 在 cure/coser/csal/clo 中调用 -> Cursor）
    (re.compile(r"((?:在|用|使用|打开|通过)[\s，,、]*)(?:课程|科手|客手|克手|棵树|科色|克色|可色|cure|coser|csal|clo|curso|curser)([\s，,、]*(?:中|里|里面|上)?(?:调用|写代码|生成|编程|开发|编辑器|模型|代码))", re.IGNORECASE), r"\1Cursor\2"),
    (re.compile(r"(?i)(?<![a-zA-Z0-9])(?:科色|克色|可色|科手|客手|cure|coser|csal|clo|curso|curser)(?=[\s，,、]*(?:中|里|里面|上|编辑器|写代码|调用|代码|插件|composer|tab|模型))"), "Cursor"),
    (re.compile(r"课程(?=[\s，,、]*(?:编辑器|写代码|调用|代码|插件|composer|tab))"), "Cursor"),
    # DeepSeek 系列与 R1/V3 声学纠错（deepsre / deeptreE / deeptickreE / deePRE / 阿 E / 阿一 -> R1；deep/deept/dept/deeps 模型 -> DeepSeek 模型）
    (re.compile(r"(?i)(?<![a-zA-Z0-9])(?:deep\s*tick\s*re\s*e|deeptickreE|deep\s*tre\s*e|deeptreE|deep\s*re|deePRE)(?![a-zA-Z0-9])"), "DeepSeek-R1"),
    (re.compile(r"(DeepSeek)[\s，,、]*(?:阿\s*[eE一1]|r\s*1|R\s*1|re|RE|阿意)", re.IGNORECASE), "DeepSeek-R1"),
    (re.compile(r"(DeepSeek)[\s，,、]*(?:微\s*[3三]|v\s*3|V\s*3)", re.IGNORECASE), "DeepSeek-V3"),
    (re.compile(r"(?i)(?<![a-zA-Z0-9])(?:deep[s\w]*|dept|deept|dip[\s]*seek|递铺[\s]*seek)(?=[\s，,、]*模型)"), "DeepSeek"),
    (re.compile(r"(?i)(?<![a-zA-Z0-9])(?:deep\s*tick|deeptick)(?![a-zA-Z0-9])"), "DeepSeek"),
    (re.compile(r"(?<![a-zA-Z0-9])(?:deep\s*sre|deepsre|deep\s*sr|deepsr)(?![a-zA-Z0-9])", re.IGNORECASE), "DeepSeek"),
    (re.compile(r"(?<![a-zA-Z0-9])(?:deep\s*seek|deep\s*sick|deepsick|dip\s*seek|递铺\s*seek|do\s*you\s*seek|t\s*seek|deeps)(?![a-zA-Z0-9])", re.IGNORECASE), "DeepSeek"),
    (re.compile(r"深度求索", re.IGNORECASE), "DeepSeek"),
    # ChatGPT 声学纠错（chatgbt / chartgpt / checkpe / checkpet / check 个屁 / GPT 生成 / ch以生成 / 切个屁替）
    (re.compile(r"(?i)(?<![a-zA-Z0-9])(?:ch[a-z]*\s*g[bp]t|check[\s]*pe|check[\s]*pet|check[\s]*个屁(?:替)?|切个屁替|恰屁替|chareadgpd)(?![a-zA-Z0-9])"), "ChatGPT"),
    (re.compile(r"((?:用|使用|通过|让)[\s，,、]*)GPT([\s，,、]*(?:生成|写|做|开发|写一个|生成一个))", re.IGNORECASE), r"\1ChatGPT\2"),
    (re.compile(r"(?i)(?<![a-zA-Z0-9])(?:ch\s*以|ch以)(?=[\s，,、]*(?:生成|写|做|开发|写一个|生成一个|模型))"), "ChatGPT "),
    # Next.js 声学纠错（leext / leex / 前端 lex / next 前端 / nex 的前端 / max 的前端 -> Next.js）
    (re.compile(r"(?i)(?<![a-zA-Z0-9])(?:next|nex)\s*前端"), "Next.js 前端"),
    (re.compile(r"(?i)(?<![a-zA-Z0-9])(?:next|nex)\s*的前端"), "Next.js 的前端"),
    (re.compile(r"(?i)(?:max\s*的前端|max\s*前端)"), "Next.js 前端"),
    (re.compile(r"(?i)(?:前端\s*(?:lex|leex|leext|nex|next))"), "Next.js 前端"),
    (re.compile(r"(?i)(?:(?:lex|leex|leext)\s*前端)"), "Next.js 前端"),
    (re.compile(r"(?i)(?:(?:lex|leex|leext)\s*的前端)"), "Next.js 的前端"),
    (re.compile(r"(?i)(?<![a-zA-Z0-9])(?:leext|leex)(?![a-zA-Z0-9])"), "Next.js"),
    # GitHub 声学纠错（geTab / getab / getha / gooden harbor / git upub / git hub -> GitHub）
    (re.compile(r"(?i)(?<![a-zA-Z0-9])(?:gooden\s*harbor|git\s*upub|ge\s*tab|getab|get\s*ha|getha|git\s*hub)(?![a-zA-Z0-9])"), "GitHub"),
    # 重复字母型误识（实测 zh 通道会吐出 gitthub / githhub；这类拼写不是正常英文词）
    (re.compile(r"(?i)(?<![a-zA-Z0-9])(?:git{2,}hub|gith{2,}ub)(?![a-zA-Z0-9])"), "GitHub"),
    # Markdown & Obsidian 半英半中与声学纠错（mark down / mark 格档 / m 个档 -> Markdown；opC 点 / Op点 / oppo 点 / obpo 知识库 / Abaia / Abaidian / Aosia / Opoid / Oosian -> Obsidian）
    (re.compile(r"(?i)(?<![a-zA-Z0-9])(?:mark\s+down|mark\s*[格个克]?[档当]|m\s*[格个克][档当]|麦克党|马克当|马可当|码克当)(?![a-zA-Z0-9])"), "Markdown"),
    (re.compile(r"(?i)(?<![a-zA-Z0-9])(?:ob\s*sid\s*i[ae]n|ob\s*sidan|ab\s*sid\s*i[ae]n|up\s*sid\s*i[ae]n|ob\s*cid\s*i[ae]n|abaidian|abaia|aosia|opoid|oosian|o[pb][a-z]{0,4}\s*[点店电典]|oppo\s*dian|奥\s*po\s*斯|奥不思一点|奥布西迪恩|欧布西迪恩|奥比斯迪恩)(?![a-zA-Z0-9])"), "Obsidian"),
    (re.compile(r"(?i)(?<![a-zA-Z0-9])(?:oppo|obpo|opc|op|ob)(?=[\s，,、]*(?:知识库|笔记|双链|插件|文档|软件|仓库|文件夹|里面|里))"), "Obsidian"),
    # MCP 协议 声学纠错（用 MP 协议 -> 用 MCP 协议）
    (re.compile(r"(?i)(?<![a-zA-Z0-9])mp(?=[\s，,、]*协议)"), "MCP"),
    # Manus 声学纠错（插孔耳机弱鼻音脱落：连接 mus / minus 和 / mus 智能体 -> Manus）
    (re.compile(r"(?i)((?:连接|和|与|用|使用|通过|调用|打开)[\s，,、]*)(?:mus|minus|manas|mannus)(?=[\s，,、]*(?:和|与|智能体|工作流|应用|平台|来))"), r"\1Manus"),
    (re.compile(r"(?i)(?<![a-zA-Z0-9])(?:mus|minus|manas|mannus)(?=[\s，,、]*(?:智能体|工作流|和\s*Dify|和\s*dify))"), "Manus"),
    # Dify 声学纠错（插孔耳机弱唇齿音 /f/ 脱落或变音：dide / dfin / difi / dife / dfy / 连接 dy 智能体 -> Dify）
    (re.compile(r"(?i)(?<![a-zA-Z0-9])(?:dide|dfin|difi|dife|dfy)(?![a-zA-Z0-9])"), "Dify"),
    (re.compile(r"(?i)((?:连接|和|与|用|使用|通过|在|搭配|结合|调用)[\s，,、]*)(?:dy|defy|divi|dfin)(?=[\s，,、]*(?:智能体|人体|工作流|平台|知识库|编排|应用|框架|和|与))"), r"\1Dify"),
    (re.compile(r"(?i)(?<![a-zA-Z0-9])(?:dy|defy|divi|dfin)(?=[\s，,、]*(?:智能体|人体|工作流|知识库|编排))"), "Dify"),
    # 智能体工作流 声学纠错（快速连读“智能体”在 Dify/Manus 后被吞首字听成“人体工作流/能体工作流”）
    (re.compile(r"(?<!智)(?:人体|能体)(?=[\s，,、]*(?:工作流|编排|应用|框架|协同|平台|开发))"), "智能体"),
    # 智谱 GLM 系列与千问纠错（G IM5.3 / GLM55.3 / GMM55.3 / GIM-5.3 / jM5.3 -> GLM-5.3；质谱/质普/智普/智博 -> 智谱；前文/千万 -> 千问）
    (re.compile(r"(?i)(?<![a-zA-Z0-9])(?:g\s*[lrim]*\s*m+|j\s*[lim]*\s*m+|d\s*[lim]*\s*m+|zlm|gln)[\s\-]*5?([345](?:\.[0-9]+)?)(?![a-zA-Z0-9])"), r"GLM-\1"),
    (re.compile(r"(?:智博|质谱|质普|智普)(?=[\s，,、]*(?:不是|是|的|和|与|跟)?(?:多模态|思维|清言|模型|大模型|AI|GLM|开放平台|API|差不多))"), "智谱"),
    (re.compile(r"((?:多模态|思维能力|跟|和|与|看了)[\s，,、]*)(?:质谱|质普|智普)"), r"\1智谱"),
    (re.compile(r"(?:前文|千万)(?=[\s，,、]*(?:和|与|的|这|那|自|支持|模型|大模型|多模态|思维|智谱|质谱|质普|3\.|2\.|可以把它作为))"), "千问"),
    # WorkBuddy / CodeBuddy / Hermes / Codex / Gemini / Opus 声学纠错
    (re.compile(r"(?i)(?<![a-zA-Z0-9])(?:work\s*b[ou]dd?y|walk\s*b[ou]dd?y|wa\s*b[ou]dd?y|word\s*b[ou]dd?y|world\s*b[ou]dd?y|沃克巴迪|wa\s*[克个]\s*巴|wa\s*克|wa\s*巴|walk\s*巴|博克巴德|波克巴德|沃克巴德|沃克巴的|work\s*about\s*it)(?![a-zA-Z0-9])"), "WorkBuddy"),
    (re.compile(r"(?i)(?<![a-zA-Z0-9])work(?=[\s，,、]*(?:的)?(?:识别|模型|平台|工具|智能体|工作流|教学|课程|开发|客户端|软件|项目|输入))"), "WorkBuddy"),
    (re.compile(r"(WorkBuddy|输入法)[\s，,、]*的?\s*(?:收入|人物)"), r"\1 的输入"),
    (re.compile(r"(?i)(?<![a-zA-Z0-9])(?:common|com|comand|commond|come\s*out)[\s，,、]*(?:加|的|\+)?[\s]*[aA](?![a-zA-Z0-9])"), "Command+A"),
    (re.compile(r"(?i)(?<![a-zA-Z0-9])(?:common|com|comand|commond)[\s，,、]*(?:加|的|\+)?[\s]*[cC](?![a-zA-Z0-9])"), "Command+C"),
    (re.compile(r"(?i)(?<![a-zA-Z0-9])(?:delay\s*t|deate)(?![a-zA-Z0-9])"), "Delete"),
    (re.compile(r"(?i)(?<![a-zA-Z0-9])(?:backbace|bspace)(?![a-zA-Z0-9])"), "Backspace"),
    (re.compile(r"(?i)(?<![a-zA-Z0-9])(?:code\s*b[ou]dd?y|扣德巴迪)(?![a-zA-Z0-9])"), "CodeBuddy"),
    (re.compile(r"(?i)(?<![a-zA-Z0-9])(?:codedex|code\s*dex)(?![a-zA-Z0-9])"), "Codex"),
    # 重复/多字母型误识（实测 zh 通道 codex -> codeex，en 通道 -> codeux）
    (re.compile(r"(?i)(?<![a-zA-Z0-9])(?:code{2,}x|codeux|coddex)(?![a-zA-Z0-9])"), "Codex"),
    (re.compile(r"(?i)(?<![a-zA-Z0-9])(?:germanni|germanize|jamin)(?![a-zA-Z0-9])"), "Gemini"),
    (re.compile(r"(?i)(?<![a-zA-Z0-9])(?:jamin|gemini)[\s\-]*3\.8(?![0-9])"), "Gemini 3.8"),
    (re.compile(r"(?i)(?<![a-zA-Z0-9])(?:ops|opposite|oppo)[\s\-]*([45]\.[05])(?![0-9])"), r"Opus \1"),
    (re.compile(r"(?i)(?<![a-zA-Z0-9])herme(?=[\s，,、]*(?:的|教学|课程|智能体|Agent|模型))"), "Hermes"),
    (re.compile(r"((?:然后|以及|还有|讲|做|在|用|输入)[\s，,、]*)工作([\s，,、]+的?(?:教学课程|课程|时候|识别))"), r"\1WorkBuddy\2"),
    (re.compile(r"写议"), "协议"),
    (re.compile(r"生沉(?=的|文字|文件|代码|内容)"), "生成"),
    # 灵动输入法与灵动声纹 声学自愈（你动/菱动/领动 -> 灵动）
    (re.compile(r"(?i)(?:你动|菱动|领动)(?=[\s，,、]*(?:输入法|声纹|再次调优|调优|客户端|版本|软件|核心))"), "灵动"),
    (re.compile(r"(?i)(?:你动输入法|菱动输入法|领动输入法)"), "灵动输入法"),
    (re.compile(r"(?i)(?:你动声纹|菱动声纹|领动声纹)"), "灵动声纹"),
    # Mac 硬件声学自愈（直接使用的 m 克 / 这台 m克 / M克 -> Mac）
    (re.compile(r"(?i)(?<![a-zA-Z0-9])[mM]\s*[克客刻课科](?![a-zA-Z0-9])"), "Mac"),
    # 误识别声学语境自愈（比较多的不识别 -> 比较多的误识别；怎那个后效果 -> 调整后的效果）
    (re.compile(r"((?:容易|比较容易|产生|出现|比较多的|很多的|容易出现|出现很多)\s*)不识别"), r"\1误识别"),
    (re.compile(r"怎那个[后候](?=效果|表现|反应|提升)"), "调整后的"),
    # 对话框与语音输入声学自愈（电话框 -> 对话框；做搜务之后/语音服务 -> 语音输入）
    (re.compile(r"(?i)(?<=[一另个在到此该当前中入])电话框"), "对话框"),
    (re.compile(r"(?i)电话框(?=里面|里|中|内|上|输入|展示|弹出|跳出)"), "对话框"),
    (re.compile(r"(?i)(?:做搜务|做搜物|搜务)(?=之后|里面|时|输入|中)"), "语音输入"),
    (re.compile(r"(?i)语音服务(?=之后|里面|时|输入|中|上屏)"), "语音输入"),
    # 两字或者4个字 / 无法上屏声学自愈
    (re.compile(r"两是\s*([2468])\s*个字"), r"两字或者是 \1 个字"),
    (re.compile(r"两字\s*([2468])\s*个字"), r"两字或者是 \1 个字"),
    (re.compile(r"法到我们在这(?=上屏|丢字|在这)"), "无法上屏"),
    (re.compile(r"(?i)无法上[频平凭评]"), "无法上屏"),
    (re.compile(r"(?i)无法[商双伤]屏"), "无法上屏"),
    # 蓝牙耳机耳语轻声自愈（带个耳认真做话 -> 带着耳机轻声说话；填复为英文 -> 生成为英文；把我所的中文 -> 把我说的中文）
    (re.compile(r"认真做话"), "轻声说话"),
    (re.compile(r"带个耳(?=轻声说话|机)"), "带着耳机"),
    (re.compile(r"填复为英文"), "生成为英文"),
    (re.compile(r"把我所的中文"), "把我说的中文"),
    (re.compile(r"(?:然后把\s*UV\s*这里查一下|然后把UV这里查一下)"), "还有误识别"),
    (re.compile(r"(?i)(\d+(?:\.\d+)?)\s*(max|pro|plus|mini|ultra|flash|lite)(?![a-zA-Z0-9])"), lambda m: f"{m.group(1)} {m.group(2).capitalize()}"),
]

# 有线麦克风强降噪门限开启瞬间，句首微弱辅音被流式/离线模型误判为短英文词的修正规则
RE_LEADING_YOU_ZH = re.compile(
    r"^(?i:youre|you're|you)\s*(?=[确定要说看想觉知可是在有先去帮给把让跟对和能会定])"
)
# 句首短英文噪声词：强降噪门限开启瞬间，微弱辅音常被流式/离线模型误判成这些词。
# 定稿前的句首噪声修正（下面 RE_LEADING_EN_NOISE_BEFORE_ZH）依赖"后面必须跟中文"的上下文，
# 可以用这份完整表；胶囊预览没有后续上下文，只能用几乎不可能是正常词的保守子集。
_EN_NOISE_WORDS = (
    "the|a|an|i|it|in|on|to|of|at|by|or|so|as|is|be|do|he|we|my|up|go|no|"
    "oh|eh|ah|uh|um|and|but|for"
)
_PREVIEW_NOISE_WORDS = "the|and|but|oh|eh|ah|uh|um"
RE_LEADING_EN_NOISE_BEFORE_ZH = re.compile(
    rf"^(?i:{_EN_NOISE_WORDS})\s+(?=[\u4e00-\u9fa5]{{2,}})"
)
RE_PREVIEW_EN_NOISE = re.compile(rf"^(?i:{_PREVIEW_NOISE_WORDS})$")


def is_preview_noise(text: str) -> bool:
    """判断一段流式预览文本是否只是英文碎片。

    成立条件（整段必须是纯 ASCII 字母，含汉字/数字/标点一律放行）：
    - 单个字母；
    - 两个字母且全是辅音（th/gh/ch/sh 这类不是词；TV 白名单放行；it/in/to/Go/So/Do 含元音，放行）；
    - 命中保守噪声词表（the/and/but/oh/eh/ah/uh/um）。
    注意：it/in/to/of/for 这类常用短词不作为碎片拦截，避免把正常英文输入吞掉。
    """
    body = (text or "").strip().strip("。.,，、！!？?；;：:")
    if not body or not body.isascii() or not body.isalpha():
        return False
    if len(body) == 1:
        return True
    if len(body) == 2:
        lower = body.lower()
        if lower == "tv":
            return False
        if RE_PREVIEW_EN_NOISE.match(body):
            return True
        return all(c not in "aeiou" for c in lower)
    return bool(RE_PREVIEW_EN_NOISE.match(body))

RE_PREFIX_CLOUD = re.compile(
    r"((?:关于|使用|调用|运行|部署|配置|测试|讨论|聊聊|探讨|问问|打开|体验|玩|注册|绑定|封号|购买|充值|关心|了解|针对|对于)[\s，,、]*)(?:cloud|Cloud)(?![a-zA-Z0-9])"
)
RE_CLOUD_SUFFIX = re.compile(
    r"(?<![a-zA-Z0-9])(?:cloud|Cloud)([\s，,、]*(?:现在|最近|平时)?(?:使用|调用|模型|账号|封号|被封|限制|官方|平台|会员|订阅|API|key|token|节点|国内|中国|海外|提示词|上下文|3\.5|sonnet|opus|haiku|anthropic))"
)
RE_CLOUD_RESULT = re.compile(
    r"(?<![a-zA-Z0-9])(?:cloud|Cloud)([\s，,、]*(?:会|将|被|造成)?(?:封号|限制|被封|不可用|报错))"
)
RE_YUN_PREFIX_SUFFIX = re.compile(
    r"((?:使用|关于|讨论|调用)[\s，,、]*)云([\s，,、]*(?:如何|会|怎样|怎么)?(?:避免)?(?:封号|被封|限制|账号|登录|问题|解决))"
)
RE_YUN_CHINA_USER = re.compile(
    r"(中国用户使用)云(问题|如何|怎样|怎么|会|被)"
)

# ==========================================
# 智能场景自适应 (Wispr Flow / Superwhisper 标杆设计)
# ==========================================
APP_CONTEXT_PROFILES = {
    "social": {
        "name": "轻松社交",
        "apps": ["wechat", "微信", "qq", "telegram", "dingtalk", "钉钉", "飞书", "lark", "messages", "信息", "signal", "whatsapp"],
        "prompt_tone": "你是社交聊天文本纠错器。保持自然网聊语气，纠正同音错别字，句末绝不加句号，亲切自然。",
        "trailing_punct": False,
    },
    "document": {
        "name": "公文写作",
        "apps": ["microsoft word", "word", "pages", "wps office", "wps", "mail", "邮件", "outlook", "notes", "备忘录", "textedit"],
        "prompt_tone": "你是公文写作纠错器。书面语润色，语法严谨，用词规范，标点符号完整清晰，段落感强。",
        "trailing_punct": True,
    },
    "developer": {
        "name": "程序员模式",
        "apps": ["code", "visual studio code", "vscode", "xcode", "cursor", "terminal", "iterm2", "warp", "pycharm", "idea", "webstorm", "antigravity"],
        "prompt_tone": "你是编程注释与命令纠错器。准确保留技术英文缩写与大小写，中英文之间自动保留空格。",
        "trailing_punct": False,
    },
    "search": {
        "name": "全局搜索工具",
        "apps": ["spotlight", "alfred", "raycast"],
        "prompt_tone": "你是搜索意图提取器。提炼核心关键词，去除冗余废话助词，句末不加标点。",
        "trailing_punct": False,
    },
}

RE_SEARCH_PREFIX = re.compile(
    r"^(?:帮我(?:搜索|查询|查一下|查查|搜一下|搜搜|找一下|找找)|搜索|查询|查一下|查查|搜一下|搜搜|找一下|找找|查|搜|找)(?:关于)?(?:一下)?\s*"
)


def detect_app_context(app_name: str) -> str:
    """根据 App 名字 5ms 毫秒级匹配场景分类：'social' | 'document' | 'developer' | 'search' | 'default'"""
    if not app_name:
        return "default"
    low = app_name.lower().strip()
    for cat, prof in APP_CONTEXT_PROFILES.items():
        if any(a in low for a in prof["apps"]):
            return cat
    return "default"


def adapt_text_for_context(text: str, context_category: str = "default") -> str:
    """根据场景模式对文本进行智能排版变脸与规范化"""
    if not text:
        return ""
    cat = context_category or "default"

    # 1. 编程类：中英文/数字混排微距半角空格
    if cat == "developer":
        text = re.sub(r"([\u4e00-\u9fa5])([A-Za-z0-9_])", r"\1 \2", text)
        text = re.sub(r"([A-Za-z0-9_])([\u4e00-\u9fa5])", r"\1 \2", text)

    # 2. 搜索类：提炼搜索词，剥离前缀废话
    elif cat == "search":
        text = RE_SEARCH_PREFIX.sub("", text)

    # 3. 全局统一剥离句末死板句号（保留问号与感叹号）
    text = re.sub(r"[。．\.]+$", "", text)

    return text


RE_END_PUNCT_CLUSTER = re.compile(r"[。．.！!？?；;]+$")


def normalize_end_punct(text: str) -> str:
    """句末标点归一：保留问号与感叹号，统一去除句末句号（。/.）"""
    if not text:
        return text
    m = RE_END_PUNCT_CLUSTER.search(text)
    if not m:
        return text
    cluster = m.group(0)
    has_zh = bool(re.search(r"[\u4e00-\u9fa5]", text))
    if any(c in cluster for c in "？?"):
        p = "？" if has_zh else "?"
    elif any(c in cluster for c in "！!"):
        p = "！" if has_zh else "!"
    elif cluster in ("；", ";"):
        return text
    else:
        p = ""
    return text[: m.start()] + p


def is_question(text: str) -> bool:
    """判断末尾分句是否为疑问语气（仅检测最后一个标点分句，防止前句的“是不是/怎么”把整段末尾误标为问号）"""
    if not text:
        return False
    stripped = re.sub(r"[，,、 \t。？！；\.]+$", "", text)
    if not stripped:
        return False
    last_clause = re.split(r"[。？！；，,]", stripped)[-1]
    return bool(QUESTION_PATTERNS.search(last_clause))


def strip_sensevoice_tags(text: str) -> str:
    """清除 SenseVoice 可能输出的 <|zh|> <|NEUTRAL|> <|Speech|> 等富文本标签"""
    if not text:
        return ""
    return RE_SENSEVOICE_TAGS.sub("", text).strip()


# 常见短英文功能词黑名单：双通道融合时严禁将中文虚词误替换为英文介词/代词
_EN_FUSION_STOPWORDS = frozenset({
    "the", "and", "for", "are", "but", "not", "you", "all", "any", "can", "had", "her", "was",
    "one", "our", "out", "day", "get", "has", "him", "his", "how", "man", "new", "now", "old",
    "see", "two", "way", "who", "boy", "did", "its", "let", "put", "say", "she", "too", "use",
    "that", "with", "have", "this", "will", "your", "from", "they", "know", "want", "been",
    "good", "much", "some", "time", "very", "when", "come", "here", "just", "like", "long",
    "make", "many", "more", "only", "over", "such", "take", "than", "them", "well", "were",
    "what", "into", "unto", "also", "back", "after", "there", "where", "which", "their", "about",
})

_RE_BILINGUAL_TOKEN = re.compile(r"[\u4e00-\u9fa5]|[a-zA-Z0-9]+(?:[.\-_][a-zA-Z0-9]+)*|[^\s\u4e00-\u9fa5a-zA-Z0-9]")


def _snap_en_to_tech_term(word: str) -> str:
    """将 EN 通道近似拼写（如 aggent / obsidien / markdon / windserf）吸附至标准专有名词"""
    wl = word.lower().strip()
    if wl in _COMPILED_TECH_MAP:
        return _COMPILED_TECH_MAP[wl]
    if wl in _COMPILED_EN_HOMO_MAP:
        return _COMPILED_EN_HOMO_MAP[wl]
    if len(wl) >= 5 and wl not in _EN_FUSION_STOPWORDS:
        best_k, best_r = None, 0.0
        for k in _COMPILED_TECH_MAP:
            if len(k) >= 5 and k[0] == wl[0] and abs(len(k) - len(wl)) <= 2:
                r = difflib.SequenceMatcher(None, wl, k).ratio()
                if r > best_r:
                    best_r, best_k = r, k
        if best_r >= 0.82 and best_k:
            return _COMPILED_TECH_MAP[best_k]
    return word


def fuse_bilingual_results(zh_text: str, en_text: str) -> str:
    """
    双通道中英融合引擎 (Dual-Channel Bilingual Fusion):
    结合 SenseVoice 的 Auto/ZH 通道与 EN 通道输出：
    - 100% 保留 zh_text 的全部中文骨架（绝不因 EN 通道而漏掉任何汉字，如“英文识别”绝不会变成“英文识”）。
    - 当 zh_text 将某个英文单词撕裂成“半英半中”（如 "生成 mark 格档文件" / "m 个档文件"）或音译碎词，
      而 en_text 在完全对应的锚点位置清晰识别出了完整英文词汇（如 "Markdown"）时，无感嫁接完整英文单词！
    """
    if not zh_text or not en_text:
        return zh_text
    if zh_text.strip() == en_text.strip():
        return zh_text

    load_custom_dict()

    # 若整句非常短（<= 5 个字）：如果 zh_text 已经是已知标准专有词（如 "Agent"），绝不用未知的 en_text（如 "aggent"）覆盖！
    zh_clean = re.sub(r"[，,。？！；.、\s]+", "", zh_text)
    en_clean = re.sub(r"[，,。？！；.、\s]+", "", en_text)
    if zh_clean.lower() in _COMPILED_TECH_MAP:
        return _COMPILED_TECH_MAP[zh_clean.lower()]
    if (
        1 <= len(zh_clean) <= 5
        and re.fullmatch(r"[a-zA-Z][a-zA-Z0-9.\-_]{2,}", en_clean)
    ):
        snapped_en = _snap_en_to_tech_term(en_clean)
        if snapped_en.lower() in _COMPILED_TECH_MAP or (len(en_clean) >= 5 and en_clean.lower() not in _EN_FUSION_STOPWORDS):
            return snapped_en

    zh_toks = _RE_BILINGUAL_TOKEN.findall(zh_text)
    en_toks = _RE_BILINGUAL_TOKEN.findall(en_text)
    if not zh_toks or not en_toks:
        return zh_text

    # 防全英覆盖保护：若 zh_text 含中文而 en_text 完全无中文（无任何对齐锚点），严禁整句替换导致中文被吞
    zh_has_chinese = bool(re.search(r"[\u4e00-\u9fa5]", zh_text))
    en_has_chinese = bool(re.search(r"[\u4e00-\u9fa5]", en_text))
    if zh_has_chinese and not en_has_chinese:
        return zh_text

    matcher = difflib.SequenceMatcher(None, zh_toks, en_toks)
    out_toks: List[str] = []

    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == "equal":
            out_toks.extend(zh_toks[i1:i2])
        elif tag == "replace":
            z_seg = zh_toks[i1:i2]
            e_seg = en_toks[j1:j2]
            z_str = "".join(z_seg)
            e_str = " ".join(e_seg).strip()
            e_compact = "".join(e_seg).strip()

            has_en_in_z = bool(re.search(r"[a-zA-Z]", z_str))
            zh_char_cnt = len(re.findall(r"[\u4e00-\u9fa5]", z_str))
            is_valid_en = bool(re.fullmatch(r"[a-zA-Z][a-zA-Z0-9.\-_\s]{2,}", e_str))
            en_alpha_len = len(re.findall(r"[a-zA-Z]", e_str))
            snapped_candidate = _snap_en_to_tech_term(e_str) if len(e_seg) == 1 else e_str
            is_known_tech = (
                e_compact.lower() in _COMPILED_TECH_MAP
                or e_str.lower() in _COMPILED_TECH_MAP
                or e_compact.lower() in _COMPILED_EN_HOMO_MAP
                or e_str.lower() in _COMPILED_EN_HOMO_MAP
                or snapped_candidate.lower() in _COMPILED_TECH_MAP
            )

            # 条件 A：zh_text 出现了“半英半中”撕裂（如 "mark 格档" / "m 个档"），而 en_text 给出了已知标准专有词
            # 严禁用未知英文噪音（如 waterme / what）覆盖含汉字的片段！
            cond_half_torn = (
                has_en_in_z
                and 1 <= zh_char_cnt <= 3
                and is_valid_en
                and is_known_tech
                and en_alpha_len > len(re.findall(r"[a-zA-Z]", z_str))
                and e_compact.lower() not in _EN_FUSION_STOPWORDS
            )
            # 条件 B：zh_text 是 1~4 个汉字音译或误译，仅当 en_text 在对齐位置给出了明确已知的专有技术词时才替换
            cond_pure_zh_phonetic = (
                not has_en_in_z
                and 1 <= zh_char_cnt <= 4
                and is_valid_en
                and (1 <= len(e_seg) <= 3 and is_known_tech)
                and (i1 > 0 or i2 < len(zh_toks))
            )
            # 条件 C：zh_text 区间本身是纯英文/数字（无任何汉字），仅当 en_text 是已知技术专有词或同为单词升级时替换（严禁用 DELAY T 等多词噪音覆盖 delete）
            cond_pure_en_upgrade = (
                has_en_in_z
                and zh_char_cnt == 0
                and is_valid_en
                and (
                    is_known_tech
                    or (
                        len(e_seg) == 1
                        and z_str.lower() not in _COMPILED_TECH_MAP
                        and en_alpha_len >= len(re.findall(r"[a-zA-Z]", z_str))
                        and e_compact.lower() not in _EN_FUSION_STOPWORDS
                    )
                )
            )

            if cond_half_torn or cond_pure_zh_phonetic or cond_pure_en_upgrade:
                # 若 zh 自身已是标准专有词且 en 不是，保留 zh；否则吸附到标准专有词
                if z_str.lower() in _COMPILED_TECH_MAP and not is_known_tech:
                    out_toks.append(_COMPILED_TECH_MAP[z_str.lower()])
                else:
                    std_en = _COMPILED_TECH_MAP.get(
                        e_compact.lower(),
                        _COMPILED_TECH_MAP.get(
                            e_str.lower(),
                            _COMPILED_EN_HOMO_MAP.get(
                                e_compact.lower(),
                                _COMPILED_EN_HOMO_MAP.get(e_str.lower(), snapped_candidate),
                            ),
                        ),
                    )
                    # 若 cond_half_torn 片段首尾带有中文高频代词/助词（如 ['我', '的', 'm'] -> 'Mac'），100% 保留首尾中文语法字
                    if cond_half_torn:
                        _zh_keep = set("我你他她它这那的了着过在有是和与或把被让给向从到对为用看想要去来做说听")
                        prefix_zh = []
                        for t in z_seg:
                            if t in _zh_keep:
                                prefix_zh.append(t)
                            else:
                                break
                        suffix_zh = []
                        for t in reversed(z_seg[len(prefix_zh):]):
                            if t in _zh_keep:
                                suffix_zh.append(t)
                            else:
                                break
                        suffix_zh.reverse()
                        out_toks.extend(prefix_zh)
                        out_toks.append(std_en)
                        out_toks.extend(suffix_zh)
                    else:
                        out_toks.append(std_en)
            else:
                out_toks.extend(z_seg)
        elif tag == "delete":
            # 100% 保留 zh_text 独有的中文字符，绝不因为 EN 通道漏字而删减汉字
            out_toks.extend(zh_toks[i1:i2])
        elif tag == "insert":
            # 忽略 EN 通道凭空多出的碎片
            pass

    # 自动合并被 SenseVoice BPE 切碎的 2~3 段连续英文子词（如 ['mark', 'down'] -> 'Markdown', ['ob', 'sid', 'ian'] -> 'Obsidian'）
    merged_toks: List[str] = []
    idx = 0
    n_toks = len(out_toks)
    while idx < n_toks:
        if re.match(r"^[a-zA-Z0-9]+$", out_toks[idx]):
            if (
                idx + 2 < n_toks
                and re.match(r"^[a-zA-Z0-9]+$", out_toks[idx + 1])
                and re.match(r"^[a-zA-Z0-9]+$", out_toks[idx + 2])
            ):
                c3 = (out_toks[idx] + out_toks[idx + 1] + out_toks[idx + 2]).lower()
                if len(c3) >= 5 and (c3 in _COMPILED_TECH_MAP or c3 in _COMPILED_EN_HOMO_MAP):
                    merged_toks.append(_COMPILED_TECH_MAP.get(c3, _COMPILED_EN_HOMO_MAP.get(c3, c3)))
                    idx += 3
                    continue
            if idx + 1 < n_toks and re.match(r"^[a-zA-Z0-9]+$", out_toks[idx + 1]):
                c2 = (out_toks[idx] + out_toks[idx + 1]).lower()
                if len(c2) >= 5 and (c2 in _COMPILED_TECH_MAP or c2 in _COMPILED_EN_HOMO_MAP):
                    merged_toks.append(_COMPILED_TECH_MAP.get(c2, _COMPILED_EN_HOMO_MAP.get(c2, c2)))
                    idx += 2
                    continue
        merged_toks.append(out_toks[idx])
        idx += 1

    # 重新拼接 token：英文单词之间保留空格，汉字之间无缝连接
    res: List[str] = []
    for tok in merged_toks:
        if (
            res
            and re.match(r"^[a-zA-Z0-9]", tok)
            and re.search(r"[a-zA-Z0-9]$", res[-1])
        ):
            res.append(" " + tok)
        else:
            res.append(tok)
    return "".join(res)


_LATIN_TOKEN = re.compile(r"(?<![A-Za-z0-9])[A-Za-z]+(?![A-Za-z0-9])")


def _zh_has_only_adjacent_repeats(zh_word: str, en_word: str) -> bool:
    """zh 比 en 多出来的字是否全是紧挨着的同一个字母。少字母、换字母都不算。"""
    if len(en_word) < 2 or len(zh_word) <= len(en_word):
        return False
    i = j = 0
    while j < len(en_word):
        if i >= len(zh_word):
            return False
        if zh_word[i].lower() == en_word[j].lower():
            i += 1
            j += 1
            continue
        if i > 0 and zh_word[i].lower() == zh_word[i - 1].lower():
            i += 1
            continue
        return False
    while i < len(zh_word):
        if zh_word[i].lower() != zh_word[i - 1].lower():
            return False
        i += 1
    return True


def correct_adjacent_latin_repeats(zh_text: str, en_text: str) -> str:
    """中文通道把英文单词里的字母连着多写时，用英文通道的拼写换掉这一小段。

    只换「多出来的字全是紧挨着的同一个字母」的片段。换了别的字母、少了字母、
    英文通道也写成同样的重复，都保持中文通道原文。每个英文单词只用一次。
    完全一样的拼写优先对上，避免较短的误识把本来写对的词改短。
    """
    if not zh_text or not en_text:
        return zh_text
    zh_matches = list(_LATIN_TOKEN.finditer(zh_text))
    en_words = [m.group(0) for m in _LATIN_TOKEN.finditer(en_text)]
    if not zh_matches or not en_words:
        return zh_text
    used = [False] * len(en_words)
    replacements = {}
    for idx, match in enumerate(zh_matches):
        zh_word = match.group(0)
        exact = None
        for en_i, en_word in enumerate(en_words):
            if used[en_i] or len(en_word) < 2:
                continue
            if zh_word.lower() == en_word.lower():
                exact = en_i
                break
        if exact is not None:
            used[exact] = True
            continue
        best = None
        for en_i, en_word in enumerate(en_words):
            if used[en_i]:
                continue
            if not _zh_has_only_adjacent_repeats(zh_word, en_word):
                continue
            if best is None or len(en_word) > len(en_words[best]):
                best = en_i
        if best is None:
            continue
        used[best] = True
        replacements[idx] = en_words[best]
    if not replacements:
        return zh_text
    parts = []
    last = 0
    for idx, match in enumerate(zh_matches):
        parts.append(zh_text[last:match.start()])
        parts.append(replacements.get(idx, match.group(0)))
        last = match.end()
    parts.append(zh_text[last:])
    return "".join(parts)


def clean_disfluency(
    text: str,
    add_end_punct: bool = False,
    is_final: bool = True,
    is_session_end: bool = False,
    preserve_internal_punct: bool = True,
    context_category: str = "default",
) -> str:
    """
    智能折中去语气词引擎（微信同款黄金平衡点）：
    - 滤除废话：自动剔除句首气口叹词（“呃”、“嗯”）、卡顿叠词口吃（“我我我”、“对对对”）与中途改口（“三点不对是四点”）。
    - 严禁误伤：绝对完整保留“然后”、“就是”、“实际上”、“基本上”、“可以说”等全部实意词汇。
    - 精准消解：仅当“那个”孤立夹在逗号中间充当卡顿垫话时去除；修饰名词时（如“那个方案”）100% 完整保留。
    - 智能防切断：中途停顿换气绝对严禁打句号！遇到悬挂词（如“是否可”）剥离标点与下文自然融合。
    """
    if not text:
        return ""

    cleaned = strip_sensevoice_tags(text)

    # 0.1 口述自然排版换行与名词语境安全防护（“关于焊行不准确” -> “关于换行不准确”；“你好换行今天开会” -> “你好\n今天开会”）
    cleaned = process_inline_newlines(cleaned, is_final=is_final)

    # 0. 过滤纯语气叹词/杂音输入
    if re.fullmatch(r"[嗯呃额啊呀哦噢哎欸哈呐哇，,、\s。？！.；]+", cleaned):
        return ""

    # 1. 口语改口精准修正（“去北京不对是去上海” -> “去上海”）
    for pat, repl in SELF_CORRECTION_PATTERNS:
        cleaned = pat.sub(repl, cleaned)

    # 2. 重复片段可能是逐字数字、强调或有意叠词，无法仅凭文本区分口吃。
    # 宁可保留口吃，不做通用单字、双字及跨标点片段去重。
    # “那个”和“然后”重复也可能有意，不做专用去重。

    # 3. 句首、标点后、句尾与字间的纯语气叹词剥离
    # （“呃，今天开会” -> “今天开会”，“回退吧。呃，包括...” -> “回退吧。包括...”，“好看的呃，” -> “好看的，”，“先呃放到最后” -> “先放到最后”）
    cleaned = RE_LEADING_YOU_ZH.sub("你", cleaned)
    cleaned = RE_LEADING_EN_NOISE_BEFORE_ZH.sub("", cleaned)
    cleaned = RE_START_SIGHS.sub("", cleaned)
    cleaned = RE_PUNCT_SIGHS.sub(r"\1", cleaned)
    cleaned = RE_TRAILING_SIGHS.sub("", cleaned)
    cleaned = RE_MID_SIGHS.sub("，", cleaned)
    cleaned = RE_INLINE_STALL.sub("", cleaned)

    # 4. 纯口癖卡顿垫话剥离（“那个现在” -> “现在”，“那个，我想问” -> “我想问”；修饰名词如“那个方案”、“那个时候”100% 完整保留！）
    # 重复“那个”可能是指代或强调；保留本次文本的垫话与标点，宁多勿少。
    if not re.search(r"那个[，,、\s]*那个", cleaned):
        cleaned = RE_START_NAGE.sub("", cleaned)
        cleaned = RE_PUNCT_NAGE.sub(r"\1", cleaned)
        cleaned = RE_NAGE_FILLERS.sub("", cleaned)
        cleaned = RE_PAD_WORDS.sub("，", cleaned)
        cleaned = RE_DEMONSTRATIVE_COMMA.sub(r"\1", cleaned)

    # 5. 不将跨标点重复片段直接视为口吃。

    # 6. 上下文同音词纠错与高频近音词修复（预编译毫秒执行）
    cleaned = RE_TIAOYOU.sub("调优", cleaned)
    cleaned = RE_ZUIYOU.sub(r"\1优", cleaned)
    cleaned = RE_HOMOPHONE_HAOYOU.sub(r"\1一些", cleaned)
    cleaned = RE_SHENSHI_PRE.sub(r"\1省事", cleaned)
    cleaned = RE_SHENSHI_SUF.sub(r"省事\1", cleaned)
    cleaned = RE_SHENSHI_LOOK.sub("省事", cleaned)
    cleaned = RE_SHENSHI_PS.sub(r"评审\1", cleaned)
    cleaned = RE_ASR_ACRO.sub("ASR", cleaned)
    cleaned = RE_DMG_ACRO.sub("DMG", cleaned)
    cleaned = RE_MIC.sub("麦克风", cleaned)
    cleaned = RE_CLIPBOARD.sub("剪贴板", cleaned)
    cleaned = RE_OPTION_KEY.sub("Option键", cleaned)
    cleaned = RE_HUA_TASK.sub(r"\1划\2", cleaned)
    cleaned = RE_HUA_YITIAO_REPEAT.sub("做一条划一条", cleaned)
    cleaned = RE_HUA_DIAO.sub(r"\1划\2", cleaned)
    cleaned = RE_WHAT_DE_TO_WODE.sub("我的 ", cleaned)
    cleaned = RE_WATERME_TO_WODE_MAC.sub("我的 Mac", cleaned)
    cleaned = RE_ZHENGDE.sub("正在", cleaned)
    cleaned = RE_LEADING_DE.sub("我的 ", cleaned)
    cleaned = RE_MAC_AFTER_PREP.sub(r"\1Mac", cleaned)
    cleaned = RE_MAC_POSSESSIVE.sub(r"\1 Mac", cleaned)
    cleaned = RE_MAC_MEIZI.sub(r"\1 Mac", cleaned)
    cleaned = RE_MAC_PURE_MAIKE.sub(r"\1 Mac", cleaned)
    cleaned = RE_MAC_MAIKE_WORDS.sub("Mac", cleaned)
    cleaned = RE_HUODE_TO_WODE.sub("我的", cleaned)
    cleaned = RE_MAC_BEFORE_SELF.sub("Mac", cleaned)
    cleaned = RE_MAC_MAIKE.sub("Mac", cleaned)
    cleaned = RE_MAC_SINGLE_M.sub(r"\1 Mac", cleaned)
    cleaned = RE_SHIPE_HOMO.sub(r"\1适配", cleaned)
    cleaned = RE_BUCHIPEI.sub(_fix_buchipei, cleaned)
    cleaned = RE_ZUOPEI_TO_SHIPEI.sub(r"\1做适配", cleaned)

    # 6.05 AI 与前沿技术专有名词上下文纠错 (彻底解决 Claude 被听成 cloud/云 的痛点)
    for pat, repl in AI_PHRASE_REPLACEMENTS:
        cleaned = pat.sub(repl, cleaned)
    cleaned = RE_PREFIX_CLOUD.sub(r"\1Claude", cleaned)
    cleaned = RE_CLOUD_SUFFIX.sub(r"Claude\1", cleaned)
    cleaned = RE_CLOUD_RESULT.sub(r"Claude\1", cleaned)
    cleaned = RE_YUN_PREFIX_SUFFIX.sub(r"\1Claude\2", cleaned)
    cleaned = RE_YUN_CHINA_USER.sub(r"\1Claude\2", cleaned)

    # 6.1 加载外部 custom_dict.json 自定义词库热替换（预编译联合正则 + 严格英文单词边界防护）
    cdict = load_custom_dict()
    if cdict:
        for phrase, repl in cdict.get("phrase_replacements", {}).items():
            if phrase and phrase in cleaned:
                cleaned = cleaned.replace(phrase, repl)
        for wrong, correct in _COMPILED_ZH_HOMO_LIST:
            if wrong in cleaned:
                cleaned = cleaned.replace(wrong, correct)
        if _COMPILED_EN_HOMO_RE is not None and re.search(r"[a-zA-Z]", cleaned):
            cleaned = _COMPILED_EN_HOMO_RE.sub(lambda m: _COMPILED_EN_HOMO_MAP[m.group(0).lower()], cleaned)
        if _COMPILED_TECH_RE is not None and re.search(r"[a-zA-Z]", cleaned):
            cleaned = _COMPILED_TECH_RE.sub(lambda m: _COMPILED_TECH_MAP[m.group(0).lower()], cleaned)

    # 7. 规范化中英文标点与空白（保留中英文单词间的必要空格，清理汉字间多余空格）
    cleaned = cleaned.replace(",", "，").replace("?", "？").replace("!", "！")
    cleaned = RE_ZH_SPACES.sub("", cleaned)
    cleaned = RE_PUNCT_COLLAPSE.sub("，", cleaned)
    cleaned = RE_START_PUNCT.sub("", cleaned)
    cleaned = RE_MULTI_COMMA.sub("，", cleaned)
    cleaned = RE_MULTI_PERIOD.sub("。", cleaned)
    cleaned = RE_MULTI_QUESTION.sub("？", cleaned)

    if not is_final:
        # 流式预览阶段去掉末尾标点，避免边说边跳标点
        cleaned = RE_TRAILING_ANY_PUNCT.sub("", cleaned)
    else:
        # 定稿阶段：完全遵从语义标点与停顿阶段
        cleaned = cleaned.rstrip(" \t\r")
        if not cleaned:
            return ""

        # 1. 如果包含疑问语气，句末修正为问号
        if is_question(cleaned):
            cleaned = re.sub(r"[，,、 \t。？！；\.]+$", "", cleaned) + "？"
        # 2. 如果是整个录音会话结束（双击Option或停止录音），剥离末尾逗号与句号（不自动加句号）
        elif is_session_end:
            cleaned = re.sub(r"[，,、 \t。．\.]+$", "", cleaned)
        # 3. 如果是中途换气分句：严禁打句号！
        else:
            chinese_chars = len(re.findall(r"[\u4e00-\u9fa5]", cleaned))
            is_dangling = bool(DANGLING_END_PATTERN.search(cleaned))
            # 清理孤立副词后的碎逗号（如“目前，看” -> “目前看”）
            cleaned = re.sub(
                r"(?<![\u4e00-\u9fa5])(目前|现在|刚刚|刚才|其实|原本|本来|已经|正在|一直|可能|大概|也许|或者|并且|而且|但是|因为|所以|如果|虽然)，(?=[\u4e00-\u9fa5])",
                r"\1",
                cleaned,
            )
            # 未说完半截词（如“是否可”）或短于5字的碎片，不打任何末尾标点，与下句无缝连贯！
            if chinese_chars < 5 or is_dangling:
                cleaned = RE_TRAILING_ANY_PUNCT.sub("", cleaned)
            else:
                # 完整分句：清除末尾任意标点（杜绝“？，”重叠），统一使用单个逗号
                cleaned = RE_TRAILING_ANY_PUNCT.sub("", cleaned)
                if cleaned and not cleaned.endswith("\n"):
                    cleaned += "，"

    # 8. 中英文排版规范化（中英文/数字间自动插入半角空格，专有名词标准格式）
    cleaned = RE_ZH_EN.sub(r"\1 \2", cleaned)
    cleaned = RE_EN_ZH.sub(r"\1 \2", cleaned)

    res = cleaned.strip(" \t\r")
    if is_final:
        res = normalize_end_punct(res)
    # 场景针对性排版变脸
    res = adapt_text_for_context(res, context_category)
    if not re.search(r"[\u4e00-\u9fa5a-zA-Z0-9\n]", res):
        return ""
    return res


def _repeat_run_count(body: str, max_width: int = 16) -> int:
    """数“相邻重复串”的段数（如 研究研究 / 带带 / 我我我 各算 1 段）。

    只用于“模型是否把重复结构删掉”的保字判定：按字符相等比较、不比较具体字形，
    所以把 带带 纠成 戴戴 仍算同一段重复，不会误拦合法纠错。
    最坏 O(len(body) * max_width)，不随重复长度平方增长。
    """
    count = 0
    i, n = 0, len(body)
    while i < n:
        width = 0
        for w in range(1, max_width + 1):
            if i + 2 * w <= n and body[i:i + w] == body[i + w:i + 2 * w]:
                width = w
                break
        if not width:
            i += 1
            continue
        count += 1
        unit = body[i:i + width]
        j = i + width
        while j + width <= n and body[j:j + width] == unit:
            j += width
        i = j
    return count


def _body_chars(text: str) -> str:
    """取正文字符（去标点/空白），与保字规则用同一口径。"""
    return ''.join(c for c in text if c.isalnum())


def _moved_chars(a: str, b: str) -> bool:
    """检测 b 相对 a 是否发生了“字符搬家”——词序颠倒的铁证。

    用 difflib 对齐 a/b：合法纠错是“原地替换”（删的是错字、插的是对字，两者不相交）；
    词序颠倒一定有字符从原位被删除、又在别的位置插回来——
    即对齐产生的“删除字符集”与“插入字符集”出现交集。
    """
    deleted, inserted = [], []
    for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(None, a, b, autojunk=False).get_opcodes():
        if tag == 'delete':
            deleted.extend(a[i1:i2])
        elif tag in ('replace', 'insert'):
            inserted.extend(b[j1:j2])
    return bool(set(deleted) & set(inserted))


def _shingles(body: str, n: int = 3):
    """取字符 n-gram 集合（默认 3 字滑窗）。"""
    return {body[i:i + n] for i in range(len(body) - n + 1)}


_CHAR_PINYIN = None
_NEAR_PINYIN = None


def _load_pinyin_tables():
    """加载包内字符拼音表与近音表（homophone_fix.json 的 chars/near 段），失败返回空表。"""
    global _CHAR_PINYIN, _NEAR_PINYIN
    if _CHAR_PINYIN is not None and _NEAR_PINYIN is not None:
        return _CHAR_PINYIN, _NEAR_PINYIN
    table = {}
    near = {}
    cands = [os.path.join(os.path.dirname(os.path.abspath(__file__)), "homophone_fix.json"),
             os.path.join(RES_DIR, "daemon", "homophone_fix.json"),
             os.path.join(RES_DIR, "homophone_fix.json")]
    for path in cands:
        try:
            if os.path.exists(path):
                with open(path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                for c, vs in (data.get("chars") or {}).items():
                    if isinstance(vs, list) and vs:
                        table[c] = set(vs)
                for syl, vs in (data.get("near") or {}).items():
                    if isinstance(vs, list) and vs:
                        near[syl] = set(vs)
                break
        except Exception:
            continue
    _CHAR_PINYIN = table
    _NEAR_PINYIN = near
    return table, near


def _load_char_pinyin():
    table, _ = _load_pinyin_tables()
    return table


def _same_sound(a: str, b: str) -> bool:
    """判断两个字符是否同音（共享至少一个读音）。拼音表查不到时按“不同音”处理。"""
    if a == b:
        return True
    table = _load_char_pinyin()
    pa, pb = table.get(a), table.get(b)
    return bool(pa and pb and (pa & pb))


def _same_or_near_sound(a: str, b: str) -> bool:
    """判断两个字符是否同音或近音（homophone_fix.json 的 near 音节邻表）。"""
    if a == b:
        return True
    table, near = _load_pinyin_tables()
    pa, pb = table.get(a), table.get(b)
    if not (pa and pb):
        return False
    if pa & pb:
        return True
    return any((pb & near.get(sa, ())) or (pa & near.get(sb, ())) for sa in pa for sb in pb)


def _homophone_only_edit(text: str, out: str) -> bool:
    """通用不变量：润色输出只允许「标点修正 + 原位同音替换」。

    正文逐字对齐后：不增字、不删字、不挪位；每处改字必须与原文同音
    （查包内 homophone_fix.json 字符拼音表）。该约束与说话人、语境、语意无关，
    从结构上杜绝“换词/调包/颠倒/凭空加词”这一整类失败。
    """
    orig = _body_chars(text)
    new = _body_chars(out)
    if not orig:
        return True
    if len(orig) != len(new):
        return False
    for a, b in zip(orig, new):
        if a != b and not _same_sound(a, b):
            return False
    return True



def _cross_clause_migration(orig_clauses, out_clauses) -> bool:
    """检测跨子句“换词调包”：A 句独有的词跑到 B 句、B 句独有的词跑到 A 句。

    真实案例：原句「我先切换了无信输入法，然后又切回了灵动输入法」被润色成
    「我先切换了灵动输入法，然后又切回了无信输入法」——两个词对调，字符本身没有
    “搬家”（各自被原地替换），_moved_chars 看不到，必须用子句独有 n-gram 的双向迁移来抓。
    两句共有的词（如共同的“输入法”后缀）不参与判定，避免误拦。
    """
    n = len(orig_clauses)
    for i in range(n):
        for j in range(i + 1, n):
            oi, oj = _shingles(orig_clauses[i]), _shingles(orig_clauses[j])
            ni, nj = _shingles(out_clauses[i]), _shingles(out_clauses[j])
            if ((oi - oj) & (nj - ni)) and ((oj - oi) & (ni - nj)):
                return True
    return False



def _order_preserved(text: str, out: str) -> bool:
    """防语序颠倒闸门（子句级）。

    旧的子句首词闸门只查逗号前后子句的先后，罩不住子句内部的词序颠倒
    （真实案例：会挡住拼音 -> 拼音会挡住）。这里逐子句做“移动字符检测”；
    子句切分数量不一致（模型动了标点结构）时，退化为整句字符子序列保真度兜底。
    返回 False 表示模型输出动了语序，调用方应整句放弃模型输出、回退原句。
    """
    orig_body = _body_chars(text)
    out_body = _body_chars(out)
    if not orig_body or not out_body:
        return True
    orig_clauses = [c for c in (_body_chars(x) for x in re.split(r"[，,、。？！；\s]+", text)) if c]
    out_clauses = [c for c in (_body_chars(x) for x in re.split(r"[，,、。？！；\s]+", out)) if c]
    if len(orig_clauses) != len(out_clauses):
        keep = sum(b.size for b in difflib.SequenceMatcher(
            None, orig_body, out_body, autojunk=False).get_matching_blocks())
        return keep / len(orig_body) >= 0.7
    for oc, nc in zip(orig_clauses, out_clauses):
        if _moved_chars(oc, nc):
            return False
    if _cross_clause_migration(orig_clauses, out_clauses):
        return False
    return True



def llm_thinking_polish(text: str, context_category: str = "default", screen_context: str = "",
                        allow_shorten: bool = False) -> str:
    """
    使用本地千问思维模型 (Qwen2.5-0.5B-Instruct) 结合当前屏幕上下文进行同音字智能纠错与标点顺滑。
    包含严格防幻觉护栏：如果模型输出偏离原意或变成对话回答，立即丢弃并回退至规则精修结果。
    """
    if not text or len(text) < 6:
        return text
    if _QWEN_LLM is None:
        return text

    prompt_tone = APP_CONTEXT_PROFILES.get(context_category, {}).get(
        "prompt_tone", "只做两件事：1.纠正同音错别字；2.修正标点符号。"
    )
    system_content = (
        f"{prompt_tone}\n"
        "严格红线：\n"
        "1. 严禁改变语句先后顺序，绝不可颠倒前后次序！\n"
        "2. 严禁扩写或回答任何提问，只输出纠错后的原句正文！\n"
        "3. 前文语境只用来判断同音错字，不得凭空替换成语境里出现过、但原句没有对应读音的词。"
    )

    clean_screen_ctx = screen_context.strip()[-100:] if screen_context else ""
    user_prompt = f"前文语境：{clean_screen_ctx}\n原句草稿：{text}\n修正：" if clean_screen_ctx else f"原句：{text}\n修正："

    with _QWEN_LOCK:
        try:
            resp = _QWEN_LLM.create_chat_completion(
                messages=[
                    {
                        "role": "system",
                        "content": system_content,
                    },
                    {"role": "user", "content": user_prompt},
                ],
                temperature=0.02,
                max_tokens=len(text) + 16,
                stop=["\n", "原句：", "解释：", "前文："],
            )
            out = resp["choices"][0]["message"]["content"].strip()
            out = re.sub(r"^(?:修正[：:]?|修改后[：:]?)", "", out).strip()
            out = out.strip('"\'“”‘’')

            # 防幻觉安全护栏：长度变化不得超过 40%，且不能包含 AI 客服套话
            bad_tokens = ["好的", "没问题", "请问", "为您", "我是", "可以帮", "意思"]
            if not out or abs(len(out) - len(text)) > max(5, int(len(text) * 0.4)):
                return text
            if any(bt in out and bt not in text for bt in bad_tokens):
                return text

            # 宁多勿少：只有用户显式选择“文档/搜索”改写场景才允许润色变短（改写授权）；
            # 普通输入与自动识别同类场景一律保字——正文变短或相邻重复段变少都回退。
            # 比较的是重复结构而不是原字形，带带→戴戴 这类等长纠错仍放行。
            if not allow_shorten:
                original_body = ''.join(c for c in text if c.isalnum())
                output_body = ''.join(c for c in out if c.isalnum())
                if len(output_body) < len(original_body):
                    return text
                if _repeat_run_count(output_body) < _repeat_run_count(original_body):
                    return text

            # 通用硬校验（与语境无关的结构不变量）：只允许「标点修正 + 原位同音替换」。
            # 不增字、不删字、不挪位、不同音一律拒绝——从机制上杜绝换词/调包/颠倒/凭空加词。
            if not _homophone_only_edit(text, out):
                return text

            # 防语序颠倒闸门（新增）：逐子句“移动字符检测”，罩住子句内部的词序颠倒
            # （真实案例：会挡住拼音 -> 拼音会挡住）。动了语序就整句回退原句。
            if not _order_preserved(text, out):
                return text

            # 防语序颠倒检测：检查逗号切分的句子首词在输出中的先后次序
            orig_clauses = [c.strip() for c in re.split(r"[，,、。？！；\s]+", text) if len(c.strip()) >= 3]
            if len(orig_clauses) >= 2:
                last_pos = -1
                for clause in orig_clauses[:4]:
                    anchor = clause[:2]
                    pos = out.find(anchor)
                    if pos != -1:
                        if pos < last_pos:
                            # 发现子句顺序被模型倒装颠倒，立刻放弃模型输出，回退到原句！
                            return text
                        last_pos = pos

            return out
        except Exception:
            return text


def distill_sentence(sentence: str) -> str:
    """对单句进行深度精炼：去修饰性虚词、提取主谓宾骨干"""
    s = sentence.strip()
    s = re.sub(r"^[，,、\s。？！]+", "", s)
    s = re.sub(r"^(?:并且|而且|另外|同时|那么|也就是说|所以说|简而言之|总的来说|综合来看)[，,]?", "", s)
    s = re.sub(r"^(?:我觉得|我认为|我想|我希望|我们需要|我们必须|我们要|大家看一下)[，,]?", "", s)
    s = re.sub(r"[，,、\s。？！]+$", "", s)
    return s.strip()


def extract_bullets(text: str) -> List[str]:
    """高智能要点归纳总结算法"""
    if not text:
        return []

    raw_sentences = [s.strip() for s in re.split(r"[。？！；，\n]", text) if len(s.strip()) >= 4]
    if not raw_sentences:
        return [text] if text else []

    ACTION_KEYWORDS = [
        "部署", "实现", "封装", "测试", "完成", "解决", "优化", "调整",
        "增加", "改用", "运行", "去除", "归纳", "开发", "升级", "修改", "制作",
    ]
    DECISION_KEYWORDS = [
        "必须", "建议", "确认", "决定", "采用", "优先", "核心", "关键", "主要", "重点", "问题",
    ]

    distilled_items = []
    seen = set()

    for idx, raw_s in enumerate(raw_sentences):
        distilled = distill_sentence(raw_s)
        if len(distilled) < 4 or distilled in seen:
            continue
        seen.add(distilled)

        score = 0
        if any(kw in distilled for kw in ACTION_KEYWORDS):
            score += 2
        if any(kw in distilled for kw in DECISION_KEYWORDS):
            score += 2
        if 8 <= len(distilled) <= 35:
            score += 1

        distilled_items.append((idx, score, distilled))

    if not distilled_items:
        return [f"1. {raw_sentences[0]}。"]

    # 1. 优先筛选核心要点
    distilled_items.sort(key=lambda x: x[1], reverse=True)
    selected = distilled_items[:5]
    # 2. 关键：严格按用户讲话的原始时间顺序 (idx) 排序，杜绝前后颠倒！
    selected.sort(key=lambda x: x[0])

    return [f"{i}. {item[2]}。" for i, item in enumerate(selected, 1)]


def refine_pipeline(raw_text: str, use_llm: bool = False) -> Dict[str, Any]:
    """主流水线：输入原始 ASR 文字，输出微信输入法式精修与高质量要点总结"""
    cleaned = clean_disfluency(raw_text, add_end_punct=True, is_final=True)
    if use_llm and cleaned:
        cleaned = llm_thinking_polish(cleaned)
    bullets = extract_bullets(cleaned)

    removed_chars = max(0, len(raw_text) - len(cleaned))
    ratio = (removed_chars / len(raw_text) * 100) if len(raw_text) > 0 else 0

    return {
        "raw": raw_text,
        "polished": cleaned,
        "bullets": bullets,
        "stats": {
            "raw_len": len(raw_text),
            "polished_len": len(cleaned),
            "removed_chars": removed_chars,
            "compression_rate": f"{ratio:.1f}%",
        },
    }
