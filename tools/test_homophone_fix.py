#!/usr/bin/env python3
"""同音护栏回归：直接测 text_refiner 现在真正在用的函数。"""
import json
import pathlib
import re
import sys

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "source-python"))
import text_refiner as tr  # noqa: E402

fails = []
CJK = re.compile(r"[\u4e00-\u9fff]")


def check(label, ok, detail=""):
    print(("PASS  " if ok else "FAIL  ") + label + (("  " + detail) if detail else ""))
    if not ok:
        fails.append(label)


tr._CHAR_PINYIN = None
tr._NEAR_PINYIN = None
table, near = tr._load_pinyin_tables()
check("拼音表已加载", len(table) > 300 and len(near) > 100, f"chars={len(table)} near={len(near)}")
check("表内只含汉字", all(len(k) == 1 and CJK.match(k) for k in list(table)[:500]))

check("「书」与「输」同音", tr._same_sound("书", "输"))
check("「测」与「策」同音", tr._same_sound("测", "策"))
check("「写」与「洗」不同音", not tr._same_sound("写", "洗"))
check("「写」与「洗」是近音", tr._same_or_near_sound("写", "洗"))
check("「写」与「猫」不是近音", not tr._same_or_near_sound("写", "猫"))
check("「有」与「也」不同音", not tr._same_sound("有", "也"))

check("同音替换+标点修正可接受", tr._homophone_only_edit("测试一下", "策试一下。"))
check("非同音改字拒绝", not tr._homophone_only_edit("我也没有", "我有没有"))
check("增字拒绝", not tr._homophone_only_edit("你好", "你好啊"))
check("语序对调拒绝", not tr._homophone_only_edit("会挡住拼音", "拼音会挡住"))
check("纯英文不当同音正文", tr._homophone_only_edit("hello", "hello"))
check("空串不处理", tr._homophone_only_edit("", ""))

raw = json.loads((ROOT / "source-python" / "homophone_fix.json").read_text(encoding="utf-8"))
check("词表结构完整", set(raw) >= {"chars", "syl", "near"} and len(raw["syl"]) > 300)

print(f"\n{'HOMOPHONE_OK' if not fails else 'HOMOPHONE_FAIL'}  (失败 {len(fails)} 项)")
sys.exit(1 if fails else 0)
