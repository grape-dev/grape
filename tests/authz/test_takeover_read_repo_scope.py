"""接管 token（tko_）业务层同仓读校验回归（A9 / CS8-02）。

tko_ 不走 auth 读守卫拦截，由业务层限定其绑定仓库：
同仓放行、异仓 403、未绑定 403；tko_ 不依赖 session_repo_scope 允许集。
"""
from fastapi.testclient import TestClient
import pytest
from fastapi import HTTPException

from src.domains.runtime.routes import events as events_routes
from src.domains.runtime.routes import issues as issues_routes


REPO_A = "gitcode:owner-a/repo-a"
REPO_B = "gitcode:owner-b/repo-b"


def _takeover(repo_key=REPO_A):
    return {"auth_type": "takeover", "repo_key": repo_key,
            "agent_type": "coding", "session_key": "takeover:t_scope", "id": 1}


@pytest.mark.parametrize("enforce", [
    issues_routes._enforce_session_repo_scope,
    events_routes._enforce_repo_session_read_scope,
])
def test_takeover_same_repo_allowed(enforce):
    enforce(_takeover(), [REPO_A])


@pytest.mark.parametrize("enforce", [
    issues_routes._enforce_session_repo_scope,
    events_routes._enforce_repo_session_read_scope,
])
def test_takeover_cross_repo_403(enforce):
    with pytest.raises(HTTPException) as exc:
        enforce(_takeover(), [REPO_B])
    assert exc.value.status_code == 403


@pytest.mark.parametrize("enforce", [
    issues_routes._enforce_session_repo_scope,
    events_routes._enforce_repo_session_read_scope,
])
def test_takeover_unbound_repo_fails_closed(enforce):
    with pytest.raises(HTTPException) as exc:
        enforce(_takeover(repo_key=""), [REPO_A])
    assert exc.value.status_code == 403


@pytest.mark.parametrize("enforce", [
    issues_routes._enforce_session_repo_scope,
    events_routes._enforce_repo_session_read_scope,
])
def test_takeover_ignores_allowed_repo_keys(monkeypatch, enforce):
    """tko_ 只认绑定仓：即使 session_repo_scope 允许集含目标仓也不放行。"""
    import src.api.session_repo_scope as scope_mod
    calls = []

    def fake_allowed(user):
        calls.append(user)
        return [REPO_B]

    monkeypatch.setattr(scope_mod, "allowed_repo_keys", fake_allowed)
    with pytest.raises(HTTPException) as exc:
        enforce(_takeover(), [REPO_B])
    assert exc.value.status_code == 403
    assert calls == []


@pytest.mark.parametrize("enforce", [
    issues_routes._enforce_session_repo_scope,
    events_routes._enforce_repo_session_read_scope,
])
def test_session_token_and_other_auth_unchanged(monkeypatch, enforce):
    # 非 repo 作用域会话不触发业务层拦截
    enforce({"auth_type": "jwt", "id": 1}, [REPO_B])
    enforce({"auth_type": "api_key", "id": 1}, [REPO_B])

    # tk_ 历史空绑定保持兼容；有绑定仓时异仓仍 403
    enforce({"auth_type": "session_token", "repo_key": "", "agent_type": "vod"}, [REPO_A])
    tk = {"auth_type": "session_token", "repo_key": REPO_A,
          "agent_type": "vod", "session_key": "s_scope", "id": 1}
    monkeypatch.setattr(
        "src.api.session_repo_scope.allowed_repo_keys",
        lambda user: [])
    enforce(tk, [REPO_A])
    with pytest.raises(HTTPException) as exc:
        enforce(tk, [REPO_B])
    assert exc.value.status_code == 403


@pytest.fixture
def client_for_takeover():
    from src.api.main import app
    from src.api.deps import get_current_user_or_api_key

    def use(repo_key=REPO_A, uid=1):
        app.dependency_overrides[get_current_user_or_api_key] = lambda: {
            "auth_type": "takeover", "repo_key": repo_key,
            "agent_type": "coding", "session_key": "takeover:t_route", "id": uid,
            "user_id": uid,
        }
        return TestClient(app)

    try:
        yield use
    finally:
        app.dependency_overrides.clear()


def test_takeover_issues_list_same_repo_200_cross_403(client_for_takeover):
    client = client_for_takeover(REPO_A)
    r = client.get("/api/issues/owner-a/repo-a")
    assert r.status_code == 200, r.text
    r = client.get("/api/issues/owner-b/repo-b")
    assert r.status_code == 403, r.text

    unbound = client_for_takeover("", uid=2)
    r = unbound.get("/api/issues/owner-a/repo-a")
    assert r.status_code == 403, r.text


def test_takeover_issues_pipeline_cross_repo_403(client_for_takeover):
    client = client_for_takeover(REPO_A)
    r = client.get("/api/issues/owner-b/repo-b/1/pipeline")
    assert r.status_code == 403, r.text


def test_takeover_events_list_same_repo_200_cross_and_unbound_403(client_for_takeover):
    client = client_for_takeover(REPO_A)
    r = client.get("/api/events/owner-a/repo-a")
    assert r.status_code == 200, r.text
    r = client.get("/api/events/owner-b/repo-b")
    assert r.status_code == 403, r.text

    unbound = client_for_takeover("")
    r = unbound.get("/api/events/owner-a/repo-a")
    assert r.status_code == 403, r.text


def test_takeover_event_detail_task_fallback_cross_repo_403(client_for_takeover):
    from src.kernel.session_manager import db, db_lock

    task_id = "tko-scope-fallback-task"
    missing_seq = 990401
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM agent_tasks WHERE id=?", (task_id,))
        c.execute(
            "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, event_seq, repo_key, "
            "prompt, attempts, status) VALUES (?,?,?,?,?,?,?,?)",
            (task_id, "", 1, 0, REPO_B, "", 0, "queued"))
        db.commit()
    try:
        client = client_for_takeover(REPO_A)
        r = client.get(f"/api/events/detail/{missing_seq}?task_id={task_id}")
        assert r.status_code == 403, r.text
    finally:
        with db_lock:
            db.cursor().execute("DELETE FROM agent_tasks WHERE id=?", (task_id,))
            db.commit()


def test_takeover_event_detail_cross_repo_row_403(client_for_takeover):
    from src.kernel.session_manager import db, db_lock

    seq = 990399
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM events WHERE seq=?", (seq,))
        c.execute(
            "INSERT INTO events (seq, repo_key, event_type, source, issue_id, title, summary, "
            "actor, payload, agent_type, status, created_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,datetime('now'))",
            (seq, REPO_B, "issue_opened", "webhook", "1", "t", "s",
             "actor", "{}", "coding", "completed"))
        db.commit()
    try:
        client = client_for_takeover(REPO_A)
        r = client.get(f"/api/events/detail/{seq}")
        assert r.status_code == 403, r.text
    finally:
        with db_lock:
            db.cursor().execute("DELETE FROM events WHERE seq=?", (seq,))
            db.commit()