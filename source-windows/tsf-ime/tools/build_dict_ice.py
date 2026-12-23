"""Build ld_dict.bin from 雾凇拼音（rime-ice）词库 —— 与 Mac 版同源。

Mac 版词库构成：8105 字表 + base 54万 + ext 34万 + tencent 98万 ≈ 187 万条。
Windows 这边原来只有 luna_pinyin（54万，截到12万），长词覆盖率差一大截。

用法:
  python tools/build_dict_ice.py <out.bin> <dict_dir> [max_entries]
"""
import os
import struct
import sys

MAGIC = b"LDPY"
VERSION = 2

# 来源优先级：curated 词库排在腾讯词库前面
SOURCE_BOOST = {
    "8105.dict.yaml": 3_000_000.0,
    "base.dict.yaml": 1_000_000.0,
    "ext.dict.yaml": 200_000.0,
    "tencent.dict.yaml": 0.0,
}


def is_gb2312(word):
    try:
        word.encode("gb2312")
        return True
    except UnicodeEncodeError:
        return False


def norm_flat(syllables):
    s = "".join(syllables).lower()
    for a, b in (("zh", "z"), ("ch", "c"), ("sh", "s")):
        s = s.replace(a, b)
    for a, b in (("iang", "ian"), ("uang", "uan"), ("ang", "an"),
                 ("eng", "en"), ("ing", "in")):
        s = s.replace(a, b)
    return s


def parse_dict(path, char_readings, boost):
    """返回 [(word, [syllables], weight)]。"""
    out = []
    started = False
    with open(path, encoding="utf-8", errors="replace") as f:
        for line in f:
            if not started:
                if line.strip() == "...":
                    started = True
                continue
            if not line or line.startswith("#"):
                continue
            parts = line.rstrip("\n").split("\t")
            if len(parts) < 2:
                continue
            word = parts[0].strip()
            if not word or not (1 <= len(word) <= 8) or not is_gb2312(word):
                continue

            syllables = None
            weight = 0.0
            col1 = parts[1].strip()

            def is_pinyin_col(text):
                toks = text.split()
                return bool(toks) and all(t.isascii() and t.isalpha() for t in toks)

            if len(parts) >= 3 and is_pinyin_col(col1):
                # 词 <tab> pin yin <tab> weight
                syllables = col1.split()
                try:
                    weight = float(parts[2].strip().rstrip("%"))
                except ValueError:
                    weight = 0.0
            elif is_pinyin_col(col1) and len(word) == len(col1.split()):
                # 没有权重列
                syllables = col1.split()
            else:
                # 只有权重列（腾讯词库），拼音靠字音表推导
                try:
                    weight = float(col1.rstrip("%"))
                except ValueError:
                    continue


            if syllables is None:
                syllables = [char_readings.get(ch, "") for ch in word]
                if any(not s for s in syllables):
                    continue
            if len(syllables) != len(word):
                continue
            if not all(s.isascii() and s.isalpha() for s in syllables):
                continue
            out.append((word, syllables, weight + boost))
    return out


def main():
    if len(sys.argv) < 3:
        raise SystemExit("usage: build_dict_ice.py <out.bin> <dict_dir> [max_entries]")
    out_path, dict_dir = sys.argv[1], sys.argv[2]
    max_entries = int(sys.argv[3]) if len(sys.argv) > 3 else 0

    files = [f for f in ("8105.dict.yaml", "base.dict.yaml", "ext.dict.yaml", "tencent.dict.yaml")
             if os.path.exists(os.path.join(dict_dir, f))]
    if not files:
        raise SystemExit(f"{dict_dir} 里没找到 rime-ice 词库")

    # 先建字音表（8105 与 base 的单字读音最可靠）
    char_readings = {}
    for name in ("8105.dict.yaml", "base.dict.yaml", "ext.dict.yaml"):
        p = os.path.join(dict_dir, name)
        if not os.path.exists(p):
            continue
        started = False
        with open(p, encoding="utf-8", errors="replace") as f:
            for line in f:
                if not started:
                    if line.strip() == "...":
                        started = True
                    continue
                parts = line.rstrip("\n").split("\t")
                if len(parts) < 3 or len(parts[0]) != 1:
                    continue
                syl = parts[1].strip()
                if not (syl.isascii() and syl.isalpha()):
                    continue
                try:
                    w = float(parts[2].strip().rstrip("%"))
                except ValueError:
                    w = 0.0
                if w > char_readings.get(parts[0], (0.0,))[0]:
                    char_readings[parts[0]] = (w, syl)

    merged = {}
    for name in files:
        entries = parse_dict(os.path.join(dict_dir, name), 
                             {k: v[1] for k, v in char_readings.items()},
                             SOURCE_BOOST.get(name, 0.0))
        for word, syllables, weight in entries:
            flat = norm_flat(syllables)
            key = (word, flat)
            if weight > merged.get(key, (-1e18, ""))[0]:
                merged[key] = (weight, " ".join(syllables))
        print(f"  {name}: {len(entries)} 条")

    rows = [(w, flat, merged[(w, flat)][1], merged[(w, flat)][0]) for (w, flat) in merged]
    print(f"合并去重后 {len(rows)} 条")

    if max_entries and len(rows) > max_entries:
        singles = [r for r in rows if len(r[0]) == 1]
        rest = sorted((r for r in rows if len(r[0]) > 1), key=lambda r: -r[3])[:max_entries - len(singles)]
        rows = singles + rest
        print(f"截断到 {len(rows)} 条")

    rows.sort(key=lambda r: (r[1], r[0]))

    # v3：把 26 个首字母的字节偏移写进文件头。
    # 这样 DLL 加载时只读 120 字节，不必扫全表（扫全表会把 90MB 全读进内存）。
    VERSION_V3 = 3
    header_size = 12 + 27 * 4

    blob = bytearray()
    bucket_off = [0] * 27
    last_letter = -1
    for i, (word, flat, sylls, weight) in enumerate(rows):
        letter = (flat[0].encode("ascii", "replace")[0] - 97) if flat and "a" <= flat[0] <= "z" else -1
        if letter != last_letter:
            if 0 <= letter <= 25:
                bucket_off[letter] = header_size + len(blob)
            last_letter = letter
        w = word.encode("utf-16-le")
        fl = flat.encode("ascii", "replace")
        sy = sylls.encode("ascii", "replace")
        ini = "".join(x[0] for x in sylls.split(" ")).encode("ascii", "replace")
        blob += struct.pack("<H", len(w) // 2) + w
        for b in (fl, sy, ini):
            blob += struct.pack("<B", len(b)) + b
        blob += struct.pack("<d", weight)

    total = header_size + len(blob)
    nxt = total
    for i in range(25, -1, -1):
        if bucket_off[i] == 0:
            bucket_off[i] = nxt
        else:
            nxt = bucket_off[i]
    bucket_off[26] = total

    tmp = out_path + ".tmp"
    with open(tmp, "wb") as f:
        f.write(MAGIC)
        f.write(struct.pack("<II", VERSION_V3, len(rows)))
        f.write(struct.pack("<27I", *bucket_off))
        f.write(blob)
    os.replace(tmp, out_path)
    print(f"wrote {out_path}: {len(rows)} entries, {os.path.getsize(out_path)} bytes (v3, 头部含分桶)")


if __name__ == "__main__":
    main()
