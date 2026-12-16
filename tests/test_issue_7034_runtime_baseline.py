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
    assert any(ln.startswith(guard.WARN_TOOLCHAIN) for ln in lines), lines

    lines2: list[str] = []
    ok = guard.check(log=lines2.append, version="0.3.4", python_version="3.12.1")
    assert ok["status"] == "ok" and ok["python_stale"] is False
    assert lines2 == []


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


def test_runtime_baseline_script_passes_on_repo():
    proc = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "check_runtime_baseline.py")],
        capture_output=True, text=True, timeout=60, check=False,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr