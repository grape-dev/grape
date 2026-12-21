"""Issue #6495：门禁解释器的探测（scripts/grape-python.sh）与直调入口的 re-exec。

探测链与依赖面只在 helper 里实现一次；这里从 helper 的 stdout/退出码和入口的 re-exec
结果这两处可观察行为验证。
"""
from __future__ import annotations

import importlib.util
import os
import subprocess
import sys

import pytest

_REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
_HELPER = os.path.join(_REPO, "scripts", "grape-python.sh")
_SCRIPT = os.path.join(_REPO, "scripts", "check-openapi-endpoints.py")

_RUNTIME_FACE = ("fastapi", "sqlalchemy", "pymysql", "bcrypt", "yaml")

_spec = importlib.util.spec_from_file_location("check_openapi_endpoints_6495", _SCRIPT)
assert _spec is not None and _spec.loader is not None
coe = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(coe)


def _run_helper(*args, env_extra=None):
    env = {k: v for k, v in os.environ.items() if k not in ("GRAPE_PYTHON",)}
    env["PATH"] = "/usr/bin:/bin"
    if env_extra:
        env.update(env_extra)
    return subprocess.run(["bash", _HELPER, *args], capture_output=True, text=True,
                          cwd=_REPO, env=env, timeout=120)


# ------------------------------------------------------------------ helper


def test_helper_passes_through_grape_python():
    r = _run_helper(env_extra={"GRAPE_PYTHON": "/custom/venv/bin/python"})
    assert r.returncode == 0
    assert r.stdout.strip() == "/custom/venv/bin/python"


def test_helper_selects_interpreter_with_gate_runtime_face():
    r = _run_helper()
    assert r.returncode == 0, r.stderr
    selected = r.stdout.strip()
    probe = subprocess.run(
        [selected, "-c", "import " + ", ".join(_RUNTIME_FACE)],
        capture_output=True, text=True, timeout=120)
    assert probe.returncode == 0, f"选中的解释器缺门禁运行期依赖: {selected}"


def test_helper_adequate_mode_accepts_the_selected_interpreter():
    selected = _run_helper().stdout.strip()
    assert selected
    assert _run_helper("--adequate", selected).returncode == 0


# ------------------------------------------------------------------ 直调入口


def _fake_helper(monkeypatch, *, adequate_rc, selection_rc, selected="", stderr=""):
    def _run(cmd, **kwargs):
        if "--adequate" in cmd:
            return subprocess.CompletedProcess(cmd, adequate_rc, "", "")
        return subprocess.CompletedProcess(cmd, selection_rc, selected, stderr)
    monkeypatch.setattr(coe.subprocess, "run", _run)


def test_adequate_interpreter_returns_without_reexec(monkeypatch):
    _fake_helper(monkeypatch, adequate_rc=0, selection_rc=1)

    def _boom(*a, **k):
        raise AssertionError("依赖齐备时不应探测候选、不应 re-exec")

    monkeypatch.setattr(os, "execv", _boom)
    coe._reexec_adequate_interpreter()


def test_inadequate_interpreter_reexecs_helper_selection(monkeypatch):
    seen = {}
    _fake_helper(monkeypatch, adequate_rc=1, selection_rc=0,
                 selected="/opt/grape/.venv/bin/python")
    monkeypatch.setattr(coe.shutil, "which", lambda _: None)
    monkeypatch.setattr(os, "execv", lambda path, argv: seen.update(path=path, argv=list(argv)))
    monkeypatch.setattr(sys, "argv", ["check-openapi-endpoints.py", "--require-baseline"])

    coe._reexec_adequate_interpreter()

    assert seen["path"] == "/opt/grape/.venv/bin/python"
    assert seen["argv"] == ["/opt/grape/.venv/bin/python",
                            "check-openapi-endpoints.py", "--require-baseline"]


def test_selection_of_current_interpreter_does_not_reexec(monkeypatch):
    _fake_helper(monkeypatch, adequate_rc=1, selection_rc=0, selected=sys.executable)

    def _boom(*a, **k):
        raise AssertionError("选中的就是当前解释器时不应 re-exec")

    monkeypatch.setattr(os, "execv", _boom)
    coe._reexec_adequate_interpreter()


def test_helper_failure_aborts_with_repair_guide(monkeypatch, capsys):
    guide = "修复一：pip install '.[all]'；修复二：GRAPE_PYTHON=/path/to/python"
    _fake_helper(monkeypatch, adequate_rc=1, selection_rc=1, stderr=guide)

    with pytest.raises(SystemExit) as ei:
        coe._reexec_adequate_interpreter()

    assert ei.value.code == 1
    assert guide in capsys.readouterr().err


def test_missing_bash_continues_with_current_interpreter(monkeypatch):
    def _no_bash(cmd, **kwargs):
        raise FileNotFoundError("bash")

    monkeypatch.setattr(coe.subprocess, "run", _no_bash)
    monkeypatch.setattr(os, "execv", lambda *a: pytest.fail("无 bash 时不应 re-exec"))
    coe._reexec_adequate_interpreter()