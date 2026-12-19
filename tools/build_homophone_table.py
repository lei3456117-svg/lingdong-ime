"""从随包 Rime 词库生成同音/近音替换表（构建期一次性，运行期只读 JSON）。

输入：rime-data/lingdong_cn_dicts/8105.dict.yaml（简体字 + 权重）、luna_pinyin.dict.yaml（读音）
输出：daemon/homophone_fix.json  {"chars":{字:[读音]}, "syl":{读音:{字:权重}}, "near":{读音:[近音]}}
"""
import collections
import json
import re
import sys
from pathlib import Path

RIME = Path(sys.argv[1])
OUT = Path(sys.argv[2])


def rows(name):
    body = False
    for line in (RIME / name).read_text(errors="replace").splitlines():
        if line.strip() == "...":
            body = True
            continue
        if not body or not line or line.startswith("#"):
            continue
        parts = line.split("\t")
        if len(parts) >= 2 and len(parts[0]) == 1 and "\u4e00" <= parts[0] <= "\u9fff":
            yield parts


syl = collections.defaultdict(dict)
chars = collections.defaultdict(set)
for p in rows("lingdong_cn_dicts/8105.dict.yaml"):
    try:
        w = float(p[2])
    except (IndexError, ValueError):
        w = 0.0
    for s in p[1].split(","):
        s = s.strip()
        if s and re.fullmatch(r"[a-z]+", s):
            syl[s][p[0]] = max(syl[s].get(p[0], 0.0), w)
            chars[p[0]].add(s)
for p in rows("luna_pinyin.dict.yaml"):
    for s in p[1].split(","):
        s = s.strip()
        if s and re.fullmatch(r"[a-z]+", s) and s in syl:
            chars[p[0]].add(s)


def split_initial(s):
    for n in (2, 1):
        if s[:n] in ("zh", "ch", "sh"):
            return s[:n], s[n:]
    return s[:1], s[1:]


def dist(a, b):
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i]
        for j, cb in enumerate(b, 1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (ca != cb)))
        prev = cur
    return prev[-1]


near = {}
for s in syl:
    i0, f0 = split_initial(s)
    near[s] = [t for t in syl if t != s and split_initial(t)[0] == i0 and dist(f0, split_initial(t)[1]) <= 1]

table = {
    "chars": {c: sorted(v) for c, v in chars.items()},
    "syl": {s: {c: round(w) for c, w in v.items()} for s, v in syl.items()},
    "near": near,
}
OUT.parent.mkdir(parents=True, exist_ok=True)
OUT.write_text(json.dumps(table, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
print(f"chars={len(table['chars'])} syl={len(syl)} bytes={OUT.stat().st_size}")
print("洗", table["chars"].get("洗"), "写", table["chars"].get("写"))
