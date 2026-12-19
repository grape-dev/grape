"""Issue #7595：分支守卫四入口 fail-closed 负向测试（缺表/只读/依赖/降级库）。"""
import contextlib
import io
import sqlite3
import threading

import pytest

from src.domains.runtime import lock_store
from src.domains.runtime.engine import branch_guard as bg
from src.domains.runtime.schema_ddl import (
    BRANCH_GUARD_STATE_DDL, DISTRIBUTED_LOCKS_DDL)

REPO_KEY = "gitcode:owner/repo"
BRANCH = "feat/issue-7595"


@pytest.fixture(autouse=True)
def _reset_state(monkeypatch, tmp_path):
    monkeypatch.setenv(lock_store.LOCK_STORE_PATH_ENV, str(tmp_path / "fb.db"))
    lock_store.reset_degraded_state()
    yield
    lock_store.reset_degraded_state()


def _audits(monkeypatch):
    from src.domains.mgmt import public as mgmt_public
    out = []
    monkeypatch.setattr(
        mgmt_public, "log_audit",
        lambda event_type, **kw: out.append((event_type, kw.get("detail"))))
    return out


def _ref_line(local="local-sha", remote="old-sha"):
    return f"refs/heads/{BRANCH} {local} refs/heads/{BRANCH} {remote}\n"


def _mem_db():
    conn = sqlite3.connect(":memory:")
    conn.execute(DISTRIBUTED_LOCKS_DDL)
    conn.execute(BRANCH_GUARD_STATE_DDL)
    conn.commit()
    return conn


class _MissingTableCursor:
    def execute(self, sql, params=()):
        if "branch_guard_state" in sql or "distributed_locks" in sql:
            raise sqlite3.OperationalError("no such table: branch_guard_state")
        return self._inner.execute(sql, params)

    def __init__(self):
        self._inner = _mem_db().cursor()

    def fetchone(self):
        return self._inner.fetchone()


class _MissingTableDB:
    def __init__(self):
        self._inner = _mem_db()

    def cursor(self):
        return _MissingTableCursor()

    def execute(self, sql, params=()):
        if "branch_guard_state" in sql or "distributed_locks" in sql:
            raise sqlite3.OperationalError("no such table: distributed_locks")
        return self._inner.execute(sql, params)

    def commit(self):
        self._inner.commit()


class _ReadonlyLock:
    _holder = "ro-holder"

    def acquire_lock(self, *a, **k):
        raise sqlite3.OperationalError("attempt to write a readonly database")

    def renew_lock(self, *a, **k):
        return False

    def release_lock(self, *a, **k):
        return None


class _DegradingLock:
    """抢锁时模拟 runtime 原语切换到 worker 本地降级库（本机互斥）。"""

    _holder = "degraded-holder"

    def acquire_lock(self, *a, **k):
        lock_store.mark_degraded("attempt to write a readonly database",
                                 "OperationalError")
        return True

    def renew_lock(self, *a, **k):
        return False

    def release_lock(self, *a, **k):
        return None


class _FreeLock:
    _holder = "free-holder"

    def acquire_lock(self, *a, **k):
        return True

    def renew_lock(self, *a, **k):
        return False

    def release_lock(self, *a, **k):
        return None


def _wire_db(monkeypatch, db_obj=None):
    from src.kernel import session_manager as sm
    conn = db_obj if db_obj is not None else _mem_db()
    monkeypatch.setattr(sm, "db", conn, raising=False)
    monkeypatch.setattr(sm, "db_lock", threading.RLock(), raising=False)
    return conn


def _wire_hook(monkeypatch, db_obj=None):
    from src.kernel import session_manager as sm
    if db_obj is None:
        db_obj = _mem_db()
    monkeypatch.setattr(sm, "db", db_obj, raising=False)
    monkeypatch.setattr(sm, "db_lock", threading.RLock(), raising=False)
    monkeypatch.setattr(bg, "_fetch_pr_state_via_grape", lambda *a, **k: {"state": ""})
    monkeypatch.setattr(bg.sys, "stdin", io.StringIO(_ref_line()))


# ========== 入口① push hook：缺表/只读/依赖 均非成功态 + 原因码 + 审计 ==========

def test_hook_missing_table_is_schema_missing_blocked(monkeypatch, capsys):
    _wire_hook(monkeypatch, _MissingTableDB())
    monkeypatch.setattr(bg, "_lock_module", lambda *a, **k: _FreeLock())
    audits = _audits(monkeypatch)

    assert bg.hook_main([REPO_KEY]) == 1
    err = capsys.readouterr().err
    assert "BLOCKED" in err and "reason_code=schema-missing" in err
    event, detail = audits[-1]
    assert event == "branch_guard_fail_open"
    assert detail["reason_code"] == "schema-missing"
    assert detail["fail_open"] is False
    assert detail["allow_result"] == "blocked"
    assert detail["repo_key"] == REPO_KEY
    assert detail["head_branch"] == BRANCH


def test_hook_readonly_lock_store_is_non_success(monkeypatch, capsys):
    _wire_hook(monkeypatch)
    monkeypatch.setattr(bg, "_lock_module", lambda *a, **k: _ReadonlyLock())
    audits = _audits(monkeypatch)

    assert bg.hook_main([REPO_KEY]) == 1
    err = capsys.readouterr().err
    assert "lock_store_readonly" in err
    assert "推送已阻断" in err or "DEGRADED" in err
    event, detail = audits[-1]
    assert event == "branch_guard_fail_open"
    assert detail["reason_code"] == "lock_store_readonly"
    assert detail["allow_result"] == "blocked"
    assert detail["fail_open"] is False


def test_hook_missing_dependency_is_non_success(monkeypatch, capsys):
    _wire_hook(monkeypatch)
    monkeypatch.setattr(bg, "_missing_hook_deps", lambda: ["src.kernel.lock"])
    audits = _audits(monkeypatch)

    assert bg.hook_main([REPO_KEY]) == 1
    err = capsys.readouterr().err
    assert "BLOCKED" in err and "reason_code=dependency-unavailable" in err
    event, detail = audits[-1]
    assert detail["reason_code"] == "dependency-unavailable"
    assert detail["fail_open"] is False


# ========== 入口② 租约获取：只读/依赖/争用 均 fail-closed ==========

def test_acquire_readonly_returns_non_success_with_reason(monkeypatch):
    _wire_db(monkeypatch)
    monkeypatch.setattr(bg, "_lock_module", lambda *a, **k: _ReadonlyLock())
    lease = bg.acquire_branch_lease(REPO_KEY, BRANCH, task_id="t1")
    assert lease["ok"] is False
    assert lease["reason_code"] == "lock_store_readonly"
    assert lease["degraded"] is True
    assert "跨 worker 互斥退化为本机互斥" in lease["message"]


def test_acquire_schema_missing_returns_non_success(monkeypatch):
    """入口② 租约 API 层：缺表 → ok=False + schema-missing（不依赖 hook 包装）。"""
    _wire_db(monkeypatch, _MissingTableDB())
    monkeypatch.setattr(bg, "_lock_module", lambda *a, **k: _FreeLock())
    audits = _audits(monkeypatch)

    lease = bg.acquire_branch_lease(REPO_KEY, BRANCH, task_id="t1")

    assert lease["ok"] is False
    assert lease["reason_code"] == "schema-missing"
    assert lease["reason"] == "guard_state_unavailable"
    assert lease["lock_key"] == bg.lease_key(REPO_KEY, BRANCH)
    event, detail = audits[-1]
    assert event == "branch_guard_fail_open"
    assert detail["reason_code"] == "schema-missing"
    assert detail["repo_key"] == REPO_KEY
    assert detail["head_branch"] == BRANCH


def test_acquire_lock_module_missing_returns_dependency_unavailable(monkeypatch):
    _wire_db(monkeypatch)
    monkeypatch.setattr(bg, "_lock_module", lambda *a, **k: None)
    lease = bg.acquire_branch_lease(REPO_KEY, BRANCH)
    assert lease["ok"] is False
    assert lease["reason_code"] == "dependency-unavailable"
    assert lease["code"] == bg.ERR_CODE_DEPENDENCY_NOT_ASSEMBLED


def test_acquire_true_contention_stays_branch_locked(monkeypatch):
    _wire_db(monkeypatch)
    monkeypatch.setattr(bg, "_lock_module", lambda *a, **k: _FreeLock())
    monkeypatch.setattr(bg, "_peek_holder", lambda *a, **k: ("other-task:1", 0))
    monkeypatch.setattr(bg, "_lock_module", lambda *a, **k: type(
        "Busy", (), {"_holder": "h", "acquire_lock": lambda s, *a, **k: False,
                     "renew_lock": lambda s, *a, **k: False,
                     "release_lock": lambda s, *a, **k: None})())
    lease = bg.acquire_branch_lease(REPO_KEY, BRANCH)
    assert lease["ok"] is False
    assert lease["reason"] == "branch_locked"
    assert lease["reason_code"] == bg.REASON_CODE_LEASE_REJECTED


class _MissingTableLock:
    """抢锁即撞 ``distributed_locks`` 缺表：API 层必须收敛为 schema-missing。"""

    _holder = "mt-holder"

    def acquire_lock(self, *a, **k):
        raise sqlite3.OperationalError("no such table: distributed_locks")

    def renew_lock(self, *a, **k):
        return False

    def release_lock(self, *a, **k):
        return None


def test_acquire_lock_table_missing_returns_schema_missing(monkeypatch):
    """入口② 抢锁阶段缺表：不抛 DB 异常，返回 ok=False + schema-missing + 审计。"""
    _wire_db(monkeypatch)
    monkeypatch.setattr(bg, "_lock_module", lambda *a, **k: _MissingTableLock())
    audits = _audits(monkeypatch)

    lease = bg.acquire_branch_lease(REPO_KEY, BRANCH, task_id="t1")

    assert lease["ok"] is False
    assert lease["reason_code"] == "schema-missing"
    assert lease["reason"] == "guard_state_unavailable"
    event, detail = audits[-1]
    assert event == "branch_guard_fail_open"
    assert detail["reason_code"] == "schema-missing"
    assert detail["stage"] == "acquire"
    assert detail["repo_key"] == REPO_KEY
    assert detail["head_branch"] == BRANCH


# ========== 入口③ 漂移校验：状态查询异常不得当空状态放行 ==========

def test_check_push_allowed_state_error_is_blocked_with_reason_code(monkeypatch):
    def _boom(*a, **k):
        raise bg.BranchGuardStateError("schema-missing", "no such table")

    monkeypatch.setattr(bg, "load_lease_state", _boom)
    verdict = bg.check_push_allowed(REPO_KEY, BRANCH, remote_sha="bbb")
    assert verdict["allowed"] is False
    assert verdict["reason_code"] == "schema-missing"
    assert verdict["reason"] == "guard_state_unavailable"


def test_reconcile_pending_propagates_state_error(monkeypatch):
    def _boom(*a, **k):
        raise bg.BranchGuardStateError("lock_store_readonly", "readonly")

    monkeypatch.setattr(bg, "load_lease_state", _boom)
    with pytest.raises(bg.BranchGuardStateError) as ei:
        bg.reconcile_pending(REPO_KEY, BRANCH, "remote")
    assert ei.value.reason_code == "lock_store_readonly"


def test_preflight_and_guarded_push_state_error_non_success(monkeypatch):
    monkeypatch.setattr(bg, "resolve_remote_head", lambda *a, **k: "remote-sha")
    monkeypatch.setattr(bg, "fetch_pr_state", lambda *a, **k: {"state": ""})

    def _boom(*a, **k):
        raise bg.BranchGuardStateError("schema-missing",
                                       "no such table: branch_guard_state")

    monkeypatch.setattr(bg, "load_lease_state", _boom)
    pre = bg.preflight_push(REPO_KEY, BRANCH, token="t")
    assert pre["allowed"] is False
    assert pre["reason_code"] == "schema-missing"

    got = bg.guarded_push(REPO_KEY, BRANCH, "/tmp", token="t")
    assert got["ok"] is False
    assert got["reason_code"] == "schema-missing"


def test_preflight_pr_query_error_is_blocked(monkeypatch):
    """入口③：PR 查询异常不得当「无 PR」放行（Issue #7595）。"""
    monkeypatch.setattr(bg, "resolve_remote_head", lambda *a, **k: "remote-sha")

    def _boom(*a, **k):
        raise RuntimeError("pr api down")

    monkeypatch.setattr(bg, "fetch_pr_state", _boom)
    pre = bg.preflight_push(REPO_KEY, BRANCH, token="t")
    assert pre["allowed"] is False
    assert pre["reason_code"] == "runtime-error"
    assert pre["reason"] == "guard_state_unavailable"


def test_hook_pr_query_error_is_blocked(monkeypatch, capsys):
    """入口③（钩子）：grape PR 查询异常 → rc=1 + 原因码 + 审计。"""
    _wire_hook(monkeypatch)
    monkeypatch.setattr(bg, "_lock_module", lambda *a, **k: _FreeLock())

    def _boom(*a, **k):
        raise RuntimeError("grape pr query down")

    monkeypatch.setattr(bg, "_fetch_pr_state_via_grape", _boom)
    audits = _audits(monkeypatch)

    assert bg.hook_main([REPO_KEY]) == 1
    err = capsys.readouterr().err
    assert "BLOCKED" in err and "reason_code=runtime-error" in err
    event, detail = audits[-1]
    assert event == "branch_guard_fail_open"
    assert detail["reason_code"] == "runtime-error"
    assert detail["fail_open"] is False


def test_repush_guarded_push_keeps_guard_reason_code(monkeypatch):
    """入口③（repush）：阻断原因码必须回传到结果体，不得只剩文案。"""
    from src.domains.runtime.engine import repogit

    monkeypatch.setattr(bg, "fetch_pr_state", lambda *a, **k: {"state": ""})
    monkeypatch.setattr(bg, "load_lease_state",
                        lambda *a, **k: {"expected_remote_sha": ""})
    monkeypatch.setattr(bg, "check_push_allowed", lambda *a, **k: {
        "allowed": False, "reason": "guard_state_unavailable",
        "reason_code": "schema-missing", "message": "no table"})

    out, err = repogit._repush_guarded_push(
        base=".", url="https://example/repo.git", head_sha="h",
        target_branch=BRANCH, remote_tip="r", token="t",
        repo_key=REPO_KEY, dry_run=True)
    assert out is None
    assert err[0] == "guard_blocked" and err[2] == "schema-missing"
    body = repogit._apply_repush_error({}, err)
    assert body["reason_code"] == "schema-missing"


# ========== 入口④ 降级库回落：进入本地库仍写原因码+审计+非成功 ==========

def test_degraded_store_fallback_is_blocked_and_audited(monkeypatch, capsys):
    _wire_hook(monkeypatch)
    monkeypatch.setattr(bg, "_lock_module", lambda *a, **k: _DegradingLock())
    audits = _audits(monkeypatch)

    lease = bg.acquire_branch_lease(REPO_KEY, BRANCH, task_id="t1")
    assert lease["ok"] is False
    assert lease["reason_code"] == "lock_store_readonly"
    assert "跨 worker 互斥退化为本机互斥" in lease["message"]
    assert any(d.get("reason_code") == "lock_store_readonly"
               for _e, d in audits)

    capsys.readouterr()
    assert bg.hook_main([REPO_KEY]) == 1
    err = capsys.readouterr().err
    assert "lock_store_readonly" in err
    event, detail = audits[-1]
    assert event == "branch_guard_fail_open"
    assert detail["reason_code"] == "lock_store_readonly"
    assert detail["fail_open"] is False


def test_degraded_store_block_releases_acquired_lease(monkeypatch):
    """入口④：降级库阻断出口必须释放已获取的租约，否则该分支锁滞留至 TTL。"""
    released = []

    class _RecordingDegradingLock(_DegradingLock):
        def release_lock(self, *a, **k):
            released.append((a, k))

    _wire_db(monkeypatch)
    monkeypatch.setattr(bg, "_lock_module", lambda *a, **k: _RecordingDegradingLock())

    lease = bg.acquire_branch_lease(REPO_KEY, BRANCH, task_id="t1")

    assert lease["ok"] is False
    assert lease["reason_code"] == "lock_store_readonly"
    assert released, "阻断出口未释放租约 → 锁滞留至 TTL"


def test_degraded_store_contention_reports_lock_store_readonly(monkeypatch):
    """入口④：降级库里租约仍被占用时按 lock_store_readonly 落审计，不报 branch_locked。"""
    class _DegradedBusyLock:
        _holder = "degraded-busy"

        def acquire_lock(self, *a, **k):
            lock_store.mark_degraded("attempt to write a readonly database",
                                     "OperationalError")
            return False

        def renew_lock(self, *a, **k):
            return False

        def release_lock(self, *a, **k):
            return None

    _wire_db(monkeypatch)
    monkeypatch.setattr(bg, "_lock_module", lambda *a, **k: _DegradedBusyLock())
    audits = _audits(monkeypatch)

    lease = bg.acquire_branch_lease(REPO_KEY, BRANCH, task_id="t1")

    assert lease["ok"] is False
    assert lease["reason_code"] == "lock_store_readonly"
    assert lease["reason"] != "branch_locked"
    assert "降级库中该分支租约仍被占用" in lease["message"]
    event, detail = audits[-1]
    assert event == "branch_guard_fail_open"
    assert detail["reason_code"] == "lock_store_readonly"
    assert detail["stage"] == "acquire"


def test_lock_store_fallback_path_skips_unreadable_task_tmpdir(monkeypatch):
    import tempfile
    monkeypatch.delenv(lock_store.LOCK_STORE_PATH_ENV, raising=False)
    monkeypatch.setenv("TASK_TMPDIR", "/nonexistent/msys/path-for-native-python")
    for k in ("TMPDIR", "TEMP", "TMP"):
        monkeypatch.delenv(k, raising=False)
    path = lock_store.fallback_path()
    assert path.startswith(tempfile.gettempdir())
    assert "/nonexistent/" not in path