#!/usr/bin/env python3
"""自定义快捷键离线单测：⌃/⌥/⌘/⇧ + 主键，以及纯修饰键组合（如 左⌘+左⌥）。

和 test_hotkey_policy.py 同一思路——从 source-python/app_native_d.py 里抽出真身函数执行，
断言的是将来打进 .so 的那段源码本身。

跑法：python3 tools/test_combo_hotkey.py
"""
import ast
import pathlib
import sys

REPO = pathlib.Path(__file__).resolve().parents[1]
SRC = REPO / "source-python" / "app_native_d.py"

CONSTS = {"COMBO_MOD_ORDER", "COMBO_MOD_SYMBOL", "COMBO_MOD_FLAG",
          "COMBO_MOD_KEYCODES", "KEY_SHORT_LABELS", "KEY_NAMES", "MOD_KEY_SHORT"}
FUNCS = {"combo_mod_for_keycode", "combo_mods_from_flags", "combo_label",
         "combo_flags_match", "mod_keycodes_label"}
METHODS = {"record_key_event", "_voice_modifier_keycodes", "_voice_modifier_needs_all"}


def load_source_bits(path=SRC):
    tree = ast.parse(path.read_text(encoding="utf-8"))
    picked, methods = [], {}
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name in FUNCS:
            picked.append(node)
        elif isinstance(node, (ast.Assign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            if any(isinstance(t, ast.Name) and t.id in CONSTS for t in targets):
                picked.append(node)
        elif isinstance(node, ast.ClassDef):
            for sub in node.body:
                if isinstance(sub, ast.FunctionDef) and sub.name in METHODS:
                    methods[sub.name] = sub
    got = {n.name for n in picked if isinstance(n, ast.FunctionDef)}
    assert FUNCS <= got, f"源码里定位不到: {sorted(FUNCS - got)}"
    missing = METHODS - set(methods)
    assert not missing, f"源码里定位不到方法: {sorted(missing)}"
    mod = ast.Module(body=picked, type_ignores=[])
    ast.fix_missing_locations(mod)
    ns = {}
    exec(compile(mod, str(path), "exec"), ns)
    fn_mod = ast.Module(body=list(methods.values()), type_ignores=[])
    ast.fix_missing_locations(fn_mod)
    exec(compile(fn_mod, str(path), "exec"), ns)
    return ns


NS = load_source_bits()
flags_match = NS["combo_flags_match"]
label = NS["combo_label"]
mods_from_flags = NS["combo_mods_from_flags"]
mod_for_kc = NS["combo_mod_for_keycode"]
mod_label = NS["mod_keycodes_label"]
record_key_event = NS["record_key_event"]
voice_keycodes = NS["_voice_modifier_keycodes"]
needs_all = NS["_voice_modifier_needs_all"]
FLAG = NS["COMBO_MOD_FLAG"]
KEY_NAMES = NS["KEY_NAMES"]

CTRL, OPT, CMD, SHIFT = FLAG["control"], FLAG["option"], FLAG["command"], FLAG["shift"]
J, E = 38, 14
LCMD, LCMD_R, LOPT, ROPT, LCTRL = 55, 54, 58, 61, 59


class Stub:
    """够这些方法跑的最小替身。"""

    def __init__(self, hotkey_voice="custom", mod_keycodes=None, keycode=None, is_modifier=True):
        self.recording_key_bind_mode = True
        self._rec_mods = set()
        self._rec_mod_kcs = []
        self._rec_last_mod_kc = None
        self._rec_saw_key = False
        self.finished = []
        self.hud = []
        self.hotkey_voice = hotkey_voice
        self.custom_voice_mod_keycodes = list(mod_keycodes or [])
        self.custom_voice_keycode = keycode
        self.custom_voice_is_modifier = is_modifier

    def safe_eval_js(self, expr):
        self.hud.append(expr)

    def finish_voice_key_recording(self, kc, is_mod, name, mods=None, mod_keycodes=None):
        self.finished.append({
            "kc": kc, "is_mod": is_mod, "name": name,
            "mods": list(mods or []), "mod_keycodes": list(mod_keycodes or []),
        })
        self.recording_key_bind_mode = False


def run_record(stub, kc, flags, is_key_down):
    return record_key_event(stub, kc, flags, is_key_down)


checks = []


def check(name, cond):
    checks.append((name, bool(cond)))
    if not cond:
        print(f"✗ {name}")


# 1. 显示名
check("⌃ + E 显示为 ⌃ E", label(["control"], E) == "⌃ E")
check("⌘+⇧+J 显示为 ⌘⇧ J", label(["command", "shift"], J) == "⌘⇧ J")
check("单键 J 没有前缀", label([], J) == "J")
check("左⌘+左⌥ 显示为 ⌘左 + ⌥左", mod_label([LCMD, LOPT]) == "⌘左 + ⌥左")
check("右⌘+左⌃ 显示为 ⌘右 + ⌃左", mod_label([LCMD_R, LCTRL]) == "⌘右 + ⌃左")

# 2. 匹配：必需修饰键都在、且没有多余的 ⌃/⌥/⌘
check("⌃J 配置，按 ⌃J → 命中", flags_match(CTRL, ["control"]))
check("⌃J 配置，按 J → 不命中", not flags_match(0, ["control"]))
check("⌃J 配置，按 ⌃⌥J → 不命中", not flags_match(CTRL | OPT, ["control"]))
check("⌃J 配置，按 ⌃⌘J → 不命中", not flags_match(CTRL | CMD, ["control"]))
check("⌃J 配置，按 ⌃⇧J → 命中（⇧ 不参与判定）", flags_match(CTRL | SHIFT, ["control"]))
check("⌥J 配置，按 ⌃J → 不命中", not flags_match(CTRL, ["option"]))
check("⌘⇧J 配置，按 ⌘⇧J → 命中", flags_match(CMD | SHIFT, ["command", "shift"]))
check("⌘⇧J 配置，只按 ⌘J → 不命中", not flags_match(CMD, ["command", "shift"]))
check("带设备位 0x18 仍命中", flags_match(CTRL | 0x18, ["control"]))

# 3. 修饰键→家族
check("keycode 61 是 option", mod_for_kc(ROPT) == "option")
check("keycode 55 是 command", mod_for_kc(LCMD) == "command")
check("字母 J 不是修饰键", mod_for_kc(J) is None)
check("control+command 顺序稳定", mods_from_flags(CTRL | CMD) == ["control", "command"])

# 4. 录制状态机：按住 ⌃ 再按 J → 绑成组合键
stub = Stub()
run_record(stub, LCTRL, CTRL, False)
check("按下 ⌃ 时还不定案", stub.finished == [] and stub._rec_mods == {"control"})
run_record(stub, J, CTRL, True)
check("⌃ + J 落成组合键",
      stub.finished == [{"kc": J, "is_mod": False, "name": "⌃ J",
                         "mods": ["control"], "mod_keycodes": []}])

# 5. 纯修饰键组合：左⌘ + 左⌥（老板实际用的就是这个）
stub = Stub()
run_record(stub, LCMD, CMD, False)
check("只按住左⌘ 不定案", stub.finished == [])
run_record(stub, LOPT, CMD | OPT, False)
check("再按住左⌥ 仍不定案", stub.finished == [])
run_record(stub, LCMD, OPT, False)          # 先松 ⌘
check("松开 ⌘ 但 ⌥ 还按着 → 不定案", stub.finished == [])
run_record(stub, LOPT, 0, False)            # 再松 ⌥
check("两键都松开 → 绑成 左⌘+左⌥",
      stub.finished == [{"kc": None, "is_mod": True, "name": "⌘左 + ⌥左",
                         "mods": ["command", "option"], "mod_keycodes": [LCMD, LOPT]}])

# 6. 只按一下修饰键就松开 → 仍可绑单个修饰键（旧用法不回归）
stub = Stub()
run_record(stub, ROPT, OPT, False)
run_record(stub, ROPT, 0, False)
check("单按右 Option 松开 → 绑纯修饰键",
      stub.finished == [{"kc": ROPT, "is_mod": True, "name": KEY_NAMES[ROPT],
                         "mods": [], "mod_keycodes": []}])

# 7. 先后按两个修饰键但中间全松开 → 只认第一个（第二次已退出录制）
stub = Stub()
run_record(stub, LOPT, OPT, False)
run_record(stub, LOPT, 0, False)
check("第一段已定案为单键", stub.finished and stub.finished[0]["kc"] == LOPT)
check("定案后退出录制", stub.recording_key_bind_mode is False)
check("定案后按键不再被消费", run_record(stub, LCMD, CMD, False) is False)

# 8. 绑定结果如何被事件分发解读
stub = Stub(mod_keycodes=[LCMD, LOPT], keycode=None)
check("左⌘+左⌥ → 两个都要按住", voice_keycodes(stub) == (LCMD, LOPT))
check("左⌘+左⌥ 需要全部按下", needs_all(stub) is True)
stub = Stub(mod_keycodes=[LOPT], keycode=LOPT)
check("单个修饰键 → 单键模式", needs_all(stub) is False)
stub = Stub(mod_keycodes=[], keycode=J, is_modifier=False)
check("⌃J 这类带主键的绑定不进入修饰键通道", voice_keycodes(stub) == ())
check("带主键不需要全部按下", needs_all(stub) is False)

# 9. 事件被吞掉（录制时别漏进目标窗口）
stub = Stub()
check("⌃ 按下事件被消费", run_record(stub, LCTRL, CTRL, False) is True)
check("J 按下事件被消费", run_record(stub, J, CTRL, True) is True)

failed = [n for n, ok in checks if not ok]
print(f"\n{'✅ 全部通过' if not failed else '❌ 有失败'}：{len(checks) - len(failed)}/{len(checks)}")
sys.exit(1 if failed else 0)
