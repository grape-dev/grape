import contextlib
import io
import sqlite3
import threading
import time

import pytest

from src.domains.runtime import lock_store
from src.domains.runtime import public as runtime_public
from src.domains.runtime.engine import branch_guard as bg

REPO_KEY = "gitcode:owner/repo"
BRANCH = "feat/issue-7422"


@pytest.fixture(autouse=True)
def _reset_lock_store(monkeypatch, tmp_path):
    monkeypatch.setenv(lock_store.LOCK_STORE_PATH_ENV, str(tmp_path / "guard-locks.db"))
    lock_store.reset_degraded_state()
    monkeypatch.setattr(bg, "check_pushed_head_ref", lambda *a, **k: {
        "checked": False, "ok": True, "reason": "no_marker", "head_ref": ""})
    yield
    lock_store.reset_degraded_state()


def _ref_line(local="local-sha", remote="old-sha", branch=BRANCH):
    return f"refs/heads/{branch} {local} refs/heads/{branch} {remote}\n"


def _capture_audit(monkeypatch):
    audits = []
    from src.domains.mgmt import public as mgmt_public
    monkeypatch.setattr(
        mgmt_public, "log_audit",
        lambda event_type, **kw: audits.append((event_type, kw.get("detail"))))
    return audits


class _ReadonlyLock:
    _holder = "readonly-holder"

    def acquire_lock(self, *a, **k):
        raise sqlite3.OperationalError("attempt to write a readonly database")

    def renew_lock(self, *a, **k):
        return False

    def release_lock(self, *a, **k):
        return None


def _make_readonly_db(path):
    from src.domains.runtime.schema_ddl import (
        BRANCH_GUARD_STATE_DDL, DISTRIBUTED_LOCKS_DDL)
    conn = sqlite3.connect(str(path))
    conn.execute(DISTRIBUTED_LOCKS_DDL)
    conn.execute(BRANCH_GUARD_STATE_DDL)
    conn.commit()
    conn.close()
    return sqlite3.connect(f"file:{path}?mode=ro", uri=True)


def test_reason_codes_distinguish_readonly_from_schema():
    from src.kernel.ports._base import PortNotBound

    assert bg._reason_code_for_exception(
        sqlite3.OperationalError("attempt to write a readonly database")
    ) == bg.REASON_CODE_LOCK_STORE_READONLY
    assert bg._reason_code_for_exception(
        sqlite3.OperationalError("no such table: distributed_locks")
    ) == bg.REASON_CODE_SCHEMA_MISSING
    assert bg._reason_code_for_exception(PortNotBound("pipeline")) == "dependency-unavailable"
    assert bg._reason_code_for_exception(RuntimeError("socket closed")) == "runtime-error"


def test_hook_main_readonly_lease_emits_degraded_marker_and_audit(monkeypatch, capsys):
    from src.domains.runtime import public as _rp
    from src.kernel import session_manager as sm

    conn = sqlite3.connect(":memory:")
    from src.domains.runtime.schema_ddl import (
        BRANCH_GUARD_STATE_DDL, DISTRIBUTED_LOCKS_DDL)
    conn.execute(DISTRIBUTED_LOCKS_DDL)
    conn.execute(BRANCH_GUARD_STATE_DDL)
    conn.commit()
    monkeypatch.setattr(sm, "db", conn, raising=False)
    monkeypatch.setattr(sm, "db_lock", threading.RLock(), raising=False)
    monkeypatch.setattr(bg, "_lock_module", lambda *a, **k: _ReadonlyLock())
    monkeypatch.setattr(bg, "_fetch_pr_state_via_grape",
                        lambda *a, **k: {"state": ""})
    monkeypatch.setattr(bg.sys, "stdin", io.StringIO(_ref_line()))
    audits = _capture_audit(monkeypatch)

    assert bg.hook_main([REPO_KEY]) == 1

    err = capsys.readouterr().err
    assert "DEGRADED" in err
    assert "reason_code=lock_store_readonly" in err
    assert "推送已阻断" in err
    assert "exception_type=OperationalError" in err

    event, detail = audits[-1]
    assert event == "branch_guard_fail_open"
    assert detail["reason_code"] == "lock_store_readonly"
    assert detail["allow_result"] == "blocked"
    assert detail["fail_open"] is False
    assert detail["exception_type"] == "OperationalError"


def test_hook_main_fallback_store_failure_keeps_degraded_marker(
        monkeypatch, capsys, tmp_path):
    from src.api import contracts_wiring
    from src.kernel import session_manager as sm

    contracts_wiring.ensure_bound()
    ro_db = _make_readonly_db(tmp_path / "main-ro-fail.db")
    monkeypatch.setattr(sm, "db", ro_db, raising=False)
    monkeypatch.setattr(sm, "db_lock", threading.RLock(), raising=False)
    monkeypatch.setattr(bg, "_lock_module", lambda *a, **k: __import__(
        "src.kernel.lock", fromlist=["x"]))
    monkeypatch.setattr(bg, "_ensure_guard_ports_bound", lambda: True)

    @contextlib.contextmanager
    def _fallback_boom():
        raise FileExistsError("fallback lock directory unavailable")
        yield

    monkeypatch.setattr(lock_store, "fallback_tx", _fallback_boom)
    monkeypatch.setattr(bg, "_fetch_pr_state_via_grape",
                        lambda *a, **k: {"state": ""})
    monkeypatch.setattr(bg.sys, "stdin", io.StringIO(_ref_line()))
    audits = _capture_audit(monkeypatch)

    assert bg.hook_main([REPO_KEY]) == 1

    err = capsys.readouterr().err
    assert "DEGRADED" in err
    assert "reason_code=lock_store_readonly" in err
    assert "exception_type=FileExistsError" in err

    event, detail = audits[-1]
    assert event == "branch_guard_fail_open"
    assert detail["reason_code"] == "lock_store_readonly"
    assert detail["allow_result"] == "blocked"
    assert detail["fail_open"] is False
    assert detail["exception_type"] == "FileExistsError"


def test_hook_main_missing_lock_table_is_schema_missing_variant(monkeypatch, capsys):
    def _boom(*a, **k):
        raise sqlite3.OperationalError("no such table: distributed_locks")

    monkeypatch.setattr(bg, "acquire_branch_lease", _boom)
    monkeypatch.setattr(bg.sys, "stdin", io.StringIO(_ref_line()))
    audits = _capture_audit(monkeypatch)

    assert bg.hook_main([REPO_KEY]) == 1

    err = capsys.readouterr().err
    assert "推送已阻断" in err
    assert "reason_code=schema-missing" in err
    assert "exception_type=OperationalError" in err
    assert "no such table" not in err

    event, detail = audits[-1]
    assert event == "branch_guard_fail_open"
    assert detail["reason_code"] == "schema-missing"
    assert detail["allow_result"] == "blocked"
    assert detail["fail_open"] is False


def test_readonly_lock_store_switches_to_worker_local_writable_store(
        monkeypatch, tmp_path):
    from src.api import contracts_wiring
    from src.kernel import session_manager as sm

    contracts_wiring.ensure_bound()
    ro_db = _make_readonly_db(tmp_path / "main-ro.db")
    assert ro_db.execute("SELECT COUNT(*) FROM distributed_locks").fetchone()[0] == 0
    monkeypatch.setattr(sm, "db", ro_db, raising=False)
    monkeypatch.setattr(sm, "db_lock", threading.RLock(), raising=False)
    monkeypatch.setattr(bg, "_lock_module", lambda *a, **k: __import__(
        "src.kernel.lock", fromlist=["x"]))
    monkeypatch.setattr(bg, "_ensure_guard_ports_bound", lambda: True)

    now = int(time.time())
    assert runtime_public.acquire_distributed_lock("k1", "holder", 60, now) is True
    assert lock_store.is_degraded() is True
    assert lock_store.degraded_state()["path"] == str(tmp_path / "guard-locks.db")
    assert runtime_public.renew_distributed_lock("k1", "holder", 60, now + 1) is True
    assert runtime_public.release_distributed_lock("k1", "holder") == 1

    lease = bg.acquire_branch_lease(REPO_KEY, BRANCH, task_id="t_task")
    assert lease["ok"] is False
    assert lease.get("degraded") is True
    assert lease["reason_code"] == bg.REASON_CODE_LOCK_STORE_READONLY
    assert lease["exception_type"] == "OperationalError"
    assert lease["message"].startswith("[DEGRADED][lock_store_readonly]")


def test_normal_writable_store_lease_and_drift_pass_no_degrade(monkeypatch):
    from src.api import contracts_wiring
    from src.kernel import session_manager as sm
    from src.domains.runtime.schema_ddl import (
        BRANCH_GUARD_STATE_DDL, DISTRIBUTED_LOCKS_DDL)

    contracts_wiring.ensure_bound()
    conn = sqlite3.connect(":memory:")
    conn.execute(DISTRIBUTED_LOCKS_DDL)
    conn.execute(BRANCH_GUARD_STATE_DDL)
    conn.commit()
    monkeypatch.setattr(sm, "db", conn, raising=False)
    monkeypatch.setattr(sm, "db_lock", threading.RLock(), raising=False)
    audits = _capture_audit(monkeypatch)

    first = bg.acquire_branch_lease(REPO_KEY, BRANCH, task_id="task-a",
                                    expected_remote_sha="remote-1")
    assert first["ok"] is True
    assert not first.get("degraded")
    assert first.get("holder", "").startswith("task-a:")
    assert first["expected_remote_sha"] == "remote-1"

    again = bg.acquire_branch_lease(REPO_KEY, BRANCH, task_id="task-a")
    assert again["ok"] is True and not again.get("degraded")

    other = bg.acquire_branch_lease(REPO_KEY, BRANCH, task_id="task-b")
    assert other["ok"] is False and other["reason"] == "branch_locked"

    verdict = bg.check_push_allowed(REPO_KEY, BRANCH, remote_sha="remote-1",
                                    expected_remote_sha="remote-1")
    assert verdict["allowed"] is True and verdict["reason"] == "ok"

    bg.release_branch_lease(REPO_KEY, BRANCH, task_id="task-a")
    assert not lock_store.is_degraded()
    assert audits == []


def test_readonly_lease_exposes_structured_lock_store_diagnostics(
        monkeypatch, tmp_path):
    from src.api import contracts_wiring
    from src.kernel import session_manager as sm
    from src.domains.runtime.schema_ddl import (
        BRANCH_GUARD_STATE_DDL, DISTRIBUTED_LOCKS_DDL)

    contracts_wiring.ensure_bound()
    store_path = tmp_path / "sessions.db"
    conn = sqlite3.connect(str(store_path))
    conn.execute(DISTRIBUTED_LOCKS_DDL)
    conn.execute(BRANCH_GUARD_STATE_DDL)
    conn.commit()
    conn.close()
    ro_db = sqlite3.connect(f"file:{store_path}?mode=ro", uri=True)
    monkeypatch.setenv("DEVOPS_DB_PATH", str(store_path))
    monkeypatch.setattr(sm, "db", ro_db, raising=False)
    monkeypatch.setattr(sm, "db_lock", threading.RLock(), raising=False)
    monkeypatch.setattr(bg, "_lock_module", lambda *a, **k: __import__(
        "src.kernel.lock", fromlist=["x"]))
    monkeypatch.setattr(bg, "_ensure_guard_ports_bound", lambda: True)
    audits = _capture_audit(monkeypatch)

    lease = bg.acquire_branch_lease(REPO_KEY, BRANCH, task_id="t_task")

    assert lease["ok"] is False
    assert lease["reason_code"] == bg.REASON_CODE_LOCK_STORE_READONLY
    assert lease["lock_store_path"] == str(store_path)
    assert lease["readonly_reason"]
    assert lease["repair_action"]
    assert lease.get("fallback_path")
    event, detail = audits[-1]
    assert event == "branch_guard_fail_open"
    assert detail["lock_store_path"] == str(store_path)
    assert detail["readonly_reason"] == lease["readonly_reason"]
    assert detail["repair_action"] == lease["repair_action"]


def test_lock_store_recovery_allows_lease_and_drift_after_writable_restored(
        monkeypatch, tmp_path):
    from src.api import contracts_wiring
    from src.kernel import session_manager as sm
    from src.domains.runtime.schema_ddl import (
        BRANCH_GUARD_STATE_DDL, DISTRIBUTED_LOCKS_DDL)

    contracts_wiring.ensure_bound()
    ro_db = _make_readonly_db(tmp_path / "main-ro.db")
    monkeypatch.setattr(sm, "db", ro_db, raising=False)
    monkeypatch.setattr(sm, "db_lock", threading.RLock(), raising=False)
    monkeypatch.setattr(bg, "_lock_module", lambda *a, **k: __import__(
        "src.kernel.lock", fromlist=["x"]))
    monkeypatch.setattr(bg, "_ensure_guard_ports_bound", lambda: True)
    audits = _capture_audit(monkeypatch)

    blocked = bg.acquire_branch_lease(REPO_KEY, BRANCH, task_id="t_task")
    assert blocked["ok"] is False
    assert blocked["reason_code"] == bg.REASON_CODE_LOCK_STORE_READONLY
    assert lock_store.is_degraded() is True

    writable = sqlite3.connect(":memory:")
    writable.execute(DISTRIBUTED_LOCKS_DDL)
    writable.execute(BRANCH_GUARD_STATE_DDL)
    writable.commit()
    monkeypatch.setattr(sm, "db", writable, raising=False)

    recovered = bg.acquire_branch_lease(
        REPO_KEY, BRANCH, task_id="t_task", expected_remote_sha="remote-9")
    assert recovered["ok"] is True
    assert not recovered.get("degraded")
    assert recovered["expected_remote_sha"] == "remote-9"
    assert lock_store.is_degraded() is False

    verdict = bg.check_push_allowed(
        REPO_KEY, BRANCH, remote_sha="remote-9", expected_remote_sha="remote-9")
    assert verdict["allowed"] is True and verdict["reason"] == "ok"
    assert len(audits) == 1


class _ReadonlyRaisingLock:
    _holder = "readonly-holder"

    def __init__(self, message):
        self._message = message

    def acquire_lock(self, *a, **k):
        raise RuntimeError(self._message)

    def renew_lock(self, *a, **k):
        return False

    def release_lock(self, *a, **k):
        return None


@pytest.mark.parametrize("message,expected_cause,expected_repair_marker", [
    ("The MySQL server is running with the --read-only option "
     "so it cannot execute this statement",
     lock_store.READONLY_CAUSE_MYSQL, "read_only"),
    ("Cannot execute statement in a read only transaction",
     lock_store.READONLY_CAUSE_TRANSACTION, "只读事务"),
])
def test_lease_readonly_cause_not_masked_by_generic_reason_in_alert(
        monkeypatch, capsys, tmp_path, message, expected_cause,
        expected_repair_marker):
    from src.kernel import session_manager as sm
    from src.domains.runtime.schema_ddl import (
        BRANCH_GUARD_STATE_DDL, DISTRIBUTED_LOCKS_DDL)

    store_path = tmp_path / "sessions.db"
    monkeypatch.setenv("DEVOPS_DB_PATH", str(store_path))
    conn = sqlite3.connect(":memory:")
    conn.execute(DISTRIBUTED_LOCKS_DDL)
    conn.execute(BRANCH_GUARD_STATE_DDL)
    conn.commit()
    monkeypatch.setattr(sm, "db", conn, raising=False)
    monkeypatch.setattr(sm, "db_lock", threading.RLock(), raising=False)
    monkeypatch.setattr(bg, "_lock_module",
                        lambda *a, **k: _ReadonlyRaisingLock(message))
    audits = _capture_audit(monkeypatch)

    lease = bg.acquire_branch_lease(REPO_KEY, BRANCH, task_id="t_task")

    assert lease["ok"] is False
    assert lease["reason_code"] == bg.REASON_CODE_LOCK_STORE_READONLY
    assert lease["reason"] == bg.DEGRADED_REASON_LOCK_STORE_READONLY
    assert lease["lock_store_path"] == str(store_path)
    assert lease["readonly_reason"] == expected_cause
    assert expected_repair_marker in lease["repair_action"]

    bg._lock_store_readonly_decision(
        REPO_KEY, BRANCH, lease.get("reason", ""),
        lease.get("exception_type", ""),
        diagnostics=bg._lease_lock_store_diagnostics(lease))
    err = capsys.readouterr().err
    assert f"readonly_reason={expected_cause}" in err
    event, detail = audits[-1]
    assert event == "branch_guard_fail_open"
    assert detail["readonly_reason"] == expected_cause
    assert detail["repair_action"] == lease["repair_action"]
    assert detail["lock_store_path"] == str(store_path)

    bg._lock_store_readonly_decision(
        REPO_KEY, BRANCH, lease.get("reason", ""),
        lease.get("exception_type", ""))
    err2 = capsys.readouterr().err
    assert f"readonly_reason={expected_cause}" in err2
    event2, detail2 = audits[-1]
    assert event2 == "branch_guard_fail_open"
    assert detail2["readonly_reason"] == expected_cause
    assert detail2["repair_action"] == lease["repair_action"]


def test_lock_store_diagnostics_prefers_degraded_raw_text_over_generic_reason(
        monkeypatch, tmp_path):
    store_path = tmp_path / "sessions.db"
    monkeypatch.setenv("DEVOPS_DB_PATH", str(store_path))
    lock_store.reset_degraded_state()
    lock_store.mark_degraded(
        "Cannot execute statement in a read only transaction", "OperationalError")
    try:
        diag = lock_store.diagnostics(
            reason="guard_lock_store_readonly",
            exception_type="OperationalError")
    finally:
        lock_store.reset_degraded_state()
    assert diag["readonly_reason"] == lock_store.READONLY_CAUSE_TRANSACTION
    assert "只读事务" in diag["repair_action"]
