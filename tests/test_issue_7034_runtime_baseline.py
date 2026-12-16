"""Issue #7034：agent 运行时工具链基线（python3 >= 3.12 / grape CLI >= 0.3.4）。

覆盖单一事实源常量、安装脚本字面量、随包轮子下限、启动期 python 告警与回归门禁脚本。
"""
from __future__ import annotations

import pathlib
import subprocess
import sys

from src.kernel.cli_version import (
    GRAPE_CLI_MIN_VERSION,
    MIN_PYTHON,
    parse_version,
    version_below,
)

ROOT = pathlib.Path(__file__).resolve().parent.parent


def test_single_source_constants():
    assert GRAPE_CLI_MIN_VERSION == (0, 3, 4)
    assert MIN_PYTHON == (3, 12)


def test_install_worker_floors_raised():
    text = (ROOT / "scripts" / "install-worker.sh").read_text(encoding="utf-8")
    # 解释器下限统一为 (3,12)，不再保留 3.10 判定。
    assert "sys.version_info >= (3,12)" in text
    assert "sys.version_info >= (3,10)" not in text
    assert 'GRAPE_CLI_MIN_VERSION="0.3.4"' in text


def test_stale_grape_wheel_removed():
    wheels = [p.name for p in (ROOT / "wheels").glob("grape*.whl")]
    from src.kernel.cli_version import GRAPE_CLI_MIN_VERSION, parse_version, version_below

    for name in wheels:
        ver = parse_version(name.split("-")[1])
        assert not version_below(ver, GRAPE_CLI_MIN_VERSION), name


def test_worker_package_rejects_below_floor_wheel(tmp_path):
    from src.kernel import worker_package as wp

    (tmp_path / "grape-0.1.5-py3-none-any.whl").write_bytes(b"x")
    (tmp_path / "grape_cli-0.3.5-py3-none-any.whl").write_bytes(b"x")
    below = wp._below_floor_grape_wheels(str(tmp_path))
    assert below == ["grape-0.1.5-py3-none-any.whl"]


def test_python_guard_warns_below_floor():
    from src.domains.runtime.engine import cli_version_guard as guard

    lines: list[str] = []
    out = guard.check(log=lines.append, version="0.3.4", python_version="3.9.9")
    assert out["python_stale"] is True
    assert out["status"] == "python-stale", out
    assert "3.12" in out["detail"], out
    assert any(ln.startswith(guard.WARN_TOOLCHAIN) for ln in lines), lines

    lines2: list[str] = []
    ok = guard.check(log=lines2.append, version="0.3.4", python_version="3.12.1")
    assert ok["status"] == "ok" and ok["python_stale"] is False
    assert ok["detail"] == ""
    assert lines2 == []


def test_python_guard_distinguishes_the_two_drifts():
    """CLI 漂移与 python 漂移的处置不同（重装轮子 vs 换解释器），返回值必须可区分。"""
    from src.domains.runtime.engine import cli_version_guard as guard

    py_only = guard.check(version="0.3.4", python_version="3.9.9")
    both = guard.check(version="0.3.3", python_version="3.9.9")

    assert py_only["status"] == "python-stale"
    assert both["status"] == "stale"
    assert py_only["status"] != both["status"]
    # 两种漂移同时发生时各自留痕：detail 给 CLI 侧原因，python_detail 恒给 python 侧原因
    assert "0.3.4" in both["detail"], both
    assert "3.12" in both["python_detail"], both
    assert "3.12" in py_only["python_detail"], py_only


def test_python_guard_skips_unknown():
    from src.domains.runtime.engine import cli_version_guard as guard

    assert guard.python_floor_hint("") is None
    assert guard.python_floor_hint("unknown") is None


def test_drift_version_gate():
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "check_grape_cli_drift", ROOT / "scripts" / "check_grape_cli_drift.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    assert mod.version_gate("0.3.3") == "fail"
    assert mod.version_gate("0.3.4") == "pass"
    assert mod.version_gate("0.4.0") == "pass"
    assert mod.version_gate("unknown") == "skip"


def _baseline_module():
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "check_runtime_baseline", ROOT / "scripts" / "check_runtime_baseline.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_runtime_baseline_covers_both_install_scripts():
    """两个安装/升级入口都在闸内，且仓库现状无漂移。"""
    mod = _baseline_module()
    assert set(mod.INSTALL_SCRIPTS) == {"install-worker.sh", "install-pull.sh"}
    for name in mod.INSTALL_SCRIPTS:
        assert mod.check_install_script(name) == [], name


def test_runtime_baseline_flags_drifted_floor():
    """install-pull.sh 若退回 3.10 门禁，闸门必须报出具体下限（防回退到 P1 的漏覆盖）。"""
    mod = _baseline_module()
    drifted = (
        "  for _c in python3.12 python3.11 python3.10 python3; do\n"
        "    if command -v \"$_c\" >/dev/null 2>&1 && \"$_c\" -c "
        "'import sys; sys.exit(0 if sys.version_info >= (3,10) else 1)' 2>/dev/null; then\n"
    )
    errors = mod.check_install_script("install-pull.sh", drifted)
    assert errors and any("3.10" in e for e in errors), errors


def test_runtime_baseline_rejects_unregistered_install_script(tmp_path):
    """带下限字面量的新脚本没登记进 INSTALL_SCRIPTS → 报未覆盖（新入口不得凭人肉记忆补录）。"""
    mod = _baseline_module()
    (tmp_path / "install-worker.sh").write_text("#!/bin/bash\n", encoding="utf-8")
    (tmp_path / "install-newentry.sh").write_text(
        'for p in python3.12 python3; do :; done\n'
        "sys.version_info >= (3,12)\n", encoding="utf-8")
    errors = mod.check_install_script_coverage(str(tmp_path))
    assert errors and "install-newentry.sh" in errors[0], errors
    assert mod.check_install_script_coverage() == []


def test_runtime_baseline_guard_check_is_behavioural():
    """启动核对只 import 常量不比较下限 → 判红；真实现通过。"""
    mod = _baseline_module()
    assert mod.check_guard_compares_floor() == []
    errors = mod.check_guard_compares_floor(lambda _v: None)
    assert errors and "不告警" in errors[0], errors


def test_runtime_baseline_script_passes_on_repo():
    proc = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "check_runtime_baseline.py")],
        capture_output=True, text=True, timeout=60, check=False,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr