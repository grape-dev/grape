from __future__ import annotations

import os
import pathlib
import subprocess
import sys

ROOT = pathlib.Path(__file__).resolve().parents[2]


def test_s14_ddl_and_ownership_scenarios_share_a_process():
    r = subprocess.run(
        [sys.executable, "-m", "pytest", "-q",
         "tests/api/test_destructive_ddl_stamp_scenarios.py",
         "tests/kernel/test_table_ownership_copy_audit.py"],
        cwd=str(ROOT), capture_output=True, text=True, timeout=300,
        env={**os.environ, "GRAPE_PYTEST_NESTED": "1"},
    )
    assert r.returncode == 0, (r.stdout + r.stderr)[-1500:]


def test_s15_ddl_scenarios_restore_globals_through_the_fixture():
    src = (ROOT / "tests/api/test_destructive_ddl_stamp_scenarios.py").read_text(encoding="utf-8")
    assert "monkeypatch.setattr(d, \"_cleanup_gate_passed\"" in src
    assert "d._cleanup_gate_passed = " not in src, "不得手工恢复模块全局（会污染同进程其它用例）"
