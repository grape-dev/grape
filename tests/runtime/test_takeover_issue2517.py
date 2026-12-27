
import time

import pytest
from fastapi.testclient import TestClient

from src.api.deps import get_current_user_or_api_key
from src.api.main import app
from src.kernel.session_manager import db, db_lock
from src.domains.runtime.engine import takeover as svc

REPO = "gitcode:o/i2517"
USER = {"id": 1, "username": "tester", "auth_type": "api_key", "token": "x", "token_type": "api_key"}


def _cleanup():
    with db_lock:
        c = db.cursor()
        for sql, args in (
            ("DELETE FROM takeover_sessions WHERE repo_key=?", (REPO,)),
            ("DELETE FROM agent_tasks WHERE repo_key=?", (REPO,)),
            ("DELETE FROM events WHERE repo_key=?", (REPO,)),
            ("DELETE FROM issue WHERE repo_key=?", (REPO,)),
            ("DELETE FROM session_api_tokens WHERE session_key LIKE 'takeover:%'", ()),
            ("DELETE FROM task_messages WHERE task_id LIKE 't_i2517_%'", ()),
            ("DELETE FROM meta WHERE key LIKE 'redispatch:%'", ()),
        ):
            try:
                c.execute(sql, args)
            except Exception:
                pass
        db.commit()


def _seed(issue_number=1, task_id="t_i2517_1", seq=995201):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO issue (user_id, repo_key, issue_number, title, status, stage, owner_agent, scene_id, assignee) "
            "VALUES (?,?,?,?,?,?,?,?,?)",
            (1, REPO, issue_number, "i2517 回归", "processing", "coding", "coding", "default", ""),
        )
        c.execute(
            "INSERT INTO events (seq, repo_key, event_type, issue_id, agent_type, status, source, title, payload) "
            "VALUES (?,?,?,?,?,?,?,?,?)",
            (seq, REPO, "a2a_event", f"#{issue_number}", "coding", "running", "a2a", "t", "{}"),
        )
        c.execute(
            "INSERT INTO agent_tasks (id, agent_session_id, status, agent_type, skill, prompt, env_extra, cwd, "
            "runtime_id, event_seq, repo_key, issue_id, user_id, account, skill_files) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (task_id, f"ses_{issue_number}", "running", "coding", "implementation", "i2517", "{}",
             f"/tmp/i2517/{issue_number}/coding", 0, seq, REPO, f"#{issue_number}", 1, "", "{}"),
        )
        db.commit()


def _get(sql, args=()):
    with db_lock:
        c = db.cursor()
        c.execute(sql, args)
        return c.fetchone()


@pytest.fixture()
def client():
    _cleanup()
    app.dependency_overrides[get_current_user_or_api_key] = lambda: USER
    try:
        yield TestClient(app)
    finally:
        app.dependency_overrides.clear()
        _cleanup()


def _start(client, issue=1):
    return client.post("/api/takeover/sessions", json={
        "repo_key": REPO, "issue_number": str(issue), "platform": "grape-kit",
        "host": "test-host", "client_version": "0.3.2-test",
    })



def test_public_channel_still_guarded_and_internal_bypasses(client):
    from src.domains.runtime.routes import events as events_mod
    from src.domains.mgmt.user.db import set_meta_value

    _seed()
    set_meta_value("redispatch:995201", str(time.time()))

    for qs in ("", "?skip_debounce=true", "?skip_debounce=1"):
        r = client.post(f"/api/events/995201/redispatch{qs}")
        assert r.status_code == 409, (qs, r.text)
        assert "已重新派发过" in r.text

    res = events_mod.redispatch_event_internal(995201, USER)
    assert res["event_seq"] == 995201
    assert res["status"] == "redispatched"
    assert res["task_id"] == "t_i2517_1"



def test_abort_happy_path_discloses_redispatched(client, monkeypatch):
    from src.domains.runtime.routes import events as events_mod
    _seed()
    sid = _start(client).json()["takeover_id"]

    monkeypatch.setattr(
        events_mod, "redispatch_event_internal",
        lambda seq, user, **kw: {"status": "redispatched", "task_id": "t_new_1", "event_seq": seq})

    res = svc.abort_takeover(session_id=sid, user=USER, reason="回归-成功路径")
    assert res["ok"] and res["status"] == "aborted"
    assert res["redispatched"] is True
    assert res["redispatch_status"] == "redispatched"
    assert res["redispatch"]["task_id"] == "t_new_1"


def test_abort_redispatch_failure_disclosed_top_level(client, monkeypatch):
    from fastapi import HTTPException
    from src.domains.runtime.routes import events as events_mod
    _seed()
    sid = _start(client).json()["takeover_id"]

    def _boom(seq, user, **kw):
        raise HTTPException(status_code=409, detail={"code": 409, "message": "已重新派发过，请 30s 后再试"})

    monkeypatch.setattr(events_mod, "redispatch_event_internal", _boom)

    res = svc.abort_takeover(session_id=sid, user=USER, reason="回归-失败路径")
    assert res["ok"] and res["status"] == "aborted"
    assert res["redispatched"] is False
    assert res["redispatch_status"] == "failed"
    assert "redispatch_error" in res and "409" in res["redispatch_error"]


def test_abort_no_redispatch_reports_false(client):
    _seed()
    sid = _start(client).json()["takeover_id"]
    res = svc.abort_takeover(session_id=sid, user=USER, reason="只停不重派", redispatch=False)
    assert res["redispatched"] is False
    assert res["redispatch_status"] == "not_requested"
    assert "redispatch_error" not in res


def test_abort_redispatch_without_event_reports_no_event(client):
    _seed(seq=0)
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM events WHERE repo_key=?", (REPO,))
        db.commit()
    sid = _start(client).json()["takeover_id"]
    res = svc.abort_takeover(session_id=sid, user=USER, reason="无事件可重派")
    assert res["ok"] and res["status"] == "aborted"
    assert res["redispatched"] is False
    assert res["redispatch_status"] == "no_event"
    assert "redispatch_error" not in res



def test_start_warns_when_node_advanced(client):
    _seed()
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO events (seq, repo_key, event_type, issue_id, agent_type, status, source, title, payload) "
            "VALUES (?,?,?,?,?,?,?,?,?)",
            (995202, REPO, "a2a_event", "#1", "qa", "running", "a2a", "t", "{}"),
        )
        db.commit()
    r = _start(client)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["ok"]
    warnings = body.get("warnings") or []
    assert any("node_already_advanced" in str(w) for w in warnings), warnings
    assert "node_already_advanced" in warnings, warnings
    assert body.get("warning_details", {}).get("node_already_advanced") == {
        "seq": 995202, "agent_type": "qa"}, body.get("warning_details")
    import json as _j
    wj, bj = _get("SELECT warnings_json, bundle_json FROM takeover_sessions WHERE id=?",
                  (body["takeover_id"],))
    assert "node_already_advanced" in (wj or "")
    assert _j.loads(bj or "{}").get("warning_details", {}).get("node_already_advanced", {}).get("seq") == 995202


def test_start_detects_advance_landing_during_cancel(client, monkeypatch):
    from src.domains.runtime.engine import service as rt

    _seed()
    real_cancel = rt.cancel_task

    def _cancel_then_advance(task_id):
        out = real_cancel(task_id)
        with db_lock:
            c = db.cursor()
            c.execute(
                "INSERT INTO events (seq, repo_key, event_type, issue_id, agent_type, status, source, title, payload) "
                "VALUES (?,?,?,?,?,?,?,?,?)",
                (995302, REPO, "a2a_event", "#1", "qa", "running", "a2a", "t", "{}"),
            )
            db.commit()
        return out

    monkeypatch.setattr(rt, "cancel_task", _cancel_then_advance)
    r = _start(client)
    assert r.status_code == 200, r.text
    warnings = r.json().get("warnings") or []
    assert any("node_already_advanced" in str(w) for w in warnings), warnings


def test_reconnect_keeps_node_already_advanced_warning(client):
    _seed()
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO events (seq, repo_key, event_type, issue_id, agent_type, status, source, title, payload) "
            "VALUES (?,?,?,?,?,?,?,?,?)",
            (995202, REPO, "a2a_event", "#1", "qa", "running", "a2a", "t", "{}"),
        )
        db.commit()

    first = _start(client).json()
    assert first["reused"] is False
    assert any("node_already_advanced" in str(w) for w in first.get("warnings") or [])

    again = _start(client).json()
    assert again["reused"] is True
    assert any("node_already_advanced" in str(w) for w in again.get("warnings") or []), again.get("warnings")
    wj, bj = _get("SELECT warnings_json, bundle_json FROM takeover_sessions WHERE id=?",
                  (again["takeover_id"],))
    assert "node_already_advanced" in (wj or "")
    assert "node_already_advanced" in (bj or "")


def test_node_advanced_detail_picks_newest_downstream_event(client):
    _seed()
    with db_lock:
        c = db.cursor()
        for _seq, _agent in ((995202, "qa"), (995204, "sre")):
            c.execute(
                "INSERT INTO events (seq, repo_key, event_type, issue_id, agent_type, status, source, title, payload) "
                "VALUES (?,?,?,?,?,?,?,?,?)",
                (_seq, REPO, "a2a_event", "#1", _agent, "running", "a2a", "t", "{}"),
            )
        db.commit()
    body = _start(client).json()
    assert body.get("warning_details", {}).get("node_already_advanced") == {
        "seq": 995204, "agent_type": "sre"}, body.get("warning_details")


def test_start_allows_when_only_non_a2a_newer_event(client):
    _seed()
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO events (seq, repo_key, event_type, issue_id, agent_type, status, source, title, payload) "
            "VALUES (?,?,?,?,?,?,?,?,?)",
            (995203, REPO, "admin_action", "#1", "", "", "admin", "t", "{}"),
        )
        db.commit()
    r = _start(client)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["ok"] and not body.get("reused")
    assert "node_already_advanced" not in (body.get("warnings") or []), body.get("warnings")
    assert "node_already_advanced" not in (body.get("warning_details") or {}), body.get("warning_details")



def test_abort_end_to_end_restores_chain_despite_debounce(client, monkeypatch):
    from src.domains.mgmt.user.db import set_meta_value
    from src.kernel.auth_sdk.auth_token import verify_takeover_token

    _seed()
    start = _start(client).json()
    sid = start["takeover_id"]
    tok = start["bundle"]["env"]["GRAPE_SESSION_TOKEN"]
    assert verify_takeover_token(tok), "start 应签发一把可用的接管 token"

    from src.domains.runtime.engine import engine_select
    monkeypatch.setattr(engine_select, "pick_engine", lambda *a, **k: 77)

    set_meta_value("redispatch:995201", str(time.time()))

    r = client.post(f"/api/takeover/sessions/{sid}/abort",
                    json={"reason": "E2E-让渡", "redispatch": True})
    assert r.status_code == 200, r.text
    res = r.json()
    assert res["ok"] and res["status"] == "aborted"
    assert res["redispatched"] is True
    assert res["redispatch_status"] == "redispatched"
    assert verify_takeover_token(tok) is None
    assert _get("SELECT status FROM takeover_sessions WHERE id=?", (sid,))[0] == "aborted"
