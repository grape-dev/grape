"""Issue #7146：会话临时根空间预检计数的心跳写侧行为回归。

远端 worker 没有 /metrics 端点，回退/高占用/阻断计数只能随心跳落
``runtime_credentials``，再由控制面按 host 转节点序列。这里直调
``runtime_heartbeat`` 钉住两态：

- 心跳携带 ``session_tmpdir_*`` → 落列（迁移 202612210004 补的列）；
- 字段为 ``None``（最小在线态心跳不上报）→ **不覆盖**旧值（口径同 #4445）。

harness 同 ``tests/api/test_issue_6887_proc_orphan_heartbeat.py``。
"""
import asyncio
import sqlite3
import threading

import pytest


@pytest.fixture
def rt_db(monkeypatch):
    c = sqlite3.connect(":memory:", check_same_thread=False)
    c.executescript("""
    CREATE TABLE agent_runtimes (
        id INTEGER PRIMARY KEY, name TEXT DEFAULT '', credential_id INTEGER DEFAULT 0,
        scope TEXT DEFAULT 'global', owner_id TEXT DEFAULT '', status TEXT DEFAULT 'offline',
        healthy INTEGER DEFAULT 0, installed INTEGER DEFAULT 0, last_seen_at TEXT,
        scene_tags TEXT DEFAULT '["default"]', agent_tags TEXT DEFAULT '[]',
        role_tags TEXT DEFAULT '', engine_uid VARCHAR(36) DEFAULT NULL,
        busy_slots INTEGER DEFAULT 0, max_concurrent INTEGER DEFAULT 4,
        probe_status TEXT DEFAULT '', probe_last TEXT DEFAULT '', probe_fail_count INTEGER DEFAULT 0,
        runtime_info TEXT DEFAULT ''
    );
    CREATE TABLE runtime_credentials (
        id INTEGER PRIMARY KEY, scope TEXT DEFAULT 'global', owner_id TEXT DEFAULT '',
        owner_name TEXT DEFAULT '', status TEXT DEFAULT 'active',
        last_seen_at TEXT DEFAULT '', last_ip TEXT DEFAULT '', device_name TEXT DEFAULT '',
        cpu_percent REAL DEFAULT 0, memory_percent REAL DEFAULT 0, disk_percent REAL DEFAULT 0,
        tmp_percent REAL DEFAULT 0, bandwidth_percent REAL DEFAULT 0, bandwidth_mbps REAL DEFAULT 0,
        load_avg TEXT DEFAULT '', spec TEXT DEFAULT '',
        acp_state_db_bytes DOUBLE DEFAULT 0,
        acp_state_db_cleanup_counts TEXT DEFAULT '',
        acp_state_db_bytes_freed_total DOUBLE DEFAULT 0,
        acp_resume_skipped_total INT DEFAULT 0,
        tmp_janitor_removed_items_total INT DEFAULT 0,
        tmp_janitor_removed_bytes_total DOUBLE DEFAULT 0,
        session_tmpdir_space_fallback_total INT DEFAULT 0,
        session_tmpdir_high_usage_total INT DEFAULT 0,
        session_tmpdir_unavailable_total INT DEFAULT 0,
        opencode_state_db_bytes DOUBLE DEFAULT 0,
        opencode_state_db_wal_bytes DOUBLE DEFAULT 0,
        opencode_state_db_total_bytes DOUBLE DEFAULT 0,
        opencode_state_db_growth_bytes DOUBLE DEFAULT 0,
        opencode_state_db_cleanup_counts TEXT DEFAULT '',
        opencode_state_db_bytes_freed_total DOUBLE DEFAULT 0,
        opencode_state_db_cleanup_failed_total INT DEFAULT 0,
        probe_failure_reason_counts TEXT DEFAULT ''
    );
    """)
    c.execute(
        "INSERT INTO runtime_credentials (id, device_name, owner_name) "
        "VALUES (7, 'worker-a', 'w')")
    c.commit()

    import src.kernel.session_manager as sm
    monkeypatch.setattr(sm, "db", c)
    monkeypatch.setattr(sm, "db_lock", threading.RLock())
    from src.domains.runtime.routes import runtime as rt_mod
    monkeypatch.setattr(rt_mod, "db", c)
    monkeypatch.setattr(rt_mod, "db_lock", threading.RLock())
    yield c
    c.close()


def _heartbeat(body):
    from src.domains.runtime.routes import runtime as rt

    class _Req:
        class client:
            host = "127.0.0.1"
    return asyncio.run(rt.runtime_heartbeat(body, _Req(), credential_id=7))


def _cols(conn):
    return conn.execute(
        "SELECT session_tmpdir_space_fallback_total, session_tmpdir_high_usage_total, "
        "session_tmpdir_unavailable_total "
        "FROM runtime_credentials WHERE id=7").fetchone()


def test_carried_values_are_persisted(rt_db, monkeypatch):
    monkeypatch.setattr("src.worker_package.worker_code_version", lambda: "abc")
    from src.domains.runtime.routes import runtime as rt
    monkeypatch.setattr(rt, "_client_ip", lambda r: "127.0.0.1")

    resp = _heartbeat(rt.HeartbeatBody(session_tmpdir_space_fallback_total=3,
                                       session_tmpdir_high_usage_total=2,
                                       session_tmpdir_unavailable_total=1))
    assert resp["status"] == "ok"
    assert _cols(rt_db) == (3, 2, 1)


def test_none_fields_do_not_overwrite(rt_db, monkeypatch):
    monkeypatch.setattr("src.worker_package.worker_code_version", lambda: "abc")
    from src.domains.runtime.routes import runtime as rt
    monkeypatch.setattr(rt, "_client_ip", lambda r: "127.0.0.1")

    _heartbeat(rt.HeartbeatBody(session_tmpdir_space_fallback_total=7,
                                session_tmpdir_high_usage_total=5,
                                session_tmpdir_unavailable_total=2))
    _heartbeat(rt.HeartbeatBody())
    assert _cols(rt_db) == (7, 5, 2)
