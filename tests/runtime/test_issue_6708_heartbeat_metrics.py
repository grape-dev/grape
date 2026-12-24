"""Issue #6708：opencode/probe 指标随心跳落库与字段契约回归。

契约三件套：``opencode_state_maintenance.metrics_snapshot()`` 的每个 key 必须是
``HeartbeatBody`` 声明字段（否则 pydantic 静默丢弃，指标到不了库）；心跳 UPDATE 的
SET 列必须是迁移补齐的列（否则 1054 Unknown column 断整条心跳）；v2 心跳透传
v1 落库。链路任何一环缺字段，表现都是「指标恒 0 / 恒空」。
"""
import asyncio
import sqlite3
import threading

import pytest

import src.domains.runtime.routes.runtime as rt

UID_A = "11111111-1111-5111-8111-111111111111"


class _Req:
    headers = {}
    client = None


@pytest.fixture()
def rt_db(tmp_path, monkeypatch):
    conn = sqlite3.connect(str(tmp_path / "rt.db"), check_same_thread=False)
    conn.executescript(
        """
        CREATE TABLE runtime_credentials (
            id INTEGER PRIMARY KEY,
            last_seen_at TEXT, last_ip TEXT,
            cpu_percent REAL DEFAULT 0, memory_percent REAL DEFAULT 0,
            disk_percent REAL DEFAULT 0, tmp_percent REAL DEFAULT 0,
            bandwidth_percent REAL DEFAULT 0, bandwidth_mbps REAL DEFAULT 0,
            load_avg TEXT DEFAULT '', spec TEXT DEFAULT '',
            acp_state_db_bytes REAL DEFAULT 0,
            acp_state_db_cleanup_counts TEXT DEFAULT '',
            acp_state_db_bytes_freed_total REAL DEFAULT 0,
            acp_resume_skipped_total INTEGER DEFAULT 0,
            tmp_janitor_removed_items_total INTEGER DEFAULT 0,
            tmp_janitor_removed_bytes_total REAL DEFAULT 0,
            opencode_state_db_bytes REAL DEFAULT 0,
            opencode_state_db_wal_bytes REAL DEFAULT 0,
            opencode_state_db_total_bytes REAL DEFAULT 0,
            opencode_state_db_growth_bytes REAL DEFAULT 0,
            opencode_state_db_cleanup_counts TEXT DEFAULT '',
            opencode_state_db_bytes_freed_total REAL DEFAULT 0,
            opencode_state_db_cleanup_failed_total INTEGER DEFAULT 0,
            probe_failure_reason_counts TEXT DEFAULT ''
        );
        CREATE TABLE agent_runtimes (
            id INTEGER PRIMARY KEY, credential_id INTEGER, name TEXT,
            engine_uid TEXT, status TEXT DEFAULT 'offline', last_seen_at TEXT,
            busy_slots INTEGER DEFAULT 0, installed INTEGER DEFAULT 1,
            scene_tags TEXT, runtime_info TEXT,
            role_tags TEXT, tags_user_set INTEGER DEFAULT 0
        );
        CREATE TABLE agent_tasks (
            id TEXT PRIMARY KEY, runtime_id INTEGER, status TEXT
        );
        """
    )
    conn.execute("INSERT INTO runtime_credentials (id) VALUES (7)")
    conn.execute(
        "INSERT INTO agent_runtimes (id, credential_id, name, engine_uid, status)"
        " VALUES (1, 7, 'eng-a', ?, 'offline')", (UID_A,))
    conn.commit()
    lock = threading.RLock()
    monkeypatch.setattr(rt, "db", conn, raising=True)
    monkeypatch.setattr(rt, "db_lock", lock, raising=True)
    import src.kernel.session_manager as sm
    monkeypatch.setattr(sm, "db", conn, raising=True)
    monkeypatch.setattr(sm, "db_lock", lock, raising=True)
    return conn


def test_worker_metrics_snapshot_keys_are_heartbeat_fields():
    """metrics_snapshot 的每个 key 必须是 HeartbeatBody 字段（否则被 pydantic 丢掉）。"""
    from src.domains.runtime.engine.opencode_state_maintenance import metrics_snapshot
    from src.domains.runtime.engine.backend_health import probe_failure_metrics_snapshot

    body_fields = set(rt.HeartbeatBody.model_fields)
    for key in metrics_snapshot():
        assert key in body_fields, f"心跳模型缺字段 {key}，指标无法上报落库"
    for key in probe_failure_metrics_snapshot():
        assert key in body_fields, f"心跳模型缺字段 {key}，探活归因计数无法上报"


def test_migration_columns_cover_heartbeat_metric_fields():
    """迁移补的列必须覆盖写侧 UPDATE 的全部指标列（否则心跳 UPDATE 1054 断链路）。"""
    from src.domains.runtime.migrations.opencode_probe_metrics_columns import COLUMNS

    body_fields = set(rt.HeartbeatBody.model_fields)
    metric_cols = {col for col, _ in COLUMNS}
    assert metric_cols <= body_fields
    opencode_cols = {c for c in body_fields if c.startswith(("opencode_state_db_",
                                                              "probe_failure_reason_counts"))}
    assert metric_cols == opencode_cols, "写侧字段与迁移列出现分叉"


def test_v2_heartbeat_persists_opencode_and_probe_metrics(rt_db):
    body = rt.HeartbeatBodyV2(
        runtime_ids=[1], engine_uids=[UID_A],
        opencode_state_db_bytes=111.0,
        opencode_state_db_wal_bytes=22.0,
        opencode_state_db_total_bytes=133.0,
        opencode_state_db_growth_bytes=44.0,
        opencode_state_db_cleanup_counts='{"ok": 1}',
        opencode_state_db_bytes_freed_total=555.0,
        opencode_state_db_cleanup_failed_total=2,
        probe_failure_reason_counts='{"disk_io_error": 3}',
    )
    resp = asyncio.run(rt.runtime_heartbeat_v2(body, _Req(), credential_id=7))
    assert resp["engine_uids_resolved"] == 1
    row = rt_db.execute(
        "SELECT opencode_state_db_bytes, opencode_state_db_wal_bytes,"
        " opencode_state_db_total_bytes, opencode_state_db_growth_bytes,"
        " opencode_state_db_cleanup_counts, opencode_state_db_bytes_freed_total,"
        " opencode_state_db_cleanup_failed_total, probe_failure_reason_counts"
        " FROM runtime_credentials WHERE id=7").fetchone()
    assert row == (111.0, 22.0, 133.0, 44.0, '{"ok": 1}', 555.0, 2,
                   '{"disk_io_error": 3}'), "v2 心跳必须把 opencode/probe 指标透传落库"


def test_minimal_heartbeat_preserves_opencode_and_probe_metrics(rt_db):
    """最小在线态心跳不带指标时，已落库的 opencode/probe 指标不得被清零。"""
    carried = rt.HeartbeatBody(
        runtime_ids=[1],
        opencode_state_db_bytes=111.0,
        opencode_state_db_wal_bytes=22.0,
        opencode_state_db_total_bytes=133.0,
        opencode_state_db_growth_bytes=44.0,
        opencode_state_db_cleanup_counts='{"ok": 1}',
        opencode_state_db_bytes_freed_total=555.0,
        opencode_state_db_cleanup_failed_total=2,
        probe_failure_reason_counts='{"disk_io_error": 3}',
    )
    asyncio.run(rt.runtime_heartbeat(carried, _Req(), credential_id=7))
    minimal = rt.HeartbeatBody(runtime_ids=[1])
    asyncio.run(rt.runtime_heartbeat(minimal, _Req(), credential_id=7))
    row = rt_db.execute(
        "SELECT opencode_state_db_bytes, opencode_state_db_wal_bytes,"
        " opencode_state_db_total_bytes, opencode_state_db_growth_bytes,"
        " opencode_state_db_cleanup_counts, opencode_state_db_bytes_freed_total,"
        " opencode_state_db_cleanup_failed_total, probe_failure_reason_counts"
        " FROM runtime_credentials WHERE id=7").fetchone()
    assert row == (111.0, 22.0, 133.0, 44.0, '{"ok": 1}', 555.0, 2,
                   '{"disk_io_error": 3}'), "最小在线态心跳把 opencode/probe 指标抹掉了"
