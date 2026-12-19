#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""隔离验证：真实千问 0.5B 是否复现词序颠倒，新闸门是否拦得住。
只读加载模型（mmap），不影响正在运行的输入法。"""

import os
import sys

os.environ["LINGDONG_RES_DIR"] = "/Library/Input Methods/LingdongInputMethod.app/Contents/Resources"
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import text_refiner

print("[1/3] 加载千问 0.5B（约 10-30 秒）...", flush=True)
ok = text_refiner.init_qwen_engine()
print("    引擎加载:", "成功" if ok else "失败", flush=True)
if not ok:
    sys.exit(2)

# 与 llm_thinking_polish 相同的提示词，直接拿原始模型输出
sentences = [
    "就例如上一句话，我说会挡住拼音，但生成的时候变成了拼音会挡住",
    "我说会挡住拼音，你看看是不是挡住了",
    "候选条会挡住拼音草稿",
]

print("[2/3] 原始模型输出（不带新闸门）:", flush=True)
for s in sentences:
    prompt_tone = "只做两件事：1.纠正同音错别字；2.修正标点符号。"
    system_content = (
        f"{prompt_tone}\n"
        "严格红线：\n"
        "1. 严禁改变语句先后顺序，绝不可颠倒前后次序！\n"
        "2. 严禁扩写或回答任何提问，只输出纠错后的原句正文！\n"
        "3. 前文语境只用来判断同音错字，不得凭空替换成语境里出现过、但原句没有对应读音的词。"
    )
    with text_refiner._QWEN_LOCK:
        resp = text_refiner._QWEN_LLM.create_chat_completion(
            messages=[{"role": "system", "content": system_content},
                      {"role": "user", "content": f"原句：{s}\n修正："}],
            temperature=0.02, max_tokens=len(s) + 16,
            stop=["\n", "原句：", "解释：", "前文："],
        )
    raw = resp["choices"][0]["message"]["content"].strip()
    print(f"    原句: {s}\n    模型: {raw}\n    词序闸门: {'拦截✅' if not text_refiner._order_preserved(s, raw) else '放行'}\n", flush=True)

print("[3/3] 带新闸门的最终输出（应与原句一致或为合法纠错）:", flush=True)
for s in sentences:
    out = text_refiner.llm_thinking_polish(s, context_category="default")
    mark = "回退原句(正确)" if out == s else "模型输出"
    print(f"    原句: {s}\n    定稿: {out}   [{mark}]\n", flush=True)
