#!/usr/bin/env python3
"""P0-5 解码线程异常隔离与草稿恢复 —— 离线行为单测。"""
import ast
import pathlib
import sys
import threading
import numpy as np

ROOT = pathlib.Path(__file__).resolve().parents[1]
SRC = ROOT / "source-python" / "app_native_d.py"


def _load_methods(*names, extra_globals=None):
    tree = ast.parse(SRC.read_text(encoding="utf-8"))
    picked = []
    for node in tree.body:
        if isinstance(node, ast.ClassDef) and node.name == "ASRDesktopEngine":
            for sub in node.body:
                if isinstance(sub, ast.FunctionDef) and sub.name in names:
                    picked.append(sub)
    assert len(picked) == len(names), f"missing methods: {set(names) - {n.name for n in picked}}"
    mod = ast.Module(body=picked, type_ignores=[])
    ast.fix_missing_locations(mod)
    ns = {"np": np}
    if extra_globals:
        ns.update(extra_globals)
    exec(compile(mod, str(SRC), "exec"), ns)
    return {name: ns[name] for name in names}


class FakeIME:
    def __init__(self):
        self.cancelled = 0
    def cancel(self):
        self.cancelled += 1


class FakeCapsule:
    def __init__(self):
        self.hidden = 0
    def hide_immediately(self):
        self.hidden += 1


class FakeVP:
    def __init__(self):
        self.finished = 0
    def finish_segment(self):
        self.finished += 1


class FakeEngine:
    def __init__(self, session_id=5):
        self.lock = threading.Lock()
        self.typing_lock = threading.RLock()
        self._history_lock = threading.Lock()
        self.current_session_id = session_id
        self.is_recording = True
        self.latest_energy = 0.5
        self._is_secure_session = False
        self._session_cancelled = False
        self._has_uncommitted_marked_text = True
        self._current_marked_draft = "流式下划线草稿"
        self.typed_in_seg = ""
        self._draft_cursor = None
        self._recovery_texts = []
        self._stream_recovery_blocked = False
        self._seg_frozen_by_cmd_a = False
        self._confirm_delete_dialog_open = False
        self._voiceprint_session = None
        self._decoder_failed_session = None
        self.noise_isolation = False
        self.whisper_boost = False
        self.current_acoustic_profile = {
            "vad_min_amp": 0.001,
            "vad_min_rms": 0.0001,
            "noise_isolation_enabled": False,
        }
        self.ime_client = FakeIME()
        self.capsule_bar = FakeCapsule()
        self.history_updates = 0
        self.js_calls = []
        self.menubar_resets = 0
        self.fail_on_context = False

    def _update_history_menu(self):
        self.history_updates += 1

    def safe_eval_js(self, expr, session=None):
        self.js_calls.append((expr, session))

    def _reset_menubar_icon(self):
        self.menubar_resets += 1

    def _transcribe_with_sensevoice(self, audio, streaming_hint=""):
        return "测试定稿文本"

    def get_current_context(self):
        if self.fail_on_context:
            raise RuntimeError("simulated context boom")
        return "general"


def test_preserve_unfinalized_draft_recovers_marked_draft_and_cancels():
    methods = _load_methods("_preserve_unfinalized_draft")
    eng = FakeEngine(session_id=5)
    saved = methods["_preserve_unfinalized_draft"](eng, session_id=5, reason="rejected_draft")
    assert saved is True
    assert eng._recovery_texts == ["流式下划线草稿"], eng._recovery_texts
    assert eng.ime_client.cancelled == 1, "未定稿流式下划线必须取消"
    assert eng._has_uncommitted_marked_text is False
    assert eng._current_marked_draft == ""
    assert eng.history_updates == 1
    assert eng.capsule_bar.hidden == 1


def test_finalize_exception_isolated_preserves_draft_and_next_segment_survives():
    def _boom_clean(*args, **kwargs):
        raise ValueError("simulated rule cleanup failure")

    methods = _load_methods(
        "_preserve_unfinalized_draft",
        "_finalize_speech_segment",
        extra_globals={
            "clean_disfluency": _boom_clean,
            "_diag_text": lambda *a, **k: None,
            "re": __import__("re"),
        },
    )
    eng = FakeEngine(session_id=5)
    vp = FakeVP()
    eng._voiceprint_session = vp
    eng._preserve_unfinalized_draft = lambda *a, **k: methods["_preserve_unfinalized_draft"](eng, *a, **k)

    # 制造一段非静音音频进入 _finalize_speech_segment（跳过 voiceprint 分支：先设为 None 测 clean_disfluency 异常）
    eng._voiceprint_session = None
    audio = np.full(4000, 0.05, dtype=np.float32)

    # 不应抛出异常
    methods["_finalize_speech_segment"](eng, audio, fallback="流式备选词", is_session_end=False, session_id=5)
    assert eng._recovery_texts == ["流式下划线草稿"], f"异常时应恢复可见草稿: {eng._recovery_texts}"
    assert eng.ime_client.cancelled == 1, "异常时必须撤销未定稿下划线"
    assert eng._current_marked_draft == ""
    assert any("异常" in js for js, _ in eng.js_calls), f"应向用户提示异常: {eng.js_calls}"

    # 下一句定稿仍可继续执行（无异常残留导致永久冻结）
    eng._current_marked_draft = "第二句草稿"
    eng._has_uncommitted_marked_text = True
    methods["_finalize_speech_segment"](eng, audio, fallback="第二句备选", is_session_end=True, session_id=5)
    assert eng._recovery_texts[0] == "第二句草稿" and eng.ime_client.cancelled == 2


def test_decoder_worker_fatal_error_sets_explicit_failed_state():
    methods = _load_methods("_preserve_unfinalized_draft", "_decoder_worker")
    eng = FakeEngine(session_id=9)
    eng._preserve_unfinalized_draft = lambda *a, **k: methods["_preserve_unfinalized_draft"](eng, *a, **k)

    def _boom_body(sid):
        raise RuntimeError("simulated fatal decoder crash")

    eng._decoder_worker_body = _boom_body
    methods["_decoder_worker"](eng, 9)

    assert eng._decoder_failed_session == 9
    assert eng.is_recording is False, "致命异常必须退出录音态而不是静默丢音频"
    assert eng._recovery_texts == ["流式下划线草稿"]
    assert eng.ime_client.cancelled == 1
    assert eng.menubar_resets == 1
    assert any("setRecordingState(false)" in js for js, _ in eng.js_calls)


if __name__ == "__main__":
    test_preserve_unfinalized_draft_recovers_marked_draft_and_cancels()
    test_finalize_exception_isolated_preserves_draft_and_next_segment_survives()
    test_decoder_worker_fatal_error_sets_explicit_failed_state()
    print("P0_DECODER_ISOLATION_OK 全部 3 项通过")
