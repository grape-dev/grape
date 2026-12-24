import logging
import sqlite3
import tempfile
import threading

import pytest

from src.domains.runtime.vcs import release_guard
from src.kernel import db_registry
from src.kernel import session_manager as sm


class _NullLock:
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


@pytest.fixture
def dual_sqlite_dbs(monkeypatch):
    tmp = tempfile.mkdtemp(prefix="grape-3811-db-")
    mgmt_path = f"{tmp}/mgmt.db"
    runtime_path = f"{tmp}/runtime.db"
    for path, issue in ((mgmt_path, "#2085"), (runtime_path, "#3811")):
        conn = sqlite3.connect(path)
        conn.execute("CREATE TABLE agent_tasks (id TEXT PRIMARY KEY, issue_id TEXT)")
        conn.execute("INSERT INTO agent_tasks (id, issue_id) VALUES ('t_3811', ?)", (issue,))
        conn.commit()
        conn.close()

    def _connect(path):
        conn = sqlite3.connect(path)
        conn.row_factory = sqlite3.Row
        return conn

    monkeypatch.setattr(sm, "_db_path", "")
    monkeypatch.delenv("GRAPE_SCHEMA_MODE", raising=False)
    yield _connect(mgmt_path), _connect(runtime_path), mgmt_path, runtime_path


def test_reads_runtime_domain_when_own_dsn(dual_sqlite_dbs, monkeypatch):
    _mgmt_conn, runtime_conn, _mgmt_path, _runtime_path = dual_sqlite_dbs
    monkeypatch.setattr(db_registry, "uses_own_dsn", lambda d: d == "runtime")
    monkeypatch.setattr(db_registry, "domain_db",
                        lambda d: runtime_conn if d == "runtime" else None)
    monkeypatch.setattr(db_registry, "domain_lock", lambda d: _NullLock())

    assert release_guard._read_task_issue_id("t_3811") == "#3811"


def test_fallback_to_process_db_warns_cross_domain(dual_sqlite_dbs, monkeypatch, caplog):
    mgmt_conn, _runtime_conn, _mgmt_path, _runtime_path = dual_sqlite_dbs
    monkeypatch.setattr(sm, "db", mgmt_conn)
    monkeypatch.setattr(sm, "db_lock", _NullLock())
    monkeypatch.setattr(db_registry, "uses_own_dsn", lambda d: False)
    monkeypatch.setattr(db_registry, "domain_db", lambda d: None)
    monkeypatch.setattr(db_registry, "_warned_cross_domains", set())

    monkeypatch.setenv("DEVOPS_DB_NAME", "grape_prod_mgmt")
    monkeypatch.setenv("GRAPE_RUNTIME_DB_NAME", "grape_prod_runtime")
    monkeypatch.delenv("GRAPE_DSN_RUNTIME", raising=False)

    with caplog.at_level(logging.ERROR):
        assert release_guard._read_task_issue_id("t_3811") == "#2085"

    guard_logs = [r.getMessage() for r in caplog.records if "[db-guard]" in r.getMessage()]
    assert guard_logs, "回落进程库必须打跨域降级告警"
    assert "runtime" in guard_logs[0] and "GRAPE_DSN_RUNTIME" in guard_logs[0]


def test_own_dsn_transient_unavailable_falls_back_and_warns(
        dual_sqlite_dbs, monkeypatch, caplog):
    mgmt_conn, _runtime_conn, _mgmt_path, _runtime_path = dual_sqlite_dbs
    monkeypatch.setattr(sm, "db", mgmt_conn)
    monkeypatch.setattr(sm, "db_lock", _NullLock())
    monkeypatch.setattr(db_registry, "uses_own_dsn", lambda d: True)
    monkeypatch.setattr(db_registry, "domain_db", lambda d: None)
    monkeypatch.setattr(db_registry, "_warned_cross_domains", set())

    monkeypatch.setenv("DEVOPS_DB_NAME", "grape_prod_mgmt")
    monkeypatch.setenv("GRAPE_RUNTIME_DB_NAME", "grape_prod_runtime")
    monkeypatch.delenv("GRAPE_DSN_RUNTIME", raising=False)

    with caplog.at_level(logging.WARNING):
        assert release_guard._read_task_issue_id("t_3811") == "#2085"

    msgs = [r.getMessage() for r in caplog.records]
    assert any("domain_db() unavailable" in m and "t_3811" in m for m in msgs), \
        "own=True 但二次探测失败必须显式告警"
    assert any("[db-guard]" in m for m in msgs), \
        "二次探测失败回落进程库也必须打跨域降级告警"


def test_cross_domain_warning_once_per_process(monkeypatch, caplog):
    monkeypatch.setattr(db_registry, "_warned_cross_domains", set())
    monkeypatch.setenv("DEVOPS_DB_NAME", "grape_prod_mgmt")
    monkeypatch.setenv("GRAPE_RUNTIME_DB_NAME", "grape_prod_runtime")
    monkeypatch.delenv("GRAPE_DSN_RUNTIME", raising=False)

    with caplog.at_level(logging.ERROR):
        db_registry.warn_if_cross_domain_fallback("runtime")
        worker = threading.Thread(
            target=db_registry.warn_if_cross_domain_fallback, args=("runtime",)
        )
        worker.start()
        worker.join()

    guard_logs = [r for r in caplog.records if "[db-guard]" in r.getMessage()]
    assert len(guard_logs) == 1


def test_fail_open_is_counted_and_logged(monkeypatch, caplog):
    class _Boom:
        def cursor(self):
            raise RuntimeError("Table 'grape_prod_mgmt.agent_tasks' doesn't exist")

    monkeypatch.setattr(sm, "_db_path", "")
    monkeypatch.setattr(db_registry, "uses_own_dsn", lambda d: False)
    monkeypatch.setattr(db_registry, "domain_db", lambda d: _Boom())
    monkeypatch.setattr(db_registry, "warn_if_cross_domain_fallback", lambda d: None)

    before = release_guard._FAIL_OPEN_STATS["count"]
    with caplog.at_level(logging.WARNING):
        assert release_guard._read_task_issue_id("t_3811") is None
    assert release_guard._FAIL_OPEN_STATS["count"] == before + 1
    msgs = [r.getMessage() for r in caplog.records]
    assert any("fail-open" in m and "t_3811" in m for m in msgs)


def test_guard_still_blocks_mismatched_issue(monkeypatch):
    monkeypatch.setattr(release_guard, "_read_task_issue_id", lambda key: "#3811")
    monkeypatch.setattr(release_guard, "_task_issue_card_exists",
                        lambda key, rk, n: True)
    user = {"auth_type": "session_token", "agent_type": "coding", "session_key": "t_3811"}
    assert release_guard.resolve_session_task_issue(user) == 3811
    ok, msg = release_guard.check_issue_consistency(
        task_issue=3811, target_issue=2085, body="普通正文", operation="issues update")
    assert not ok and "#2085" in msg and "#3811" in msg
