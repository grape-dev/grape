"""Issue #7196：分支守卫 fail-open —— no such table: distributed_locks。

表此前只登记在老轨 ``db_setup._NEW_TABLES``：存量库被 legacy-stamp 盖章后老轨不再执行，
worker 独立进程也不跑域迁移，守卫经 ``src.kernel.lock`` 抢锁时抛
``no such table: distributed_locks``，异常被 fail-open 吞掉 —— 租约/漂移校验实际
从未生效，日志也看不出「放行的原因是缺表」。

本文件按真实路径验收：迁移补存量库、启动自检补 worker 本地库、SKIP/归属守卫生效、
缺表时放行可归因、表在位时租约真的互斥。
"""
import io
import logging
import sqlite3
import threading

import pytest

from src.domains.runtime import distributed_locks_schema as dls
from src.domains.runtime.engine import branch_guard as bg

REPO_KEY = "gitcode:owner/repo"
BRANCH = "feat/issue-7196"


def _db():
    """用例内独立的内存库：不碰共享测试库，也不留跨用例状态。"""
    return sqlite3.connect(":memory:")


def _table_present(conn) -> bool:
    return bool(conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' "
        "AND name='distributed_locks'").fetchone())


def _use_process_db(monkeypatch, conn):
    """把进程库与进程锁切到本用例连接（守卫经 owner_db 回落时读的就是这两个符号）。"""
    import src.kernel.session_manager as sm
    monkeypatch.setattr(sm, "db", conn, raising=False)
    monkeypatch.setattr(sm, "db_lock", threading.RLock(), raising=False)


@pytest.fixture
def process_db(monkeypatch):
    from src.api import contracts_wiring
    import src.kernel.session_manager as sm

    contracts_wiring.ensure_bound()
    conn = _db()
    _use_process_db(monkeypatch, conn)
    monkeypatch.setattr(sm, "_schema_bootstrapped", False)
    return conn


def test_fresh_install_creates_table_with_all_columns():
    conn = _db()
    assert dls.ensure_distributed_locks(conn) == dls.CREATED
    assert _table_present(conn)
    assert dls.verify_distributed_locks(conn) == list(dls.COLUMNS)


def test_ensure_is_idempotent_on_existing_table():
    conn = _db()
    dls.ensure_distributed_locks(conn)
    assert dls.ensure_distributed_locks(conn) == dls.PRESENT


def test_registered_migration_backfills_table_missing_in_stamped_db(monkeypatch):
    """存量库（已有版本台账、缺这张表）由注册式迁移补齐；post_check 通过才盖章。"""
    from src.api import db_setup

    conn = _db()
    monkeypatch.setattr(db_setup, "_migration_conn", lambda *a, **k: conn)
    mig = next(m for m in db_setup._MIGRATIONS if m.version == "202612240004")
    assert mig.domains == ("runtime",), "distributed_locks 归 runtime，迁移只能在该域跑"

    mig.fn()
    assert _table_present(conn)
    assert mig.post_check() == list(dls.COLUMNS)

    empty = _db()
    monkeypatch.setattr(db_setup, "_migration_conn", lambda *a, **k: empty)
    with pytest.raises(RuntimeError, match="post_check 未收敛"):
        mig.post_check()


def test_migration_executor_runs_and_stamps_distributed_locks_migration(tmp_path, monkeypatch):
    from src.api import db_setup

    conn = sqlite3.connect(str(tmp_path / "mig.db"))
    conn.execute(db_setup._SCHEMA_MIGRATIONS_DDL)
    conn.execute(
        "INSERT INTO grape_t_schema_migrations (version, name, kind, applied_at) "
        "VALUES (?, ?, 'legacy-stamp', '2026-10-30 00:00:00')",
        (db_setup._LEGACY_STAMP_VERSION, db_setup._LEGACY_STAMP_NAME))
    conn.commit()
    monkeypatch.setattr(db_setup, "_migration_conn", lambda *a, **k: conn)
    mig = next(m for m in db_setup._MIGRATIONS if m.version == "202612240004")

    try:
        db_setup._run_migrations_with_conn(conn, registry=[mig])
        assert _table_present(conn)
        row = conn.execute(
            "SELECT name FROM grape_t_schema_migrations WHERE version=?",
            ("202612240004",)).fetchone()
        assert row and row[0] == mig.name
    finally:
        conn.close()


def test_bootstrap_entry_creates_worker_local_table(process_db, caplog):
    """worker 独立进程不跑域迁移：既有启动入口内自检补建并记 created。"""
    import src.kernel.session_manager as sm

    with caplog.at_level(logging.INFO):
        sm._bootstrap_domain_schema()

    assert _table_present(process_db)
    assert any("schema self-check: distributed_locks created" in r.message
               for r in caplog.records), [r.message for r in caplog.records]


def test_bootstrap_self_check_skips_when_db_init_disabled(process_db, monkeypatch, caplog):
    import src.kernel.session_manager as sm

    monkeypatch.setenv("GRAPE_SKIP_DB_INIT", "1")
    with caplog.at_level(logging.INFO):
        sm._bootstrap_domain_schema()

    assert not _table_present(process_db)
    assert any("schema self-check: distributed_locks skipped" in r.message
               for r in caplog.records), [r.message for r in caplog.records]


def test_skip_db_init_suppresses_ddl(monkeypatch):
    monkeypatch.setenv("GRAPE_SKIP_DB_INIT", "1")
    conn = _db()
    assert dls.ensure_distributed_locks(conn) == dls.SKIPPED
    assert not _table_present(conn)


def test_ownership_guard_skips_non_runtime_process(monkeypatch):
    """分库模式下 mgmt 进程不得把 runtime 的表建进自己的库。"""
    monkeypatch.setenv("DEVOPS_DB_BACKEND", "mysql")
    monkeypatch.setenv("DEVOPS_DB_NAME", "grape_stage_mgmt")
    conn = _db()
    assert dls.ensure_distributed_locks(conn) == dls.SKIPPED
    assert not _table_present(conn)


def test_lease_is_mutually_exclusive_once_table_exists(process_db):
    """表在位时租约真的生效：同分支第二个任务拿到 branch_locked（fail-closed）。"""
    assert dls.ensure_distributed_locks(process_db) == dls.CREATED

    first = bg.acquire_branch_lease(REPO_KEY, BRANCH, task_id="task-a")
    assert first["ok"] is True and not first.get("degraded")

    second = bg.acquire_branch_lease(REPO_KEY, BRANCH, task_id="task-b")
    assert second["ok"] is False
    assert second["reason"] == "branch_locked"

    bg.release_branch_lease(REPO_KEY, BRANCH, task_id="task-a")


def test_lease_renew_and_release_respect_holder(process_db):
    assert dls.ensure_distributed_locks(process_db) == dls.CREATED

    first = bg.acquire_branch_lease(REPO_KEY, BRANCH, task_id="task-a")
    renewed = bg.acquire_branch_lease(REPO_KEY, BRANCH, task_id="task-a")
    assert renewed["ok"] is True
    assert renewed["holder"] == first["holder"]

    bg.release_branch_lease(REPO_KEY, BRANCH, task_id="task-b")
    assert bg.acquire_branch_lease(REPO_KEY, BRANCH, task_id="task-b")["reason"] == "branch_locked"

    bg.release_branch_lease(REPO_KEY, BRANCH, task_id="task-a")
    assert bg.acquire_branch_lease(REPO_KEY, BRANCH, task_id="task-b")["ok"] is True


def test_remote_drift_fails_closed(monkeypatch, capsys):
    monkeypatch.setattr(bg, "acquire_branch_lease", lambda *a, **k: {"ok": True})
    monkeypatch.setattr(bg, "release_branch_lease", lambda *a, **k: None)
    monkeypatch.setattr(bg, "_hook_ensure_delivery_baseline", lambda *a, **k: {"ok": True})
    monkeypatch.setattr(bg, "reconcile_pending", lambda *a, **k: "expected-sha")
    monkeypatch.setattr(bg, "_fetch_pr_state_via_grape", lambda *a, **k: {"state": "open"})
    monkeypatch.setattr(bg, "_ancestor_relation", lambda *a, **k: False)
    monkeypatch.setattr(bg.sys, "stdin", io.StringIO(
        f"refs/heads/{BRANCH} local-sha refs/heads/{BRANCH} remote-sha\n"))

    assert bg.hook_main([REPO_KEY]) == 1
    err = capsys.readouterr().err
    assert "漂移" in err


def test_hook_main_missing_lock_table_fails_open_with_structured_alert(
        monkeypatch, capsys, caplog):
    """缺表 → 放行（不改既有语义），但放行原因/异常/结果必须可检索。"""
    def _boom(*a, **k):
        raise sqlite3.OperationalError("no such table: distributed_locks")

    audits = []
    from src.domains.mgmt import public as mgmt_public
    monkeypatch.setattr(mgmt_public, "log_audit",
                        lambda event_type, **kw: audits.append((event_type, kw.get("detail"))))
    monkeypatch.setattr(bg, "acquire_branch_lease", _boom)
    monkeypatch.setattr(bg.sys, "stdin", io.StringIO(
        f"refs/heads/{BRANCH} local-sha refs/heads/{BRANCH} old-sha\n"))

    with caplog.at_level(logging.WARNING):
        assert bg.hook_main([REPO_KEY]) == 0

    err = capsys.readouterr().err
    assert "推送已放行（fail-open）" in err
    assert "reason_code=schema-missing" in err
    assert "exception_type=OperationalError" in err

    logged = " ".join(r.message for r in caplog.records)
    assert '"fail_open": true' in logged
    assert '"allow_result": "allowed"' in logged
    assert '"reason_code": "schema-missing"' in logged

    assert len(audits) == 1, audits
    event_type, detail = audits[0]
    assert event_type == bg.BRANCH_GUARD_FAIL_OPEN_AUDIT_EVENT
    assert detail["fail_open"] is True
    assert detail["allow_result"] == "allowed"
    assert detail["exception_type"] == "OperationalError"
    assert "distributed_locks" in detail["error_message"]


def test_aggregate_fail_open_alert_is_structured_and_audited(
        monkeypatch, capsys, caplog):
    audits = []
    from src.domains.mgmt import public as mgmt_public
    monkeypatch.setattr(mgmt_public, "log_audit",
                        lambda event_type, **kw: audits.append((event_type, kw.get("detail"))))
    exc = sqlite3.OperationalError("no such table: distributed_locks")

    with caplog.at_level(logging.INFO):
        bg._emit_fail_open_alert(REPO_KEY, [
            {"stage": "state_read",
             "message": "branch guard state read failed: no such table: distributed_locks",
             "exc": exc},
        ])

    err = capsys.readouterr().err
    assert "推送已放行（fail-open）" in err
    assert "reason_code=schema-missing" in err
    assert "exception_type=OperationalError" in err
    assert "fail_open=true" in err
    assert "allow_result=allowed" in err
    assert "no such table" not in err

    logged = " ".join(r.message for r in caplog.records)
    assert '"fail_open": true' in logged
    assert '"allow_result": "allowed"' in logged
    assert '"reason_code": "schema-missing"' in logged
    assert '"exception_type": "OperationalError"' in logged

    assert len(audits) == 1, audits
    event_type, detail = audits[0]
    assert event_type == bg.BRANCH_GUARD_FAIL_OPEN_AUDIT_EVENT
    assert detail["fail_open"] is True
    assert detail["allow_result"] == "allowed"
    assert detail["exception_type"] == "OperationalError"
    assert "distributed_locks" in detail["error_message"]


def test_fail_open_reason_codes_distinguish_dependency_from_runtime():
    from src.kernel.ports._base import PortNotBound

    assert bg._fail_open_reason_code(
        sqlite3.OperationalError("no such table: distributed_locks")) == "schema-missing"
    assert bg._fail_open_reason_code(PortNotBound("pipeline")) == "dependency-unavailable"
    assert bg._fail_open_reason_code(RuntimeError("socket closed")) == "runtime-error"


def test_fail_open_alert_event_type_is_an_audit_event_type():
    """审计白名单没登记的事件会被丢弃 —— 「写事件流」必须落成真实事件类型。"""
    from src.domains.mgmt.auth.audit import EVENT_TYPES

    assert bg.BRANCH_GUARD_FAIL_OPEN_AUDIT_EVENT in EVENT_TYPES