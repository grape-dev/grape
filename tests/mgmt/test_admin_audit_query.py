import sqlite3

from src.domains.mgmt.audit import common as audit_common
from src.domains.mgmt.audit.admin_query import get, query
from src.kernel.audit import config as audit_config
from src.kernel.audit import privacy
from src.kernel.audit.privacy import encrypt_field


def _db():
    conn = sqlite3.connect(":memory:")
    conn.execute(
        "CREATE TABLE audit_logs ("
        "id INTEGER PRIMARY KEY, seq INTEGER, event_uid TEXT, event_type TEXT,"
        "domain TEXT, actor_id TEXT, actor_type TEXT, operator_id TEXT,"
        "subject_id TEXT, op_type TEXT, target_type TEXT, target_id TEXT,"
        "repo_key TEXT, ip TEXT, method TEXT, route TEXT, operation_id TEXT,"
        "status INTEGER, result TEXT, duration_ms INTEGER, error_code TEXT,"
        "source TEXT, user_agent TEXT, trace_id TEXT, span_id TEXT,"
        "request_id TEXT, ts_utc TEXT, created_at TEXT, hash_version INTEGER,"
        "detail TEXT, prev_hash TEXT, curr_hash TEXT)"
    )
    conn.execute("CREATE TABLE grape_accounts (id TEXT, username TEXT)")
    conn.execute("INSERT INTO grape_accounts VALUES ('u1', 'alice')")
    actor = encrypt_field("u1")
    ip = encrypt_field("203.0.113.9")
    conn.execute(
        "INSERT INTO audit_logs VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (1, 1, "e1", "http_write", "runtime", actor, "user", "0", encrypt_field("u2"),
         "create", "user", encrypt_field("u2"), "org/repo", ip, "POST",
         "/api/issues/org/repo", "issues_create", 200, "success", 12, "",
         "decorator", "ua", "t1", "s1", "r1", "2026-12-24 00:00:00",
         "2026-12-24 00:00:00", 1, '{"title":"demo"}', "p1", "h1"),
    )
    conn.execute(
        "INSERT INTO audit_logs VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (2, 2, "e2", "http_write", "runtime", "", "anonymous", "0", "",
         "action", "issue", "4592", "", "", "POST", "/api/runtime/heartbeat",
         "runtime_heartbeat", 200, "success", 2, "", "middleware", "ua",
         "t2", "s2", "r2", "2026-12-24 00:00:01", "2026-12-24 00:00:01", 1,
         "{}", "p2", "h2"),
    )
    conn.commit()
    return conn


def test_admin_audit_query_filters_and_masks():
    conn = _db()
    page = query(conn, size=10, actor="alice", actor_scope="user")
    assert len(page["items"]) == 1
    item = page["items"][0]
    assert item["id"] == 1
    assert item["actorId"] == "u1"
    assert item["actorUsername"] == "alice"
    assert item["subjectId"] == "u2"
    assert item["ip"] == "203.0.113.*"
    assert item["targetId"] == "u2"

    system = query(conn, actor_scope="system")
    assert [item["id"] for item in system["items"]] == [2]
    detail = get(conn, 1)
    assert detail["actorId"] == "u1"
    assert detail["prevHash"] == "p1"
    assert get(conn, 99) is None


def test_admin_audit_query_keyword_matches_encrypted_fields():
    conn = _db()
    for term in ("alice", "u1", "u2", "203.0.113", "203.0.113.9", "issues_create"):
        page = query(conn, size=10, keyword=term)
        assert len(page["items"]) == 1, term
        assert page["items"][0]["id"] == 1, term
    assert query(conn, keyword="4592")["items"][0]["id"] == 2
    assert query(conn, keyword="heartbeat")["items"][0]["id"] == 2


def test_ip_mask_prefix_single_source():
    assert audit_common.IPV4_MASK_PREFIX == audit_config.IPV4_MASK_PREFIX
    assert privacy.IPV4_MASK_PREFIX == audit_config.IPV4_MASK_PREFIX
    assert privacy.IPV6_MASK_PREFIX == audit_config.IPV6_MASK_PREFIX


def test_ip_candidates_share_mask_prefix(monkeypatch):
    monkeypatch.setattr(audit_common, "IPV4_MASK_PREFIX", 24)
    assert audit_common.ip_candidates("203.0.113")
    monkeypatch.setattr(audit_common, "IPV4_MASK_PREFIX", 32)
    assert audit_common.ip_candidates("203.0.113") == []


def test_admin_audit_query_cursor_pagination():
    conn = _db()
    first = query(conn, size=1)
    assert first["items"][0]["id"] == 2
    assert first["hasMore"] is True
    assert first["nextCursor"] == 2
    second = query(conn, size=1, after_id=first["nextCursor"])
    assert second["items"][0]["id"] == 1
    assert second["hasMore"] is False
    assert second["nextCursor"] is None
