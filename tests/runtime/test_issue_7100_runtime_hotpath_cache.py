"""Issue #7100：运行时热点统一（场景节点缓存 / 批查守卫 / IM 去重内存化）。

覆盖验收口径：
- R1：各口径（不过滤 is_active / 批量 / 仅 active）各保留，逐字节等价；
      写路径失效即时生效、TTL 到期重解析；各访问器共享同一缓存（底层解析次数）。
- R2：既有单 SQL 批查与逐条语义等价（含 key 缺失/空集），守卫断言非逐 key SQL。
- R3：冷启动首条查 DB；热路径不逐条写库、批量落库；内存集有上界并淘汰最旧。
"""
import json
import time

import pytest

from src.domains.runtime.pipeline import scene_cache
from src.domains.runtime.pipeline import event_pipeline as ep
from src.domains.runtime import issues_center as ic
from src.domains.runtime.im import seen_store


# ============================== R1 ==============================

def test_scene_cache_preserves_three_states(monkeypatch):
    """A 不过滤 is_active / B 批量多场景 / C 仅 active 各返还原值，互不削平。"""
    import src.domains.mgmt.public as mgmt

    calls = {"nodes": 0, "rows": 0, "active": 0}

    def _nodes(repo_key, scene_id):
        calls["nodes"] += 1
        return None  # 单场景无行 -> None

    def _rows(repo_key):
        calls["rows"] += 1
        return [("s1", "[]", "{}"), ("s2", '{"a":1}', '{"work_branch":"dev"}')]

    def _active(repo_key, scene_id):
        calls["active"] += 1
        return (9, '{"tag":"qa"}')

    monkeypatch.setattr(mgmt, "scene_nodes_any", _nodes)
    monkeypatch.setattr(mgmt, "list_pr_subscription_scenes_any", _rows)
    monkeypatch.setattr(mgmt, "scene_active_nodes_any", _active)

    assert scene_cache.scene_nodes_any("rk", "s1") is None  # A: 保留 None，不兜 "[]"
    assert scene_cache.list_pr_subscription_scenes_any("rk") == [
        ("s1", "[]", "{}"), ("s2", '{"a":1}', '{"work_branch":"dev"}')]
    assert scene_cache.scene_active_nodes_any("rk", "s1") == (9, '{"tag":"qa"}')

    # A 与 C 是同一 (scene_id, repo_key) 但口径不同：必须各存各的，不能互相命中。
    assert calls == {"nodes": 1, "rows": 1, "active": 1}


def test_scene_cache_shared_across_event_pipeline_sites(monkeypatch):
    """QA skill 解析与 PR 订阅匹配走同一份缓存：同一底层解析只发生一次。"""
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
    """写路径失效即时生效；TTL 到期后重新解析。"""
    import src.domains.mgmt.public as mgmt

    state = {"v": '{"n":1}'}
    monkeypatch.setattr(mgmt, "scene_nodes_any", lambda repo_key, scene_id: state["v"])

    assert scene_cache.scene_nodes_any("rk", "s1") == '{"n":1}'
    state["v"] = '{"n":2}'
    assert scene_cache.scene_nodes_any("rk", "s1") == '{"n":1}'  # 命中缓存

    scene_cache.invalidate_scene_cache("s1", "rk")
    assert scene_cache.scene_nodes_any("rk", "s1") == '{"n":2}'  # 写路径失效即时生效

    # TTL 到期：把 TTL 置负，写入的条目立即过期 -> 下次调用重解析
    monkeypatch.setattr(scene_cache, "_SCENE_CACHE_TTL", -1.0)
    scene_cache.invalidate_scene_cache("s1", "rk")
    state["v"] = '{"n":3}'
    assert scene_cache.scene_nodes_any("rk", "s1") == '{"n":3}'  # 失效后首次：写入即过期
    state["v"] = '{"n":4}'
    assert scene_cache.scene_nodes_any("rk", "s1") == '{"n":4}'  # TTL 过期后重新解析


def test_scene_cache_batch_key_invalidated_by_scene_write(monkeypatch):
    """单场景写路径（scene_id+repo_key）必须同时失效该仓库的批量订阅键。"""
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
    """pipeline_config 无参清空也必须落到 runtime scene_cache，否则派发读旧节点。"""
    from src.domains.mgmt import pipeline_config as pc
    import src.domains.mgmt.public as mgmt

    state = {"v": '{"n":1}'}
    monkeypatch.setattr(mgmt, "scene_nodes_any", lambda repo_key, scene_id: state["v"])

    assert scene_cache.scene_nodes_any("rk", "s1") == '{"n":1}'
    state["v"] = '{"n":2}'

    pc.invalidate_scene_cache()
    assert scene_cache.scene_nodes_any("rk", "s1") == '{"n":2}'


# ============================== R2 ==============================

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
    """2 个 key 只发 1 次 PR 事件 SQL（非逐 key）；结果与逐 key 口径一致。"""
    pr_hit, issue_hit = ("rk", "#1"), ("rk", "#2")
    responses = [[pr_hit, issue_hit], [issue_hit]]  # 第二次查询：issue 生命周期命中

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

    # key 缺失（issue_id 为空）不崩溃、不逐 key：PR 事件 SQL 一次、无命中即跳过
    assert ic._batch_fetch_pr_issue_keys([("rk", ""), ("rk", None)]) == set()
    assert len(cur.executes) == 1


def test_batch_agent_statuses_single_sql(monkeypatch):
    """多 key 一次 SQL 取回全部事件，而非逐 key 查询。"""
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


# ============================== R3 ==============================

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
    """新进程首条（内存未加载）仍查 DB：库里已有的消息判为重复。"""
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        db.cursor().execute(
            "INSERT OR IGNORE INTO bot_seen_messages (app_id, message_id, seen_at) VALUES (?,?,?)",
            (_seen_app, "old-1", time.time()))
        db.commit()

    assert seen_store.check_and_mark_seen(_seen_app, "old-1") is False
    assert seen_store.check_and_mark_seen(_seen_app, "new-1") is True


def test_seen_hot_path_batches_no_immediate_db_write(_seen_app):
    """热路径不逐条写库；flush 一次批量落库。"""
    assert seen_store.check_and_mark_seen(_seen_app, "m-1") is True
    assert seen_store.check_and_mark_seen(_seen_app, "m-2") is True
    assert seen_store.check_and_mark_seen(_seen_app, "m-2") is False  # 内存去重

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
    """冷启动快照超上界：装载保留 seen_at 顺序，溢出一条时淘汰快照里最旧的。"""
    from src.kernel.session_manager import db, db_lock
    monkeypatch.setattr(seen_store, "_SEEN_MSG_MAX_LOAD", 3)
    now = time.time()
    with db_lock:
        for i in range(5):   # m-4 最新，m-0 最旧
            db.cursor().execute(
                "INSERT OR IGNORE INTO bot_seen_messages (app_id, message_id, seen_at) VALUES (?,?,?)",
                (_seen_app, f"m-{i}", now + i))
        db.commit()

    # 首条触发冷启动装载最近 3 条（m-2/m-3/m-4）→ 记 m-5 溢出淘汰 m-2。
    assert seen_store.check_and_mark_seen(_seen_app, "m-5") is True

    ids = list(seen_store._state(_seen_app).ids)
    assert ids == ["m-3", "m-4", "m-5"], "冷启动快照须保留旧→新顺序，淘汰最旧而非任意"

def test_seen_pending_bounded_and_logged_on_db_failure(_seen_app, monkeypatch, caplog):
    """DB 持续不可写：待写队列不超上界，失败批次有告警，不静默。"""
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
    """mgmt 与 runtime 两份缓存 TTL 取自同一 kernel 常量，避免双源漂移。"""
    from src.domains.mgmt import pipeline_config as pc
    from src.kernel.scene_cache_defaults import SCENE_CACHE_TTL_SECONDS

    assert scene_cache._SCENE_CACHE_TTL is SCENE_CACHE_TTL_SECONDS
    assert pc._SCENE_CACHE_TTL is SCENE_CACHE_TTL_SECONDS


def test_runtime_public_invalidate_scene_cache(monkeypatch):
    """mgmt 写路径经 runtime.public 门面失效，不直接依赖 runtime 内部模块。"""
    import src.domains.mgmt.public as mgmt
    from src.domains.runtime import public

    state = {"v": '{"n":1}'}
    monkeypatch.setattr(mgmt, "scene_nodes_any", lambda repo_key, scene_id: state["v"])
    assert scene_cache.scene_nodes_any("rk", "s1") == '{"n":1}'

    state["v"] = '{"n":2}'
    public.invalidate_scene_cache("s1", "rk")
    assert scene_cache.scene_nodes_any("rk", "s1") == '{"n":2}'
