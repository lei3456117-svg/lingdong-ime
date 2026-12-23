#!/usr/bin/env python3
"""计算灵动输入法源码与打包资源指纹，防止复用过期 stage。"""
import hashlib
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def compute_source_stamp(root: str = ROOT) -> str:
    h = hashlib.sha256()
    targets = [
        ("dir", "source-swift", {"build", ".DS_Store"}),
        ("dir", "source-python", {"__pycache__", ".DS_Store"}),
        ("file", "LICENSE", set()),
        ("file", "THIRD_PARTY_NOTICES.md", set()),
    ]
    entries = []
    for kind, rel, skip_names in targets:
        full = os.path.join(root, rel)
        if kind == "file":
            if os.path.isfile(full):
                entries.append((rel, full))
            else:
                entries.append((f"MISSING:{rel}", None))
        else:
            for cur, dirs, files in os.walk(full):
                dirs[:] = sorted(d for d in dirs if d not in skip_names)
                for fn in sorted(files):
                    if fn in skip_names or fn.endswith((".pyc", ".pyo")):
                        continue
                    fp = os.path.join(cur, fn)
                    entries.append((os.path.relpath(fp, root), fp))
    entries.sort(key=lambda x: x[0])
    for rel_path, fp in entries:
        h.update(rel_path.encode("utf-8"))
        h.update(b"\0")
        if fp is not None:
            with open(fp, "rb") as f:
                while True:
                    chunk = f.read(65536)
                    if not chunk:
                        break
                    h.update(chunk)
        h.update(b"\0")
    return h.hexdigest()


if __name__ == "__main__":
    target_root = sys.argv[1] if len(sys.argv) > 1 else ROOT
    print(compute_source_stamp(target_root))
