import json
import sqlite3
import sys
import threading

import pytest
from fastapi import HTTPException

_PATCH_DB_MODULES = (
    "src.kernel.session_manager", "src.domains.runtime.event_store", "src.domains.runtime.pipeline.event_pipeline",
    "src.domains.mgmt.user.db", "src.api.session_store", "src.domains.runtime.issues_center",
    "src.api.db_setup", "src.domains.runtime.routes.events", "src.api.token_resolver",
)

RK = "gitcode:test/i4965e2e"
ISSUE = "#4965"
TYPE = "issue_comment"
CID = "4965001"
SELF_LOOP_REASONS = ("self_loop", "self_loop_path_b", "outbound_ledger_hit")


@pytest.fixture
def e2e_db(monkeypatch):
    import src.kernel.session_manager as sm
    import src.api.db_setup as dbs
    from src.domains.mgmt.user.db import _MANAGED_REPOS_DDL

    conn = sqlite3.connect(":memory:", check_same_thread=False)
    lock = threading.RLock()
    _real_db, _real_lock = sm.db, sm.db_lock
    for name in _PATCH_DB_MODULES:
        mod = sys.modules.get(name)
        if mod is None:
            continue
        monkeypatch.setattr(mod, "db", conn, raising=False)
        monkeypatch.setattr(mod, "db_lock", lock, raising=False)
    dbs.init_database()
    with lock:
        c = conn.cursor()
        c.execute(_MANAGED_REPOS_DDL)
        c.execute("ALTER TABLE managed_repos ADD COLUMN org_id TEXT DEFAULT ''")
        c.execute("INSERT INTO managed_repos (repo_key, repo_owner, repo_name, full_name, "
                  "bot_username) VALUES (?,?,?,?,?)",
                  (RK, "test", "i4965e2e", "test/i4965e2e", "grape_bot"))
        c.execute("ALTER TABLE events ADD COLUMN org_id TEXT DEFAULT ''")
        conn.commit()
    yield conn, lock
    for m in list(sys.modules.values()):
        try:
            if getattr(m, "db", None) is conn:
                m.db = _real_db
            if getattr(m, "db_lock", None) is lock:
                m.db_lock = _real_lock
        except Exception:
            pass
    try:
        from src.domains.runtime.pipeline.event_pipeline import wait_pi_refresh_drain
        wait_pi_refresh_drain(timeout=35.0)
    except Exception:
        pass
    conn.close()


def _comment_payload(username="realuser", note="用户评论", num=5, cid=CID):
    return {
        "object_kind": "note",
        "project": {"path_with_namespace": "test/i4965e2e"},
        "object_attributes": {"noteable_type": "Issue", "iid": num, "note": note, "id": cid},
        "issue": {"iid": num, "number": num},
        "user": {"username": username},
    }


def _seed_blocked_event(conn, lock):
    from src.kernel import outbound_ledger as ol
    payload = _comment_payload()
    ol.record_outbound("gitcode", RK, TYPE, CID, issue_number="5")
    with lock:
        c = conn.cursor()
        c.execute("INSERT INTO event_skipped (repo_key, issue_id, event_type, reason, detail) "
                  "VALUES (?,?,?,?,?)", (RK, ISSUE, TYPE, "outbound_ledger_hit", ""))
        c.execute("INSERT INTO events (repo_key, issue_id, event_type, status, payload, source, actor) "
                  "VALUES (?,?,?,?,?,?,?)",
                  (RK, ISSUE, TYPE, "failed", json.dumps(payload), "gitcode", "realuser"))
        conn.commit()
        c.execute("SELECT MAX(seq) FROM events")
        return int(c.fetchone()[0])


def _patch_access(monkeypatch, ev, allowed=True):
    from src.domains.mgmt import public as mgmt_public
    monkeypatch.setattr("src.api.deps.check_repo_access", lambda user, repo_key: None)
    monkeypatch.setattr("src.api.deps.check_repo_write_access", lambda *a, **k: None)
    monkeypatch.setattr(mgmt_public, "user_can_manage_repo", lambda uid, repo_key: bool(allowed))
    monkeypatch.setattr(ev, "_audit_admin_action", lambda *a, **kw: None)
    monkeypatch.setattr(mgmt_public, "log_audit", lambda *a, **kw: None)


def _reasons(conn, lock):
    with lock:
        c = conn.cursor()
        c.execute("SELECT reason FROM event_skipped WHERE repo_key=? ORDER BY id", (RK,))
        return [r[0] for r in c.fetchall()]


def test_blocked_event_without_clear_still_409_keeps_markers(e2e_db, monkeypatch):
    conn, lock = e2e_db
    import src.domains.runtime.routes.events as ev
    seq = _seed_blocked_event(conn, lock)
    _patch_access(monkeypatch, ev, allowed=True)

    with pytest.raises(HTTPException) as ei:
        ev._redispatch_event(seq=seq, user={"id": "u-owner", "username": "owner"},
                             clear_self_loop=False)
    assert ei.value.status_code == 409
    assert "outbound_ledger_hit" in _reasons(conn, lock)
    assert ev._self_loop_block_info(ev._load_event(seq)).get("blocked") is True


def test_owner_clear_redispatches_real_blocked_event_e2e(e2e_db, monkeypatch):
    conn, lock = e2e_db
    import src.domains.runtime.routes.events as ev
    from src.kernel import outbound_ledger as ol
    seq = _seed_blocked_event(conn, lock)
    _patch_access(monkeypatch, ev, allowed=True)

    result = ev._run_redispatch(
        seq, local_only=False, user={"id": "u-owner", "username": "owner"},
        skip_debounce=False, clear_self_loop=True, reason="确认误拦，切换内容后重派")

    assert isinstance(result, dict)
    assert result.get("status") == "redispatched"
    assert int(result.get("event_seq") or 0) > 0
    remaining = [r for r in _reasons(conn, lock) if r in SELF_LOOP_REASONS]
    assert remaining == [], remaining
    assert ol.is_our_outbound("gitcode", RK, TYPE, CID) is False
    assert ev._self_loop_block_info(ev._load_event(seq)).get("blocked") is False
    assert (result.get("self_loop_cleared") or {}).get("cleared_skipped", 0) >= 1
    assert (result.get("self_loop_cleared") or {}).get("cleared_ledger", 0) >= 1

def test_clear_param_on_unblocked_event_does_not_bypass_pipeline_guards(e2e_db, monkeypatch):
    conn, lock = e2e_db
    import src.domains.runtime.routes.events as ev
    payload = _comment_payload(note="系统回帖 <!-- grape-auto-comment -->")
    with lock:
        c = conn.cursor()
        c.execute("INSERT INTO event_skipped (repo_key, issue_id, event_type, reason, detail) "
                  "VALUES (?,?,?,?,?)", (RK, ISSUE, TYPE, "system_auto_comment", ""))
        c.execute("INSERT INTO events (repo_key, issue_id, event_type, status, payload, source, actor) "
                  "VALUES (?,?,?,?,?,?,?)",
                  (RK, ISSUE, TYPE, "failed", json.dumps(payload), "gitcode", "realuser"))
        conn.commit()
        c.execute("SELECT MAX(seq) FROM events")
        seq = int(c.fetchone()[0])
    _patch_access(monkeypatch, ev, allowed=True)

    with pytest.raises(HTTPException) as ei:
        ev._run_redispatch(
            seq, local_only=False, user={"id": "u-owner", "username": "owner"},
            skip_debounce=True, clear_self_loop=True, reason="尝试绕过护栏")
    assert ei.value.status_code == 409
    assert "system_auto_comment" in _reasons(conn, lock)


_ISSUE_LEDGER_CASES = (
    ("issue_opened", "issue"),
    ("issue_updated", "issue_edit"),
    ("issue_closed", "issue_close"),
    ("issue_reopened", "issue_meta"),
    ("issue_assigned", "issue_meta"),
    ("issue_labeled", "issue_meta"),
)


def _issue_payload(num=42, body="编辑后的正文"):
    return {
        "object_kind": "issue",
        "project": {"path_with_namespace": "test/i4965e2e"},
        "object_attributes": {"iid": num, "number": num, "description": body},
        "issue": {"iid": num, "number": num},
        "user": {"username": "realuser"},
    }


def _seed_issue_blocked_event(conn, lock, evt_type, content_type, num=42, body="编辑后的正文"):
    from src.kernel import outbound_ledger as ol
    payload = _issue_payload(num, body)
    ol.record_outbound("gitcode", RK, content_type, str(num), issue_number=str(num),
                       content_hash=ol.content_hash_md5(body))
    with lock:
        c = conn.cursor()
        c.execute("INSERT INTO event_skipped (repo_key, issue_id, event_type, reason, detail) "
                  "VALUES (?,?,?,?,?)", (RK, ISSUE, evt_type, "outbound_ledger_hit", ""))
        c.execute("INSERT INTO events (repo_key, issue_id, event_type, status, payload, source, actor) "
                  "VALUES (?,?,?,?,?,?,?)",
                  (RK, ISSUE, evt_type, "failed", json.dumps(payload), "gitcode", "realuser"))
        conn.commit()
        c.execute("SELECT MAX(seq) FROM events")
        return int(c.fetchone()[0])


def test_issue_family_ledger_hit_clears_real_coords(e2e_db, monkeypatch):
    conn, lock = e2e_db
    import src.domains.runtime.routes.events as ev
    from src.kernel import outbound_ledger as ol
    _patch_access(monkeypatch, ev, allowed=True)

    for evt_type, content_type in _ISSUE_LEDGER_CASES:
        seq = _seed_issue_blocked_event(conn, lock, evt_type, content_type)
        info = ev._self_loop_block_info(ev._load_event(seq))
        assert info.get("blocked") is True, (evt_type, info)
        assert (info.get("content_type"), info.get("content_id")) == (content_type, "42"), \
            (evt_type, info)
        counts = ev._clear_self_loop_markers(ev._load_event(seq), info)
        assert counts.get("cleared_ledger", 0) >= 1, (evt_type, counts)
        assert ol.is_our_outbound("gitcode", RK, content_type, "42",
                                  content_hash=ol.content_hash_md5("编辑后的正文")) is False, evt_type
        assert ev._self_loop_block_info(ev._load_event(seq)).get("blocked") is False, evt_type


def test_issue_opened_owner_clear_redispatch_e2e(e2e_db, monkeypatch):
    conn, lock = e2e_db
    import src.domains.runtime.routes.events as ev
    from src.kernel import outbound_ledger as ol
    seq = _seed_issue_blocked_event(conn, lock, "issue_opened", "issue")
    _patch_access(monkeypatch, ev, allowed=True)

    result = ev._run_redispatch(
        seq, local_only=False, user={"id": "u-owner", "username": "owner"},
        skip_debounce=False, clear_self_loop=True, reason="确认误拦，清理后重派")

    assert isinstance(result, dict)
    assert result.get("status") == "redispatched", result
    assert ev._self_loop_block_info(ev._load_event(seq)).get("blocked") is False
    assert ol.is_our_outbound("gitcode", RK, "issue", "42") is False
    assert [r for r in _reasons(conn, lock) if r in SELF_LOOP_REASONS] == []
    assert (result.get("self_loop_cleared") or {}).get("cleared_ledger", 0) >= 1
