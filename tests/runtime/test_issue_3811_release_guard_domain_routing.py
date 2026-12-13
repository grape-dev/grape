"""Issue #3811：release guard 按域读取 runtime.agent_tasks。

三库拓扑下 `agent_tasks` 属 runtime 域；mgmt/worker 进程主库是 mgmt，裸 SQL 恒 1146。
本用例锁三件事：
1. runtime 有自有 DSN 时，`_read_task_issue_id` 命中 runtime 库（不是进程库）；
2. 无自有 DSN 回落进程库时，打跨域降级告警；
3. 查询异常时 fail-open 可观测（计数 + 告警）。
"""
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
    """双库 fixture：mgmt 库存错值、runtime 库存正确值。"""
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

    monkeypatch.setattr(sm, "_db_path", "")  # 跳过 SQLite 只读快路径，进入域路由分支
    # 固定裸表名：schema mode 开启时 t_runtime() 会生成 rt_agent_tasks，与 fixture
    # 建的 agent_tasks 不匹配（回落分支会查不到而 fail-open），故显式关闭灰度开关。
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
    """二次探测瞬时不可用：own=True 但 domain_db() 返回 None 时按回落处理并告警。

    `uses_own_dsn()` 内部探活成功后连接可能立即失效（退避重试窗口），此时若继续用
    裸表名 `agent_tasks` 打到进程库会恒 1146，且既无回落告警也无跨域告警。
    """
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
    """回落告警去重应为每进程每域一次，跨请求线程不重复刷同一条。"""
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
    """回归：域路由修好后，任务 Issue 可解析，跨 Issue 正文写入仍返回 409。"""
    monkeypatch.setattr(release_guard, "_read_task_issue_id", lambda key: "#3811")
    # Issue #6690 存在性探测：卡片存在，任务 Issue 维持可解析。
    monkeypatch.setattr(release_guard, "_task_issue_card_exists",
                        lambda key, rk, n: True)
    user = {"auth_type": "session_token", "agent_type": "coding", "session_key": "t_3811"}
    assert release_guard.resolve_session_task_issue(user) == 3811
    ok, msg = release_guard.check_issue_consistency(
        task_issue=3811, target_issue=2085, body="普通正文", operation="issues update")
    assert not ok and "#2085" in msg and "#3811" in msg