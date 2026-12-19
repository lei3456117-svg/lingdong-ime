#!/usr/bin/env python3
"""内置词库（Resources/custom_dict.json）回归：结构 + 本轮补入的同音错词 + 打包脚本携带。"""
import json
import os
import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parents[1]
DICT = ROOT / "source-python" / "custom_dict.json"

failures = []


def check(label, ok, detail=""):
    print(("PASS  " if ok else "FAIL  ") + label + (("  " + detail) if detail else ""))
    if not ok:
        failures.append(label)


def apply_zh_homophones(text, homophones):
    # 与 text_refiner.clean_disfluency 同规则：键按长度降序，逐条子串替换
    for wrong, right in sorted(homophones.items(), key=lambda kv: len(kv[0]), reverse=True):
        if wrong and not any(c.isascii() and c.isalpha() for c in wrong):
            text = text.replace(wrong, right)
    return text


d = json.loads(DICT.read_text(encoding="utf-8"))
check("词库文件可解析且含三节", set(d) >= {"homophones", "technical_terms", "phrase_replacements"})

homo = d.get("homophones", {})
expected = {
    "书入法": "输入法",
    "误扇": "误删",
}
for k, v in expected.items():
    check(f"homophones 含「{k}」→「{v}」", homo.get(k) == v, repr(homo.get(k)))

samples = [
    ("顶部书入法菜单还是没有", "顶部输入法菜单还是没有"),
    ("你之前误扇过一个英特尔的底座", "你之前误删过一个英特尔的底座"),
]
for src, want in samples:
    got = apply_zh_homophones(src, homo)
    check(f"替换生效: {src} -> {want}", got == want, got)

pkg = (ROOT / "tools" / "package_dmg.sh").read_text(encoding="utf-8")
check("package_dmg.sh 会把 custom_dict.json 拷进包", "source-python/custom_dict.json" in pkg)
bstub = (ROOT / "source-swift" / "build.sh").read_text(encoding="utf-8")
check("build.sh 也会拷 custom_dict.json", "source-python/custom_dict.json" in bstub)

if failures:
    print("\nBUNDLED_DICT_FAIL")
    sys.exit(1)
print("\nBUNDLED_DICT_OK")
sys.exit(0)
