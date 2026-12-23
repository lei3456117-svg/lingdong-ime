#!/usr/bin/env python3
"""P0 出包必须用当前源码重编 daemon，并用 inspect_payload 核对 .so。"""
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile

ROOT = pathlib.Path(__file__).resolve().parents[1]
STAGE_SO = next((ROOT / "build/pkg-arm64/stage/LingdongInputMethod.app/Contents/Resources/daemon").glob("lingdong_runtime.*.so"))
PY312 = os.environ.get("LD_PYTHON312") or shutil.which("python3.12") or sys.executable


def run(cmd, cwd=None):
    return subprocess.run(cmd, cwd=cwd or str(ROOT), text=True, capture_output=True)


def test_package_scripts_rebuild_daemon_and_inspect_payload():
    dmg = (ROOT / "tools/package_dmg.sh").read_text(encoding="utf-8")
    pkg = (ROOT / "tools/package_pkg.sh").read_text(encoding="utf-8")
    rebuild = (ROOT / "tools/rebuild_daemon.sh").read_text(encoding="utf-8")
    check = (ROOT / "tools/check_app_payload.sh").read_text(encoding="utf-8")
    assert "rebuild_daemon.sh" in dmg, "package_dmg.sh 必须用当前源码重编 daemon"
    assert "check_app_payload.sh" in dmg, "package_dmg.sh 必须核对 .so 与当前源码"
    assert "check_app_payload.sh" in pkg, "package_pkg.sh 必须核对 .so 与当前源码"
    assert "build_encrypted_daemon.py" in rebuild, "重编脚本必须调用 build_encrypted_daemon.py"
    assert "inspect_payload.py" in rebuild and "inspect_payload.py" in check, "必须调用 inspect_payload.py"


def test_inspect_payload_mismatch_against_mutated_source_returns_nonzero():
    assert STAGE_SO.is_file(), f"缺少 stage .so: {STAGE_SO}"
    with tempfile.TemporaryDirectory(prefix="ld-payload-") as td:
        mutated = os.path.join(td, "source-python")
        shutil.copytree(ROOT / "source-python", mutated, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
        target = pathlib.Path(mutated) / "ipc" / "lingdong_ipc_client.py"
        target.write_text(target.read_text(encoding="utf-8") + "\n_LINGDONG_MUTATE_PROBE = 1\n", encoding="utf-8")
        rc = run([PY312, str(ROOT / "tools/inspect_payload.py"), str(STAGE_SO), mutated])
        assert rc.returncode != 0, "源码被改过后 inspect_payload 仍返回 0\n" + rc.stdout + rc.stderr
        assert "DIFF" in (rc.stdout + rc.stderr)


def test_fresh_rebuild_matches_current_source():
    py = pathlib.Path(PY312)
    inc = py.resolve().parent.parent / "include" / "python3.12"
    if not (inc / "Python.h").is_file():
        # uv 布局：可执行文件在 ~/.local/bin，头文件在 share/uv/python/...
        probe = run([str(py), "-c", "import sysconfig; print(sysconfig.get_path('include'))"])
        inc = pathlib.Path(probe.stdout.strip())
    assert (inc / "Python.h").is_file(), f"缺少 Python.h: {inc}"
    with tempfile.TemporaryDirectory(prefix="ld-rebuild-") as td:
        rc = run([
            str(py),
            str(ROOT / "source-python/bin/build_encrypted_daemon.py"),
            str(ROOT / "source-python"),
            td,
            "arm64-apple-macosx14.0",
            str(inc),
        ])
        assert rc.returncode == 0, rc.stdout + rc.stderr
        so = pathlib.Path(td) / "lingdong_runtime.cpython-312-darwin.so"
        chk = run([str(py), str(ROOT / "tools/inspect_payload.py"), str(so), str(ROOT / "source-python")])
        assert chk.returncode == 0, chk.stdout + chk.stderr
        assert "MATCH" in chk.stdout


if __name__ == "__main__":
    test_package_scripts_rebuild_daemon_and_inspect_payload()
    test_inspect_payload_mismatch_against_mutated_source_returns_nonzero()
    test_fresh_rebuild_matches_current_source()
    print("P0_PAYLOAD_MATCH_OK 全部 3 项通过")
