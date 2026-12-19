#!/usr/bin/env python3
"""从词条派生缺失的单字条目（Rime 词库补全）。

结构不变量：凡在受信任词库中出现过的汉字，都必须有单字条目。
单字的读音由包含它的词条注音逐字对齐得到；权重取一个「低频但真实存在」的固定档，
让它排在常用字之后、并且不改变常用字之间的次序。

用法：
  python3 derive_single_chars.py --rime-data <rime-data目录> --out <输出.dict.yaml> \
      [--weight 200000] [--table lingdong_cn_dicts/8105.dict.yaml] \
      <词库1> [<词库2> ...]

词库路径可写成相对 --rime-data 的路径。
"""
import argparse
import collections
import os
import re
import sys

HAN = re.compile(r'^[\u4e00-\u9fff]+$')
READ = re.compile(r'^[a-z]+(?: [a-z]+)*$')

DEFAULT_WEIGHT = 200000
DEFAULT_TABLE = 'lingdong_cn_dicts/8105.dict.yaml'
DEFAULT_WORDS = [
    'lingdong_cn_dicts/base.dict.yaml',
    'lingdong_cn_dicts/ext.dict.yaml',
]


def _entries(path):
    """按 Rime 字典格式产出 (表头行, 已进入正文?, 行)。"""
    in_body = False
    with open(path, encoding='utf-8') as f:
        for raw in f:
            line = raw.rstrip('\n')
            if line.startswith('...'):
                in_body = True
                continue
            yield in_body, line


def read_single_chars(path):
    chars = set()
    for in_body, line in _entries(path):
        if not in_body or not line or line[0] == '#':
            continue
        p = line.split('\t')
        if len(p[0]) == 1 and HAN.match(p[0]):
            chars.add(p[0])
    return chars


def read_words(path):
    """yield (词, [音节], 权重) —— 只保留汉字与注音能逐字对齐的条目。"""
    for in_body, line in _entries(path):
        if not in_body or not line or line[0] == '#':
            continue
        parts = line.split('\t')
        if len(parts) < 2:
            continue
        word, reading = parts[0], parts[1]
        if not HAN.match(word) or not READ.match(reading):
            continue
        syls = reading.split()
        if len(syls) != len(word):
            continue
        weight = 0
        if len(parts) > 2 and parts[2].isdigit():
            weight = int(parts[2])
        yield word, syls, weight


def derive(rime_data, table, words):
    table_chars = read_single_chars(os.path.join(rime_data, table))
    readings = collections.OrderedDict()   # 字 -> set(音节)
    evidence = {}                          # 字 -> 最强证据词
    existing_single = set()                # 词库里已经有的单字条目，不再重复派生
    parsed = []
    for rel in words:
        for word, syls, weight in read_words(os.path.join(rime_data, rel)):
            parsed.append((word, syls, weight))
            if len(word) == 1:
                existing_single.add(word)
    for word, syls, weight in parsed:
        for ch, sy in zip(word, syls):
            if ch in table_chars or ch in existing_single:
                continue
            readings.setdefault(ch, set()).add(sy)
            best = evidence.get(ch)
            if best is None or weight > best[0]:
                evidence[ch] = (weight, word)
    return table_chars, readings, evidence


def render(readings, weight):
    lines = [
        '# Rime dictionary',
        '# encoding: utf-8',
        '#',
        '# 自动生成，勿手改。',
        '# 来源：受信任词库中出现过、但字表里没有的汉字；读音取自词条注音逐字对齐。',
        '# 生成器：tools/derive_single_chars.py',
        '---',
        'name: derived_single',
        'version: "1"',
        '...',
        '',
    ]
    for ch in readings:
        for sy in sorted(readings[ch]):
            lines.append('%s\t%s\t%d' % (ch, sy, weight))
    return '\n'.join(lines) + '\n'


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument('--rime-data', required=True)
    ap.add_argument('--out', required=True)
    ap.add_argument('--weight', type=int, default=DEFAULT_WEIGHT)
    ap.add_argument('--table', default=DEFAULT_TABLE)
    ap.add_argument('words', nargs='*', default=None)
    args = ap.parse_args(argv)

    words = args.words or DEFAULT_WORDS
    table_chars, readings, evidence = derive(args.rime_data, args.table, words)
    text = render(readings, args.weight)
    with open(args.out, 'w', encoding='utf-8') as f:
        f.write(text)

    print('table chars: %d' % len(table_chars))
    print('derived chars: %d' % len(readings))
    print('derived entries: %d' % sum(len(v) for v in readings.values()))
    print('weight: %d' % args.weight)
    for ch in ('祎', '喆', '镕', '堃', '珺', '玥'):
        if ch in readings:
            print('  %s -> %s  (evidence: %s)' % (ch, ', '.join(sorted(readings[ch])), evidence[ch][1]))
    return 0


if __name__ == '__main__':
    sys.exit(main())
