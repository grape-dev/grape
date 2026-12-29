import os
import uuid

os.environ.setdefault(
    "DEVOPS_DB_PATH",
    os.path.join(os.path.dirname(__file__), "..", "..", "data", "test_sessions.db"),
)

import pytest
from fastapi.testclient import TestClient

from src.api.db_setup import init_database
from src.api.main import app
from src.kernel.auth_sdk import auth_token
from src.kernel.session_manager import db, db_lock

client = TestClient(app)

_NAME_PREFIX = "issue8216_"
_REPO_A = "gitcode:issue8216/repo-a"
_REPO_B = "gitcode:issue8216/repo-b"
_REPO_C = "gitcode:issue8216/repo-c"


class _StubStorage:
    def temporary_url(self, key, expires=300):
        return f"https://obs.test/{key}"


def _cleanup():
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM skill WHERE skill_name LIKE ?", (_NAME_PREFIX + "%",))
        c.execute("DELETE FROM session_api_tokens WHERE session_key LIKE 's8216_%'")
        c.execute("DELETE FROM grape_accounts WHERE username LIKE 'u8216_%'")
        db.commit()


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    init_database()
    monkeypatch.setattr(
        "src.domains.runtime.storage.get_skill_storage",
        lambda: _StubStorage(),
    )
    monkeypatch.setattr(
        "src.domains.runtime.storage.skill_md_content",
        lambda object_key, skill_name: f"# {skill_name}",
    )
    _cleanup()
    yield
    _cleanup()


def _session_headers(repo_key, user_id=""):
    tok = auth_token.issue_session_token(
        session_key=f"s8216_{uuid.uuid4().hex[:8]}",
        repo_key=repo_key,
        agent_type="coding",
        user_id=str(user_id),
    )
    return {"Authorization": f"Bearer {tok}"}


def _jwt_headers():
    from src.domains.mgmt.auth.grape_account_db import create_grape_account, get_token_version
    from src.kernel.auth_sdk.jwt_utils import create_access_token
    uname = f"u8216_{uuid.uuid4().hex[:6]}"
    uid = create_grape_account(uname, "", "test123")["id"]
    token = create_access_token(uid, uname, get_token_version(uid))
    return {"Authorization": f"Bearer {token}"}, str(uid)


def _insert_skill(name, scope, owner_id="", created_by=""):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO skill (skill_name, display_name, description, agent_type, "
            "skill_path, file_path, scope, owner_id, created_by, is_active) "
            "VALUES (?,?,?,?,?,?,?,?,?,1)",
            (name, name, "desc", "coding", f"/skills/{name}",
             f"skills/issue8216/{name}.zip", scope, str(owner_id), str(created_by)),
        )
        db.commit()
        return c.lastrowid


def _assert_actionable_404(resp):
    assert resp.status_code == 404, f"{resp.status_code}: {resp.text[:200]}"
    detail = resp.json()["detail"]
    assert detail["code"] == 404
    message = detail["message"]
    assert "技能未找到" in message
    assert "--repo" in message
    assert "skill_id" in message


class TestIssue8216SkillDetailRepoScope:

    def test_bound_repo_session_resolves_name_without_repo(self):
        name = f"{_NAME_PREFIX}bound_a"
        sid = _insert_skill(name, "repo", owner_id=_REPO_A)
        r = client.get(f"/api/skills/by-id/{name}", headers=_session_headers(_REPO_A))
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["id"] == sid
        assert body["name"] == name

    def test_same_name_does_not_leak_across_repos(self):
        name = f"{_NAME_PREFIX}same_name"
        sid_a = _insert_skill(name, "repo", owner_id=_REPO_A)
        sid_b = _insert_skill(name, "repo", owner_id=_REPO_B)

        r_a = client.get(f"/api/skills/by-id/{name}", headers=_session_headers(_REPO_A))
        assert r_a.status_code == 200, r_a.text
        assert r_a.json()["id"] == sid_a

        r_b = client.get(f"/api/skills/by-id/{name}", headers=_session_headers(_REPO_B))
        assert r_b.status_code == 200, r_b.text
        assert r_b.json()["id"] == sid_b

        r_c = client.get(f"/api/skills/by-id/{name}", headers=_session_headers(_REPO_C))
        _assert_actionable_404(r_c)

    def test_explicit_repo_overrides_bound_repo(self):
        _, uid = _jwt_headers()
        name = f"{_NAME_PREFIX}priority"
        sid_a = _insert_skill(name, "repo", owner_id=_REPO_A, created_by=uid)
        sid_b = _insert_skill(name, "repo", owner_id=_REPO_B, created_by=uid)
        headers = _session_headers(_REPO_A, user_id=uid)

        r_default = client.get(f"/api/skills/by-id/{name}", headers=headers)
        assert r_default.status_code == 200, r_default.text
        assert r_default.json()["id"] == sid_a

        r_explicit = client.get(
            f"/api/skills/by-id/{name}?repo=issue8216/repo-b", headers=headers)
        assert r_explicit.status_code == 200, r_explicit.text
        assert r_explicit.json()["id"] == sid_b

    def test_no_bound_repo_keeps_user_priority_and_actionable_404(self):
        headers, uid = _jwt_headers()
        name = f"{_NAME_PREFIX}user_prio"
        sid_user = _insert_skill(name, "user", owner_id=uid)
        _insert_skill(name, "repo", owner_id=_REPO_A)

        r_user = client.get(f"/api/skills/by-id/{name}", headers=headers)
        assert r_user.status_code == 200, r_user.text
        assert r_user.json()["id"] == sid_user

        repo_only = f"{_NAME_PREFIX}repo_only"
        _insert_skill(repo_only, "repo", owner_id=_REPO_A)
        r_unknown = client.get(f"/api/skills/by-id/{repo_only}", headers=headers)
        _assert_actionable_404(r_unknown)

        r_missing = client.get(f"/api/skills/by-id/{_NAME_PREFIX}missing", headers=headers)
        _assert_actionable_404(r_missing)
