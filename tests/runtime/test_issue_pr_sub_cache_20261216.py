import contextlib
import sqlite3
import sys
import threading

import pytest

_PATCH_DB_MODULES = (
    "src.kernel.session_manager", "src.domains.runtime.event_store", "src.domains.runtime.pipeline.event_pipeline",
    "src.domains.mgmt.user.db", "src.api.session_store", "src.domains.runtime.issues_center",
    "src.api.db_setup", "src.domains.runtime.routes.events", "src.api.token_resolver",
    "src.domains.runtime.routes.issues",
)

RK = "gitcode:test/icache"
RKS = [RK, "test/icache"]
PR_NUM = 4321
SCENE = "scene-cache"


@pytest.fixture(autouse=True)
def _mock_db(monkeypatch):
    import src.kernel.session_manager as _sm
    import src.api.db_setup as _dbs
    _conn = sqlite3.connect(":memory:", check_same_thread=False)
    _lock = threading.RLock()
    for _name in _PATCH_DB_MODULES:
        _mod = sys.modules.get(_name)
        if _mod is None:
            continue
        monkeypatch.setattr(_mod, "db", _conn, raising=False)
        monkeypatch.setattr(_mod, "db_lock", _lock, raising=False)
    import src.domains.mgmt.user.db as _mg_db
    import src.kernel.bulk_read as _bulk
    _mg_db.init_db()
    _dbs.init_database()

    @contextlib.contextmanager
    def _fake_reader(domain=""):
        _c = _conn.cursor()
        try:
            yield _c
        finally:
            _c.close()

    monkeypatch.setattr(_bulk, "reader", _fake_reader)
    from src.domains.mgmt.user.db import _USER_REPOS_DDL
    with _lock:
        _conn.execute(_USER_REPOS_DDL)
        _c = _conn.cursor()
        _c.execute(
            "INSERT OR REPLACE INTO managed_repos (repo_key, repo_owner, repo_name, full_name) "
            "VALUES (?,?,?,?)", (RK, "test", "icache", "test/icache"))
        _conn.commit()

    state = {"n": 0}

    def _trace(_stmt):
        state["n"] += 1

    _conn.set_trace_callback(_trace)
    yield _conn, state
    _conn.set_trace_callback(None)
    _conn.close()


from src.domains.runtime.routes import issues as issues_mod


def _seed_pr_event(conn):
    with conn:
        c = conn.cursor()
        c.execute("DELETE FROM events WHERE repo_key=? AND issue_id LIKE '#pr_%'", (RK,))
        c.execute(
            "INSERT INTO events (repo_key, issue_id, event_type, agent_type, title, status, result, scene_id) "
            "VALUES (?,?,?,?,?,?,?,?)",
            (RK, f"#pr_{PR_NUM}_{SCENE}", "a2a_event", "qa", "失败1", "failed", "boom", SCENE))
    conn.commit()


@pytest.fixture(autouse=True)
def _clear_cache():
    issues_mod._pr_sub_cache_clear()
    yield
    issues_mod._pr_sub_cache_clear()


def test_empty_numbers_short_circuits_without_sql(_mock_db):
    _conn, state = _mock_db
    for fn in (issues_mod._group_events_by_issue, issues_mod._issue_stage_map,
               issues_mod._task_status_map):
        before = state["n"]
        out = fn(RKS, numbers=[])
        assert not out, f"{fn.__name__}(numbers=[]) 必须返回空"
        assert state["n"] == before, (
            f"{fn.__name__}(numbers=[]) 不得访问数据库（空集合曾被放大成整仓扫描）")


def test_numbers_none_still_means_full_repo(_mock_db):
    _conn, state = _mock_db
    for fn in (issues_mod._group_events_by_issue, issues_mod._issue_stage_map,
               issues_mod._task_status_map):
        before = state["n"]
        fn(RKS, numbers=None)
        assert state["n"] > before, f"{fn.__name__}(numbers=None) 必须照旧读库（异常路径的全量语义）"


def test_cache_hit_avoids_second_scan_and_isolates_top_level_keys(_mock_db):
    _conn, state = _mock_db
    _seed_pr_event(_conn)
    first = issues_mod._query_pr_subscription_events(RKS, cache=True)
    assert first, "种了 PR 事件却拿到空卡片"
    after_first = state["n"]

    second = issues_mod._query_pr_subscription_events(RKS, cache=True)
    assert second == first, "缓存命中必须返回等价卡片"
    assert state["n"] == after_first, "TTL 内二次调用不得再扫库"

    second[0]["attachments"] = second[0].get("attachments", []) + ["__probe__"]
    third = issues_mod._query_pr_subscription_events(RKS, cache=True)
    assert "__probe__" not in (third[0].get("attachments") or []), "缓存被调用方污染"


def test_empty_result_is_not_cached(_mock_db):
    _conn, state = _mock_db
    empty = issues_mod._query_pr_subscription_events(["gitcode:test/nothing"], cache=True)
    assert empty == []
    before = state["n"]
    issues_mod._query_pr_subscription_events(["gitcode:test/nothing"], cache=True)
    assert state["n"] > before, "空结果不得进缓存（否则一次读失败被放大成整个 TTL 的空白）"


def test_degraded_result_is_not_cached(_mock_db, monkeypatch):
    _conn, state = _mock_db
    _seed_pr_event(_conn)

    def _boom(*_a, **_kw):
        raise RuntimeError("simulated shard failure")

    import src.domains.runtime.event_status as _es
    monkeypatch.setattr(_es, "latest_task_status_map", _boom)

    first = issues_mod._query_pr_subscription_events(RKS, cache=True)
    assert first, "分片失败不应清空卡片（只降级字段）"
    after_first = state["n"]
    issues_mod._query_pr_subscription_events(RKS, cache=True)
    assert state["n"] > after_first, "降级结果不得进缓存（否则整个 TTL 都复制这份降级卡片）"


def test_branch_tip_single_encodes_slash_ref_and_falls_back(monkeypatch):
    from src.api import git_repo_api as G
    from fastapi import HTTPException

    seen = {}

    monkeypatch.setattr(G, "_vcs_url",
                        lambda owner, repo, sub, params, p: f"https://x/api/v5/repos/{owner}/{repo}/branches")
    monkeypatch.setattr(G, "_remember_branch_tip", lambda *a, **k: None)

    def _ok(p, method, url, token):
        seen["url"] = url
        return {"name": "fix/123", "commit": {"sha": "abc123"}}

    monkeypatch.setattr(G, "_vcs_req", _ok)
    got = G._branch_tip_single("o", "r", "fix/123", "tok", "gitcode", "gitcode:o/r")
    assert got and got["sha"] == "abc123" and got["exists"] is True
    assert seen["url"].endswith("/branches/fix%2F123"), seen["url"]

    def _not_found(*_a, **_kw):
        raise HTTPException(status_code=404, detail="branch not found")

    monkeypatch.setattr(G, "_vcs_req", _not_found)
    assert G._branch_tip_single("o", "r", "missing", "tok", "gitcode", "gitcode:o/r") is None

    def _boom(*_a, **_kw):
        raise RuntimeError("network down")

    monkeypatch.setattr(G, "_vcs_req", _boom)
    assert G._branch_tip_single("o", "r", "dev", "tok", "gitcode", "gitcode:o/r") is None
