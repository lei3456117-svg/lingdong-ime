#!/usr/bin/env python3
"""A-1 跨输入法粘贴降级的两条真行为回归（不 import AppKit，不碰真实剪贴板）。

1) 剪贴板还原：原实现把 pb.pasteboardItems() 返回的 NSPasteboardItem 直接 writeObjects_
   回已清空的剪贴板，真实 AppKit 会抛 NSInvalidArgumentException（对象已绑定另一块剪贴板），
   被 except 吞掉后用户剪贴板变成空。必须字节级快照 + 新建 NSPasteboardItem 还原。
2) 密码框保护：焦点在 AXSecureTextField 时粘贴降级必须拒绝，不能把语音内容写进剪贴板再 ⌘V。

跑法：python3 tools/test_cross_ime_insert.py [macos.py 路径]
不带参数时测 source-python/platform_adapter/macos.py；可用 LD_SOURCE 指向旧版做红对照。
"""
import ast
import os
import sys
import time
import types

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

METHOD_NAMES = (
    "_focused_is_secure_field",
    "_snapshot_pasteboard_items",
    "_restore_pasteboard_items",
    "insert_text_via_paste",
)


class NSInvalidArgumentException(ValueError):
    pass


class FakePasteboardItem:
    def __init__(self, pb=None):
        self._pairs = {}
        self._generation = None
        if pb is not None:
            self._generation = pb._generation

    def types(self):
        return list(self._pairs.keys())

    def dataForType_(self, t):
        return self._pairs.get(t)

    def setData_forType_(self, data, t):
        self._pairs[t] = bytes(data)
        return True


class FakePasteboard:
    def __init__(self, initial=()):
        self._generation = 0
        self.items = []
        for pairs in initial:
            item = FakePasteboardItem(self)
            item._pairs = dict(pairs)
            self.items.append(item)

    def pasteboardItems(self):
        return list(self.items)

    def clearContents(self):
        self._generation += 1
        self.items = []
        return 1

    def setString_forType_(self, s, t):
        item = FakePasteboardItem(self)
        item._pairs = {t: s.encode("utf-8")}
        self.items = [item]
        return True

    def writeObjects_(self, objs):
        for o in objs:
            if o._generation != self._generation:
                raise NSInvalidArgumentException(
                    "It is already associated with another pasteboard"
                )
        self.items = list(objs)
        return True

    def texts(self):
        out = []
        for item in self.items:
            for t, data in item._pairs.items():
                if t == "public.utf8-plain-text":
                    out.append(data.decode("utf-8", "replace"))
        return out


class FakeNSData:
    @staticmethod
    def dataWithBytes_length_(data, length):
        return bytes(data[:length])


class FakeAppKit:
    NSPasteboardTypeString = "public.utf8-plain-text"

    def __init__(self, pasteboard):
        self._pb = pasteboard
        self.NSPasteboardItem = type(
            "NSPasteboardItem",
            (),
            {"alloc": staticmethod(lambda: type("Alloc", (), {"init": lambda _self: _new_item(pasteboard)})())},
        )
        self.NSData = FakeNSData
        outer = self

        class _PasteboardClass:
            @staticmethod
            def generalPasteboard():
                return outer._pb

        class _Workspace:
            @staticmethod
            def sharedWorkspace():
                class _WS:
                    @staticmethod
                    def frontmostApplication():
                        class _App:
                            @staticmethod
                            def processIdentifier():
                                return 4242
                        return _App()
                return _WS()

        self.NSPasteboard = _PasteboardClass
        self.NSWorkspace = _Workspace


def _new_item(pasteboard):
    item = FakePasteboardItem(pasteboard)
    return item


class FakeCG:
    def __init__(self):
        self.posted = []
        self.flag_calls = 0

    def CGEventCreateKeyboardEvent(self, source, keycode, down):
        return {"keycode": keycode, "down": down}

    def CGEventSetFlags(self, ev, flags):
        self.flag_calls += 1
        ev["flags"] = flags

    def CGEventPostToPid(self, pid, ev):
        self.posted.append(("pid", pid, ev["down"]))

    def CGEventPost(self, tap, ev):
        self.posted.append(("tap", tap, ev["down"]))


class FakeCF:
    def CFRelease(self, obj):
        pass


class FakeTime:
    @staticmethod
    def sleep(_x):
        pass


def load_methods(src_path):
    tree = ast.parse(open(src_path, encoding="utf-8").read())
    found = {}
    for node in tree.body:
        if isinstance(node, ast.ClassDef):
            for fn in node.body:
                if isinstance(fn, ast.FunctionDef) and fn.name in METHOD_NAMES:
                    fn.decorator_list = []
                    found[fn.name] = fn
    return found


class FakeInjector:
    def __init__(self, methods, appkit, cg, cf, secure=False, focus=None, strings=None):
        self.stats = {"fallback_count": 0}
        self._secure = secure
        self._focus = focus
        self._strings = strings or {}
        self._cf = cf
        for name, fn in methods.items():
            setattr(self, name, types.MethodType(fn, self))

    def is_available(self):
        return True

    def _get_focused_element(self, force_refresh=False):
        return self._focus

    def _get_string_attribute(self, elem, attr):
        return self._strings.get(attr)


def build(src_path, pasteboard, secure=False, focus="ELEM", strings=None):
    methods = load_methods(src_path)
    cg = FakeCG()
    cf = FakeCF()
    appkit = FakeAppKit(pasteboard)
    env = {
        "AppKit": appkit,
        "_cg": cg,
        "_cf": cf,
        "time": FakeTime,
        "_KVK_ANSI_V": 9,
        "_CMD_FLAG": 1 << 20,
        "_ATTR_SUBROLE": "AXSubrole",
        "Exception": Exception,
    }
    for name, fn in methods.items():
        fn_env = dict(env)
        # 原文件里这两个是 @staticmethod（首参就是 pb / snapshot）；绑定成实例方法调用，
        # 所以补一个 self 形参占位。
        if name in ("_snapshot_pasteboard_items", "_restore_pasteboard_items"):
            fn.args.args.insert(0, ast.arg(arg="self"))
        mod = ast.Module(body=[fn], type_ignores=[])
        ast.fix_missing_locations(mod)
        code = compile(mod, "<macos>", "exec")
        exec(code, fn_env)
        methods[name] = fn_env[name]
    inj = FakeInjector(methods, appkit, cg, cf, secure=secure, focus=focus, strings=strings)
    return inj, pasteboard, cg


def test_clipboard_restore_preserves_original_content(src_path):
    pb = FakePasteboard([{"public.utf8-plain-text": b"original-clip-42"}])
    inj, pb, cg = build(src_path, pb)
    ok = inj.insert_text_via_paste("hello")
    assert ok is True, "posted 成功时应返回 True"
    assert pb.texts() == ["original-clip-42"], f"原剪贴板被破坏: {pb.texts()}"
    assert cg.flag_calls >= 1, "应以 ⌘V 修饰键发键"
    assert inj.stats["fallback_count"] == 1


def test_secure_text_field_blocks_paste_fallback(src_path):
    pb = FakePasteboard([{"public.utf8-plain-text": b"keep-me"}])
    inj, pb, cg = build(src_path, pb, secure=True,
                        strings={"AXSubrole": "AXSecureTextField"})
    ok = inj.insert_text_via_paste("secret")
    assert ok is False, "密码框必须拒绝粘贴降级"
    assert pb.texts() == ["keep-me"], "密码框场景不许动剪贴板"
    assert not cg.posted, "密码框场景不许发任何键盘事件"


def main():
    src = sys.argv[1] if len(sys.argv) > 1 else os.environ.get(
        "LD_SOURCE", os.path.join(ROOT, "source-python/platform_adapter/macos.py")
    )
    print("SOURCE:", os.path.abspath(src))
    failed = 0
    for fn in (test_clipboard_restore_preserves_original_content,
               test_secure_text_field_blocks_paste_fallback):
        try:
            fn(src)
            print("PASS", fn.__name__)
        except AssertionError as e:
            failed += 1
            print("FAIL", fn.__name__, "-", e)
    if failed:
        print(f"CROSS_IME_INSERT_FAILED {failed}")
        sys.exit(1)
    print("CROSS_IME_INSERT_OK 2")


if __name__ == "__main__":
    main()
