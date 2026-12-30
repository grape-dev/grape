import time
import uuid

import pytest
from fastapi.testclient import TestClient

from src.api.main import app
from src.kernel.session_manager import db, db_lock

REPO = "gitcode:issue8153/r"
_client = TestClient(app)


def _enqueue(agent="coding"):
    from src.domains.runtime.engine.service import enqueue_task

    with db_lock:
        c = db.cursor()
        sid = f"i8153sess-{agent}-{uuid.uuid4().hex[:6]}"
        c.execute(
            "INSERT OR REPLACE INTO devops_agent_session (id, repo_key, agent_type, status) "
            "VALUES (?,?,?,'idle')", (sid, REPO, agent))
        name = "i8153rt-" + uuid.uuid4().hex[:6]
        c.execute(
            "INSERT INTO agent_runtimes (name, display_name, credential_id, installed, "
            "healthy, status, scope, owner_id) VALUES (?,?,'0',1,1,'online','global','')",
            (name, name))
        rid = c.lastrowid
        db.commit()
    tid = enqueue_task(agent_session_id=sid, runtime_id=rid, prompt="p", cwd=".",
                       repo_key=REPO, agent_type=agent, env_extra={},
                       issue_id="#8153")
    return tid, _snapshot_token(tid)


def _snapshot_token(tid):
    with db_lock:
        row = db.cursor().execute(
            "SELECT env_extra FROM agent_tasks WHERE id=?", (tid,)).fetchone()
    from src.domains.runtime.engine.env_extra_security import decrypt_env_extra
    return decrypt_env_extra(row[0])["GRAPE_SESSION_TOKEN"]


def _set_status(tid, status):
    with db_lock:
        db.cursor().execute("UPDATE agent_tasks SET status=? WHERE id=?", (status, tid))
        db.commit()


def _token_row(tid):
    with db_lock:
        return db.cursor().execute(
            "SELECT token_sha256, expires_at, revoked_at FROM session_api_tokens "
            "WHERE session_key=?", (tid,)).fetchone()


@pytest.fixture(autouse=True)
def _clean():
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM agent_tasks WHERE repo_key=?", (REPO,))
        c.execute("DELETE FROM events WHERE repo_key=?", (REPO,))
        c.execute("DELETE FROM issue WHERE repo_key=?", (REPO,))
        c.execute("DELETE FROM devops_agent_session WHERE repo_key=?", (REPO,))
        c.execute("DELETE FROM session_api_tokens WHERE repo_key=?", (REPO,))
        db.commit()
    yield


def _apply_token_state(tid, token_state):
    from src.domains.mgmt.public import session_token_set_expiry
    from src.kernel.auth_sdk.auth_token import revoke_session_token

    if token_state == "grace":
        assert revoke_session_token(tid) is True
    else:
        assert session_token_set_expiry(tid, int(time.time()) - 1) >= 1


@pytest.mark.parametrize("token_state", ["grace", "expired"])
@pytest.mark.parametrize("status", ["completed", "failed", "cancelled"])
def test_renew_rejected_for_terminal_task(status, token_state):
    from src.kernel.auth_sdk.auth_token import (
        TOKEN_REVOKED_OR_TASK_FINISHED, inspect_session_token)

    tid, old_tok = _enqueue()
    _set_status(tid, status)
    _apply_token_state(tid, token_state)
    state = inspect_session_token(old_tok)
    assert state.get("revoked") is (token_state == "grace")
    before = _token_row(tid)

    r = _client.post(f"/api/tasks/{tid}/token/renew",
                     headers={"Authorization": f"Bearer {old_tok}"})

    assert r.status_code == 403, r.text
    assert r.json()["detail"]["error_code"] == TOKEN_REVOKED_OR_TASK_FINISHED
    assert _token_row(tid) == before, "终态任务续签不得轮换签发新令牌"
    assert _snapshot_token(tid) == old_tok


def test_sync_terminal_task_returns_empty_and_writes_no_row():
    from src.domains.runtime.engine.service import sync_task_session_token
    from src.domains.mgmt.public import session_token_set_expiry

    tid, old_tok = _enqueue()
    _set_status(tid, "cancelled")
    assert session_token_set_expiry(tid, int(time.time()) - 1) >= 1
    before = _token_row(tid)

    assert sync_task_session_token(tid) == ""
    assert _token_row(tid) == before, "终态任务同步不得写入新 session_api_tokens 行"
    assert _snapshot_token(tid) == old_tok


def test_renew_self_heals_expired_token_of_running_task():
    from src.domains.mgmt.public import session_token_set_expiry
    from src.kernel.auth_sdk.auth_token import verify_session_token

    tid, old_tok = _enqueue()
    _set_status(tid, "running")
    assert session_token_set_expiry(tid, int(time.time()) - 1) >= 1
    assert verify_session_token(old_tok) is None

    r = _client.post(f"/api/tasks/{tid}/token/renew",
                     headers={"Authorization": f"Bearer {old_tok}"})

    assert r.status_code == 200, r.text
    new_tok = r.json().get("token") or ""
    assert new_tok and new_tok != old_tok
    assert verify_session_token(new_tok) is not None
    assert _snapshot_token(tid) == new_tok


def test_classify_failure_treats_expired_revoked_token_as_revoked():
    from src.domains.mgmt.public import session_token_set_expiry
    from src.kernel.auth_sdk.auth_token import (
        TOKEN_REVOKED_OR_TASK_FINISHED, classify_session_token_failure,
        revoke_session_token)

    tid, tok = _enqueue()
    _set_status(tid, "running")
    assert revoke_session_token(tid) is True
    assert session_token_set_expiry(tid, int(time.time()) - 1) >= 1

    assert classify_session_token_failure(tok, "running") == TOKEN_REVOKED_OR_TASK_FINISHED
    assert classify_session_token_failure(tok, "") == TOKEN_REVOKED_OR_TASK_FINISHED


def test_classify_failure_keeps_grace_period_revoked_token_valid():
    from src.domains.mgmt.public import session_token_set_expiry
    from src.kernel.auth_sdk.auth_token import (
        TOKEN_REVOKED_OR_TASK_FINISHED, classify_session_token_failure,
        inspect_session_token, revoke_session_token)

    tid, tok = _enqueue()
    _set_status(tid, "running")
    assert revoke_session_token(tid) is True
    state = inspect_session_token(tok)
    assert state.get("status") == "valid"
    assert state.get("revoked") is True
    assert classify_session_token_failure(tok, "running") == ""
    assert classify_session_token_failure(tok, "completed") == ""

    assert session_token_set_expiry(tid, int(time.time()) - 1) >= 1
    assert classify_session_token_failure(tok, "running") == TOKEN_REVOKED_OR_TASK_FINISHED
