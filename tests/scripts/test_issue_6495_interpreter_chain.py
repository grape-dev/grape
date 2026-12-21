"""Issue #6495：门禁解释器的探测（scripts/grape-python.sh）与直调入口的 re-exec。

探测链与依赖面只在 helper 里实现一次；这里从 helper 的 stdout/退出码、直调入口在真实
解释器下跑出的门禁结论这两处可观察行为验证。
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys

import pytest

_REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
_HELPER = os.path.join(_REPO, "scripts", "grape-python.sh")
_SCRIPT = os.path.join(_REPO, "scripts", "check-openapi-endpoints.py")
# 指向不存在的基线：门禁走到这一步即证明解释器与 import 链都正常，结论与仓内容无关。
_MISSING_BASELINE = ("--require-baseline", "--baseline", "no-such-openapi-baseline.json")


def _clean_env(**extra):
    env = {k: v for k, v in os.environ.items() if k not in ("GRAPE_PYTHON", "PYTHONPATH")}
    env["PATH"] = "/usr/bin:/bin"
    env.update(extra)
    return env


def _run_helper(*args, **env_extra):
    return subprocess.run(["bash", _HELPER, *args], capture_output=True, text=True,
                          cwd=_REPO, env=_clean_env(**env_extra), timeout=120)


def _run_gate(python, args=_MISSING_BASELINE, **env_extra):
    return subprocess.run([python, _SCRIPT, *args], capture_output=True, text=True,
                          cwd=_REPO, env=_clean_env(**env_extra), timeout=300)


@pytest.fixture(scope="module")
def bare_interpreter(tmp_path_factory):
    """只带标准库的解释器：门禁运行期依赖一项都不在其中。"""
    venv = tmp_path_factory.mktemp("bare-venv") / "venv"
    created = subprocess.run([sys.executable, "-m", "venv", "--without-pip", str(venv)],
                             capture_output=True, text=True)
    python = venv / "bin" / "python"
    if created.returncode != 0 or not python.exists():
        pytest.skip(f"无法创建无依赖解释器: {created.stderr}")
    assert subprocess.run([str(python), "-c", "import fastapi"]).returncode != 0, \
        "该解释器意外具备门禁依赖，用例前提不成立"
    return str(python)


def _selected_interpreter():
    selected = _run_helper()
    assert selected.returncode == 0, selected.stderr
    assert selected.stdout.strip()
    return selected.stdout.strip()


def test_helper_selected_interpreter_runs_the_gate_entry():
    r = _run_gate(_selected_interpreter())
    assert "baseline contract missing" in r.stdout + r.stderr


def test_entry_reexecs_from_interpreter_without_gate_deps(bare_interpreter):
    r = _run_gate(bare_interpreter, GRAPE_PYTHON=_selected_interpreter())
    assert "baseline contract missing" in r.stdout + r.stderr, r.stderr
    assert "ModuleNotFoundError" not in r.stderr


def test_entry_fails_loud_when_explicit_interpreter_lacks_gate_deps(bare_interpreter):
    r = _run_gate(bare_interpreter, GRAPE_PYTHON=bare_interpreter)
    assert r.returncode == 1
    assert f"GRAPE_PYTHON={bare_interpreter}" in r.stderr
    assert "pip install" in r.stderr
    assert "Traceback" not in r.stderr


def test_entry_fails_loud_when_probe_helper_cannot_run(bare_interpreter, tmp_path):
    """探测不可用（无 bash/超时）不得当作通过继续：必须显式失败，不裸抛 import 错误。"""
    r = _run_gate(bare_interpreter, PATH=str(tmp_path))
    assert r.returncode == 1
    assert "无法执行解释器探测" in r.stderr
    assert "ModuleNotFoundError" not in r.stderr
    assert "Traceback" not in r.stderr


def test_helper_rejects_explicit_interpreter_without_gate_deps(bare_interpreter):
    r = _run_helper(GRAPE_PYTHON=bare_interpreter)
    assert r.returncode == 1
    assert r.stdout.strip() == ""
    assert f"GRAPE_PYTHON={bare_interpreter}" in r.stderr
    assert "pip install" in r.stderr


def test_helper_rejects_missing_explicit_interpreter():
    r = _run_helper(GRAPE_PYTHON="/nonexistent/venv/bin/python")
    assert r.returncode == 1
    assert "GRAPE_PYTHON=/nonexistent/venv/bin/python" in r.stderr


def test_helper_adequate_mode_reports_verdict_without_output(bare_interpreter):
    adequate = _run_helper("--adequate", _selected_interpreter())
    assert (adequate.returncode, adequate.stdout, adequate.stderr) == (0, "", "")
    inadequate = _run_helper("--adequate", bare_interpreter)
    assert (inadequate.returncode, inadequate.stdout, inadequate.stderr) == (1, "", "")


def test_make_lint_runs_its_pytest_step_under_the_selected_interpreter():
    if shutil.which("make") is None:
        pytest.skip("平台无 make")
    dry_run = subprocess.run(["make", "-n", "lint"], capture_output=True, text=True,
                             cwd=_REPO, env=_clean_env(), timeout=120)
    assert dry_run.returncode == 0, dry_run.stderr
    pytest_steps = [line.strip() for line in dry_run.stdout.splitlines() if "-m pytest" in line]
    assert pytest_steps, dry_run.stdout
    for line in pytest_steps:
        assert "python3 " not in line, line
        assert "LINT_PYTHON" in line, line