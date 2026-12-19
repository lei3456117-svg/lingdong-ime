#!/usr/bin/env python3
"""
将 daemon 核心 Python 源码编译为 C 原生加密扩展模块 (lingdong_runtime.cpython-312-darwin.so)
- 本地仓库保留完整明文 .py 便于后续开发维护
- 打包进 DMG 的 Contents/Resources/daemon/ 中彻底移除明文源码，仅保留二进制 .so 与 3 行启动引导入口
"""
import hashlib
import marshal
import os
import subprocess
import sys
import tempfile
import zlib

MODULES = [
    ("platform_adapter.base", "platform_adapter/base.py", False),
    ("platform_adapter.macos", "platform_adapter/macos.py", False),
    ("platform_adapter", "platform_adapter/__init__.py", True),
    ("ipc.lingdong_ipc_client", "ipc/lingdong_ipc_client.py", False),
    ("persistence_guard", "persistence_guard.py", False),
    ("quiet_preview", "quiet_preview.py", False),
    ("fixed_phrase_audio_probe", "fixed_phrase_audio_probe.py", False),
    ("capsule_waveform", "capsule_waveform.py", False),
    ("speaker_guard", "speaker_guard.py", False),
    ("text_refiner", "text_refiner.py", False),
    ("caret_policy", "caret_policy.py", False),
    ("updater", "updater.py", False),
    ("app_native_d", "app_native_d.py", False),
]


def _keystream_xor(data: bytes, key32: bytes) -> bytes:
    """使用确定性 64 位 FNV/SplitMix64 流密码在 C 与 Python 间对称加解密"""
    out = bytearray(len(data))
    state = int.from_bytes(key32[:8], "little") ^ 0x9E3779B97F4A7C15
    salt = int.from_bytes(key32[8:16], "little") | 1
    for i, b in enumerate(data):
        if (i & 7) == 0:
            state = (state + 0x9E3779B97F4A7C15 + salt) & 0xFFFFFFFFFFFFFFFF
            z = state
            z = ((z ^ (z >> 30)) * 0xBF58476D1CE4E5B9) & 0xFFFFFFFFFFFFFFFF
            z = ((z ^ (z >> 27)) * 0x94D049BB133111EB) & 0xFFFFFFFFFFFFFFFF
            block = z ^ (z >> 31)
        out[i] = b ^ ((block >> ((i & 7) * 8)) & 0xFF)
    return bytes(out)


def build_encrypted_so(repo_dir: str, out_daemon_dir: str, target_triple: str, py_include_dir: str):
    items = []
    # 固定构建把关需确保必须由 Python 3.12 生成字节码
    if sys.version_info[:2] != (3, 12):
        raise RuntimeError(f"必须使用 Python 3.12 编译字节码，当前为 {sys.version}")

    for mod_name, rel_path, is_pkg in MODULES:
        src_path = os.path.join(repo_dir, rel_path)
        with open(src_path, "r", encoding="utf-8") as f:
            src = f.read()
        code_obj = compile(src, rel_path, "exec", optimize=2)
        items.append((mod_name, rel_path, is_pkg, marshal.dumps(code_obj)))

    raw_bundle = marshal.dumps(items)
    compressed = zlib.compress(raw_bundle, level=9)
    key32 = hashlib.sha256(b"LingdongIME-v2.3.4-Commercial-Core-Guard").digest()
    encrypted = _keystream_xor(compressed, key32)

    state_init = int.from_bytes(key32[:8], "little") ^ 0x9E3779B97F4A7C15
    salt_init = int.from_bytes(key32[8:16], "little") | 1

    hex_bytes = ", ".join(f"0x{b:02x}" for b in encrypted)

    c_code = f"""
#define PY_SSIZE_T_CLEAN
#include <Python.h>
#include <stdint.h>
#include <stdlib.h>

static const unsigned char kEncryptedPayload[{len(encrypted)}] = {{
    {hex_bytes}
}};

static PyObject* run_encrypted_daemon(PyObject* self, PyObject* args) {{
    const char* daemon_dir = NULL;
    if (!PyArg_ParseTuple(args, "s", &daemon_dir)) {{
        return NULL;
    }}

    size_t n = sizeof(kEncryptedPayload);
    unsigned char* decrypted = (unsigned char*)malloc(n);
    if (!decrypted) {{
        return PyErr_NoMemory();
    }}

    uint64_t state = {state_init}ULL;
    uint64_t salt = {salt_init}ULL;
    uint64_t block = 0;
    for (size_t i = 0; i < n; ++i) {{
        if ((i & 7) == 0) {{
            state += 0x9E3779B97F4A7C15ULL + salt;
            uint64_t z = state;
            z = (z ^ (z >> 30)) * 0xBF58476D1CE4E5B9ULL;
            z = (z ^ (z >> 27)) * 0x94D049BB133111EBULL;
            block = z ^ (z >> 31);
        }}
        decrypted[i] = kEncryptedPayload[i] ^ (unsigned char)((block >> ((i & 7) * 8)) & 0xFF);
    }}

    PyObject* zlib_mod = PyImport_ImportModule("zlib");
    PyObject* marshal_mod = PyImport_ImportModule("marshal");
    PyObject* os_path = PyImport_ImportModule("os.path");
    PyObject* types_mod = PyImport_ImportModule("types");
    if (!zlib_mod || !marshal_mod || !os_path || !types_mod) {{
        free(decrypted);
        return NULL;
    }}

    PyObject* comp_bytes = PyBytes_FromStringAndSize((const char*)decrypted, (Py_ssize_t)n);
    memset(decrypted, 0, n);
    free(decrypted);
    if (!comp_bytes) return NULL;

    PyObject* raw_bytes = PyObject_CallMethod(zlib_mod, "decompress", "O", comp_bytes);
    Py_DECREF(comp_bytes);
    if (!raw_bytes) return NULL;

    PyObject* items = PyObject_CallMethod(marshal_mod, "loads", "O", raw_bytes);
    Py_DECREF(raw_bytes);
    if (!items || !PyList_Check(items)) return NULL;

    PyObject* sys_modules = PyImport_GetModuleDict();

    // 预注册 ipc 顶层包
    PyObject* ipc_pkg = PyModule_New("ipc");
    PyObject* ipc_dir = PyObject_CallMethod(os_path, "join", "ss", daemon_dir, "ipc");
    PyObject* ipc_path_list = PyList_New(1);
    PyList_SET_ITEM(ipc_path_list, 0, ipc_dir);
    PyObject_SetAttrString(ipc_pkg, "__path__", ipc_path_list);
    Py_DECREF(ipc_path_list);
    PyDict_SetItemString(sys_modules, "ipc", ipc_pkg);
    Py_DECREF(ipc_pkg);

    Py_ssize_t count = PyList_Size(items);
    for (Py_ssize_t i = 0; i < count; ++i) {{
        PyObject* tup = PyList_GetItem(items, i);
        PyObject* mod_name_obj = PyTuple_GetItem(tup, 0);
        PyObject* rel_path_obj = PyTuple_GetItem(tup, 1);
        int is_pkg = PyObject_IsTrue(PyTuple_GetItem(tup, 2));
        PyObject* code_bytes = PyTuple_GetItem(tup, 3);

        PyObject* code_obj = PyObject_CallMethod(marshal_mod, "loads", "O", code_bytes);
        if (!code_obj) {{
            Py_DECREF(items);
            return NULL;
        }}

        const char* mod_name = PyUnicode_AsUTF8(mod_name_obj);
        PyObject* full_file = PyObject_CallMethod(os_path, "join", "sO", daemon_dir, rel_path_obj);

        if (strcmp(mod_name, "app_native_d") == 0) {{
            PyObject* main_mod = PyImport_AddModule("__main__");
            PyObject* main_dict = PyModule_GetDict(main_mod);
            PyDict_SetItemString(main_dict, "__file__", full_file);
            Py_DECREF(full_file);
            PyObject* res = PyEval_EvalCode(code_obj, main_dict, main_dict);
            Py_DECREF(code_obj);
            if (!res) {{
                Py_DECREF(items);
                return NULL;
            }}
            Py_DECREF(res);
        }} else {{
            PyObject* mod = PyImport_AddModule(mod_name);
            PyObject* mod_dict = PyModule_GetDict(mod);
            if (!PyDict_GetItemString(mod_dict, "__builtins__")) {{
                PyDict_SetItemString(mod_dict, "__builtins__", PyEval_GetBuiltins());
            }}
            PyDict_SetItemString(mod_dict, "__file__", full_file);
            if (is_pkg) {{
                PyObject* pkg_dir = PyObject_CallMethod(os_path, "dirname", "O", full_file);
                PyObject* pkg_path_list = PyList_New(1);
                PyList_SET_ITEM(pkg_path_list, 0, pkg_dir);
                PyDict_SetItemString(mod_dict, "__path__", pkg_path_list);
                Py_DECREF(pkg_path_list);
            }}
            Py_DECREF(full_file);
            PyObject* res = PyEval_EvalCode(code_obj, mod_dict, mod_dict);
            Py_DECREF(code_obj);
            if (!res) {{
                Py_DECREF(items);
                return NULL;
            }}
            Py_DECREF(res);

            // 若是子模块，同时挂载到父包属性上
            const char* dot = strchr(mod_name, '.');
            if (dot) {{
                char parent_name[64];
                size_t plen = (size_t)(dot - mod_name);
                memcpy(parent_name, mod_name, plen);
                parent_name[plen] = '\\0';
                PyObject* parent_mod = PyDict_GetItemString(sys_modules, parent_name);
                if (parent_mod) {{
                    PyObject_SetAttrString(parent_mod, dot + 1, mod);
                }}
            }}
        }}
    }}

    Py_DECREF(items);
    Py_RETURN_NONE;
}}

static PyMethodDef kMethods[] = {{
    {{"run", run_encrypted_daemon, METH_VARARGS, NULL}},
    {{NULL, NULL, 0, NULL}}
}};

static struct PyModuleDef kModule = {{
    PyModuleDef_HEAD_INIT,
    "lingdong_runtime",
    NULL,
    -1,
    kMethods
}};

PyMODINIT_FUNC PyInit_lingdong_runtime(void) {{
    return PyModule_Create(&kModule);
}}
"""

    os.makedirs(out_daemon_dir, exist_ok=True)
    so_out = os.path.join(out_daemon_dir, "lingdong_runtime.cpython-312-darwin.so")
    with tempfile.NamedTemporaryFile("w", suffix=".c", delete=False) as tf:
        tf.write(c_code)
        c_path = tf.name

    try:
        subprocess.check_call([
            "clang", "-O3", "-dynamiclib", "-fvisibility=hidden",
            "-undefined", "dynamic_lookup",
            "-target", target_triple,
            f"-I{py_include_dir}",
            c_path,
            "-o", so_out
        ])
        subprocess.check_call(["strip", "-x", so_out])
        subprocess.check_call(["codesign", "--force", "--sign", "-", so_out])
    finally:
        print("RETAINED_C", c_path)

    # 写入 3 行启动壳 app_native_d.py (保持进程特征与 main.swift pgrep 100% 兼容，不含任何业务源码)
    boot_path = os.path.join(out_daemon_dir, "app_native_d.py")
    with open(boot_path, "w", encoding="utf-8") as bf:
        bf.write(
            "# Lingdong Input Method Encrypted Runtime Bootstrap\n"
            "import os, sys\n"
            "_D = os.path.dirname(os.path.abspath(__file__))\n"
            "sys.path.insert(0, _D)\n"
            "import lingdong_runtime\n"
            "lingdong_runtime.run(_D)\n"
        )
    print(f"✅ 已生成加密原生模块: {so_out} ({os.path.getsize(so_out)} bytes, target={target_triple})")


if __name__ == "__main__":
    if len(sys.argv) != 5:
        print("Usage: build_encrypted_daemon.py <repo_dir> <out_daemon_dir> <target_triple> <py_include_dir>")
        sys.exit(1)
    build_encrypted_so(sys.argv[1], sys.argv[2], sys.argv[3], sys.argv[4])
