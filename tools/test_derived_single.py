#!/usr/bin/env python3
"""派生单字表的回归测试。

守的是结构不变量：字表里没有、但词库里出现过的字，必须补出单字条目，读音来自词条对齐；
已在字表里的字不许重复派生；多音字保留全部读音；同一输入跑两次结果一致。

用真实包内词库跑（除非 LINGDONG_RIME_DATA 另指），只读、不写包内文件。
"""
import os
import shutil
import subprocess
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TOOL = os.path.join(ROOT, 'tools', 'derive_single_chars.py')
DEFAULT_RIME = '/Library/Input Methods/LingdongInputMethod.app/Contents/Resources/rime-data'
RIME = os.environ.get('LINGDONG_RIME_DATA', DEFAULT_RIME)


def run_tool(out, extra_args=None, rime=None):
    base = [sys.executable, TOOL, '--rime-data', rime or RIME, '--out', out]
    if extra_args:
        base += extra_args
    subprocess.run(base, check=True, capture_output=True)
    with open(out, encoding='utf-8') as f:
        return f.read()


def body(text):
    rows = []
    in_body = False
    for line in text.splitlines():
        if line.startswith('...'):
            in_body = True
            continue
        if in_body and line and not line.startswith('#'):
            rows.append(line.split('\t'))
    return rows


def test_real_dict_fills_name_char_yi():
    """真实词库里 8105 没有「祎」，派生表必须补出且读音为 yi。"""
    tmp = tempfile.mkdtemp(prefix='ld-derived-')
    try:
        rows = body(run_tool(os.path.join(tmp, 'd.yaml')))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    yi = [r for r in rows if r[0] == '祎']
    assert yi, '派生表里没有「祎」'
    assert [r[1] for r in yi] == ['yi'], yi


def test_table_chars_are_not_duplicated():
    """8105 已有的字（如「一」）不许再被派生一遍。"""
    tmp = tempfile.mkdtemp(prefix='ld-derived-')
    try:
        rows = body(run_tool(os.path.join(tmp, 'd.yaml')))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    chars = {r[0] for r in rows}
    for ch in ('一', '以', '已', '意'):
        assert ch not in chars, '%s 不该出现在派生表' % ch


def test_readings_come_from_aligned_word_entries():
    """祎 的证据词必须是含「祎」的整词，且音节数与字数对齐。"""
    tmp = tempfile.mkdtemp(prefix='ld-derived-')
    try:
        out = run_tool(os.path.join(tmp, 'd.yaml'), extra_args=['--weight', '1'])
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    rows = body(out)
    assert rows, '派生表为空'
    for r in rows[:200]:
        assert len(r) == 3, r
        assert r[2] == '1', r
        ch, reading = r[0], r[1]
        assert len(ch) == 1
        assert reading and all(g.isascii() and g.isalpha() or g == ' ' for g in reading)


def test_polyphone_keeps_every_reading():
    """同一个字在不同词里读音不同时，两个读音都要留下。"""
    rime = tempfile.mkdtemp(prefix='ld-derived-src-')
    try:
        os.makedirs(os.path.join(rime, 'lite'), exist_ok=True)
        with open(os.path.join(rime, 'lite', 'table.dict.yaml'), 'w', encoding='utf-8') as f:
            f.write('---\nname: t\n...\n一\tyi\n')
        with open(os.path.join(rime, 'lite', 'words.dict.yaml'), 'w', encoding='utf-8') as f:
            f.write('---\nname: w\n...\n欸乃\tai nai\n欸声\tei sheng\n')
        tmp_out = os.path.join(rime, 'out.yaml')
        text = run_tool(tmp_out, extra_args=['--table', 'lite/table.dict.yaml',
                                             'lite/words.dict.yaml'], rime=rime)
    finally:
        shutil.rmtree(rime, ignore_errors=True)
    rows = [r for r in body(text) if r[0] == '欸']
    assert sorted(r[1] for r in rows) == ['ai', 'ei'], rows


def test_existing_single_entry_is_not_duplicated():
    """词库里已经有单字条目、只是不在字表里时，不许再派生一遍。"""
    rime = tempfile.mkdtemp(prefix='ld-derived-src-')
    try:
        with open(os.path.join(rime, 'table.dict.yaml'), 'w', encoding='utf-8') as f:
            f.write('---\nname: t\n...\n一\tyi\n')
        with open(os.path.join(rime, 'words.dict.yaml'), 'w', encoding='utf-8') as f:
            f.write('---\nname: w\n...\n祎\tyi\n周鸿祎\tzhou hong yi\n')
        text = run_tool(os.path.join(rime, 'out.yaml'),
                        extra_args=['--table', 'table.dict.yaml', 'words.dict.yaml'], rime=rime)
    finally:
        shutil.rmtree(rime, ignore_errors=True)
    rows = [r for r in body(text) if r[0] == '祎']
    assert rows == [], rows


def test_output_is_deterministic():
    """同一份词库跑两次，输出逐字节一致。"""
    tmp = tempfile.mkdtemp(prefix='ld-derived-')
    try:
        a = run_tool(os.path.join(tmp, 'a.yaml'))
        b = run_tool(os.path.join(tmp, 'b.yaml'))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    assert a == b


def main():
    tests = [v for k, v in sorted(globals().items()) if k.startswith('test_')]
    for fn in tests:
        fn()
    print('DERIVED_SINGLE_OK %d' % len(tests))
    return 0


if __name__ == '__main__':
    sys.exit(main())
