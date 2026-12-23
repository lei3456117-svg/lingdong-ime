"""Build ld_dict.bin (v2) from 灵动's pinyin data —— 带音节切分。

v1 的致命问题：只存整串拼音（"nihao"），匹配靠 nrm.startswith(code)。
              于是打 nihao 只能命中"完整拼音以 nihao 开头"的词，
              词典里只有 3 个；再打一个字母候选数直接归零。
v2：额外存音节序列（"ni hao"），DLL 端按音节匹配，
    "nihaom" → ni/hao/m(末音节部分) 也能命中"你好吗"。

Usage:
  python tools/build_dict.py <dict.yaml> <essay.txt> <out.bin> <pkgs_dir>
"""
import os
import struct
import sys

MAGIC = b"LDPY"
VERSION = 2
MAX_PHRASES = 120000


def main():
    if len(sys.argv) != 5:
        raise SystemExit("usage: build_dict.py <dict.yaml> <essay.txt> <out.bin> <pkgs_dir>")
    dict_path, essay_path, out_path, pkgs_dir = sys.argv[1:]

    sys.path.insert(0, pkgs_dir)
    import pinyin_engine as pe  # noqa: E402

    # 只要读音表，不跑整份 _build（省一次 15MB 词库的重复解析）
    readings = pe.Pinyin.__new__(pe.Pinyin)._readings(dict_path)
    if not readings:
        raise SystemExit("dict.yaml 里没读到任何读音")

    merged = {}

    def put(word, syllables, weight):
        if not word or not syllables or not pe._gb(word):
            return
        if len(word) != len(syllables):
            return
        if not all(s.isascii() and s.isalpha() for s in syllables):
            return
        flat = pe.norm("".join(syllables))
        initials = "".join(s[0] for s in syllables)
        key = (word, flat, initials)
        if weight > merged.get(key, (-1.0, ""))[0]:
            merged[key] = (weight, " ".join(syllables))

    for char, (syllable, weight) in readings.items():
        put(char, [syllable], weight or 1.0)

    with open(essay_path, encoding="utf-8") as handle:
        for line in handle:
            parts = line.rstrip("\n").split("\t")
            if len(parts) < 2:
                continue
            word, weight = parts[0], pe._weight(parts[1])
            if weight <= 0 or not 1 <= len(word) <= 8:
                continue
            syllables = pe._given_syllables(word, parts[2]) if len(parts) > 2 else None
            if syllables is None:
                syllables = []
                for char in word:
                    reading = readings.get(char)
                    if reading is None:
                        syllables = None
                        break
                    syllables.append(reading[0])
            if syllables:
                put(word, syllables, weight)

    entries = [(w, flat, merged[(w, flat, ini)][1], ini, merged[(w, flat, ini)][0])
               for (w, flat, ini) in merged]
    # DLL 在每个 TSF 进程里都加载，体积要克制。
    # 但只按权重截断会把长词全挤掉 —— 长词权重天然低于常用短词，
    # 结果就是打 5 个以上字母时只剩 0~1 个候选。
    # 所以分层：单字全留 / 双字取前 45k / 三字及以上取前 75k。
    singles = [e for e in entries if len(e[0]) == 1]
    two = sorted((e for e in entries if len(e[0]) == 2), key=lambda e: -e[4])[:45000]
    longw = sorted((e for e in entries if len(e[0]) >= 3), key=lambda e: -e[4])[:75000]
    entries = singles + two + longw
    entries.sort(key=lambda e: (e[1], e[0]))

    tmp = out_path + ".tmp"
    with open(tmp, "wb") as f:
        f.write(MAGIC)
        f.write(struct.pack("<II", VERSION, len(entries)))
        for word, flat, sylls, ini, weight in entries:
            w = word.encode("utf-16-le")
            fl = flat.encode("ascii", "replace")
            sy = sylls.encode("ascii", "replace")
            it = ini.encode("ascii", "replace")
            f.write(struct.pack("<H", len(w) // 2))
            f.write(w)
            for blob in (fl, sy, it):
                f.write(struct.pack("<B", len(blob)))
                f.write(blob)
            f.write(struct.pack("<d", weight))
    os.replace(tmp, out_path)
    print(f"wrote {out_path}: {len(entries)} entries, {os.path.getsize(out_path)} bytes")


if __name__ == "__main__":
    main()
