"""Issue #7887：管理台审计按真实动作事件类型落库 + 旧 admin_config_saved 查询兼容。"""
from __future__ import annotations

import sqlite3

from src.domains.mgmt.audit.query import ADMIN_CONFIG_LEGACY_EVENT_TYPES, query
from src.domains.mgmt.auth.audit import EVENT_TYPES


NEW_EVENT_TYPES = {
    "admin_config_updated",
    "admin_job_redriven", "admin_job_redrive_failed",
    "admin_template_published", "admin_template_publish_failed",
    "admin_template_disabled", "admin_template_deleted",
    "admin_template_cleanup_missing", "admin_templates_scanned",
    "admin_scan_job_enqueued", "admin_scan_job_wait_failed",
    "admin_probe_job_enqueued",
    "admin_worker_renamed", "admin_worker_disabled", "admin_worker_enabled",
    "admin_worker_device_reset", "admin_worker_reissue_failed",
    "admin_worker_disable_failed", "admin_worker_enable_failed",
    "admin_worker_revoke_credential_delete_failed",
    "admin_worker_revoke_relay_reclaim_failed",
    "admin_provider_created", "admin_provider_updated", "admin_provider_deleted",
    "admin_provider_disabled_on_revoke", "admin_provider_observe_enqueued",
    "admin_sandbox_kill_enqueued", "admin_sandbox_kill_failed",
    "admin_system_llm_created", "admin_system_llm_updated",
    "admin_system_llm_enabled", "admin_system_llm_disabled",
    "admin_system_llm_deleted",
}


def test_new_event_types_are_registered():
    missing = NEW_EVENT_TYPES - EVENT_TYPES
    assert not missing, f"未登记进 EVENT_TYPES，写审计会被 warning 丢弃: {missing}"
    assert "admin_config_saved" in EVENT_TYPES, "旧行类型仍需明确映射保留"


def test_legacy_admin_config_saved_query_hits_real_actions():
    conn = sqlite3.connect(":memory:")
    conn.execute(
        "CREATE TABLE audit_logs (id INTEGER PRIMARY KEY, seq INT, event_type TEXT, "
        "user_id TEXT, operator_id TEXT, ip TEXT, detail TEXT, created_at TEXT)"
    )
    conn.executemany(
        "INSERT INTO audit_logs (id, seq, event_type, detail, created_at) VALUES (?,?,?,?,?)",
        [
            (1, 1, "admin_config_saved", '{"action":"legacy"}', "2026-12-23 10:00:00"),
            (2, 2, "admin_provider_created",
             '{"action":"create_provider_only"}', "2026-12-23 10:01:00"),
            (3, 3, "admin_worker_disabled", '{"action":"disable"}', "2026-12-23 10:02:00"),
        ],
    )
    res = query(conn, event_type="admin_config_saved", mask=False)
    ids = {it["id"] for it in res["items"]}
    assert ids == {1, 2, 3}, res["items"]
    res2 = query(conn, event_type="admin_provider_created", mask=False)
    assert [it["id"] for it in res2["items"]] == [2]
    assert "admin_provider_created" in ADMIN_CONFIG_LEGACY_EVENT_TYPES
    conn.close()