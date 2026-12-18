"""Issue #7514：list_plugins 的 usage_map 解析/累加必须在全局 db_lock 之外。

seam：直接驱动 GET /api/plugins 的处理体 ``list_plugins``，用计数锁代理记录
「json.loads 被调用时所持 db_lock 深度」与「SELECT nodes_json 取数时所持 db_lock
深度」，并回归 usage_count 口径（节点引用次数、坏 JSON/空行容错、场景变更后下次
请求即为最新值）。每个用例前自建所需场景，用例间不共享可变场景状态。
"""
import json
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

os.environ["DEVOPS_DB_PATH"] = os.path.join(
    os.path.dirname(__file__), "..", "..", "data", "test_sessions.db")

from src.domains.mgmt.routes.plugins import list_plugins
from src.kernel.session_manager import db, db_lock

_UID = "7514001"

_SCENE_NODES = json.dumps([
    {"id": "coding", "plugins": ["p7514-inuse", "p7514-other"]},
    {"id": "qa", "plugins": ["p7514-inuse"]},
])


class _LockProbe:
    """db_lock 代理：记录当前线程的持锁深度（RLock 可重入，按 acquire 计）。"""

    def __init__(self, inner):
        self._inner = inner
        self.depth = 0

    def __enter__(self):
        self._inner.acquire()
        self.depth += 1
        return self

    def __exit__(self, *exc):
        self.depth -= 1
        self._inner.release()
        return False

    def acquire(self, *args, **kwargs):
        ok = self._inner.acquire(*args, **kwargs)
        if ok:
            self.depth += 1
        return ok

    def release(self):
        self.depth -= 1
        self._inner.release()


class _FetchProbe:
    """游标代理：记录 nodes_json 查询 fetchall 时的持锁深度。"""

    def __init__(self, inner, probe, fetch_depths):
        self._inner = inner
        self._probe = probe
        self._fetch_depths = fetch_depths

    def fetchall(self):
        self._fetch_depths.append(self._probe.depth)
        return self._inner.fetchall()

    def __getattr__(self, name):
        return getattr(self._inner, name)


class _CursorProbe:
    """游标代理：记录 nodes_json SELECT 发出时的持锁深度。"""

    def __init__(self, inner, probe, select_depths, fetch_depths):
        self._inner = inner
        self._probe = probe
        self._select_depths = select_depths
        self._fetch_depths = fetch_depths

    def execute(self, sql, *args, **kwargs):
        cur = self._inner.execute(sql, *args, **kwargs)
        if "SELECT nodes_json FROM devops_pipeline_scene" in sql:
            self._select_depths.append(self._probe.depth)
            return _FetchProbe(cur, self._probe, self._fetch_depths)
        return cur

    def __getattr__(self, name):
        return getattr(self._inner, name)


class _DbProbe:
    """连接代理：仅拦截 cursor()，其余属性透传。"""

    def __init__(self, inner, probe, select_depths, fetch_depths):
        self._inner = inner
        self._probe = probe
        self._select_depths = select_depths
        self._fetch_depths = fetch_depths

    def cursor(self):
        return _CursorProbe(
            self._inner.cursor(), self._probe, self._select_depths, self._fetch_depths)

    def __getattr__(self, name):
        return getattr(self._inner, name)


@pytest.fixture(autouse=True)
def _reset_7514_scenes():
    """每个用例独占 7514 场景集合：起始只有 scene-7514-a（_SCENE_NODES）。"""
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM devops_pipeline_scene WHERE scene_id LIKE 'scene-7514-%'")
        c.execute(
            "INSERT OR REPLACE INTO devops_pipeline_scene "
            "(scene_id, name, repo_key, nodes_json, is_active) VALUES (?,?,?,?,1)",
            ("scene-7514-a", "7514 A", "", _SCENE_NODES))
        db.commit()
    yield


def setup_module():
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM grape_t_plugin WHERE name LIKE 'p7514-%'")
        for name in ("p7514-inuse", "p7514-idle", "p7514-other"):
            c.execute(
                "INSERT OR REPLACE INTO grape_t_plugin "
                "(id, name, version, display_name, description, manifest, category_id, "
                "like_count, object_key, scope, owner_id, created_by, status, org_id) "
                "VALUES (?,?,?,?,?,?,0,0,?,?,'','7514','active',0)",
                (f"id-{name}", name, "1.0.0", name, f"{name} desc", "{}",
                 f"test/plugins/official/{name}-1.0.0.zip", "official"))
        db.commit()


def teardown_module():
    with db_lock:
        db.execute("DELETE FROM devops_pipeline_scene WHERE scene_id LIKE 'scene-7514-%'")
        db.execute("DELETE FROM grape_t_plugin WHERE name LIKE 'p7514-%'")
        db.commit()


def _list_by_name():
    out = list_plugins(user={"id": _UID, "org_id": 0})
    return {p["name"]: p for p in out["plugins"]}


def test_usage_map_parsed_outside_db_lock(monkeypatch):
    probe = _LockProbe(db_lock)
    loads_depth = []
    select_depth = []
    fetch_depth = []
    _real_loads = json.loads

    def _loads(s, *args, **kwargs):
        if isinstance(s, str) and s == _SCENE_NODES:
            loads_depth.append(probe.depth)
        return _real_loads(s, *args, **kwargs)

    monkeypatch.setattr("src.kernel.session_manager.db_lock", probe)
    monkeypatch.setattr(
        "src.kernel.session_manager.db",
        _DbProbe(db, probe, select_depth, fetch_depth))
    monkeypatch.setattr(json, "loads", _loads)

    by_name = _list_by_name()

    assert select_depth, "nodes_json 行读取仍应经 SELECT 取自 DB"
    assert fetch_depth, "nodes_json 行读取仍应经 fetchall 取回"
    assert min(select_depth) >= 1, f"SELECT nodes_json 必须在 db_lock 内，实际深度 {select_depth}"
    assert min(fetch_depth) >= 1, f"fetchall 必须在 db_lock 内，实际深度 {fetch_depth}"
    assert loads_depth, "nodes_json 必须照旧经过 json.loads 解析"
    assert set(loads_depth) == {0}, (
        f"nodes_json 反序列化不得持 db_lock，实际持锁深度 {loads_depth}")
    assert by_name["p7514-inuse"]["usage_count"] == 2
    assert by_name["p7514-idle"]["usage_count"] == 0


def test_usage_count_tolerates_bad_json_and_follows_scene_changes():
    with db_lock:
        c = db.cursor()
        for scene_id, name, nodes_json in (
            ("scene-7514-bad", "7514 bad", "{not json"),
            ("scene-7514-empty", "7514 empty", ""),
            ("scene-7514-null", "7514 null", None),
        ):
            c.execute(
                "INSERT OR REPLACE INTO devops_pipeline_scene "
                "(scene_id, name, repo_key, nodes_json, is_active) VALUES (?,?,?,?,1)",
                (scene_id, name, "", nodes_json))
        db.commit()

    by_name = _list_by_name()
    assert by_name["p7514-inuse"]["usage_count"] == 2, "坏 JSON/空行/空值必须跳过，不影响其它场景计数"

    with db_lock:
        db.execute(
            "UPDATE devops_pipeline_scene SET nodes_json=? WHERE scene_id='scene-7514-a'",
            (json.dumps([{"id": "coding", "plugins": ["p7514-idle"]}]),))
        db.commit()

    by_name = _list_by_name()
    assert by_name["p7514-inuse"]["usage_count"] == 0
    assert by_name["p7514-idle"]["usage_count"] == 1, "节点 plugins 变更后下次请求必须是最新值"