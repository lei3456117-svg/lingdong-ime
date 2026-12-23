#!/usr/bin/env python3
"""P0-8 打包与装机脚本可信度回归。"""
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile

ROOT = pathlib.Path(__file__).resolve().parents[1]
STAGE = ROOT / "build/pkg-arm64/stage/LingdongInputMethod.app"


def run(cmd, env=None, check=False):
    return subprocess.run(cmd, cwd=str(ROOT), env=env, text=True, capture_output=True, check=check)


def test_install_script_does_not_execute_constructed_filename():
    with tempfile.TemporaryDirectory(prefix="ld-p08-") as td:
        dmg = os.path.join(td, "foo $HOME 'quote' \"x\".dmg")
        with open(dmg, "wb") as f:
            f.write(b"not-a-real-dmg")
        env = os.environ.copy()
        env["LD_INSTALL_DRY_RUN"] = "1"
        env["HOME"] = td
        rc = run(["bash", str(ROOT / "tools/install_from_dmg.sh"), dmg], env=env)
        assert rc.returncode == 0, rc.stdout + rc.stderr
        assert "DRY_RUN_OK" in rc.stdout
        src = (ROOT / "tools/install_from_dmg.sh").read_text(encoding="utf-8")
        assert "<<'EOF'" in src and "shlex.quote" in src
        assert "<<EOF" not in src.replace("<<'EOF'", "")


def test_verify_bundle_fails_when_model_missing():
    assert STAGE.is_dir(), f"缺少现有 stage: {STAGE}"
    with tempfile.TemporaryDirectory(prefix="ld-p08-stage-") as td:
        cloned = os.path.join(td, "LingdongInputMethod.app")
        subprocess.run(["cp", "-cR", str(STAGE), cloned], check=True)
        res = pathlib.Path(cloned) / "Contents/Resources"
        shutil.copy2(ROOT / "LICENSE", res / "LICENSE")
        shutil.copy2(ROOT / "THIRD_PARTY_NOTICES.md", res / "THIRD_PARTY_NOTICES.md")
        stamp = subprocess.check_output([sys.executable, str(ROOT / "tools/source_stamp.py")], text=True).strip()
        (res / ".lingdong-source-stamp").write_text(stamp + "\n", encoding="utf-8")
        ok = run([
            sys.executable,
            str(ROOT / "tools/verify_bundle.py"),
            "verify",
            cloned,
            "--arch", "arm64",
            "--skip-codesign",
        ])
        assert ok.returncode == 0, ok.stdout + ok.stderr
        model = res / "models/silero_vad.onnx"
        model.unlink()
        rc = run([
            sys.executable,
            str(ROOT / "tools/verify_bundle.py"),
            "verify",
            cloned,
            "--arch", "arm64",
            "--skip-codesign",
        ])
        assert rc.returncode != 0, "删掉模型后校验仍通过"
        assert "silero_vad.onnx" in (rc.stderr + rc.stdout)


def test_package_pkg_refuses_stale_or_incomplete_stage():
    rc = run(["bash", str(ROOT / "tools/package_pkg.sh"), "arm64"])
    assert rc.returncode != 0, "旧 stage 被直接复用"
    text = rc.stdout + rc.stderr
    assert ("拒绝复用旧 stage" in text) or ("VERIFY_ERROR" in text) or ("缺少" in text), text


def _python312():
    env_py = os.environ.get("LD_PYTHON312")
    if env_py:
        return env_py
    which = shutil.which("python3.12")
    if which:
        return which
    local = os.path.expanduser("~/.local/bin/python3.12")
    if os.path.isfile(local):
        return local
    raise AssertionError("找不到 python3.12，无法运行 inspect_payload.py")


def test_inspect_payload_mismatch_returns_nonzero():
    py312 = _python312()
    so = next((STAGE / "Contents/Resources/daemon").glob("lingdong_runtime.*.so"))
    assert so.is_file(), f"缺少 stage .so: {so}"
    with tempfile.TemporaryDirectory(prefix="ld-p08-src-") as td:
        mutated = os.path.join(td, "source-python")
        shutil.copytree(ROOT / "source-python", mutated, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
        target = pathlib.Path(mutated) / "app_native_d.py"
        target.write_text(target.read_text(encoding="utf-8") + "\n_LINGDONG_MUTATE_PROBE = 1\n", encoding="utf-8")
        rc = run([py312, str(ROOT / "tools/inspect_payload.py"), str(so), mutated])
        assert rc.returncode != 0, "源码不一致时 inspect_payload 必须失败\n" + rc.stdout + rc.stderr
        assert "DIFF" in (rc.stdout + rc.stderr), rc.stdout + rc.stderr


def test_inspect_payload_fresh_daemon_matches_current_source():
    py312 = _python312()
    probe = run([py312, "-c", "import sysconfig; print(sysconfig.get_path('include'))"])
    inc = probe.stdout.strip()
    assert os.path.isfile(os.path.join(inc, "Python.h")), f"缺少 Python.h: {inc}"
    with tempfile.TemporaryDirectory(prefix="ld-p08-daemon-") as td:
        built = run([
            py312,
            str(ROOT / "source-python/bin/build_encrypted_daemon.py"),
            str(ROOT / "source-python"),
            td,
            "arm64-apple-macosx14.0",
            inc,
        ])
        assert built.returncode == 0, built.stdout + built.stderr
        so = os.path.join(td, "lingdong_runtime.cpython-312-darwin.so")
        chk = run([py312, str(ROOT / "tools/inspect_payload.py"), so, str(ROOT / "source-python")])
        assert chk.returncode == 0, chk.stdout + chk.stderr
        assert "MATCH" in chk.stdout, chk.stdout + chk.stderr


if __name__ == "__main__":
    test_install_script_does_not_execute_constructed_filename()
    test_verify_bundle_fails_when_model_missing()
    test_package_pkg_refuses_stale_or_incomplete_stage()
    test_inspect_payload_mismatch_returns_nonzero()
    test_inspect_payload_fresh_daemon_matches_current_source()
    print("P0_PACKAGING_OK 全部 5 项通过")
