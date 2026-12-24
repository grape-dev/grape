"""事件详情引擎行「待派发」标记测试（Issue #3960）

背景：任务未派发/未开始时，事件详情页 Engine: 行因归因链兜底（场景绑定/类型名
匹配）显示出具体引擎名（如 opencode），与「已派发」无法区分，用户误以为已在执行。

改动点（EventEngineAttribution）：
- resolve() 增加「未派发守卫」：最近 task 非空且非 completed/running、且无任何
  真实绑定（task runtime_id>0 / 场景 / session）时，不做实例名/类型名兜底。
- 增加 engine_pending：引擎来自场景/session 绑定或类型名兜底（非 task 真实
  派发）且最近 task 未跑完 → True，前端引擎名旁标「待派发」。

本用例直接实例化 EventEngineAttribution（detail 端点 #6831 已切到该类，
单测归因类比走 HTTP 更稳）。
"""
import os, sys, sqlite3

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_sessions.db"))

import pytest


RK = "gitcode:org/engfallback"


@pytest.fixture
def attr_db(tmp_path, monkeypatch):
    """临时 SQLite + 归因类所需四表；替身掉会拿全局锁的 resolve_instance_id。"""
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
    # resolve_instance_id 内部 read_all_any 拿全局 session_manager.db_lock，
    # 与进程内其它持锁路径可能死锁；归因链里类型名解析非本用例被测面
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
    """场景绑定（未派发）→ engine_pending=True；真实派发 → False。"""

    def test_scene_bound_pending(self, attr_db, monkeypatch):
        """场景绑定解析出引擎、task 无 runtime_id → engine_pending=True。"""
        import src.domains.mgmt.pipeline_config as _pc
        monkeypatch.setattr(_pc, "get_scene_engine_ids", lambda *a, **k: [6001])
        _seed_runtime(attr_db, 6001, device="scene-host")
        _seed_task(attr_db, 6101, runtime_id=0, status="pending")

        r = _resolve(attr_db, 6101, runtime="opencode", scene_id="sc-1")
        assert r["engine_instance"] != "", "场景绑定应解析出引擎实例"
        assert r["engine_pending"] is True, \
            f"场景绑定（未派发）engine_pending 应为 True，实际={r.get('engine_pending')}"

    def test_dispatched_not_pending(self, attr_db):
        """agent_tasks.runtime_id>0（真实派发）→ engine_pending=False。"""
        _seed_runtime(attr_db, 2001, device="worker-001")
        _seed_task(attr_db, 6102, runtime_id=2001, status="completed")

        r = _resolve(attr_db, 6102, runtime="opencode")
        assert r["engine_instance"] != ""
        assert r["engine_pending"] is False, \
            "真实派发（task runtime_id>0）engine_pending 必须为 False"

    def test_undispatched_guard_blocks_name_fallback(self, attr_db):
        """未派发守卫：pending/failed 的 bare 类型名不做类型名兜底 → 引擎字段空。"""
        _seed_runtime(attr_db, 1079, device="master-002")
        _seed_task(attr_db, 6103, runtime_id=0, status="pending")

        r = _resolve(attr_db, 6103, runtime="opencode")
        assert r["engine_instance"] == "", \
            f"未派发（pending task + bare 类型名）不应兜底出引擎，实际={r['engine_instance']!r}"
        assert r["engine_pending"] is False

    def test_failed_task_guard_blocks_fallback(self, attr_db):
        """failed 同样不兜底（用户原始报障形态：失败任务 Engine: 显示 opencode）。"""
        _seed_runtime(attr_db, 1080, device="master-003")
        _seed_task(attr_db, 6106, runtime_id=0, status="failed")

        r = _resolve(attr_db, 6106, runtime="opencode")
        assert r["engine_instance"] == ""
        assert r["engine_pending"] is False

    def test_scene_bound_then_dispatched_not_pending(self, attr_db, monkeypatch):
        """场景绑定的事件后来派发（task 行有 runtime_id）→ engine_pending=False。"""
        import src.domains.mgmt.pipeline_config as _pc
        monkeypatch.setattr(_pc, "get_scene_engine_ids", lambda *a, **k: [6002])
        _seed_runtime(attr_db, 6002, device="scene-host2")
        _seed_task(attr_db, 6104, runtime_id=6002, status="running")

        r = _resolve(attr_db, 6104, runtime="opencode", scene_id="sc-1")
        assert r["engine_instance"] != ""
        assert r["engine_pending"] is False, \
            "场景绑定 + 已派发（task runtime_id>0 优先命中①）→ engine_pending=False"


class TestFallbackStillWorksForExecuted:
    """守卫不误伤既有兜底语义（!415 历史回写 / broadcast 自跑）。"""

    def test_completed_task_no_runtime_still_falls_back(self, attr_db):
        """runtime_id=0 且 completed（broadcast 自跑回写）→ 仍走类型名兜底。"""
        _seed_runtime(attr_db, 4001, device="fallback-host")
        _seed_task(attr_db, 6105, runtime_id=0, status="completed")

        r = _resolve(attr_db, 6105, runtime="opencode")
        assert r["engine_instance"] != "", "completed 的 runtime_id=0 应走类型名兜底"
        assert r["engine_pending"] is False

    def test_task_row_cleaned_history_falls_back(self, attr_db):
        """task 行被清理的历史事件（!415）→ 兜底照走，且不标待派发。"""
        _seed_runtime(attr_db, 4002, device="history-host")

        r = _resolve(attr_db, 6107, runtime="opencode")
        assert r["engine_instance"] != "", "!415 历史事件应走类型名兜底"
        assert r["engine_pending"] is False, "task 行已清理（引擎确已执行）不标待派发"


class TestEnginePendingFieldContract:
    """engine_pending 在 resolve 结果中恒为布尔。"""

    def test_field_always_bool(self, attr_db):
        r = _resolve(attr_db, 6108, runtime="")
        assert isinstance(r.get("engine_pending"), bool)
        assert r["engine_pending"] is False
