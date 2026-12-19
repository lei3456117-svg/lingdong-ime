"""同音替换逻辑回归：候选生成 + 替换范围 + 守卫条件。"""
import json
import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "source-python"))
import homophone_fix as hf  # noqa: E402

fails = []


def check(label, ok, detail=""):
    print(("PASS  " if ok else "FAIL  ") + label + (("  " + detail) if detail else ""))
    if not ok:
        fails.append(label)


def u16(s):
    return len(s.encode("utf-16-le")) // 2


c = hf.candidates("写")
check("「写」的候选含「洗」", "洗" in c, str(c))
check("候选不超过 21 个且无重复", len(c) <= 21 and len(set(c)) == len(c), f"{len(c)}")

c2 = hf.candidates("洗")
check("「洗」的候选含「写」", "写" in c2, str(c2))

p = hf.plan_fix("写")
check("单词替换：标签与替换长度", p and p["labels"][0] in c and p["replace_len"] == 1, str(p and p["replace_len"]))
check("单词替换：整句拼装", p and all(it.startswith(lbl) for it, lbl in zip(p["items"], p["labels"])), str(p and p["items"][:2]))

p2 = hf.plan_fix("他写。")
check("带标点：替换范围含句尾标点", p2 and p2["replace_len"] == u16("写。"), str(p2 and p2["replace_len"]))
check("带标点：前缀保留", p2 and p2["items"][0] == "他" + p2["labels"][0] + "。", str(p2 and p2["items"][0]))

check("纯英文不处理", hf.plan_fix("hello") is None)
check("空串不处理", hf.plan_fix("") is None)
check("标点结尾仍能定位汉字", hf.plan_fix("写完，") is not None)

# 人工改正 → 双字规则
r = hf.bigram_rules("我去写衣服", "我去洗衣服")
check("单字改法拆成双字规则", r == {"写衣": "洗衣"} or r == {"去写": "去洗", "写衣": "洗衣"}, str(r))
check("多字差异不产双字规则", hf.bigram_rules("写衣服", "洗裤子") == {})
check("长度不同不产规则", hf.bigram_rules("写衣服", "洗衣服了") == {})
check("相同文本不产规则", hf.bigram_rules("洗衣服", "洗衣服") == {})

table = hf.load_table()
check("词表结构完整", set(table) == {"chars", "syl", "near"} and len(table["syl"]) > 300)
check("表内只含汉字", all(len(k) == 1 and hf.CJK.match(k) for k in list(table["chars"])[:500]))

print(f"\n{'HOMOPHONE_OK' if not fails else 'HOMOPHONE_FAIL'}  (失败 {len(fails)} 项)")
sys.exit(1 if fails else 0)
