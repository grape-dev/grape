import os

import pytest

os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(
    os.path.dirname(__file__), "..", "data", "test_sessions.db"))
os.environ.setdefault("DEVOPS_DB_BACKEND", "sqlite")

from fastapi.testclient import TestClient

from src.api import deps
from src.api.main import app
from src.kernel.session_manager import db, db_lock

UID = 99117
OWNER = "pvowner"
REPO = "pvrepo"
REPO_KEY = f"gitlab:{OWNER}/{REPO}"


def _cleanup():
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM managed_repos WHERE repo_key LIKE 'gitlab:pvowner/%'")
        c.execute("DELETE FROM user_repos WHERE repo_key LIKE 'gitlab:pvowner/%'")
        db.commit()


@pytest.fixture
def client():
    _cleanup()
    from src.domains.mgmt.user.db import add_managed_repo
    add_managed_repo(REPO_KEY, OWNER, REPO)
    with db_lock:
        c = db.cursor()
        c.execute("INSERT INTO user_repos (user_id, repo_key, owner, name, description, "
                  "role, is_admin, is_join, synced_at) VALUES (?,?,?,?,'','admin',1,0,'')",
                  (UID, REPO_KEY, OWNER, REPO))
        db.commit()
    app.dependency_overrides[deps.get_current_user_or_api_key] = \
        lambda: {"id": UID, "username": "pv_tester", "auth_type": "jwt",
                 "is_platform_admin": False}
    yield TestClient(app)
    app.dependency_overrides.pop(deps.get_current_user_or_api_key, None)
    _cleanup()


def test_session_token_takes_platform_from_the_managed_repo(client):
    r = client.get(f"/api/git-repo/{OWNER}/{REPO}/branches")
    assert r.status_code == 424, r.text
    assert "gitlab" in r.json()["detail"]["message"]
