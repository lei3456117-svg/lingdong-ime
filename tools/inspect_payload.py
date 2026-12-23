#!/usr/bin/env python3
"""从已打包的加密 daemon .so 里反解出载荷，并判定它是不是某份源码编译出来的。

用法（必须 python3.12）：
    python3.12 inspect_payload.py <daemon.so> [候选源码目录 ...]

原理：构建器用确定性 keystream XOR（无随机数、key 固定），
所以逆向 = 同一条 keystream 再 XOR 一次；载荷是 zlib(marshal(items))。
先按 zlib 魔数定位载荷起点，再解密解压反序列化，最后把每个模块的 code object
与候选源码 compile(optimize=2) 逐字段比对。

退出码：0 = 至少一个候选完全一致；1 = 都不一致；2 = 没能在 .so 里定位到载荷。
"""
import hashlib
import marshal
import sys
import types
import zlib

KEY = hashlib.sha256(b"LingdongIME-v2.3.4-Commercial-Core-Guard").digest()
BLOCK = 8


def keystream(length: int) -> bytes:
    state = int.from_bytes(KEY[:8], "little") ^ 0x9E3779B97F4A7C15
    salt = int.from_bytes(KEY[8:16], "little") | 1
    out = bytearray(length)
    block = 0
    for i in range(length):
        if i % BLOCK == 0:
            state = (state + 0x9E3779B97F4A7C15 + salt) & 0xFFFFFFFFFFFFFFFF
            z = state
            z = ((z ^ (z >> 30)) * 0xBF58476D1CE4E5B9) & 0xFFFFFFFFFFFFFFFF
            z = ((z ^ (z >> 27)) * 0x94D049BB133111EB) & 0xFFFFFFFFFFFFFFFF
            block = z ^ (z >> 31)
        out[i] = (block >> ((i % BLOCK) * 8)) & 0xFF
    return bytes(out)


def find_payload(blob: bytes):
    ks = keystream(BLOCK)
    for off in range(len(blob) - 2):
        if (blob[off] ^ ks[0]) != 0x78:
            continue
        if (blob[off + 1] ^ ks[1]) not in (0x01, 0x5E, 0x9C, 0xDA):
            continue
        # 试解密 + 解压：长度上限取剩余字节数
        tail = blob[off:]
        dec = bytes(b ^ k for b, k in zip(tail, keystream(len(tail))))
        try:
            raw = zlib.decompress(dec)
        except zlib.error:
            continue
        try:
            items = marshal.loads(raw)
        except Exception:
            continue
        if isinstance(items, list) and items and isinstance(items[0], tuple) and len(items[0]) == 4:
            return off, items
    return None, None


ATTRS = ['co_argcount', 'co_posonlyargcount', 'co_kwonlyargcount', 'co_nlocals',
         'co_stacksize', 'co_flags', 'co_code', 'co_names', 'co_varnames',
         'co_name', 'co_qualname', 'co_firstlineno', 'co_linetable',
         'co_exceptiontable', 'co_freevars', 'co_cellvars']


def same(a: types.CodeType, b: types.CodeType) -> bool:
    if not all(getattr(a, k) == getattr(b, k) for k in ATTRS):
        return False
    if len(a.co_consts) != len(b.co_consts):
        return False
    for x, y in zip(a.co_consts, b.co_consts):
        if isinstance(x, types.CodeType):
            if not isinstance(y, types.CodeType) or not same(x, y):
                return False
        elif x != y:
            return False
    return True


def main() -> int:
    so_path = sys.argv[1]
    candidates = sys.argv[2:]
    blob = open(so_path, "rb").read()
    off, items = find_payload(blob)
    if items is None:
        print(f"没在 {so_path} 里定位到载荷（{len(blob)} B）")
        return 2

    print(f"载荷定位：offset={off}，模块 {len(items)} 个，密文约 {len(blob)-off} B")
    for name, rel, is_pkg, _code in items:
        print(f"  - {name}{'（包）' if is_pkg else ''}  ← {rel}")

    if not candidates:
        return 0

    import os
    matched_any = False
    for cand in candidates:
        ok, detail = True, []
        for name, rel, is_pkg, code_bytes in items:
            path = os.path.join(cand, rel)
            if not os.path.exists(path):
                ok = False
                detail.append(f"{rel}: 候选里没有这个文件")
                break
            with open(path, encoding="utf-8") as f:
                src = f.read()
            if not same(marshal.loads(code_bytes), compile(src, rel, "exec", optimize=2)):
                ok = False
                detail.append(f"{rel}: code object 不一致")
        if ok:
            matched_any = True
        print(f"{'MATCH  ' if ok else 'DIFF   '}{cand}")
        for d in detail[:3]:
            print(f"         {d}")
    return 0 if matched_any else 1


if __name__ == "__main__":
    sys.exit(main())
