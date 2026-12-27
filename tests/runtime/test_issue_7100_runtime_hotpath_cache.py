import json
import time

import pytest

from src.domains.runtime.pipeline import scene_cache
from src.domains.runtime.pipeline import event_pipeline as ep
from src.domains.runtime import issues_center as ic
from src.domains.runtime.im import seen_store



def test_scene_cache_preserves_three_states(monkeypatch):
    import src.domains.mgmt.public as mgmt

    calls = {"nodes": 0, "rows": 0, "active": 0}

    def _nodes(repo_key, scene_id):
        calls["nodes"] += 1
        return None

    def _rows(repo_key):
        calls["rows"] += 1
        return [("s1", "[]", "{}"), ("s2", '{"a":1}', '{"work_branch":"dev"}')]

    def _active(repo_key, scene_id):
        calls["active"] += 1
        return (9, '{"tag":"qa"}')

    monkeypatch.setattr(mgmt, "scene_nodes_any", _nodes)
    monkeypatch.setattr(mgmt, "list_pr_subscription_scenes_any", _rows)
    monkeypatch.setattr(mgmt, "scene_active_nodes_any", _active)

    assert scene_cache.scene_nodes_any("rk", "s1") is None
    assert scene_cache.list_pr_subscription_scenes_any("rk") == [
        ("s1", "[]", "{}"), ("s2", '{"a":1}', '{"work_branch":"dev"}')]
    assert scene_cache.scene_active_nodes_any("rk", "s1") == (9, '{"tag":"qa"}')

    assert calls == {"nodes": 1, "rows": 1, "active": 1}


def test_scene_cache_shared_across_event_pipeline_sites(monkeypatch):
    import src.domains.mgmt.public as mgmt

    calls = {"nodes": 0, "rows": 0}
    qa_json = json.dumps([{"tag": "qa", "enabled": True, "skill": "qa-cli"}])
    rows = [("scene-1", qa_json, json.dumps({"work_branch": "dev"}))]

    def _nodes(repo_key, scene_id):
        calls["nodes"] += 1
        return qa_json

    def _rows(repo_key):
        calls["rows"] += 1
        return list(rows)

    monkeypatch.setattr(mgmt, "scene_nodes_any", _nodes)
    monkeypatch.setattr(mgmt, "list_pr_subscription_scenes_any", _rows)

    assert ep._scene_qa_skill("rk", "scene-1", []) == "qa-cli"
    assert ep._scene_qa_skill("rk", "scene-1", []) == "qa-cli"
    assert ep._match_pr_subscription("rk", {}, "pull_request_opened", "dev")[0][1] == "qa-cli"
    assert ep._match_pr_subscription("rk", {}, "pull_request_opened", "dev")[0][1] == "qa-cli"

    assert calls == {"nodes": 1, "rows": 1}


def test_scene_cache_invalidation_and_ttl(monkeypatch):
    import src.domains.mgmt.public as mgmt

    state = {"v": '{"n":1}'}
    monkeypatch.setattr(mgmt, "scene_nodes_any", lambda repo_key, scene_id: state["v"])

    assert scene_cache.scene_nodes_any("rk", "s1") == '{"n":1}'
    state["v"] = '{"n":2}'
    assert scene_cache.scene_nodes_any("rk", "s1") == '{"n":1}'

    scene_cache.invalidate_scene_cache("s1", "rk")
    assert scene_cache.scene_nodes_any("rk", "s1") == '{"n":2}'

    monkeypatch.setattr(scene_cache, "_SCENE_CACHE_TTL", -1.0)
    scene_cache.invalidate_scene_cache("s1", "rk")
    state["v"] = '{"n":3}'
    assert scene_cache.scene_nodes_any("rk", "s1") == '{"n":3}'
    state["v"] = '{"n":4}'
    assert scene_cache.scene_nodes_any("rk", "s1") == '{"n":4}'


def test_scene_cache_batch_key_invalidated_by_scene_write(monkeypatch):
    import src.domains.mgmt.public as mgmt

    rows = [("s1", "[]", "{}")]
    monkeypatch.setattr(mgmt, "list_pr_subscription_scenes_any", lambda repo_key: list(rows))

    assert scene_cache.list_pr_subscription_scenes_any("rk") == [("s1", "[]", "{}")]
    rows.clear()
    rows.append(("s1", '{"work_branch":"main"}', "{}"))

    scene_cache.invalidate_scene_cache("s1", "rk")
    assert scene_cache.list_pr_subscription_scenes_any("rk") == [
        ("s1", '{"work_branch":"main"}', "{}")], "保存场景后批量键须立即失效"


def test_pipeline_config_clear_reaches_runtime_cache(monkeypatch):
    from src.domains.mgmt import pipeline_config as pc
    import src.domains.mgmt.public as mgmt

    state = {"v": '{"n":1}'}
    monkeypatch.setattr(mgmt, "scene_nodes_any", lambda repo_key, scene_id: state["v"])

    assert scene_cache.scene_nodes_any("rk", "s1") == '{"n":1}'
    state["v"] = '{"n":2}'

    pc.invalidate_scene_cache()
    assert scene_cache.scene_nodes_any("rk", "s1") == '{"n":2}'



class _FakeCursor:
    def __init__(self, responder):
        self._responder = responder
        self.executes = []
        self._rows = []

    def execute(self, sql, params=()):
        self.executes.append((sql, params))
        self._rows = self._responder(sql, params)

    def fetchall(self):
        return self._rows


class _FakeReadCtx:
    def __init__(self, cursor):
        self._cursor = cursor

    def __enter__(self):
        return self._cursor

    def __exit__(self, *exc):
        return False


def test_batch_pr_issue_keys_single_sql_and_equivalence(monkeypatch):
    pr_hit, issue_hit = ("rk", "#1"), ("rk", "#2")
    responses = [[pr_hit, issue_hit], [issue_hit]]

    class _Responder:
        def __init__(self):
            self.i = 0

        def __call__(self, sql, params):
            rows = responses[self.i]
            self.i += 1
            return rows

    cur = _FakeCursor(_Responder())
    monkeypatch.setattr(ic, "runtime_read", lambda _db: _FakeReadCtx(cur))

    keys = [pr_hit, issue_hit]
    out = ic._batch_fetch_pr_issue_keys(keys)

    assert out == {pr_hit}, "PR 事件命中但存在 issue 生命周期事件的编号应排除"
    assert len(cur.executes) == 2, "2 个 key 应为 1 次 PR SQL + 1 次 issue SQL，不得逐 key"
    assert " OR " in cur.executes[0][0]
    _flat = cur.executes[0][1]
    assert "rk" in _flat and "#1" in _flat and "#2" in _flat, "同一 SQL OR 链须覆盖全部 key"


def test_batch_pr_issue_keys_empty_and_missing_key(monkeypatch):
    cur = _FakeCursor(lambda sql, params: [])
    monkeypatch.setattr(ic, "runtime_read", lambda _db: _FakeReadCtx(cur))
    assert ic._batch_fetch_pr_issue_keys([]) == set()
    assert cur.executes == []

    assert ic._batch_fetch_pr_issue_keys([("rk", ""), ("rk", None)]) == set()
    assert len(cur.executes) == 1


def test_batch_agent_statuses_single_sql(monkeypatch):
    cur = _FakeCursor(lambda sql, params: [])

    class _FakeDb:
        def cursor(self):
            return cur

    monkeypatch.setattr(ic, "_rt_db", _FakeDb())
    keys = [("rk", "#1"), ("rk", "#2"), ("rk", "#3")]
    out = ic._batch_fetch_agent_statuses(keys)

    assert set(out) == set(keys)
    assert len(cur.executes) == 1, "3 个 key 只应发一次 events SQL"
    assert " OR " in cur.executes[0][0]


def test_batch_agent_statuses_empty_does_no_sql(monkeypatch):
    cur = _FakeCursor(lambda sql, params: [])

    class _FakeDb:
        def cursor(self):
            return cur

    monkeypatch.setattr(ic, "_rt_db", _FakeDb())
    assert ic._batch_fetch_agent_statuses([]) == {}
    assert cur.executes == []



@pytest.fixture()
def _seen_app():
    from src.kernel.session_manager import db, db_lock
    app = f"cli_i7100_{int(time.time() * 1000000)}"
    yield app
    with db_lock:
        db.cursor().execute("DELETE FROM bot_seen_messages WHERE app_id=?", (app,))
        db.commit()
    seen_store._STATES.pop(app, None)
    seen_store._PENDING.pop(app, None)


def _db_seen_rows(app):
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        return {r[0] for r in db.cursor().execute(
            "SELECT message_id FROM bot_seen_messages WHERE app_id=?", (app,)).fetchall()}


def test_seen_cold_start_reads_db(_seen_app):
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        db.cursor().execute(
            "INSERT OR IGNORE INTO bot_seen_messages (app_id, message_id, seen_at) VALUES (?,?,?)",
            (_seen_app, "old-1", time.time()))
        db.commit()

    assert seen_store.check_and_mark_seen(_seen_app, "old-1") is False
    assert seen_store.check_and_mark_seen(_seen_app, "new-1") is True


def test_seen_hot_path_batches_no_immediate_db_write(_seen_app):
    assert seen_store.check_and_mark_seen(_seen_app, "m-1") is True
    assert seen_store.check_and_mark_seen(_seen_app, "m-2") is True
    assert seen_store.check_and_mark_seen(_seen_app, "m-2") is False

    assert _db_seen_rows(_seen_app) == set(), "热路径不得逐条写库"
    assert seen_store.flush_seen_msg_ids(_seen_app) == 2
    assert _db_seen_rows(_seen_app) == {"m-1", "m-2"}


def test_seen_memory_set_bounded_evicts_oldest(_seen_app, monkeypatch):
    monkeypatch.setattr(seen_store, "_SEEN_MSG_MAX_LOAD", 3)
    for i in range(5):
        assert seen_store.check_and_mark_seen(_seen_app, f"m-{i}") is True

    ids = list(seen_store._state(_seen_app).ids)
    assert len(ids) <= 3
    assert ids == ["m-2", "m-3", "m-4"], "超上界应淘汰最旧条目"


def test_seen_cold_start_over_bound_evicts_oldest(_seen_app, monkeypatch):
    from src.kernel.session_manager import db, db_lock
    monkeypatch.setattr(seen_store, "_SEEN_MSG_MAX_LOAD", 3)
    now = time.time()
    with db_lock:
        for i in range(5):
            db.cursor().execute(
                "INSERT OR IGNORE INTO bot_seen_messages (app_id, message_id, seen_at) VALUES (?,?,?)",
                (_seen_app, f"m-{i}", now + i))
        db.commit()

    assert seen_store.check_and_mark_seen(_seen_app, "m-5") is True

    ids = list(seen_store._state(_seen_app).ids)
    assert ids == ["m-3", "m-4", "m-5"], "冷启动快照须保留旧→新顺序，淘汰最旧而非任意"

def test_seen_pending_bounded_and_logged_on_db_failure(_seen_app, monkeypatch, caplog):
    class _BadCursor:
        def executemany(self, *args, **kwargs):
            raise RuntimeError("database is locked")

    class _BadDb:
        def cursor(self):
            return _BadCursor()

    monkeypatch.setattr(seen_store, "db", _BadDb())
    monkeypatch.setattr(seen_store, "_PENDING_MAX", 3)
    for i in range(6):
        assert seen_store.check_and_mark_seen(_seen_app, f"m-{i}") is True
    assert len(seen_store._PENDING[_seen_app]) == 3, "待写队列须按上界裁剪"

    with caplog.at_level("WARNING"):
        assert seen_store.flush_seen_msg_ids(_seen_app) == 0
    assert len(seen_store._PENDING[_seen_app]) <= 3, "失败重排后仍须受上界约束"
    assert any("flush seen msg ids failed" in r.message for r in caplog.records)


def test_scene_cache_ttl_single_source():
    from src.domains.mgmt import pipeline_config as pc
    from src.kernel.scene_cache_defaults import SCENE_CACHE_TTL_SECONDS

    assert scene_cache._SCENE_CACHE_TTL is SCENE_CACHE_TTL_SECONDS
    assert pc._SCENE_CACHE_TTL is SCENE_CACHE_TTL_SECONDS


def test_runtime_public_invalidate_scene_cache(monkeypatch):
    import src.domains.mgmt.public as mgmt
    from src.domains.runtime import public

    state = {"v": '{"n":1}'}
    monkeypatch.setattr(mgmt, "scene_nodes_any", lambda repo_key, scene_id: state["v"])
    assert scene_cache.scene_nodes_any("rk", "s1") == '{"n":1}'

    state["v"] = '{"n":2}'
    public.invalidate_scene_cache("s1", "rk")
    assert scene_cache.scene_nodes_any("rk", "s1") == '{"n":2}'
