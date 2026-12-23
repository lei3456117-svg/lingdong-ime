#!/usr/bin/env python3
"""校验 LingdongInputMethod.app 包体完整性、架构、加密 daemon 与全量文件清单一致性。"""
import argparse
import glob
import hashlib
import json
import os
import plistlib
import subprocess
import sys

REQUIRED_FILES = [
    "Contents/Info.plist",
    "Contents/MacOS/LingdongInputMethod",
    "Contents/Resources/bin/select_ime",
    "Contents/Resources/daemon/app_native_d.py",
    "Contents/Resources/daemon/homophone_fix.json",
    "Contents/Resources/custom_dict.json",
    "Contents/Resources/LICENSE",
    "Contents/Resources/THIRD_PARTY_NOTICES.md",
    "Contents/Resources/icon.icns",
    "Contents/Resources/AppIcon.icns",
    "Contents/Resources/menu_icon.pdf",
    "Contents/Resources/zh-Hans.lproj/InfoPlist.strings",
    "Contents/Resources/InfoPlist.strings",
    "Contents/Resources/python-isolated/bin/python3.12",
    "Contents/Resources/rime-data/luna_pinyin.dict.yaml",
    "Contents/Resources/rime-data/lingdong_cn_dicts/8105.dict.yaml",
    "Contents/Resources/models/silero_vad.onnx",
    "Contents/Resources/models/sense-voice-zh-en-ja-ko-yue/model.int8.onnx",
    "Contents/Resources/models/sense-voice-zh-en-ja-ko-yue/tokens.txt",
    "Contents/Resources/models/sherpa-onnx-streaming-zipformer-bilingual-zh-en-2023-02-20/tokens.txt",
    "Contents/Resources/models/sherpa-onnx-streaming-zipformer-bilingual-zh-en-2023-02-20/encoder-epoch-99-avg-1.int8.onnx",
    "Contents/Resources/models/sherpa-onnx-streaming-zipformer-bilingual-zh-en-2023-02-20/decoder-epoch-99-avg-1.onnx",
    "Contents/Resources/models/sherpa-onnx-streaming-zipformer-bilingual-zh-en-2023-02-20/joiner-epoch-99-avg-1.int8.onnx",
    "Contents/Resources/models/qwen/qwen2.5-0.5b-instruct-q4_k_m.gguf",
]


def _lipo_verify(path: str, arch: str):
    rc = subprocess.run(["/usr/bin/lipo", "-verify_arch", arch, path], capture_output=True)
    if rc.returncode != 0:
        raise AssertionError(f"架构校验失败 ({arch}): {path}")


def verify_app(app: str, arch: str, expected_ver: str = None, expected_stamp: str = None, check_codesign: bool = True):
    if not os.path.isdir(app):
        raise AssertionError(f".app 不存在: {app}")

    for rel in REQUIRED_FILES:
        fp = os.path.join(app, rel)
        if not os.path.exists(fp) or os.path.getsize(fp) == 0:
            raise AssertionError(f"缺少或空文件: {rel}")

    with open(os.path.join(app, "Contents/Info.plist"), "rb") as f:
        pl = plistlib.load(f)
    ver = str(pl.get("CFBundleShortVersionString") or "")
    if expected_ver and ver != expected_ver:
        raise AssertionError(f"版本号不一致: {ver} != {expected_ver}")

    shell_path = os.path.join(app, "Contents/Resources/daemon/app_native_d.py")
    if os.path.getsize(shell_path) != 187:
        raise AssertionError(f"引导壳字节数异常: {os.path.getsize(shell_path)} != 187")

    daemon_dir = os.path.join(app, "Contents/Resources/daemon")
    stray_py = []
    for cur, _dirs, files in os.walk(daemon_dir):
        for fn in files:
            if fn.endswith(".py"):
                rel_p = os.path.relpath(os.path.join(cur, fn), daemon_dir)
                if rel_p != "app_native_d.py":
                    stray_py.append(rel_p)
    if stray_py:
        raise AssertionError(f"daemon 目录残留明文 .py: {stray_py}")

    so_files = sorted(glob.glob(os.path.join(daemon_dir, "lingdong_runtime.*.so")))
    if len(so_files) != 1:
        raise AssertionError(f"daemon .so 数量异常: {so_files}")

    for bin_path in (
        os.path.join(app, "Contents/MacOS/LingdongInputMethod"),
        os.path.join(app, "Contents/Resources/bin/select_ime"),
        os.path.join(app, "Contents/Resources/python-isolated/bin/python3.12"),
        so_files[0],
    ):
        _lipo_verify(bin_path, arch)

    with open(os.path.join(app, "Contents/Resources/daemon/homophone_fix.json"), "r", encoding="utf-8") as f:
        hf = json.load(f)
    if not (isinstance(hf, dict) and {"chars", "syl", "near"} <= set(hf)):
        raise AssertionError("homophone_fix.json 结构不完整")

    with open(os.path.join(app, "Contents/Resources/custom_dict.json"), "r", encoding="utf-8") as f:
        cd = json.load(f)
    if not (isinstance(cd, dict) and {"homophones", "technical_terms", "phrase_replacements"} <= set(cd)):
        raise AssertionError("custom_dict.json 结构不完整")

    if expected_stamp:
        stamp_path = os.path.join(app, "Contents/Resources/.lingdong-source-stamp")
        if not os.path.isfile(stamp_path):
            raise AssertionError("stage 缺少源码指纹 .lingdong-source-stamp（请传 --rebuild 重建）")
        got_stamp = open(stamp_path, "r", encoding="utf-8").read().strip()
        if got_stamp != expected_stamp:
            raise AssertionError(f"源码已变更，stage 已过期 ({got_stamp[:12]} != {expected_stamp[:12]})，拒绝复用旧 stage")

    if check_codesign:
        cs = subprocess.run(["/usr/bin/codesign", "--verify", "--deep", "--strict", app], capture_output=True, text=True)
        if cs.returncode != 0:
            raise AssertionError(f"codesign 验签失败: {cs.stderr.strip()}")


def _bundle_manifest(app: str) -> dict:
    contents = os.path.join(app, "Contents")
    manifest = {}
    for cur, dirs, files in os.walk(contents, followlinks=False):
        dirs.sort()
        for name in sorted(dirs + files):
            full = os.path.join(cur, name)
            rel = os.path.relpath(full, app)
            if os.path.islink(full):
                manifest[rel] = ("L", os.readlink(full))
            elif os.path.isfile(full):
                h = hashlib.sha256()
                with open(full, "rb") as f:
                    while True:
                        chunk = f.read(65536)
                        if not chunk:
                            break
                        h.update(chunk)
                manifest[rel] = ("F", h.hexdigest())
    return manifest


def compare_apps(app_a: str, app_b: str) -> int:
    ma = _bundle_manifest(app_a)
    mb = _bundle_manifest(app_b)
    if ma != mb:
        only_a = sorted(set(ma) - set(mb))
        only_b = sorted(set(mb) - set(ma))
        diff = sorted(k for k in (set(ma) & set(mb)) if ma[k] != mb[k])
        if only_a:
            print(f"ERROR: 仅左侧存在 ({len(only_a)}): {only_a[:5]}", file=sys.stderr)
        if only_b:
            print(f"ERROR: 仅右侧存在 ({len(only_b)}): {only_b[:5]}", file=sys.stderr)
        if diff:
            print(f"ERROR: 内容/哈希不一致 ({len(diff)}): {diff[:5]}", file=sys.stderr)
        raise AssertionError("全量文件清单比对失败")
    return len(ma)


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)

    vp = sub.add_parser("verify")
    vp.add_argument("app")
    vp.add_argument("--arch", required=True)
    vp.add_argument("--version", default=None)
    vp.add_argument("--stamp", default=None)
    vp.add_argument("--skip-codesign", action="store_true")

    cp = sub.add_parser("compare")
    cp.add_argument("app_a")
    cp.add_argument("app_b")

    args = ap.parse_args()
    try:
        if args.cmd == "verify":
            verify_app(
                args.app,
                arch=args.arch,
                expected_ver=args.version,
                expected_stamp=args.stamp,
                check_codesign=not args.skip_codesign,
            )
            print(f"BUNDLE_VERIFY_OK {args.arch}")
        elif args.cmd == "compare":
            count = compare_apps(args.app_a, args.app_b)
            print(f"MANIFEST_COMPARE_OK files={count}")
    except AssertionError as e:
        print(f"VERIFY_ERROR: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
