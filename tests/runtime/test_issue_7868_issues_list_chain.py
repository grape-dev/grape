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
            conversation_id TEXT, vcs_exists INTEGER, vcs_checked_at TEXT, carried_context TEXT,
            review_refs TEXT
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
            repo_key TEXT, exit_code INTEGER, failure_info TEXT, started_at TEXT, payload TEXT,
            scene_id TEXT
        );
        CREATE TABLE agent_tasks (
            id TEXT PRIMARY KEY, event_seq INTEGER, status TEXT, created_at TEXT,
            started_at TEXT, completed_at TEXT, repo_key TEXT, issue_id TEXT
        );
        CREATE TABLE grape_t_pr_failure_disposition (
            id TEXT PRIMARY KEY, repo_key TEXT, pr_number INTEGER, event_seq INTEGER,
            scene_id TEXT, action TEXT, reason TEXT, evidence TEXT, actor TEXT, created_at TEXT
        );
        CREATE TABLE grape_t_pr_intervention_ticket (
            id TEXT PRIMARY KEY, repo_key TEXT, pr_number INTEGER, event_seq INTEGER,
            scene_id TEXT, action TEXT, issue_number TEXT, actor TEXT, created_at TEXT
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

        def commit(self):
            conn.commit()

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
    from src.domains.runtime import schema_probe
    schema_probe.invalidate_schema_cache("case-7868-fixture")
    ri._pr_sub_cache_clear()
    with ri._ATTACH_LOCK:
        ri._ATTACH_CACHE.clear()
    yield _Env(conn, sqls)
    schema_probe.invalidate_schema_cache("case-7868-fixture")
    ri._pr_sub_cache_clear()
    with ri._ATTACH_LOCK:
        ri._ATTACH_CACHE.clear()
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


def test_group_events_skips_pr_rows_before_parse(env, monkeypatch):
    from src.domains.runtime.routes import issues as ri
    from src.domains.runtime.agents import failure_info
    from src.domains.runtime.engine import finish_reason
    with env.conn:
        env.conn.execute(
            "INSERT INTO events (seq, issue_id, event_type, agent_type, title, status, "
            "created_at, entity_type, repo_key, result, failure_info, started_at) "
            "VALUES (90, '#99', 'pull_request_opened', 'qa', 'PR', 'failed', "
            "'2026-12-01 00:00:00', 'pull_request', ?, 'boom', ?, NULL)",
            (RK, '{"error_type":"X"}'))

    def _boom(*_a, **_k):
        raise AssertionError("pull_request event must not be parsed")

    monkeypatch.setattr(failure_info, "parse_failure_info", _boom)
    monkeypatch.setattr(finish_reason, "terminal_fields", _boom)
    assert ri._group_events_by_issue([RK], numbers=["99"]) == {}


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


def _observe_real_db_lock(monkeypatch, modules):
    import src.kernel.session_manager as sm
    held: list[bool] = []
    for mod in modules:
        _orig = mod.runtime_read

        @contextlib.contextmanager
        def _observed(_db, _orig=_orig):
            held.append(sm.db_lock._is_owned())
            with _orig(_db) as c:
                yield c

        monkeypatch.setattr(mod, "runtime_read", _observed)
    return held


def _patch_list_dependencies(monkeypatch, ri, ic, *, real_pr_cache: bool = False):
    monkeypatch.setattr(ri, "_repo_keys_of", lambda owner, repo: [RK])
    monkeypatch.setattr(ri, "_enforce_session_repo_scope", lambda user, keys: None)
    monkeypatch.setattr(ri, "guard_repo_read", lambda user, perm, full: None)
    monkeypatch.setattr(ri, "_repo_scene_options", lambda owner, repo, q="": [])
    monkeypatch.setattr(ri, "_issue_attachments_batch", lambda repo_keys: {})
    monkeypatch.setattr(ri, "_runtime_status_write_gen", lambda: 1)
    monkeypatch.setattr(ic, "_nicknames_by_usernames", lambda usernames: {})
    import src.domains.mgmt.public as mgmt_public
    monkeypatch.setattr(mgmt_public, "get_repo_scene", lambda repo_key: "")
    import src.domains.runtime.scene_name_resolve as scene_name_resolve
    monkeypatch.setattr(scene_name_resolve, "resolve_scene_name", lambda *a, **k: ("", "none"))
    if not real_pr_cache:
        monkeypatch.setattr(ri, "_query_pr_subscription_events", lambda *a, **k: [])


def _list_once(ri, user_id: int):
    return ri.list_repo_issues(
        "org", "issue7868", status="", sort_order="desc", mode="default",
        assignees="", creators="", q="", statuses="", scene_id="", page=1,
        per_page=0, recent_terminal=0, include_deleted=0, include_synthetic=0,
        user={"id": user_id})


def test_list_repo_issues_read_paths_lock_free_with_real_db_lock(env, monkeypatch):
    from src.domains.runtime.routes import issues as ri
    from src.domains.runtime import issues_center as ic
    _seed_events(env.conn)
    with env.conn:
        env.conn.execute(
            "INSERT INTO issue (id, repo_key, issue_number, status, stage, title, created_by) "
            "VALUES (1, ?, 11, 'active', 'coding', 't11', 'u1')", (RK,))
        env.conn.execute(
            "INSERT INTO issue (id, repo_key, issue_number, status, stage, title, created_by) "
            "VALUES (2, ?, 12, 'processing', 'qa', 't12', 'u1')", (RK,))
        env.conn.execute(
            "INSERT INTO events (seq, issue_id, event_type, agent_type, title, status, created_at, "
            "entity_type, repo_key, payload) VALUES (21, '#12', 'a2a_event', 'qa', '真实标题', "
            "'running', '2026-12-01 00:04:00', '', ?, '{}')", (RK,))
    _patch_list_dependencies(monkeypatch, ri, ic)
    held = _observe_real_db_lock(monkeypatch, [ri, ic])
    first = _list_once(ri, 786801)
    assert any(it.get("issue_number") == 12 for it in first["issues"])
    second = _list_once(ri, 786801)
    assert [it.get("status") for it in second["issues"]] == [it.get("status") for it in first["issues"]]
    assert held and not any(held), "列表读路径不得持有真实 db_lock"
    held.clear()
    assert ic._get_issue_title(RK, 12) == "真实标题"
    assert held and not any(held), "_get_issue_title 不得持有真实 db_lock"


def test_repo_live_keys_single_query_and_lock_free(env, monkeypatch):
    from src.domains.runtime.routes import issues as ri
    with env.conn:
        env.conn.execute(
            "INSERT INTO issue (repo_key, issue_number, status) VALUES (?,?,?)",
            (RK, 1, "active"))
    env.sqls.clear()
    held = _observe_real_db_lock(monkeypatch, [ri])
    assert ri._repo_live_keys([RK, RK_ALT]) == [RK]
    assert len([s for s in env.sqls if "FROM issue" in s]) == 1, "repo 探测应合并为一次查询"
    assert ri._repo_live_keys(["gitcode:org/none"]) == ["gitcode:org/none"]
    assert held and not any(held)


def test_issue_status_by_ids_reads_without_db_lock(env, monkeypatch):
    from src.domains.runtime.routes import issues as ri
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
    held = _observe_real_db_lock(monkeypatch, [ri])
    out = ri._issue_status_by_ids([1, 2])
    assert out == {1: "active", 2: "processing"}
    assert len([s for s in env.sqls if "FROM issue" in s]) == 1
    assert ri._issue_status_snapshot["changes"] == 7
    before = len(env.sqls)
    assert ri._issue_status_by_ids([]) == {}
    assert len(env.sqls) == before
    assert held and not any(held)


def test_issue_status_snapshot_not_written_on_write_gen_race(env, monkeypatch):
    from src.domains.runtime.routes import issues as ri
    gens = iter([5, 6])
    monkeypatch.setattr(ri, "_runtime_status_write_gen", lambda: next(gens))
    ri._issue_status_snapshot.update({"ts": 0.0, "changes": -1, "data": {}})
    with env.conn:
        env.conn.execute(
            "INSERT INTO issue (id, repo_key, issue_number, status) VALUES (1, ?, 11, 'active')",
            (RK,))
    out = ri._issue_status_by_ids([1])
    assert out == {1: "active"}
    assert ri._issue_status_snapshot["ts"] == 0.0, "读窗口写代变化必须作废快照"
    assert ri._issue_status_snapshot["changes"] != 6
    assert 1 not in ri._issue_status_snapshot["data"]


def test_issue_status_reuse_write_race_requeries_all_ids(env, monkeypatch):
    from src.domains.runtime.routes import issues as ri
    with env.conn:
        env.conn.execute(
            "INSERT INTO issue (id, repo_key, issue_number, status) VALUES (1, ?, 11, 'active')",
            (RK,))
        env.conn.execute(
            "INSERT INTO issue (id, repo_key, issue_number, status) VALUES (2, ?, 12, 'processing')",
            (RK,))
    with ri._issue_status_snapshot_lock:
        ri._issue_status_snapshot.update(
            {"ts": ri._time_cache.time(), "changes": 7, "data": {1: "active"}})
    gens = iter([7, 8, 8])
    monkeypatch.setattr(ri, "_runtime_status_write_gen", lambda: next(gens))
    env.sqls.clear()
    out = ri._issue_status_by_ids([1, 2])
    assert out == {1: "active", 2: "processing"}
    assert ri._issue_status_snapshot["ts"] == 0.0, "补查写代变化必须作废快照"
    assert len([s for s in env.sqls if "FROM issue" in s]) == 2


def test_pr_disposition_invalidates_pr_sub_cache_end_to_end(env, monkeypatch):
    from src.domains.runtime.routes import issues as ri
    from src.domains.runtime import issues_center as ic
    with env.conn:
        env.conn.execute(
            "INSERT INTO events (seq, issue_id, event_type, agent_type, title, status, "
            "created_at, entity_type, repo_key, result, scene_id, payload) "
            "VALUES (40, '#pr_4321_scene7868', 'a2a_event', 'qa', 'PR 失败', 'failed', "
            "'2026-12-01 00:05:00', '', ?, 'boom', 'scene7868', '{}')", (RK,))
    _patch_list_dependencies(monkeypatch, ri, ic, real_pr_cache=True)
    first = _list_once(ri, 786802)
    pr1 = [it for it in first["issues"] if it.get("is_pr_event") and int(it.get("number") or 0) == 4321]
    assert pr1 and pr1[0]["status"] == "failed"
    assert ri._PR_SUB_CACHE, "首次列表应写入 PR 订阅缓存"
    monkeypatch.setattr(ri, "_user_can_manage_repo", lambda repo_keys, user: True)
    monkeypatch.setattr(
        ri, "_pr_failed_event_row",
        lambda repo_keys, pr_number, event_seq: (event_seq, "#pr_4321_scene7868", "failed", "scene7868"))
    body = ri._PrDispositionBody(
        event_seq=40, action="mark_disposed", reason="verified", evidence="", scene_id="scene7868")
    ri.register_pr_disposition("org", "issue7868", 4321, body, user={"id": 1, "username": "u"})
    assert ri._PR_SUB_CACHE == {}, "PR 处置写入后必须清空 _PR_SUB_CACHE"
    second = _list_once(ri, 786803)
    pr2 = [it for it in second["issues"] if it.get("is_pr_event") and int(it.get("number") or 0) == 4321]
    assert pr2 and pr2[0]["status"] == "disposed"


def test_attachment_upload_and_delete_clear_attach_cache(env, monkeypatch):
    import asyncio
    from src.domains.runtime.routes import issues as ri
    from src.domains.runtime import issues_center as ic
    with env.conn:
        env.conn.execute(
            "INSERT INTO issue (id, repo_key, issue_number, status) VALUES (7, ?, 0, 'active')",
            (RK,))
    held = _observe_real_db_lock(monkeypatch, [ri])

    class _Upload:
        filename = "note.txt"

        async def read(self):
            return b"hello"

    monkeypatch.setattr(ic, "_attach_save", lambda *a, **k: "https://example.com/note.txt")
    with ri._ATTACH_LOCK:
        ri._ATTACH_CACHE[("stale",)] = (0.0, {})
    asyncio.run(ri.upload_issue_attachment(7, _Upload(), user={"id": 1}))
    assert ri._ATTACH_CACHE == {}, "附件上传后必须清空 _ATTACH_CACHE"

    monkeypatch.setattr(ic, "_attach_delete", lambda *a, **k: True)
    with ri._ATTACH_LOCK:
        ri._ATTACH_CACHE[("stale",)] = (0.0, {})
    out = ri.delete_issue_attachment(7, "a" * 32 + ".txt", user={"id": 1})
    assert out["ok"] is True
    assert ri._ATTACH_CACHE == {}, "附件删除后必须清空 _ATTACH_CACHE"
    assert held and not any(held)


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
        except BaseException as exc:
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


def test_schema_probe_waiter_retries_and_registers_after_failure():
    from src.domains.runtime import schema_probe

    class _FailOnceCursor:
        cache_scope = "case-7868-fail-once"

        def __init__(self, state, barrier):
            self.state = state
            self.barrier = barrier
            self.last = ""

        def execute(self, sql, params=None):
            self.last = sql
            if "schema_version" in sql:
                try:
                    self.barrier.wait(timeout=3)
                except Exception:
                    pass
                return self
            if "table_info" in sql:
                with self.state["lock"]:
                    self.state["probes"] += 1
                    attempt = self.state["probes"]
                if attempt == 1:
                    raise RuntimeError("transient probe failure")
                time.sleep(0.05)
            return self

        def fetchall(self):
            return [(0, "id"), (1, "target_col")]

        def fetchone(self):
            return (1,) if "schema_version" in self.last else None

    schema_probe.invalidate_schema_cache("case-7868-fail-once")
    state = {"probes": 0, "lock": threading.Lock()}
    barrier = threading.Barrier(2)
    results: list[bool] = []
    errors: list[BaseException] = []

    def _worker():
        try:
            results.append(schema_probe.column_exists(
                _FailOnceCursor(state, barrier), "t7868", "target_col"))
        except BaseException as exc:
            errors.append(exc)

    threads = [threading.Thread(target=_worker) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=5)
    assert not errors, errors
    assert sorted(results) == [False, True], results
    assert state["probes"] == 2, "首探失败后等待者必须重新登记并单独探测一次"


def test_schema_invalidate_wakes_waiters_and_discards_old_flight():
    from src.domains.runtime import schema_probe

    started = threading.Event()
    release = threading.Event()

    class _SignalingEvent(threading.Event):
        def __init__(self):
            super().__init__()
            self.waiting = threading.Event()

        def wait(self, timeout=None):
            self.waiting.set()
            return super().wait(timeout)

    class _BlockingCursor:
        cache_scope = "case-7868-invalidate-wake"

        def __init__(self, state):
            self.state = state
            self.last = ""

        def execute(self, sql, params=None):
            self.last = sql
            if "table_info" in sql:
                with self.state["lock"]:
                    self.state["probes"] += 1
                if self.state["probes"] == 1:
                    started.set()
                    release.wait(timeout=5)
            return self

        def fetchall(self):
            return [(0, "id"), (1, "target_col")]

        def fetchone(self):
            return (1,) if "schema_version" in self.last else None

    schema_probe.invalidate_schema_cache("case-7868-invalidate-wake")
    state = {"probes": 0, "lock": threading.Lock()}
    results: list[bool] = []

    def _worker():
        results.append(schema_probe.column_exists(
            _BlockingCursor(state), "t7868", "target_col"))

    first = threading.Thread(target=_worker)
    first.start()
    assert started.wait(timeout=3), "首个探测未启动"
    with schema_probe._LOCK:
        flight = next(iter(schema_probe._COLUMN_INFLIGHT.values()))
    flight.done = _SignalingEvent()
    second = threading.Thread(target=_worker)
    second.start()
    assert flight.done.waiting.wait(timeout=3), "等待者未登记"
    schema_probe.invalidate_schema_cache("case-7868-invalidate-wake")
    second.join(timeout=3)
    assert not second.is_alive(), "失效后等待者必须被唤醒并重新探测"
    release.set()
    first.join(timeout=3)
    assert not first.is_alive()
    assert results == [True, True], results
    assert state["probes"] == 2, "失效后旧探测结果必须丢弃，等待者重新探测一次"


def test_issue_state_by_ids_reads_status_and_stage_without_db_lock(env, monkeypatch):
    from src.domains.runtime.routes import issues as ri
    monkeypatch.setattr(ri, "_runtime_status_write_gen", lambda: 11)
    ri._issue_status_snapshot.update({"ts": 0.0, "changes": -1, "data": {}})
    with env.conn:
        env.conn.execute(
            "INSERT INTO issue (id, repo_key, issue_number, status, stage) VALUES "
            "(1, ?, 11, 'active', 'coding')", (RK,))
    env.sqls.clear()
    held = _observe_real_db_lock(monkeypatch, [ri])
    assert ri._issue_status_by_ids([1]) == {1: "active"}
    assert ri._issue_stage_by_ids([1]) == {1: "coding"}
    assert len([s for s in env.sqls if "FROM issue" in s]) == 1
    assert held and not any(held)


def test_cached_list_is_current_detects_stage_drift(env, monkeypatch):
    from src.domains.runtime.routes import issues as ri
    gen = {"n": 21}
    monkeypatch.setattr(ri, "_runtime_status_write_gen", lambda: gen["n"])
    ri._issue_status_snapshot.update({"ts": 0.0, "changes": -1, "data": {}})
    with env.conn:
        env.conn.execute(
            "INSERT INTO issue (id, repo_key, issue_number, status, stage) VALUES "
            "(1, ?, 11, 'active', 'coding')", (RK,))
    payload = {"issues": [{"id": 1, "status": "active", "stage": "coding"}]}
    assert ri._cached_list_is_current(payload) is True
    with env.conn:
        env.conn.execute("UPDATE issue SET stage='qa' WHERE id=1")
    gen["n"] = 22
    assert ri._cached_list_is_current(payload) is False
