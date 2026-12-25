import os
import sys

import pytest
from fastapi.testclient import TestClient

SRC = os.path.join(os.path.dirname(__file__), "..", "..", "src")
if SRC not in sys.path:
    sys.path.insert(0, SRC)

ALICE_REPO = "gitcode:alice/repo1"
BOB_REPO = "gitcode:bob/repo2"

_current_uid = {"id": 1}


def _fake_user():
    return {"id": _current_uid["id"], "username": f"ra_{'alice' if _current_uid['id'] == 1 else 'bob'}",
            "auth_type": "jwt"}


@pytest.fixture(scope="module")
def client():
    from src.api.main import app
    from src.api.deps import get_current_user, get_current_user_or_api_key
    app.dependency_overrides[get_current_user] = _fake_user
    app.dependency_overrides[get_current_user_or_api_key] = _fake_user
    yield TestClient(app)
    app.dependency_overrides.clear()


@pytest.fixture(autouse=True)
def _seed(client):
    from src.domains.mgmt.user import db as user_db
    from src.kernel.session_manager import db, db_lock

    user_db.add_managed_repo(ALICE_REPO, "alice", "repo1")
    user_db.add_managed_repo(BOB_REPO, "bob", "repo2")
    user_db.mark_user_repo_join(1, ALICE_REPO, is_join=True, is_admin=True)
    user_db.mark_user_repo_join(2, BOB_REPO, is_join=True, is_admin=True)
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM events WHERE seq=?", (9101,))
        c.execute(
            "INSERT INTO events (seq, repo_key, event_type, status, title) VALUES (?,?,?,?,?)",
            (9101, ALICE_REPO, "issue_opened", "failed", "t"))
        db.commit()
    yield
    _current_uid["id"] = 1


def _as(uid):
    _current_uid["id"] = uid



def test_bot_token_cross_user_403(client):
    _as(2)
    r = client.put("/api/repos/bot-token", json={"full_name": "alice/repo1", "bot_token": "tk_x"})
    assert r.status_code == 403, r.text


def test_bot_token_owner_ok(client):
    _as(1)
    r = client.put("/api/repos/bot-token", json={"full_name": "alice/repo1", "bot_token": "tk_owner"})
    assert r.status_code == 200, r.text


def test_deploy_url_cross_user_403(client):
    _as(2)
    r = client.put("/api/repos/deploy-url", json={"full_name": "alice/repo1", "deploy_url": "http://x"})
    assert r.status_code == 403, r.text


def test_repair_host_cross_user_403(client):
    _as(2)
    r = client.post("/api/repos/alice/repo1/repair-host")
    assert r.status_code == 403, r.text



def test_terminate_cross_user_403(client):
    _as(2)
    r = client.post("/api/events/9101/terminate")
    assert r.status_code == 403, r.text


def test_terminate_owner_passes_acl(client):
    _as(1)
    r = client.post("/api/events/9101/terminate")
    assert r.status_code == 400, r.text


def test_redispatch_cross_user_403(client):
    _as(2)
    r = client.post("/api/events/9101/redispatch")
    assert r.status_code == 403, r.text



def test_agent_config_cross_user_403(client):
    _as(2)
    r = client.put("/api/agents/vod/alice/repo1", json={})
    assert r.status_code == 403, r.text


def test_agent_clean_cross_user_403(client):
    _as(2)
    r = client.post("/api/agents/vod/alice/repo1/clean")
    assert r.status_code == 403, r.text


def test_agent_clean_owner_passes_acl(client):
    _as(1)
    r = client.post("/api/agents/vod/alice/repo1/clean")
    assert r.status_code == 200, r.text



def test_deploy_url_valid_http(client):
    _as(1)
    r = client.put("/api/repos/deploy-url", json={"full_name": "alice/repo1", "deploy_url": "http://1.2.3.4:5000"})
    assert r.status_code == 200, r.text
    assert r.json()["deploy_url"] == "http://1.2.3.4:5000"


def test_deploy_url_valid_https(client):
    _as(1)
    r = client.put("/api/repos/deploy-url", json={"full_name": "alice/repo1", "deploy_url": "https://example.com"})
    assert r.status_code == 200, r.text


def test_deploy_url_empty_allowed(client):
    _as(1)
    r = client.put("/api/repos/deploy-url", json={"full_name": "alice/repo1", "deploy_url": ""})
    assert r.status_code == 200, r.text


def test_deploy_url_reject_javascript(client):
    _as(1)
    r = client.put("/api/repos/deploy-url", json={"full_name": "alice/repo1", "deploy_url": "javascript:alert(1)"})
    assert r.status_code == 400, r.text


def test_deploy_url_reject_xss_attempt(client):
    _as(1)
    r = client.put("/api/repos/deploy-url", json={"full_name": "alice/repo1", "deploy_url": 'x" onmouseover="alert(1)'})
    assert r.status_code == 400, r.text


def test_deploy_url_reject_too_long(client):
    _as(1)
    r = client.put("/api/repos/deploy-url", json={"full_name": "alice/repo1", "deploy_url": "http://" + "a" * 510})
    assert r.status_code == 400, r.text
