"""遗留 security_keyring 搬运脚本的运行分支与只读 dry-run 约束。"""
from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "migrate_legacy_security_keyring.py"


def _load():
    spec = importlib.util.spec_from_file_location(
        "migrate_legacy_security_keyring_mod", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class _FakeCursor:
    def __init__(self, row=None):
        self.row = row
        self.executed = []

    def execute(self, sql, params=None):
        self.executed.append(sql)
        return self

    def fetchone(self):
        return self.row


def test_dry_run_probe_is_readonly_and_apply_probe_creates_table(monkeypatch):
    mod = _load()
    from src.kernel import db_registry

    read_cur = _FakeCursor(None)

    @contextmanager
    def _read(domain):
        assert domain == "mgmt"
        yield read_cur

    @contextmanager
    def _write(domain, write=False):
        assert write is True
        yield _FakeCursor(None)

    monkeypatch.setattr(db_registry, "read_cursor_for", _read)
    monkeypatch.setattr(db_registry, "cursor_for", _write)
    assert mod._target_has_row(create=False) is False
    assert all("CREATE TABLE" not in sql for sql in read_cur.executed)
    assert mod._target_has_row(create=True) is False


def test_main_branches(monkeypatch, capsys):
    mod = _load()
    monkeypatch.setattr(mod, "_register_audit_writer", lambda: None)
    audited = []
    monkeypatch.setattr(mod, "_audit_legacy_move", lambda: audited.append(True))

    # 已有目标行：跳过读取/写入
    monkeypatch.setattr(mod, "_target_has_row", lambda **kw: True)
    assert mod.main([]) == 0
    assert "已有" in capsys.readouterr().out

    # dry-run：只读分支不写入、不审计
    monkeypatch.setattr(mod, "_target_has_row", lambda **kw: False)
    monkeypatch.setattr(mod, "_read_legacy", lambda: "secenc1:abc")
    writes = []
    monkeypatch.setattr(mod, "_write_target", lambda raw: writes.append(raw))
    assert mod.main([]) == 0
    assert writes == [] and audited == []

    # 无遗留行
    monkeypatch.setattr(mod, "_read_legacy", lambda: "")
    assert mod.main([]) == 0

    # 非 secenc1 拒绝
    monkeypatch.setattr(mod, "_read_legacy", lambda: "plain-text")
    assert mod.main([]) == 2
    assert writes == []

    # --apply 写入 + 审计
    monkeypatch.setattr(mod, "_read_legacy", lambda: "secenc1:abc")
    assert mod.main(["--apply"]) == 0
    assert writes == ["secenc1:abc"] and audited == [True]

    # 写入异常 exit 2
    def _boom(raw):
        raise RuntimeError("db down")
    monkeypatch.setattr(mod, "_write_target", _boom)
    assert mod.main(["--apply"]) == 2


def test_is_missing_table_error_uses_structured_code_not_bare_substring():
    mod = _load()
    assert mod._is_missing_table_error(ValueError("no such table: x")) is True
    assert mod._is_missing_table_error(RuntimeError("Table 'x' doesn't exist")) is True
    err = RuntimeError("unrelated")
    err.args = (1146, "Table 'x' doesn't exist")
    assert mod._is_missing_table_error(err) is True
    assert mod._is_missing_table_error(RuntimeError("error 1146 unrelated")) is False

def test_cli_entry_runs_without_pythonpath(tmp_path):
    """架构 A11 附注：从仓库根直接执行脚本不应报 ModuleNotFoundError。"""
    env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    env.update({
        "DEVOPS_DB_BACKEND": "sqlite",
        "DEVOPS_DB_PATH": str(tmp_path / "empty.db"),
        "GRAPE_DISABLE_LOCAL_ENGINE": "1",
    })
    proc = subprocess.run(
        [sys.executable, str(SCRIPT)],
        cwd=str(ROOT), capture_output=True, text=True, timeout=30, env=env)
    assert "No module named 'src" not in proc.stderr, proc.stderr
    assert proc.returncode in (0, 2), (proc.returncode, proc.stderr)

