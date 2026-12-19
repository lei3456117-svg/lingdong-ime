#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
红测：润色防词序颠倒闸门
背景：真实案例 —— 老板说「会挡住拼音」，千问 0.5B 润色输出「拼音会挡住」，
     现有子句顺序闸门只查逗号前后的子句首词，罩不住子句内部词序颠倒。
验收：llm_thinking_polish 在模型输出打乱词序时，必须整句放弃模型输出、回退原句。
"""

import sys

sys.path.insert(0, ".")

import text_refiner
from text_refiner import llm_thinking_polish


class FakeLLM:
    """伪造千问模型：固定返回，用于验证 llm_thinking_polish 的护栏行为。"""

    def __init__(self, output: str):
        self.output = output
        self.calls = 0

    def create_chat_completion(self, messages, **kw):
        self.calls += 1
        return {"choices": [{"message": {"content": self.output}}]}


def run_case(name, text, model_output, expected):
    fake = FakeLLM(model_output)
    text_refiner._QWEN_LLM = fake
    text_refiner._QWEN_LOCK  # 确认锁存在
    got = llm_thinking_polish(text, context_category="default")
    ok = got == expected
    print(f"{'PASS' if ok else 'FAIL'}  {name}")
    if not ok:
        print(f"      原句: {text}")
        print(f"      模型: {model_output}")
        print(f"      期望: {expected}")
        print(f"      实际: {got}")
    return ok


results = []

# 1. 真实案例：子句内部词序颠倒（会挡住拼音 -> 拼音会挡住）必须回退原句
results.append(run_case(
    "真实案例-子句内词序颠倒",
    "就例如上一句话，我说会挡住拼音，但生成的时候变成了拼音会挡住",
    "就例如上一句话，我说拼音会挡住，但生成的时候变成了拼音会挡住",
    "就例如上一句话，我说会挡住拼音，但生成的时候变成了拼音会挡住",
))

# 2. 短句整体颠倒也必须拦
results.append(run_case(
    "短句词序颠倒",
    "今天开会讨论候选框挡字",
    "候选框挡字讨论今天开会",
    "今天开会讨论候选框挡字",
))

# 3. 合法纠错：同音字替换必须放行
results.append(run_case(
    "合法-同音字纠错",
    "今天开会在带带的东西",
    "今天开会在戴戴的东西",
    "今天开会在戴戴的东西",
))

# 4. 期望行为记录：模型润色不允许变短（保字规则），去语气词由规则引擎负责
results.append(run_case(
    "合法但变短-保字规则回退（现有行为）",
    "嗯我觉得吧这个应该可以",
    "我觉得这个应该可以",
    "嗯我觉得吧这个应该可以",
))

# 4b. 真实第二例：识别错听 + 语境驱动的跨子句换词（无信/微信 ↔ 灵动 调包）
results.append(run_case(
    "真实案例2-跨子句换词调包",
    "我先切换了无信输入法，然后又切回了灵动输入法",
    "我先切换了灵动输入法，然后又切回了无信输入法。",
    "我先切换了无信输入法，然后又切回了灵动输入法",
))

# 5. 合法：标点修正必须放行
results.append(run_case(
    "合法-标点修正",
    "你好。今天天气怎么样",
    "你好！今天天气怎么样？",
    "你好！今天天气怎么样？",
))

# 6. 模型原样返回：保持模型输出
results.append(run_case(
    "合法-无改动",
    "就例如上一句话，我说会挡住拼音",
    "就例如上一句话，我说会挡住拼音",
    "就例如上一句话，我说会挡住拼音",
))

# 7. 通用不变量：非同位异音替换必须拒绝（北京→南京，读音不同）
results.append(run_case(
    "非同位异音替换-拒绝",
    "我明天去北京开会",
    "我明天去南京开会",
    "我明天去北京开会",
))

# 8. 通用不变量：原位同音替换放行（在→再）
results.append(run_case(
    "原位同音替换-在再",
    "这个在说一遍",
    "这个再说一遍",
    "这个再说一遍",
))

# 9. 通用不变量：原位同音替换放行（的→得）
results.append(run_case(
    "原位同音替换-的得",
    "跑的快才是好",
    "跑得快才是好",
    "跑得快才是好",
))

print()
if all(results):
    print("全部通过（GREEN）")
    sys.exit(0)
else:
    print(f"{results.count(False)} 项失败（RED）")
    sys.exit(1)
