"""Issue #8000: pending_review external review comments must reach review owner."""
import json
import sqlite3
import sys
import threading

import pytest

_PATCH_DB_MODULES = (
    "src.kernel.session_manager", "src.domains.runtime.event_store", "src.domains.runtime.pipeline.event_pipeline",
    "src.domains.mgmt.user.db", "src.api.session_store", "src.domains.runtime.issues_center",
    "src.api.db_setup", "src.domains.runtime.routes.events", "src.api.token_resolver",
    "src.domains.runtime.routes.webhook",
)

RK = "gitcode:test/i8000"
NUM = 8000


class _DbProxy:
    def __getattr__(self, attr):
        import src.kernel.session_manager as _sm
        return getattr(_sm.db, attr)


class _DbLockProxy:
    def __enter__(self):
        import src.kernel.session_manager as _sm
        self._real = _sm.db_lock
        return self._real.__enter__()

    def __exit__(self, *args):
        return self._real.__exit__(*args)


db = _DbProxy()
db_lock = _DbLockProxy()


@pytest.fixture(autouse=True)
def _mock_db(monkeypatch):
    import src.kernel.session_manager as _sm
    import src.api.db_setup as _dbs
    import src.domains.mgmt.user.db as _mg_db
    _conn = sqlite3.connect(":memory:", check_same_thread=False)
    _lock = threading.RLock()
    for _name in _PATCH_DB_MODULES:
        _mod = sys.modules.get(_name)
        if _mod is None:
            continue
        monkeypatch.setattr(_mod, "db", _conn, raising=False)
        monkeypatch.setattr(_mod, "db_lock", _lock, raising=False)
    _mg_db.init_db()
    _dbs.init_database()
    yield
    try:
        from src.domains.runtime.pipeline.event_pipeline import wait_pi_refresh_drain
        wait_pi_refresh_drain(timeout=35.0)
    except Exception:
        pass
    _conn.close()


from src.domains.runtime.pipeline import event_pipeline as ep
from src.kernel import outbound_ledger as ol


def _clean():
    ol._ensure_table()
    with ol._TTL_LOCK:
        ol._TTL_SET.clear()
    with db_lock:
        c = db.cursor()
        for sql in (
            "DELETE FROM events WHERE repo_key=?",
            "DELETE FROM event_skipped WHERE repo_key=?",
            "DELETE FROM event_active_guard WHERE repo_key=?",
            "DELETE FROM issue_state WHERE repo_key=?",
            "DELETE FROM issue WHERE repo_key=?",
            "DELETE FROM agent_tasks WHERE repo_key=?",
            "DELETE FROM outbound_content_ledger WHERE repo_key=?",
            "DELETE FROM devops_agent_session WHERE repo_key=?",
            "DELETE FROM managed_repos WHERE repo_key=?",
        ):
            try:
                c.execute(sql, (RK,))
            except Exception:
                pass
        db.commit()


def _seed(status="pending_review", stage="pending_review", owner="qa"):
    from src.api.session_store import set_issue_stage
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO managed_repos (repo_key, repo_owner, repo_name, full_name) "
            "VALUES (?,?,?,?)", (RK, "test", "i8000", "test/i8000"))
        c.execute(
            "INSERT INTO issue (user_id, assignee, repo_key, issue_number, title, "
            "task_description, status) VALUES (?,?,?,?,?,?,?)",
            (2, "realuser", RK, NUM, "需求标题", "desc", status))
        c.execute(
            "INSERT INTO devops_agent_session (id, repo_key, agent_type, status, skill) "
            "VALUES (?,?,?,?,?)", ("s-i8000", RK, owner or "qa", "idle", "qa-cli-1"))
        db.commit()
    if stage:
        set_issue_stage(RK, f"#{NUM}", stage, owner)


def _comment_payload(username="realuser", note="验收通过", cid=8000001):
    return {
        "object_kind": "note",
        "project": {"path_with_namespace": "test/i8000"},
        "object_attributes": {
            "noteable_type": "Issue", "noteable_iid": NUM, "note": note, "id": cid,
        },
        "user": {"username": username},
    }


def _run(payload, monkeypatch=None):
    if monkeypatch is not None:
        import src.api.session_store as ss
        import src.domains.runtime.routes.webhook as wh
        monkeypatch.setattr(ss, "is_agent_enabled", lambda *a, **k: True)
        monkeypatch.setattr(wh, "_scene_node_check",
                            lambda *a, **k: {"in_scene": True, "scene_id": "", "nodes": []})
        monkeypatch.setattr(ep, "_stage_dispatch_3",
                            lambda **kw: (ep._PIPELINE_GO, kw))
    return ep.run_pipeline(
        json.dumps(payload).encode(), {"X-GitCode-Event": "Note Hook"},
        account="test/i8000", repo_key_override="test/i8000")


def _skipped():
    with db_lock:
        return db.cursor().execute(
            "SELECT reason, detail FROM event_skipped WHERE repo_key=? ORDER BY id",
            (RK,)).fetchall()


def _events():
    with db_lock:
        return db.cursor().execute(
            "SELECT seq, event_type, agent_type, issue_id, payload FROM events "
            "WHERE repo_key=? ORDER BY seq", (RK,)).fetchall()


def _status():
    with db_lock:
        row = db.cursor().execute(
            "SELECT status FROM issue WHERE repo_key=? AND issue_number=?",
            (RK, NUM)).fetchone()
        return row[0] if row else None


@pytest.mark.parametrize("ledger_before_webhook", [True, False])
def test_pending_review_ledgered_review_comment_routes_to_owner(
        monkeypatch, ledger_before_webhook):
    _clean()
    _seed()
    cid = 8000001
    if ledger_before_webhook:
        ol.record_outbound("gitcode", RK, "issue_comment", str(cid), issue_number=str(NUM))
    res = _run(_comment_payload(cid=cid), monkeypatch)
    if not ledger_before_webhook:
        ol.record_outbound("gitcode", RK, "issue_comment", str(cid), issue_number=str(NUM))
    assert res.get("seq", 0) > 0, res
    assert res.get("event_type") == "issue_comment", res
    assert res.get("ok") is True, res
    assert all(r != "outbound_ledger_hit" for r, _d in _skipped()), _skipped()
    assert _status() == "pending_review", _status()
    events = _events()
    assert len(events) == 1, events
    seq, event_type, agent_type, issue_id, payload = events[0]
    assert seq == res["seq"]
    assert event_type == "issue_comment"
    assert agent_type == "qa"
    assert issue_id == f"#{NUM}"
    assert str(cid) in payload
    ol.record_outbound("gitcode", RK, "issue_comment", str(cid), issue_number=str(NUM))
    dup = _run(_comment_payload(cid=cid), monkeypatch)
    assert dup.get("skipped") in ("duplicate_comment_delivery", "comment_no_increment"), dup
    assert len(_events()) == 1, _events()


def test_pending_review_status_keeps_active_stage_routes_owner(monkeypatch):
    _clean()
    _seed(status="pending_review", stage="qa", owner="qa")
    ol.record_outbound("gitcode", RK, "issue_comment", "8000008", issue_number=str(NUM))
    res = _run(_comment_payload(cid=8000008), monkeypatch)
    assert res.get("seq", 0) > 0, res
    assert all(r != "outbound_ledger_hit" for r, _d in _skipped()), _skipped()
    events = _events()
    assert len(events) == 1 and events[0][2] == "qa", events
    assert _status() == "pending_review", _status()


def test_pending_review_bot_self_comment_still_suppressed(monkeypatch):
    _clean()
    _seed()
    monkeypatch.setattr("src.domains.mgmt.public.get_all_bot_usernames", lambda: ["grape_bot"])
    ol.record_outbound("gitcode", RK, "issue_comment", "8000002", issue_number=str(NUM))
    _run(_comment_payload(username="grape_bot", cid=8000002), monkeypatch)
    assert _events() == [], _events()
    assert any(r in ("self_loop", "outbound_ledger_hit") for r, _d in _skipped()), _skipped()
    assert _status() == "pending_review", _status()


def test_pending_review_auto_comment_marker_still_suppressed(monkeypatch):
    _clean()
    _seed()
    _run(_comment_payload(note="回执 <!-- grape-auto-comment -->", cid=8000003), monkeypatch)
    assert _events() == [], _events()
    assert any(r == "system_auto_comment" and "comment_id=8000003" in (d or "")
               for r, d in _skipped()), _skipped()


def test_saved_review_source_skips_outbound_ledger(monkeypatch):
    _clean()
    from src.api import git_repo_api as gra

    def _vcs(provider, method, url, token, body=None):
        path = url.split("?", 1)[0]
        if method == "POST" and path.endswith(f"/issues/{NUM}/comments"):
            return {"id": 8000009, "note_id": 8000009, "body": (body or {}).get("body", "")}
        if method == "GET" and path.endswith("/issues/comments/8000009"):
            return {"id": 8000009, "body": "验收通过"}
        if method == "GET" and path.endswith(f"/issues/{NUM}/comments"):
            return [{"id": 8000009, "body": "验收通过"}]
        return {"ok": True}

    monkeypatch.setattr(gra, "_vcs_req", _vcs)
    monkeypatch.setattr(gra, "_repo_token",
                        lambda *a, **k: gra._IdentToken("tok", RK, "user"))
    user = {"username": "realuser", "agent_type": "vod", "session_key": "s8000"}
    created = gra.create_issue_comment(
        "test", "i8000", NUM,
        gra.IssueCommentCreateBody(body="验收通过", comment_source="external_review"),
        user=user, p="gitcode")
    assert created["id"] == 8000009
    with db_lock:
        n = db.cursor().execute(
            "SELECT COUNT(*) FROM outbound_content_ledger WHERE repo_key=? "
            "AND content_type='issue_comment' AND content_id='8000009'", (RK,)).fetchone()[0]
    assert n == 0, n


def test_bot_identity_cannot_bypass_ledger_with_external_review(monkeypatch, caplog):
    _clean()
    from src.api import git_repo_api as gra

    def _vcs(provider, method, url, token, body=None):
        path = url.split("?", 1)[0]
        if method == "POST" and path.endswith(f"/issues/{NUM}/comments"):
            return {"id": 8000012, "note_id": 8000012, "body": (body or {}).get("body", "")}
        if method == "GET" and path.endswith("/issues/comments/8000012"):
            return {"id": 8000012, "body": "伪装复核"}
        if method == "GET" and path.endswith(f"/issues/{NUM}/comments"):
            return [{"id": 8000012, "body": "伪装复核"}]
        return {"ok": True}

    monkeypatch.setattr(gra, "_vcs_req", _vcs)
    monkeypatch.setattr(gra, "_repo_token",
                        lambda *a, **k: gra._IdentToken("tok", RK, "bot"))
    user = {"username": "grape_bot", "agent_type": "vod", "session_key": "s8000"}
    with caplog.at_level("WARNING"):
        gra.create_issue_comment(
            "test", "i8000", NUM,
            gra.IssueCommentCreateBody(body="伪装复核", comment_source="external_review"),
            user=user, p="gitcode")
    with db_lock:
        n = db.cursor().execute(
            "SELECT COUNT(*) FROM outbound_content_ledger WHERE repo_key=? "
            "AND content_type='issue_comment' AND content_id='8000012'", (RK,)).fetchone()[0]
    assert n == 1, n
    assert "outbound_ledger.external_review_ignored" in caplog.text
    assert "8000012" in caplog.text


def test_ledgered_issue_comment_create_flows_to_pending_review_owner(monkeypatch):
    _clean()
    _seed()
    from src.api import git_repo_api as gra

    def _vcs(provider, method, url, token, body=None):
        path = url.split("?", 1)[0]
        if method == "POST" and path.endswith(f"/issues/{NUM}/comments"):
            return {"id": 8000011, "note_id": 8000011, "body": (body or {}).get("body", "")}
        if method == "GET" and path.endswith("/issues/comments/8000011"):
            return {"id": 8000011, "body": "验收通过"}
        if method == "GET" and path.endswith(f"/issues/{NUM}/comments"):
            return [{"id": 8000011, "body": "验收通过"}]
        return {"ok": True}

    monkeypatch.setattr(gra, "_vcs_req", _vcs)
    monkeypatch.setattr(gra, "_repo_token",
                        lambda *a, **k: gra._IdentToken("tok", RK, "bot"))
    user = {"username": "", "agent_type": "vod", "session_key": "s8000"}
    gra.create_issue_comment(
        "test", "i8000", NUM,
        gra.IssueCommentCreateBody(body="验收通过"),
        user=user, p="gitcode")
    with db_lock:
        n = db.cursor().execute(
            "SELECT COUNT(*) FROM outbound_content_ledger WHERE repo_key=? "
            "AND content_type='issue_comment' AND content_id='8000011'", (RK,)).fetchone()[0]
        assert n == 1, n
        assert db.cursor().execute(
            "SELECT COUNT(*) FROM events WHERE repo_key=?", (RK,)).fetchone()[0] == 0
    res = _run(_comment_payload(cid=8000011), monkeypatch)
    assert res.get("seq", 0) > 0, res
    assert res.get("event_type") == "issue_comment", res
    assert all(r != "outbound_ledger_hit" for r, _d in _skipped()), _skipped()
    assert _status() == "pending_review", _status()
    events = _events()
    assert len(events) == 1, events
    assert "8000011" in events[0][4], events
    assert events[0][2] == "qa", events


def test_skipped_comment_exposes_reason_and_comment_id_in_issue_detail(monkeypatch):
    _clean()
    _seed(status="processing", stage="coding", owner="coding")
    ol.record_outbound("gitcode", RK, "issue_comment", "8000004", issue_number=str(NUM))
    _run(_comment_payload(cid=8000004), monkeypatch)
    rows = _skipped()
    assert any(r == "outbound_ledger_hit" and "comment_id=8000004" in (d or "")
               for r, d in rows), rows
    from src.domains.runtime.event_store import get_issue_visible_skipped
    visible = get_issue_visible_skipped(RK, f"#{NUM}")
    assert any(r.get("reason") == "outbound_ledger_hit"
               and r.get("comment_id") == "8000004" for r in visible), visible
    import src.domains.runtime.routes.issues as ri
    import src.domains.runtime.pipeline_status as ps
    monkeypatch.setitem(sys.modules, "src.api.pipeline_status", ps)
    monkeypatch.setattr(ri, "_repo_keys_of", lambda o, r: [RK])
    monkeypatch.setattr(ri, "_enforce_session_repo_scope", lambda u, ks: None)
    monkeypatch.setattr(ri, "_repo_is_hosted", lambda o, r: True)
    monkeypatch.setattr(ri, "guard_repo_read", lambda *a, **k: None)
    monkeypatch.setattr(ri, "_issue_vcs_readback", lambda *a, **k: {
        "state": "", "labels": [], "priority": None, "issue_type": ""})
    monkeypatch.setattr(ri, "_issue_stage_map", lambda ks, numbers=None, **kw: {
        str(NUM): {"stage": "coding", "internal_id": None, "title": "t", "issue_id": f"#{NUM}"}})
    monkeypatch.setattr(ri, "_task_status_map", lambda ks, numbers=None: {str(NUM): "processing"})
    monkeypatch.setattr(ri, "_group_events_by_issue", lambda ks, numbers=None: {str(NUM): []})
    monkeypatch.setattr(ri, "_issue_title_map", lambda ks, numbers=None: {str(NUM): "t"})
    monkeypatch.setattr(ri, "_resolve_issue_presence", lambda *a, **k: {
        "state": "exists", "vcs": None, "synced": False, "source": "ledger", "vcs_provider": ""})
    monkeypatch.setattr(ri, "_get_external_sync_status", lambda *a: None)
    monkeypatch.setattr(ri, "_issue_attachments_batch", lambda *a, **k: {})
    monkeypatch.setattr(ri, "_review_point_readonly", lambda *a, **k: {"status": "", "references": ""})
    monkeypatch.setattr(ri, "_pipeline_readout", lambda *a, **k: {
        "issue": {}, "summary": "", "status": "unknown", "segments": [],
        "seq_sources": [], "seq_source": "live", "as_of": "", "latest_seq": 0})
    monkeypatch.setattr(ri, "_issue_internal_id_by_number", lambda *a, **k: None)
    monkeypatch.setattr(ri, "_issue_stage_status_by_id", lambda *a, **k: None)
    monkeypatch.setattr(ri, "_issue_sync_fields", lambda *a, **k: {
        "vcs_check": "ok", "vcs_exists": True, "vcs_checked_at": ""})
    monkeypatch.setattr(ri, "_attach_person_nicknames", lambda *a, **k: None)
    monkeypatch.setattr(ps, "load_issue_business_status", lambda ks, n: ("coding", "processing"))
    monkeypatch.setattr(ps, "load_segment_task_refs", lambda ks, seqs: {})
    monkeypatch.setattr(ps, "enrich_pipeline_business_status", lambda *a, **k: None)
    monkeypatch.setattr(ps, "_pipeline_segment_seqs", lambda p: [])
    monkeypatch.setattr(ps, "attach_observability", lambda *a, **k: None)
    out = ri.get_issue_detail("test", "i8000", str(NUM),
                              user={"id": 1, "auth_type": "jwt"})
    assert any(r.get("reason") == "outbound_ledger_hit"
               and r.get("comment_id") == "8000004"
               for r in out.get("skipped_events", [])), out.get("skipped_events")