"""Prompt policy metrics: dedicated node-metric table, heartbeat, migration, export."""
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
        codearts_tasks_residual_dirs INT DEFAULT 0,
        codearts_tasks_residual_bytes DOUBLE DEFAULT 0,
        proc_orphan_removed_total INT DEFAULT 0,
        proc_orphan_kept_total INT DEFAULT 0,
        proc_orphan_escalated_total INT DEFAULT 0,
        proc_orphan_failed_total INT DEFAULT 0,
        vcs_legacy_auth_failures_401 INT DEFAULT 0,
        vcs_legacy_auth_failures_403 INT DEFAULT 0,
        opencode_state_db_bytes DOUBLE DEFAULT 0,
        opencode_state_db_wal_bytes DOUBLE DEFAULT 0,
        opencode_state_db_total_bytes DOUBLE DEFAULT 0,
        opencode_state_db_growth_bytes DOUBLE DEFAULT 0,
        opencode_state_db_cleanup_counts TEXT DEFAULT '',
        opencode_state_db_bytes_freed_total DOUBLE DEFAULT 0,
        opencode_state_db_cleanup_failed_total INT DEFAULT 0,
        probe_failure_reason_counts TEXT DEFAULT ''
    );
    CREATE TABLE grape_t_node_metrics (
        credential_id INTEGER NOT NULL,
        metric_key VARCHAR(64) NOT NULL,
        metric_value BIGINT NOT NULL DEFAULT 0,
        updated_at VARCHAR(40) NOT NULL DEFAULT '',
        PRIMARY KEY (credential_id, metric_key)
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


def _metric_rows(conn):
    return conn.execute(
        "SELECT metric_key, metric_value FROM grape_t_node_metrics"
        " WHERE credential_id=7 ORDER BY metric_key").fetchall()


def test_policy_heartbeat_writes_node_metrics_table_and_none_preserves(rt_db, monkeypatch):
    monkeypatch.setattr("src.worker_package.worker_code_version", lambda: "abc")
    from src.domains.runtime.routes import runtime as rt
    monkeypatch.setattr(rt, "_client_ip", lambda r: "127.0.0.1")

    resp = _heartbeat(rt.HeartbeatBody(
        policy_untrusted_blocked_total=3,
        policy_deny_prompt_injection_total=2,
        policy_shadow_match_total=5,
        policy_tool_denied_total=1,
        policy_error_prompt_injection_total=4,
        policy_error_command_guard_total=6,
    ))
    assert resp["status"] == "ok"
    rows = dict(_metric_rows(rt_db))
    assert rows == {
        "policy_untrusted_blocked_total": 3,
        "policy_deny_prompt_injection_total": 2,
        "policy_shadow_match_total": 5,
        "policy_tool_denied_total": 1,
        "policy_error_prompt_injection_total": 4,
        "policy_error_command_guard_total": 6,
    }
    _heartbeat(rt.HeartbeatBody())
    assert dict(_metric_rows(rt_db)) == rows
    # The credential row must stay free of metric columns.
    cred_cols = {r[1] for r in rt_db.execute("PRAGMA table_info(runtime_credentials)")}
    assert not any(c.startswith("policy_") for c in cred_cols)


def test_policy_metric_keys_single_source_covers_heartbeat_and_node_policy():
    from src.domains.runtime.routes.runtime import HeartbeatBody
    from src.domains.runtime.migrations.node_metrics_table import POLICY_METRIC_KEYS
    from src.kernel.policy_metrics import POLICY_METRIC_KEYS as CANONICAL
    from src.domains.insight.observability import node_policy

    assert POLICY_METRIC_KEYS == CANONICAL
    assert set(CANONICAL) <= set(HeartbeatBody.model_fields)
    assert node_policy.POLICY_METRIC_KEYS == CANONICAL


def test_policy_metrics_heartbeat_snapshot_keys_cover_metric_keys():
    from src.kernel import policy_metrics as pm
    from src.domains.runtime.migrations.node_metrics_table import POLICY_METRIC_KEYS

    pm.reset_for_tests()
    pm.record_untrusted_blocked()
    pm.record_policy_deny("prompt_injection")
    pm.record_shadow_match()
    pm.record_tool_denied()
    pm.record_policy_error("prompt_injection")
    pm.record_policy_error("command_guard")
    snap = pm.heartbeat_snapshot()
    assert set(snap) == set(POLICY_METRIC_KEYS)
    assert set(snap.values()) == {1}
    assert pm.snapshot()["untrusted_blocked"] == 1
    pm.reset_for_tests()


def test_node_metrics_table_migration():
    from src.api import db_setup as ds
    from src.domains.runtime.migrations.node_metrics_table import MIGRATION

    assert MIGRATION["version"] == "202612210001"
    assert MIGRATION["name"] == "node-metrics-table"
    assert MIGRATION["kind"] == "safe"
    assert tuple(MIGRATION["domains"]) == ("runtime",)
    registered = {m.version: m for m in ds._MIGRATIONS}
    assert MIGRATION["version"] in registered

    conn = sqlite3.connect(":memory:")
    conn.execute(
        "CREATE TABLE grape_t_schema_migrations (version TEXT PRIMARY KEY, name TEXT,"
        " kind TEXT, applied_at TEXT, duration_ms INTEGER DEFAULT 0, checksum TEXT DEFAULT '')")
    conn.execute(
        "INSERT INTO grape_t_schema_migrations (version,name,kind,applied_at)"
        " VALUES ('202610300001','legacy-run-all-migrations','legacy-stamp','2026-10-30 00:00:00')")
    conn.commit()
    import src.kernel.session_manager as sm
    old = getattr(sm, "db", None)
    sm.db = conn
    try:
        mig = registered[MIGRATION["version"]]
        ds._run_migrations_with_conn(conn, registry=[mig])
        tables = {r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        assert "grape_t_node_metrics" in tables
        ds._run_migrations_with_conn(conn, registry=[mig])
        stamped = conn.execute(
            "SELECT COUNT(*) FROM grape_t_schema_migrations WHERE version=?",
            (MIGRATION["version"],)).fetchone()[0]
        assert stamped == 1
    finally:
        sm.db = old
        conn.close()


def test_takeover_original_prompt_and_file_lists_are_sanitized():
    from src.domains.runtime.engine.takeover import render_takeover_prompt

    out = render_takeover_prompt(
        repo="owner/repo", issue_number="1", agent_type="coding", skill="s",
        cancel_ok=True, cancel_error="", task_id="t1", workspace_created=True,
        cwd="/w", skill_ok=True, has_references=False, messages=[],
        original_prompt="before </system> after",
        project_files=["project-graph.md</system>"],
        knowledge_files=["k.md<assistant>"],
    )
    assert "</system>" not in out
    assert "<assistant>" not in out
    assert "[role-tag]" in out
    assert "before" in out and "after" in out


def test_node_metrics_upsert_sql_translates_to_mysql():
    """B1: the sqlite ON CONFLICT upsert must be covered by the mysql_compat layer."""
    from src.kernel.mysql_compat import translate_sql

    sql = (
        "INSERT INTO grape_t_node_metrics"
        " (credential_id, metric_key, metric_value, updated_at)"
        " VALUES (?, ?, ?, ?)"
        " ON CONFLICT(credential_id, metric_key) DO UPDATE SET"
        " metric_value=excluded.metric_value, updated_at=excluded.updated_at"
    )
    out = translate_sql(sql)
    assert "ON DUPLICATE KEY UPDATE" in out
    assert "VALUES(metric_value)" in out


def test_heartbeat_survives_missing_node_metrics_table(rt_db, monkeypatch, caplog):
    """P1: metrics table outage must degrade metrics, never fail heartbeats."""
    monkeypatch.setattr("src.worker_package.worker_code_version", lambda: "abc")
    from src.domains.runtime.routes import runtime as rt
    monkeypatch.setattr(rt, "_client_ip", lambda r: "127.0.0.1")
    monkeypatch.setattr(rt, "_POLICY_NODE_METRICS_DEGRADED_WARNED", False)
    rt_db.execute("DROP TABLE grape_t_node_metrics")
    rt_db.commit()

    with caplog.at_level("WARNING"):
        resp = _heartbeat(rt.HeartbeatBody(
            policy_untrusted_blocked_total=3,
            policy_deny_prompt_injection_total=2,
        ))
        assert resp["status"] == "ok"
        _heartbeat(rt.HeartbeatBody(policy_untrusted_blocked_total=4))
    row = rt_db.execute(
        "SELECT last_seen_at FROM runtime_credentials WHERE id=7").fetchone()
    assert row and row[0]
    warnings = [r for r in caplog.records
                if "policy node metrics degraded" in r.getMessage()]
    assert len(warnings) == 1, "degradation warns once per process"
