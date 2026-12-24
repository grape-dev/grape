import io
import json
import logging
import sqlite3
import subprocess

import src.kernel.session_manager as sm
from src.domains.runtime.engine import branch_guard as bg

REPO_KEY = "gitcode:owner/repo"
BRANCH = "feat/issue-2890"


def _ref_line(branch=BRANCH, local="local-sha", remote="old-sha"):
    return f"refs/heads/{branch} {local} refs/heads/{branch} {remote}\n"


class _MissingTableCursor:
    def __init__(self, real):
        self._real = real

    def execute(self, sql, params=()):
        if "branch_guard_state" in sql:
            raise sqlite3.OperationalError("no such table: branch_guard_state")
        return self._real.execute(sql, params)

    def __getattr__(self, name):
        return getattr(self._real, name)


class _MissingTableDB:

    def __init__(self, real):
        self._real = real

    def cursor(self):
        return _MissingTableCursor(self._real.cursor())

    def execute(self, sql, params=()):
        if "branch_guard_state" in sql:
            raise sqlite3.OperationalError("no such table: branch_guard_state")
        return self._real.execute(sql, params)

    def __getattr__(self, name):
        return getattr(self._real, name)


def _guard_warning_payloads(stderr: str) -> list:
    payloads = []
    for line in stderr.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            payload = json.loads(line)
        except ValueError:
            continue
        if isinstance(payload, dict) and str(payload.get("level", "")).upper() == "WARNING":
            payloads.append(payload)
    return payloads


def _warning_log_messages(caplog) -> list:
    return [
        record.getMessage()
        for record in caplog.records
        if record.levelno >= logging.WARNING
    ]


def test_missing_table_emits_single_readable_block_hint(monkeypatch, capsys, caplog):
    caplog.set_level(logging.DEBUG)
    monkeypatch.setattr(sm, "db", _MissingTableDB(sm.db))
    monkeypatch.setattr(
        bg.subprocess, "run",
        lambda *a, **k: subprocess.CompletedProcess(
            args=a[0] if a else [], returncode=1, stdout="", stderr="network down"))
    monkeypatch.setattr(bg.sys, "stdin", io.StringIO(_ref_line()))

    assert bg.hook_main([REPO_KEY]) == 1

    err = capsys.readouterr().err
    block_lines = [line for line in err.splitlines() if "[branch-guard] BLOCKED" in line]
    assert len(block_lines) == 1, err
    assert "reason_code=schema-missing" in block_lines[0]
    assert "推送已阻断" in block_lines[0]
    assert "no such table" not in err
    assert "network down" not in err
    debug_messages = [record.getMessage() for record in caplog.records
                      if record.levelno == logging.DEBUG]
    assert any("state read failed" in message for message in debug_messages)


def test_no_guard_errors_emits_no_degrade_alert(monkeypatch, capsys):
    monkeypatch.setattr(bg, "acquire_branch_lease", lambda *a, **k: {"ok": True})
    monkeypatch.setattr(bg, "release_branch_lease", lambda *a, **k: None)
    monkeypatch.setattr(bg, "reconcile_pending", lambda *a, **k: "")
    monkeypatch.setattr(bg, "_fetch_pr_state_via_grape",
                        lambda *a, **k: {"state": "open"})
    monkeypatch.setattr(bg, "record_pending_push", lambda *a, **k: {})
    monkeypatch.setattr(bg.sys, "stdin", io.StringIO(_ref_line()))

    assert bg.hook_main([REPO_KEY]) == 0
    err = capsys.readouterr().err
    assert _guard_warning_payloads(err) == []
    assert "fail_open" not in err


def test_aggregate_alert_write_failure_does_not_block_push(monkeypatch):

    class _Boom:
        def write(self, *a, **k):
            raise RuntimeError("stderr closed")

        def flush(self):
            raise RuntimeError("stderr closed")

    monkeypatch.setattr(bg.sys, "stderr", _Boom())
    bg._emit_stage_degrade_alert(REPO_KEY, [{"stage": "state_read", "error": "x"}])


def test_real_block_still_fail_closed_without_degrade_alert(monkeypatch, capsys):
    monkeypatch.setattr(bg, "acquire_branch_lease", lambda *a, **k: {"ok": True})
    monkeypatch.setattr(bg, "release_branch_lease", lambda *a, **k: None)
    monkeypatch.setattr(bg, "reconcile_pending", lambda *a, **k: "")
    monkeypatch.setattr(bg, "_fetch_pr_state_via_grape",
                        lambda *a, **k: {"state": "merged", "number": 42,
                                         "base": "weekly-mys"})
    monkeypatch.setattr(bg.sys, "stdin", io.StringIO(_ref_line()))

    assert bg.hook_main([REPO_KEY]) == 1
    err = capsys.readouterr().err
    assert "PR #42" in err
    assert _guard_warning_payloads(err) == []
