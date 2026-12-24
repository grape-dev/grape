"""Issue #7868：/api/issues 列表链四类根因治理回归。

覆盖：
- 读路径去进程级 db_lock（repo key 探测 / 状态回读 / 标题读取 / 附件查询）；
- 列表事件聚合仅取轻量列（不读 result/payload/failure_info），空编号集合零 SQL；
- issue 表已覆盖编号时跳过 issue_state 兜底查询（减少串行 SQL）；
- schema_probe 同键并发冷 miss 单飞，只探测一次；
- 缓存失效触发点：schema 缓存失效后重新探测。
"""
from __future__ import annotations

import contextlib
import sqlite3
import threading
import time

import pytest


RK = "gitcode:org/issue7868"
RK_ALT = "github:org/issue7868"


def _mk_db():
    conn = sqlite3.connect(":memory:", check_same_thread=False)
    conn.executescript(
        """
        CREATE TABLE issue (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            repo_key TEXT, issue_number INTEGER, stage TEXT, owner_agent TEXT, assignee TEXT,
            a2a_seq INTEGER, scene_id TEXT, parent_issue_id TEXT, is_subtask_mode INTEGER,
            scene_user_id INTEGER, allow_scene_override INTEGER, org_id TEXT, created_by TEXT,
            status TEXT, title TEXT, task_description TEXT, user_id INTEGER,
            completed_reason TEXT, created_at TEXT, completed_at TEXT, parent_issue_number INTEGER,
            conversation_id TEXT, vcs_exists INTEGER, vcs_checked_at TEXT, carried_context TEXT
        );
        CREATE TABLE issue_state (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            repo_key TEXT, issue_id TEXT, stage TEXT, owner_agent TEXT, assignee TEXT,
            a2a_seq INTEGER, scene_id TEXT, parent_issue_id TEXT, is_subtask_mode INTEGER,
            scene_user_id INTEGER, allow_scene_override INTEGER
        );
        CREATE TABLE events (
            seq INTEGER PRIMARY KEY, issue_id TEXT, event_type TEXT, agent_type TEXT,
            title TEXT, actor TEXT, summary TEXT, status TEXT, created_at TEXT,
            entity_type TEXT, runtime TEXT, skill TEXT, result TEXT, completed_at TEXT,
            repo_key TEXT, exit_code INTEGER, failure_info TEXT, started_at TEXT, payload TEXT
        );
        """
    )
    return conn


class _Env:
    def __init__(self, conn, sqls):
        self.conn = conn
        self.sqls = sqls

    def execute(self, sql, params=()):
        c = self.conn.cursor()
        if params:
            c.execute(sql, params)
        else:
            c.execute(sql)
        return c


@pytest.fixture()
def env(monkeypatch):
    conn = _mk_db()
    sqls: list[str] = []
    conn.set_trace_callback(sqls.append)

    def _cursor():
        return conn.cursor()

    class _Proxy:
        def cursor(self):
            return _cursor()

    proxy = _Proxy()

    @contextlib.contextmanager
    def _runtime_read(_db):
        c = conn.cursor()
        try:
            yield c
        finally:
            c.close()

    from src.domains.runtime.routes import issues as ri
    from src.domains.runtime import issues_center as ic
    monkeypatch.setattr(ri, "runtime_read", _runtime_read)
    monkeypatch.setattr(ic, "runtime_read", _runtime_read)
    monkeypatch.setattr(ri, "_rt_db", proxy)
    monkeypatch.setattr(ic, "_rt_db", proxy)
    yield _Env(conn, sqls)
    conn.set_trace_callback(None)
    conn.close()


def _seed_events(conn):
    rows = [
        (1, "#11", "a2a_event", "coding", "第一轮", "running", "2026-12-01 00:00:00", "", RK,
         None, "", "{}"),
        (2, "#11", "a2a_event", "qa", "第二轮", "completed", "2026-12-01 00:01:00", "", RK,
         None, "", "{}"),
        (3, "#11", "pull_request_opened", "qa", "PR 事件", "completed", "2026-12-01 00:02:00",
         "pull_request", RK, None, "", "{}"),
        (4, "#12", "issue_opened", "vod", "", "active", "2026-12-01 00:03:00", "", RK,
         None, "", "{}"),
    ]
    with conn:
        conn.executemany(
            "INSERT INTO events (seq, issue_id, event_type, agent_type, title, status, created_at, "
            "entity_type, repo_key, exit_code, result, payload) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            rows)


def test_list_events_lightweight_columns_and_semantics(env):
    from src.domains.runtime.routes import issues as ri
    _seed_events(env.conn)
    env.sqls.clear()
    groups = ri._list_events_by_issue([RK], numbers=["11", "12"])
    stmt = [s for s in env.sqls if "FROM events" in s][0]
    assert "result" not in stmt and "payload" not in stmt, "列表事件聚合不得读大列"
    assert "failure_info" not in stmt
    key11 = ri._issue_group_key(RK, "#11")
    key12 = ri._issue_group_key(RK, "#12")
    assert len(groups[key11]) == 2
    assert groups[key11][-1]["title"] == "第二轮"
    assert groups[key11][-1]["status"] == "completed"
    assert groups[key12][-1]["title"] == "issue_opened"
    assert not ri._group_read_failed(groups)


def test_list_events_empty_numbers_no_sql(env):
    from src.domains.runtime.routes import issues as ri
    before = len(env.sqls)
    out = ri._list_events_by_issue([RK], numbers=[])
    assert out == {}
    assert len(env.sqls) == before, "空编号集合不得访问数据库"


def test_list_events_read_failure_is_distinguishable(env, monkeypatch):
    from src.domains.runtime.routes import issues as ri

    class _BoomCursor:
        def execute(self, *a, **k):
            raise RuntimeError("db down")

        def fetchall(self):
            return []

    @contextlib.contextmanager
    def _boom(_db):
        yield _BoomCursor()

    monkeypatch.setattr(ri, "runtime_read", _boom)
    out = ri._list_events_by_issue([RK], numbers=["11"])
    assert ri._group_read_failed(out) is True


def test_stage_map_skips_redundant_fallback_when_issue_table_covers_all(env):
    from src.domains.runtime.routes import issues as ri
    with env.conn:
        env.conn.execute(
            "INSERT INTO issue (repo_key, issue_number, stage, owner_agent, assignee, status, "
            "title, created_by) VALUES (?,?,?,?,?,?,?,?)",
            (RK, 11, "coding", "coding", "alice", "active", "t11", "u1"))
        env.conn.execute(
            "INSERT INTO issue_state (repo_key, issue_id, stage, owner_agent) VALUES (?,?,?,?)",
            (RK, "#11", "vod", "vod"))
        env.conn.execute(
            "INSERT INTO issue_state (repo_key, issue_id, stage, owner_agent) VALUES (?,?,?,?)",
            (RK, "#99", "sre", "sre"))
    env.sqls.clear()
    covered = ri._issue_stage_map([RK], numbers=["11"])
    assert not any("FROM issue_state" in s for s in env.sqls), "issue 表已覆盖时不得再查 issue_state 兜底"
    assert covered["11"]["stage"] == "coding"

    env.sqls.clear()
    fallback = ri._issue_stage_map([RK], numbers=["11", "99"])
    assert any("FROM issue_state" in s for s in env.sqls), "缺失编号必须走 issue_state 兜底"
    assert fallback["11"]["stage"] == "coding"
    assert fallback["99"]["stage"] == "sre"


def test_repo_live_keys_single_query_and_lock_free(env, monkeypatch):
    from src.domains.runtime.routes import issues as ri
    import src.kernel.session_manager as sm

    @contextlib.contextmanager
    def _no_lock():
        raise AssertionError("read path must not take db_lock")
        yield

    monkeypatch.setattr(sm, "db_lock", _no_lock)
    with env.conn:
        env.conn.execute(
            "INSERT INTO issue (repo_key, issue_number, status) VALUES (?,?,?)",
            (RK, 1, "active"))
    env.sqls.clear()
    assert ri._repo_live_keys([RK, RK_ALT]) == [RK]
    assert len([s for s in env.sqls if "FROM issue" in s]) == 1, "repo 探测应合并为一次查询"
    assert ri._repo_live_keys(["gitcode:org/none"]) == ["gitcode:org/none"]


def test_issue_status_by_ids_reads_without_db_lock(env, monkeypatch):
    from src.domains.runtime.routes import issues as ri
    import src.kernel.session_manager as sm

    @contextlib.contextmanager
    def _no_lock():
        raise AssertionError("read path must not take db_lock")
        yield

    monkeypatch.setattr(sm, "db_lock", _no_lock)
    monkeypatch.setattr(ri, "_runtime_status_write_gen", lambda: 7)
    ri._issue_status_snapshot.update({"ts": 0.0, "changes": -1, "data": {}})
    with env.conn:
        env.conn.execute(
            "INSERT INTO issue (id, repo_key, issue_number, status) VALUES (1, ?, 11, 'active')",
            (RK,))
        env.conn.execute(
            "INSERT INTO issue (id, repo_key, issue_number, status) VALUES (2, ?, 12, 'processing')",
            (RK,))
    env.sqls.clear()
    out = ri._issue_status_by_ids([1, 2])
    assert out == {1: "active", 2: "processing"}
    assert len([s for s in env.sqls if "FROM issue" in s]) == 1
    before = len(env.sqls)
    assert ri._issue_status_by_ids([]) == {}
    assert len(env.sqls) == before


def test_schema_probe_concurrent_cold_miss_single_flight():
    from src.domains.runtime import schema_probe

    class _SlowCursor:
        cache_scope = "case-7868-single-flight"

        def __init__(self, state, barrier=None):
            self.state = state
            self.barrier = barrier
            self.last = ""

        def execute(self, sql, params=None):
            self.last = sql
            if "schema_version" in sql and self.barrier is not None:
                try:
                    self.barrier.wait(timeout=3)
                except Exception:
                    pass
            if "table_info" in sql:
                with self.state["lock"]:
                    self.state["probes"] += 1
                time.sleep(0.05)
            return self

        def fetchall(self):
            return [(0, "id"), (1, "target_col")]

        def fetchone(self):
            return (1,) if "schema_version" in self.last else None

    schema_probe.invalidate_schema_cache("case-7868")
    state = {"probes": 0, "lock": threading.Lock()}
    barrier = threading.Barrier(2)
    results: list[bool] = []
    errors: list[BaseException] = []

    def _worker():
        try:
            results.append(schema_probe.column_exists(
                _SlowCursor(state, barrier), "t7868", "target_col"))
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=_worker) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=5)
    assert not errors, errors
    assert results == [True, True]
    assert state["probes"] == 1, "同键并发冷 miss 只应探测一次"

    state["probes"] = 0
    schema_probe.clear_schema_cache()
    schema_probe.invalidate_schema_cache("case-7868-invalidated")
    assert schema_probe.column_exists(_SlowCursor(state), "t7868", "target_col") is True
    assert state["probes"] == 1, "schema 缓存失效后应重新探测一次"
