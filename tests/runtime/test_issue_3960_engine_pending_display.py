import os, sys, sqlite3

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_sessions.db"))

import pytest


RK = "gitcode:org/engfallback"


@pytest.fixture
def attr_db(tmp_path, monkeypatch):
    _conn = sqlite3.connect(str(tmp_path / "attr.db"), check_same_thread=False)
    _conn.executescript("""
    CREATE TABLE agent_tasks (
        id TEXT PRIMARY KEY, event_seq INTEGER, runtime_id INTEGER DEFAULT 0,
        repo_key TEXT DEFAULT '', agent_type TEXT DEFAULT '',
        status TEXT DEFAULT 'queued', created_at TEXT
    );
    CREATE TABLE agent_runtimes (
        id INTEGER PRIMARY KEY, credential_id INTEGER DEFAULT 0, name TEXT,
        status TEXT DEFAULT 'offline', healthy INTEGER DEFAULT 0
    );
    CREATE TABLE runtime_credentials (
        id INTEGER PRIMARY KEY, device_name TEXT DEFAULT '', last_ip TEXT DEFAULT '',
        name TEXT DEFAULT '', status TEXT DEFAULT 'active'
    );
    CREATE TABLE devops_agent_session (
        id TEXT PRIMARY KEY, repo_key TEXT DEFAULT '', agent_type TEXT DEFAULT '',
        runtime_id INTEGER DEFAULT 0
    );
    """)
    import src.domains.runtime.engine.instances as _inst
    monkeypatch.setattr(_inst, "resolve_instance_id", lambda *_a, **_k: None)
    yield _conn
    _conn.close()


def _seed_runtime(conn, rid, name="opencode", device="worker-001", ip="127.0.0.1"):
    conn.execute(
        "INSERT INTO agent_runtimes (id, credential_id, name, status, healthy) VALUES (?,?,?, 'online', 1)",
        (rid, rid, name))
    conn.execute(
        "INSERT INTO runtime_credentials (id, device_name, name, last_ip) VALUES (?,?,?,?)",
        (rid, device, device, ip))
    conn.commit()


def _seed_task(conn, seq, runtime_id=0, status="pending", created="2026-12-01T00:00:00Z"):
    conn.execute(
        "INSERT INTO agent_tasks (id, event_seq, runtime_id, status, created_at) VALUES (?,?,?,?,?)",
        (f"task-{seq}", seq, runtime_id, status, created))
    conn.commit()


def _resolve(conn, seq, runtime="", scene_id="", agent_type="coding"):
    from src.domains.runtime.routes.events import EventEngineAttribution
    ev = [{"seq": seq, "repo_key": RK, "agent_type": agent_type,
           "runtime": runtime, "scene_id": scene_id}]
    return EventEngineAttribution(conn.cursor(), ev).resolve(seq)


class TestEnginePendingMarker:

    def test_scene_bound_pending(self, attr_db, monkeypatch):
        import src.domains.mgmt.pipeline_config as _pc
        monkeypatch.setattr(_pc, "get_scene_engine_ids", lambda *a, **k: [6001])
        _seed_runtime(attr_db, 6001, device="scene-host")
        _seed_task(attr_db, 6101, runtime_id=0, status="pending")

        r = _resolve(attr_db, 6101, runtime="opencode", scene_id="sc-1")
        assert r["engine_instance"] != "", "场景绑定应解析出引擎实例"
        assert r["engine_pending"] is True, \
            f"场景绑定（未派发）engine_pending 应为 True，实际={r.get('engine_pending')}"

    def test_dispatched_not_pending(self, attr_db):
        _seed_runtime(attr_db, 2001, device="worker-001")
        _seed_task(attr_db, 6102, runtime_id=2001, status="completed")

        r = _resolve(attr_db, 6102, runtime="opencode")
        assert r["engine_instance"] != ""
        assert r["engine_pending"] is False, \
            "真实派发（task runtime_id>0）engine_pending 必须为 False"

    def test_undispatched_guard_blocks_name_fallback(self, attr_db):
        _seed_runtime(attr_db, 1079, device="master-002")
        _seed_task(attr_db, 6103, runtime_id=0, status="pending")

        r = _resolve(attr_db, 6103, runtime="opencode")
        assert r["engine_instance"] == "", \
            f"未派发（pending task + bare 类型名）不应兜底出引擎，实际={r['engine_instance']!r}"
        assert r["engine_pending"] is False

    def test_failed_task_guard_blocks_fallback(self, attr_db):
        _seed_runtime(attr_db, 1080, device="master-003")
        _seed_task(attr_db, 6106, runtime_id=0, status="failed")

        r = _resolve(attr_db, 6106, runtime="opencode")
        assert r["engine_instance"] == ""
        assert r["engine_pending"] is False

    def test_scene_bound_then_dispatched_not_pending(self, attr_db, monkeypatch):
        import src.domains.mgmt.pipeline_config as _pc
        monkeypatch.setattr(_pc, "get_scene_engine_ids", lambda *a, **k: [6002])
        _seed_runtime(attr_db, 6002, device="scene-host2")
        _seed_task(attr_db, 6104, runtime_id=6002, status="running")

        r = _resolve(attr_db, 6104, runtime="opencode", scene_id="sc-1")
        assert r["engine_instance"] != ""
        assert r["engine_pending"] is False, \
            "场景绑定 + 已派发（task runtime_id>0 优先命中①）→ engine_pending=False"


class TestFallbackStillWorksForExecuted:

    def test_completed_task_no_runtime_still_falls_back(self, attr_db):
        _seed_runtime(attr_db, 4001, device="fallback-host")
        _seed_task(attr_db, 6105, runtime_id=0, status="completed")

        r = _resolve(attr_db, 6105, runtime="opencode")
        assert r["engine_instance"] != "", "completed 的 runtime_id=0 应走类型名兜底"
        assert r["engine_pending"] is False

    def test_task_row_cleaned_history_falls_back(self, attr_db):
        _seed_runtime(attr_db, 4002, device="history-host")

        r = _resolve(attr_db, 6107, runtime="opencode")
        assert r["engine_instance"] != "", "!415 历史事件应走类型名兜底"
        assert r["engine_pending"] is False, "task 行已清理（引擎确已执行）不标待派发"


class TestEnginePendingFieldContract:

    def test_field_always_bool(self, attr_db):
        r = _resolve(attr_db, 6108, runtime="")
        assert isinstance(r.get("engine_pending"), bool)
        assert r["engine_pending"] is False
