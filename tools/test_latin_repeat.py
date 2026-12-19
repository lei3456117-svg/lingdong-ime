#!/usr/bin/env python3
"""中文通道把英文单词中间的字母连着多写一遍时，只用英文通道换掉这一小段。

不按词补。book / Google 这种本来就有双写的词，英文通道写对了就不动。
字母被听成别的字母、少了字母，也不靠这条规则猜。
"""
import os
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "source-python"))

# 导入 text_refiner 会按资源目录合并用户词库。测试指到空目录，不碰真实词库。
_iso = tempfile.mkdtemp(prefix="ld-latin-repeat-")
os.makedirs(os.path.join(_iso, "models"))
os.environ["LINGDONG_RES_DIR"] = _iso

from text_refiner import correct_adjacent_latin_repeats


def test_appaac_becomes_apac_and_chinese_stays():
    zh = "还会再调到 APPAAC 这个规则里面"
    en = "还会再调到 APAC 这个规则里面"
    assert correct_adjacent_latin_repeats(zh, en) == "还会再调到 APAC 这个规则里面"


def test_en_channel_without_chinese_still_fixes_the_latin_span():
    zh = "还会再调到 APPAAC 这个规则里面"
    en = "APAC"
    assert correct_adjacent_latin_repeats(zh, en) == "还会再调到 APAC 这个规则里面"


def test_gitthub_and_githhub_take_en_spelling():
    assert correct_adjacent_latin_repeats("看 gitthub", "看 GitHub") == "看 GitHub"
    assert correct_adjacent_latin_repeats("看 githhub", "看 GitHub") == "看 GitHub"


def test_codeex_takes_en_spelling():
    assert correct_adjacent_latin_repeats("用 codeex 改", "用 Codex 改") == "用 Codex 改"


def test_two_words_in_one_sentence():
    zh = "用 gitthub 和 codeex"
    en = "用 GitHub 和 Codex"
    assert correct_adjacent_latin_repeats(zh, en) == "用 GitHub 和 Codex"


def test_legitimate_doubles_stay_when_en_matches():
    assert correct_adjacent_latin_repeats("读 book 和 Google", "读 book 和 Google") == "读 book 和 Google"
    assert correct_adjacent_latin_repeats("bookkeeper", "bookkeeper") == "bookkeeper"


def test_extra_adjacent_repeat_on_a_real_double_uses_en():
    assert correct_adjacent_latin_repeats("Gooogle", "Google") == "Google"


def test_different_letter_is_not_guessed():
    assert correct_adjacent_latin_repeats("调到 AXPAC 规则", "调到 APAC 规则") == "调到 AXPAC 规则"
    assert correct_adjacent_latin_repeats("用 codeux", "用 Codex") == "用 codeux"


def test_shorter_zh_is_not_expanded():
    assert correct_adjacent_latin_repeats("调到 APA 规则", "调到 APAC 规则") == "调到 APA 规则"


def test_single_letter_en_token_cannot_eat_a_word():
    assert correct_adjacent_latin_repeats("AA", "A") == "AA"
    assert correct_adjacent_latin_repeats("看 APPLE", "a APPLE") == "看 APPLE"


def test_each_en_spelling_is_used_once():
    # 顺序不一致时按拼写对上，同一个英文结果不能用两次
    assert correct_adjacent_latin_repeats("code codeex", "Codex code") == "code Codex"
    assert correct_adjacent_latin_repeats("APPAAC APPAAC", "APAC") == "APAC APPAAC"


def test_exact_spelling_wins_over_a_shorter_en_token():
    assert correct_adjacent_latin_repeats("Google", "Gogle Google") == "Google"


def test_en_agreement_on_the_duplicate_keeps_it():
    assert correct_adjacent_latin_repeats("APPAAC", "APPAAC") == "APPAAC"


def test_empty_inputs_return_zh():
    assert correct_adjacent_latin_repeats("", "APAC") == ""
    assert correct_adjacent_latin_repeats("APPAAC", "") == "APPAAC"
    assert correct_adjacent_latin_repeats(None, "APAC") is None


def test_same_en_token_is_not_reused():
    assert correct_adjacent_latin_repeats("APPAAC APPAAC", "APAC") == "APAC APPAAC"


def test_transcribe_asks_en_channel_then_applies_the_rule():
    app = os.path.join(ROOT, "source-python", "app_native_d.py")
    src = open(app, encoding="utf-8").read()
    start = src.index("def _transcribe_with_sensevoice")
    end = src.index("def start_recording", start)
    body = src[start:end]
    assert "recognizer_en" in body
    assert "correct_adjacent_latin_repeats(" in body


if __name__ == "__main__":
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for fn in tests:
        fn()
        print("ok", fn.__name__)
    print(f"LATIN_REPEAT_OK {len(tests)}")
