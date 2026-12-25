
import pytest
from fastapi.testclient import TestClient

from src.api.deps import get_current_user_or_api_key
from src.api.main import app
from src.domains.runtime.engine import takeover as svc
from src.kernel.session_manager import db, db_lock

REPO = "gitcode:probe/issue3244"
SEQ = 3244
TASK = "t_3244"


@pytest.fixture(autouse=True)
def _bind_db():
    global db, db_lock
    from src.domains.runtime.engine import takeover as _svc
    db, db_lock = _svc.db, _svc.db_lock


def _cleanup():
    with db_lock:
        c = db.cursor()
        for sql, args in (
            ("DELETE FROM takeover_sessions WHERE repo_key=?", (REPO,)),
            ("DELETE FROM agent_tasks WHERE repo_key=?", (REPO,)),
            ("DELETE FROM events WHERE repo_key=?", (REPO,)),
            ("DELETE FROM issue WHERE repo_key=?", (REPO,)),
            ("DELETE FROM session_api_tokens WHERE session_key LIKE 'takeover:%'", ()),
        ):
            try:
                c.execute(sql, args)
            except Exception:
                pass
        db.commit()


def _seed():
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO issue (user_id, repo_key, issue_number, title, status, stage,"
            " owner_agent, scene_id, assignee) VALUES (?,?,?,?,?,?,?,?,?)",
            (1, REPO, 3244, "finish 状态细分", "processing", "coding", "coding", "default", ""),
        )
        c.execute(
            "INSERT INTO events (seq, repo_key, event_type, issue_id, agent_type, status,"
            " source, title, payload) VALUES (?,?,?,?,?,?,?,?,?)",
            (SEQ, REPO, "a2a_event", "#3244", "coding", "running", "a2a", "t", "{}"),
        )
        c.execute(
            "INSERT INTO agent_tasks (id, agent_session_id, status, agent_type, skill, prompt,"
            " env_extra, cwd, runtime_id, event_seq, repo_key, issue_id, user_id, account, skill_files)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (TASK, "ses_3244", "running", "coding", "implementation", "run", "{}",
             "/tmp/takeover-3244/coding", 0, SEQ, REPO, "#3244", 1, "", "{}"),
        )
        db.commit()


def _get(sql, args=()):
    with db_lock:
        c = db.cursor()
        c.execute(sql, args)
        return c.fetchone()


def _exec(sql, args=()):
    with db_lock:
        c = db.cursor()
        c.execute(sql, args)
        db.commit()


def _start(client):
    r = client.post("/api/takeover/sessions", json={
        "repo_key": REPO, "issue_number": "3244", "platform": "dsh", "host": "test-host",
    })
    assert r.status_code == 200, r.text
    return r.json()["takeover_id"]


@pytest.fixture()
def client():
    _cleanup()
    app.dependency_overrides[get_current_user_or_api_key] = lambda: {
        "id": 1, "username": "tester", "auth_type": "api_key", "token": "x", "token_type": "api_key",
    }
    try:
        yield TestClient(app)
    finally:
        app.dependency_overrides.clear()
        _cleanup()


def test_expired_finish_returns_structured_conflict(client):
    _seed()
    sid = _start(client)
    _exec("UPDATE takeover_sessions SET status='expired', active_key=NULL WHERE id=?", (sid,))

    r = client.post(f"/api/takeover/sessions/{sid}/finish", json={"outcome": "completed"})
    assert r.status_code == 409, r.text
    body = r.json()
    assert body["ok"] is False
    assert body["code"] == "session_expired"
    assert body["status"] == "expired"
    assert body["recovery"] == "restart_takeover"
    assert body["recovery_hint"]
    assert body.get("request_id")
    assert _get("SELECT status FROM events WHERE seq=?", (SEQ,))[0] == "takeover"
    assert _get("SELECT status FROM takeover_sessions WHERE id=?", (sid,))[0] == "expired"


def test_aborted_finish_returns_structured_conflict(client):
    _seed()
    sid = _start(client)
    _exec("UPDATE takeover_sessions SET status='aborted', active_key=NULL WHERE id=?", (sid,))

    r = client.post(f"/api/takeover/sessions/{sid}/finish", json={"outcome": "completed"})
    assert r.status_code == 409, r.text
    body = r.json()
    assert body["ok"] is False
    assert body["code"] == "session_aborted"
    assert body["status"] == "aborted"
    assert body["recovery"] == "restart_takeover"


def test_active_finish_still_completes_and_repeat_is_idempotent(client, monkeypatch):
    _seed()
    sid = _start(client)

    monkeypatch.setattr(svc, "_advance_stage", lambda repo_key, issue, agent: ("qa", False))
    monkeypatch.setattr(svc, "_dispatch_next", lambda **kw: {"ok": True, "seq": 4000})

    r = client.post(f"/api/takeover/sessions/{sid}/finish",
                    json={"outcome": "completed", "summary": "done", "handoff": "a2a"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["ok"] is True and body["status"] == "finished"
    assert _get("SELECT status FROM events WHERE seq=?", (SEQ,))[0] == "completed"
    assert _get("SELECT status FROM takeover_sessions WHERE id=?", (sid,))[0] == "finished"

    r2 = client.post(f"/api/takeover/sessions/{sid}/finish", json={"outcome": "completed"})
    assert r2.status_code == 200, r2.text
    assert r2.json()["ok"] is True
    assert r2.json()["changed"] is False
    assert r2.json()["status"] == "finished"

def test_unknown_status_finish_returns_not_finishable(client):
    _seed()
    sid = _start(client)
    _exec("UPDATE takeover_sessions SET status='unknown_state', active_key=NULL WHERE id=?", (sid,))

    r = client.post(f"/api/takeover/sessions/{sid}/finish", json={"outcome": "completed"})
    assert r.status_code == 409, r.text
    body = r.json()
    assert body["ok"] is False
    assert body["code"] == "session_not_finishable"
    assert body["status"] == "unknown_state"
    assert body["recovery"] == "restart_takeover"
    assert body["recovery_hint"]
    assert body.get("request_id")
    assert _get("SELECT status FROM events WHERE seq=?", (SEQ,))[0] == "takeover"
    assert _get("SELECT status FROM takeover_sessions WHERE id=?", (sid,))[0] == "unknown_state"
