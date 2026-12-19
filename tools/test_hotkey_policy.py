#!/usr/bin/env python3
"""热键「松开」语义离线单测（不启动 daemon、不碰真机按键）。

直接从 source-python/app_native_d.py 里抽出 decide_hotkey_release 与两个窗口常量执行，
断言的就是将来打进 .so 的那段源码本身，不是复制品。

跑法：python3 tools/test_hotkey_policy.py
"""
import ast
import pathlib
import sys

REPO = pathlib.Path(__file__).resolve().parents[1]
SRC = REPO / "source-python" / "app_native_d.py"


def load_policy(path=SRC):
    text = path.read_text(encoding="utf-8")
    tree = ast.parse(text)
    wanted_consts = {"HOTKEY_HOLD_SECONDS", "HOTKEY_TAP_WINDOW"}
    wanted_funcs = {"decide_hotkey_release"}
    picked = []
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name in wanted_funcs:
            picked.append(node)
        elif isinstance(node, (ast.Assign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            if any(isinstance(t, ast.Name) and t.id in wanted_consts for t in targets):
                picked.append(node)
    missing = wanted_consts | wanted_funcs
    got = set()
    for n in picked:
        if isinstance(n, ast.FunctionDef):
            got.add(n.name)
        elif isinstance(n, ast.Assign):
            got.add(n.targets[0].id)
        else:
            got.add(n.target.id)
    assert missing <= got, f"源码里定位不到: {sorted(missing - got)}"
    mod = ast.Module(body=picked, type_ignores=[])
    ast.fix_missing_locations(mod)
    ns = {}
    exec(compile(mod, str(path), "exec"), ns)
    return ns


POLICY = load_policy()
decide = POLICY["decide_hotkey_release"]
HOLD = POLICY["HOTKEY_HOLD_SECONDS"]
WINDOW = POLICY["HOTKEY_TAP_WINDOW"]

CASES = [
    # 名称, kwargs, 期望
    ("长按 0.9s 松开 → 即按即停定稿",
     dict(press_duration=0.90), "hold_commit"),
    ("长按阈值边界 0.20s → 仍算长按",
     dict(press_duration=HOLD), "hold_commit"),
    ("0.199s 未到阈值且首击 → 挂起",
     dict(press_duration=HOLD - 0.001), "tap_wait"),
    ("check_hold 已确认（is_hold）即使时长短 → 定稿",
     dict(press_duration=0.05, is_hold=True), "hold_commit"),
    ("夹带其他键的组合快捷键 → 取消，优先级最高",
     dict(press_duration=0.90, other_key=True), "combo_cancel"),
    ("单击第一下（0.08s，未在录音）→ 挂起等第二击",
     dict(press_duration=0.08), "tap_wait"),
    ("双击第二击（间隔 0.20s 落在窗口内）→ 自由畅谈常开",
     dict(press_duration=0.08, tap_age=0.20, was_recording=True), "double_tap_on"),
    ("双击窗口边界 0.35s → 仍算双击",
     dict(press_duration=0.08, tap_age=WINDOW, was_recording=True), "double_tap_on"),
    ("间隔超过窗口 0.36s → 不算双击，按首击挂起",
     dict(press_duration=0.08, tap_age=WINDOW + 0.01), "tap_wait"),
    ("常开录音中单击（未在窗口内）→ 立刻停",
     dict(press_duration=0.08, was_recording=True), "free_talk_stop"),
    ("常开录音中长按松开 → 照样定稿收句",
     dict(press_duration=0.60, was_recording=True), "hold_commit"),
    ("上一次单击超时线程被拖延：不按“停止定稿”处理，按首击挂起",
     dict(press_duration=0.08, was_recording=True, unresolved_tap=True), "tap_wait"),
]


def main():
    failures = []
    for name, kwargs, expect in CASES:
        got = decide(**kwargs)
        ok = got == expect
        print(f"{'PASS' if ok else 'FAIL'}  {name}  → {got}（期望 {expect}）")
        if not ok:
            failures.append(name)
    print()
    if failures:
        print(f"HOTKEY_POLICY_FAIL 失败 {len(failures)} 项: {failures}")
        return 1
    print(f"HOTKEY_POLICY_OK 全部 {len(CASES)} 项通过（HOLD={HOLD}s, TAP_WINDOW={WINDOW}s）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
