"""Issue #7422：分支守卫锁库只读 —— 装配可写降级 + 出口显式化。

覆盖 Spec R4 三变体：
- 只读锁库：push 结果可判定（DEGRADED + reason_code=lock_store_readonly 进 stderr /
  任务日志 / 审计事件 branch_guard_fail_open），不再是无标记 fail-open；
- 表缺失（#7196 出口）：保持 fail-open 但 reason_code=schema-missing，事件名与 #7196 同通道；
- 正常可写：租约获取/续期/互斥/漂移判定 PASS，不标降级、不写 fail-open 审计。
另验证 R1：主锁库只读时 runtime 锁原语切 worker 本地可写降级库（不依赖挂载可写）。
"""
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


def test_fail_open_reason_codes_distinguish_readonly_from_schema():
    from src.kernel.ports._base import PortNotBound

    assert bg._fail_open_reason_code(
        sqlite3.OperationalError("attempt to write a readonly database")
    ) == bg.REASON_CODE_LOCK_STORE_READONLY
    assert bg._fail_open_reason_code(
        sqlite3.OperationalError("no such table: distributed_locks")
    ) == bg.REASON_CODE_SCHEMA_MISSING
    assert bg._fail_open_reason_code(PortNotBound("pipeline")) == "dependency-unavailable"
    assert bg._fail_open_reason_code(RuntimeError("socket closed")) == "runtime-error"


def test_hook_main_readonly_lease_emits_degraded_marker_and_audit(monkeypatch, capsys):
    from src.domains.runtime import public as _rp
    from src.kernel import session_manager as sm

    conn = sqlite3.connect(":memory:")
    from src.domains.runtime.schema_ddl import (
        _BRANCH_GUARD_STATE_DDL, _DISTRIBUTED_LOCKS_DDL)
    conn.execute(_DISTRIBUTED_LOCKS_DDL)
    conn.execute(_BRANCH_GUARD_STATE_DDL)
    conn.commit()
    monkeypatch.setattr(sm, "db", conn, raising=False)
    monkeypatch.setattr(sm, "db_lock", threading.RLock(), raising=False)
    monkeypatch.setattr(bg, "_lock_module", lambda *a, **k: _ReadonlyLock())
    monkeypatch.setattr(bg, "_fetch_pr_state_via_grape",
                        lambda *a, **k: {"state": ""})
    monkeypatch.setattr(bg.sys, "stdin", io.StringIO(_ref_line()))
    audits = _capture_audit(monkeypatch)

    assert bg.hook_main([REPO_KEY]) == 0

    err = capsys.readouterr().err
    assert "DEGRADED" in err
    assert "reason_code=lock_store_readonly" in err
    assert "推送已放行（fail-open）" not in err
    assert "exception_type=OperationalError" in err

    event, detail = audits[-1]
    assert event == "branch_guard_fail_open"
    assert detail["reason_code"] == "lock_store_readonly"
    assert detail["allow_result"] == "degraded_allowed"
    assert detail["fail_open"] is True
    assert detail["exception_type"] == "OperationalError"


def test_hook_main_missing_lock_table_is_schema_missing_variant(monkeypatch, capsys):
    """#7196 表缺失变体：fail-open 保留，但用同一事件通道 + schema-missing 原因码。"""
    def _boom(*a, **k):
        raise sqlite3.OperationalError("no such table: distributed_locks")

    monkeypatch.setattr(bg, "acquire_branch_lease", _boom)
    monkeypatch.setattr(bg.sys, "stdin", io.StringIO(_ref_line()))
    audits = _capture_audit(monkeypatch)

    assert bg.hook_main([REPO_KEY]) == 0

    err = capsys.readouterr().err
    assert "推送已放行（fail-open）" in err
    assert "reason_code=schema-missing" in err
    assert "exception_type=OperationalError" in err
    assert "no such table" not in err

    event, detail = audits[-1]
    assert event == "branch_guard_fail_open"
    assert detail["reason_code"] == "schema-missing"
    assert detail["allow_result"] == "allowed"


class _ReadOnlyDB:
    """主库只读桩：任何写语句都抛 SQLite READONLY，读不做。"""

    def __init__(self):
        self.rollbacks = 0

    def cursor(self):
        raise sqlite3.OperationalError("attempt to write a readonly database")

    def execute(self, *a, **k):
        raise sqlite3.OperationalError("attempt to write a readonly database")

    def commit(self):
        raise sqlite3.OperationalError("attempt to write a readonly database")

    def rollback(self):
        self.rollbacks += 1


def test_readonly_lock_store_switches_to_worker_local_writable_store(
        monkeypatch, tmp_path):
    """R1：主锁库只读时 runtime 锁原语切 worker 本地可写降级库，租约照常生效。"""
    from src.api import contracts_wiring
    from src.kernel import session_manager as sm

    contracts_wiring.ensure_bound()
    ro_db = _ReadOnlyDB()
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
    assert lease["ok"] is True
    assert lease.get("degraded") is True
    assert lease["reason_code"] == bg.REASON_CODE_LOCK_STORE_READONLY
    assert lease["exception_type"] == "OperationalError"
    assert lease["message"].startswith("[DEGRADED][lock_store_readonly]")


def test_normal_writable_store_lease_and_drift_pass_no_degrade(monkeypatch):
    """R4 正常可写变体：租约获取/续期/互斥/漂移 PASS，不标降级、不写 fail-open 审计。"""
    from src.api import contracts_wiring
    from src.kernel import session_manager as sm
    from src.domains.runtime.schema_ddl import (
        _BRANCH_GUARD_STATE_DDL, _DISTRIBUTED_LOCKS_DDL)

    contracts_wiring.ensure_bound()
    conn = sqlite3.connect(":memory:")
    conn.execute(_DISTRIBUTED_LOCKS_DDL)
    conn.execute(_BRANCH_GUARD_STATE_DDL)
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

    # 同任务重入 = 续期成功
    again = bg.acquire_branch_lease(REPO_KEY, BRANCH, task_id="task-a")
    assert again["ok"] is True and not again.get("degraded")

    # 另一任务被互斥阻断（真实校验失败，非降级）
    other = bg.acquire_branch_lease(REPO_KEY, BRANCH, task_id="task-b")
    assert other["ok"] is False and other["reason"] == "branch_locked"

    # 漂移判定：正常可写且 expected == remote → PASS
    verdict = bg.check_push_allowed(REPO_KEY, BRANCH, remote_sha="remote-1",
                                    expected_remote_sha="remote-1")
    assert verdict["allowed"] is True and verdict["reason"] == "ok"

    bg.release_branch_lease(REPO_KEY, BRANCH, task_id="task-a")
    assert not lock_store.is_degraded()
    assert audits == []