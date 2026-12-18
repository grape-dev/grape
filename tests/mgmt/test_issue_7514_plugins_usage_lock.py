"""Issue #7514：list_plugins 的 usage_map 解析/累加必须在全局 db_lock 之外。

seam：直接驱动 GET /api/plugins 的处理体 ``list_plugins``，用计数锁代理记录
「json.loads 被调用时所持 db_lock 深度」，并回归 usage_count 口径
（节点引用次数、坏 JSON/空行容错、场景变更后下次请求即为最新值）。
"""
import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

os.environ["DEVOPS_DB_PATH"] = os.path.join(
    os.path.dirname(__file__), "..", "..", "data", "test_sessions.db")

from src.kernel.session_manager import db, db_lock  # noqa: E402
from src.domains.mgmt.routes.plugins import list_plugins  # noqa: E402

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


def setup_module():
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM devops_pipeline_scene WHERE scene_id LIKE 'scene-7514-%'")
        c.execute("DELETE FROM grape_t_plugin WHERE name LIKE 'p7514-%'")
        for name in ("p7514-inuse", "p7514-idle", "p7514-other"):
            c.execute(
                "INSERT OR REPLACE INTO grape_t_plugin "
                "(id, name, version, display_name, description, manifest, category_id, "
                "like_count, object_key, scope, owner_id, created_by, status, org_id) "
                "VALUES (?,?,?,?,?,?,0,0,?,?,'','7514','active',0)",
                (f"id-{name}", name, "1.0.0", name, f"{name} desc", "{}",
                 f"test/plugins/official/{name}-1.0.0.zip", "official"))
        c.execute(
            "INSERT OR REPLACE INTO devops_pipeline_scene "
            "(scene_id, name, repo_key, nodes_json, is_active) VALUES (?,?,?,?,1)",
            ("scene-7514-a", "7514 A", "", _SCENE_NODES))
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
    _real_loads = json.loads

    def _loads(s, *args, **kwargs):
        if isinstance(s, str) and s == _SCENE_NODES:
            loads_depth.append(probe.depth)
        return _real_loads(s, *args, **kwargs)

    monkeypatch.setattr("src.kernel.session_manager.db_lock", probe)
    monkeypatch.setattr(json, "loads", _loads)

    by_name = _list_by_name()

    assert loads_depth, "nodes_json 必须照旧经过 json.loads 解析"
    assert set(loads_depth) == {0}, (
        f"nodes_json 反序列化不得持 db_lock，实际持锁深度 {loads_depth}")
    assert by_name["p7514-inuse"]["usage_count"] == 2
    assert by_name["p7514-idle"]["usage_count"] == 0


def test_usage_count_tolerates_bad_json_and_follows_scene_changes():
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT OR REPLACE INTO devops_pipeline_scene "
            "(scene_id, name, repo_key, nodes_json, is_active) VALUES (?,?,?,?,1)",
            ("scene-7514-bad", "7514 bad", "", "{not json"))
        c.execute(
            "INSERT OR REPLACE INTO devops_pipeline_scene "
            "(scene_id, name, repo_key, nodes_json, is_active) VALUES (?,?,?,?,1)",
            ("scene-7514-empty", "7514 empty", "", ""))
        c.execute(
            "INSERT OR REPLACE INTO devops_pipeline_scene "
            "(scene_id, name, repo_key, nodes_json, is_active) VALUES (?,?,?,?,1)",
            ("scene-7514-null", "7514 null", "", None))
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