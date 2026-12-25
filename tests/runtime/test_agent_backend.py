import os
from src.domains.mgmt.auth import grape_account_db
import sys

ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", ".."))
sys.path.insert(0, ROOT)

os.environ["DEVOPS_DB_PATH"] = os.path.join(
    os.path.dirname(__file__), "..", "..", "data", "test_sessions.db")

from src.kernel.session_manager import db, db_lock


def _clean():
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM devops_agent_session WHERE repo_key LIKE '%test-agents%'")
        c.execute("DELETE FROM user_repos WHERE repo_key LIKE '%test-agents%'")
        c.execute("DELETE FROM managed_repos WHERE repo_key LIKE '%test-agents%'")
        db.commit()


def setup_function():
    _clean()


def teardown_function():
    _clean()


def _jwt_access_token(user_id, username="test"):
    from src.kernel.auth_sdk.jwt_utils import create_access_token
    from src.domains.mgmt.auth.grape_account_db import get_token_version
    return create_access_token(user_id, username, get_token_version(user_id))


def test_agents_routes():
    from src.api.main import app
    from fastapi.testclient import TestClient
    from src.domains.mgmt.user import db as user_db

    _clean()
    uid = grape_account_db.create_grape_account("test_agents", email=None, password="test123")
    if not uid:
        uid = grape_account_db.get_grape_account_by_username("test_agents")
    token = _jwt_access_token(uid["id"], uid["username"])
    headers = {"Authorization": f"Bearer {token}"}

    user_db.add_managed_repo("gitcode:owner/test-agents", "owner", "test-agents")
    user_db.mark_user_repo_join(uid["id"], "gitcode:owner/test-agents")

    with TestClient(app) as client:
        r = client.put(
            "/api/agents/coding/owner/test-agents",
            json={"backends": ["opencode"], "skill": ""},
            headers=headers,
        )
        assert r.status_code == 200, f"PUT 应返回 200, got {r.status_code}: {r.text}"
        with db_lock:
            c = db.cursor()
            row = c.execute(
                "SELECT runtime_id, agent_type, status FROM devops_agent_session "
                "WHERE repo_key LIKE '%test-agents%'"
            ).fetchone()
    assert row, "agent session 应已写入"
    assert row[1] == "coding", "agent_type 应为 coding"
