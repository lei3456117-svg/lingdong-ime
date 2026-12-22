#!/usr/bin/env python3
"""退格自学习与词库入库护栏 —— 行为回归测试。

覆盖类问题（不针对单一例子打补丁）：
1. record_learned_correction：
   - 拦截纯中文词被替换成未上屏小写拼音碎片段（如 '输入' -> 'li', '压缩这个图片' -> 'wui', '输入法' -> '输li'）
   - 拦截仅偶然共用1个常见字的长短语整句替换（如 '我要再确认一下' -> '不需要了', '你好呀' -> '你走开'）
   - 放行真实同音/近音汉字纠错（'写衣服'->'洗衣服', '写澡'->'洗澡', '杜取'->'读取', '事实'->'实时'）
     与规范中译英转写（'派森'->'Python', '麦克'->'Mac'）
2. extract_backspace_correction：
   - 前方已有文段时按 clean_orig 前缀锚定到文末附近，不再用 index-0 全句错位
   - 删空重打不同长句/切框残留/含未上屏小写拼音后缀时拒绝提取
   - 短词整词重打且退格数匹配时正常提取
3. _rebuild_compiled_dict：
   - 即便历史用户词库里残留了「纯中文 -> 纯小写短拼音」，运行期也会跳过，不污染 '灵动输入法'
4. app_native_d._schedule_learning_analyzer：
   - 接线检查：使用 extract_backspace_correction 并校对 bundle_id 与 focus_anchor
"""
import json
import os
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "source-python"))

import text_refiner  # noqa: E402


def _with_temp_dict(fn):
    old_dict = text_refiner.DICT_FILE
    old_cache = text_refiner._CACHED_DICT
    old_mtime = text_refiner._CACHED_DICT_MTIME
    old_check = text_refiner._LAST_DICT_CHECK
    with tempfile.TemporaryDirectory(prefix="ld-learn-") as td:
        dpath = os.path.join(td, "custom_dict.json")
        with open(dpath, "w", encoding="utf-8") as f:
            json.dump({"homophones": {}}, f, ensure_ascii=False)
        text_refiner.DICT_FILE = dpath
        text_refiner._CACHED_DICT = {}
        text_refiner._CACHED_DICT_MTIME = 0.0
        text_refiner._LAST_DICT_CHECK = 0.0
        try:
            fn(dpath)
        finally:
            text_refiner.DICT_FILE = old_dict
            text_refiner._CACHED_DICT = old_cache
            text_refiner._CACHED_DICT_MTIME = old_mtime
            text_refiner._LAST_DICT_CHECK = old_check
            text_refiner._rebuild_compiled_dict(old_cache if old_cache else {})


def test_record_rejects_pinyin_fragments_and_unrelated_phrases():
    def run(dpath):
        bad_pairs = [
            ("输入", "li"),
            ("压缩这个图片", "wui"),
            ("输入法", "输li"),
            ("我要再确认一下", "不需要了"),
            ("你好呀", "你走开"),
            ("我好累啊", "我想睡觉"),
            ("张三", "李四"),
            ("你好", "ni hao"),
            ("好", "很好"),
            ("件夹", "件"),
            ("问题", "问"),
            ("试一下", "一下"),
            ("饭了", "晚饭了"),
            ("明天开会", "昨天开会"),
            ("一个测试", "两个测试"),
            ("打开文件", "打开文档"),
            ("读立", "读取"),
        ]
        for w, c in bad_pairs:
            ok = text_refiner.record_learned_correction(w, c)
            assert ok is False, f"污染/错配词对居然放行了: {w!r} -> {c!r}"
        saved = json.load(open(dpath, encoding="utf-8")).get("homophones", {})
        assert saved == {}, f"不应写入任何垃圾词条: {saved}"

    _with_temp_dict(run)


def test_record_accepts_legitimate_homophones_and_tech_terms():
    def run(dpath):
        good_pairs = [
            ("写衣服", "洗衣服"),
            ("写澡", "洗澡"),
            ("杜取", "读取"),
            ("事实", "实时"),
            ("派森", "Python"),
            ("麦克", "Mac"),
        ]
        for w, c in good_pairs:
            ok = text_refiner.record_learned_correction(w, c)
            assert ok is True, f"合法纠错被误拦了: {w!r} -> {c!r}"
        saved = json.load(open(dpath, encoding="utf-8")).get("homophones", {})
        for w, c in good_pairs:
            assert saved.get(w) == c, saved

    _with_temp_dict(run)


def test_extract_backspace_correction_alignment_and_guards():
    fn = text_refiner.extract_backspace_correction
    # 1. 前方已有文字：应在末尾锚定到 clean_orig 前缀，绝不把前面的 '你好，' 吃进 new_tail
    assert fn("我想写衣服", "你好，我想洗衣服", n_deleted=3) == ("写衣服", "洗衣服")
    # 2. 退格数太少（只按 1 下，不可能是 7 字整句被替换）
    assert fn("我要再确认一下", "不需要了", n_deleted=1) is None
    # 3. 退格数够但盒子另有长前文、无共同锚点 -> 不允许盲目取全句
    assert fn("我要再确认一下", "前面无关的一段话不需要了", n_deleted=7) is None
    # 4. 还在打未上屏的小写拼音 -> 拒绝提取
    assert fn("输入法", "输li", n_deleted=2) is None
    assert fn("输入法", "这里输入法刚改成li", n_deleted=2) is None
    assert fn("压缩这个图片", "wui", n_deleted=6) is None
    # 5. 组合态标记开启 -> 拒绝提取
    assert fn("我想写衣服", "我想洗衣服", n_deleted=3, has_active_marked=True) is None
    # 6. 空框短词整词替换且退格数匹配 -> 允许提取
    assert fn("杜取", "读取", n_deleted=2) == ("杜取", "读取")


def test_compiled_dict_ignores_legacy_pinyin_pollution():
    def run(dpath):
        with open(dpath, "w", encoding="utf-8") as f:
            json.dump({"homophones": {"输入": "li", "写澡": "洗澡"}}, f, ensure_ascii=False)
        text_refiner._CACHED_DICT = {}
        text_refiner._CACHED_DICT_MTIME = 0.0
        text_refiner._LAST_DICT_CHECK = 0.0
        text_refiner.load_custom_dict()
        out = text_refiner.clean_disfluency("我在测试灵动输入法，顺便写澡。", is_final=True)
        assert "输入法" in out and "li" not in out, f"残留拼音污染仍生效: {out!r}"
        assert "洗澡" in out, f"合法用户规则失效: {out!r}"

    _with_temp_dict(run)


def test_app_native_d_learning_analyzer_wired():
    py_path = os.path.join(ROOT, "source-python", "app_native_d.py")
    src = open(py_path, encoding="utf-8").read()
    body = src.split("def _schedule_learning_analyzer")[1].split("def undo_last_sentence")[0]
    assert "extract_backspace_correction(" in body, "_schedule_learning_analyzer 必须使用 extract_backspace_correction"
    assert "last_committed_bundle" in body, "必须校对提交时的前台应用，切应用后不许学"
    assert "is_focus_anchor_matched" in body, "必须校对焦点锚点，切输入框后不许学"
    assert "with self.typing_lock:" in body, "必须加锁快照并在未切句时复位计数"
    assert "anchor is not None" in body, "缺焦点锚点时必须 fail-closed 不学"
    assert "not commit_bundle" not in body, "缺 bundle 时不得放行" 


if __name__ == "__main__":
    tests = [v for k, v in list(globals().items()) if k.startswith("test_")]
    failed = 0
    for fn in tests:
        try:
            fn()
            print(f"OK {fn.__name__}")
        except Exception as e:
            failed += 1
            print(f"RED {fn.__name__}: {e}")
    if failed:
        raise SystemExit(1)
    print(f"SELF_LEARNING_GUARD_OK {len(tests)}")
