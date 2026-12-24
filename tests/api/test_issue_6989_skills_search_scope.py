"""Issue #6989：skills search 覆盖 repo/user 档 + 鉴权边界。

覆盖（`GET /api/skills/search` 是调用方按名找技能的唯一检索入口）：
- repo 档技能：绑定该仓库的会话（tk_）按名精确命中；他仓会话 / 无关用户不命中。
- user 档技能：本人命中；他人（含 tk_ 会话）不命中。
- 关键词分支同样覆盖 repo 档，且不越过仓库边界。
- official 档检索行为不变（任何调用方按名命中）。
"""
import os
import sys
import uuid

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))
os.environ["DEVOPS_DB_PATH"] = os.path.join(
    os.path.dirname(__file__), "..", "..", "data", "test_sessions.db")

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from src.kernel.auth_sdk import auth_token  # noqa: E402
from src.api.main import app  # noqa: E402
from src.kernel.session_manager import db, db_lock  # noqa: E402

client = TestClient(app)

_REPO = "gitcode:dev6989/repo-a"
_REPO_FULL = "dev6989/repo-a"
_OTHER_REPO = "gitcode:dev6989/repo-b"


def _tk_headers(repo_key: str) -> dict:
    tok = auth_token.issue_session_token(
        session_key=f"s6989_{uuid.uuid4().hex[:8]}", repo_key=repo_key, agent_type="coding")
    return {"Authorization": f"Bearer {tok}"}


def _jwt_headers() -> tuple[dict, str]:
    from src.domains.mgmt.auth.grape_account_db import create_grape_account, get_token_version
    from src.kernel.auth_sdk.jwt_utils import create_access_token
    uname = f"t6989_{uuid.uuid4().hex[:6]}"
    uid = create_grape_account(uname, "", "test123")
    return ({"Authorization": "Bearer " + create_access_token(
        uid["id"], uid["username"], get_token_version(uid["id"]))}, uid["id"])


def _seed_skill(name: str, scope: str, owner_id: str = "", description: str = "",
                created_by: str = "") -> int:
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM skill WHERE skill_name=?", (name,))
        c.execute(
            "INSERT INTO skill (skill_name, display_name, description, agent_type, scope, "
            "owner_id, created_by, is_active) VALUES (?,?,?,'coding',?,?,?,1)",
            (name, name.replace("-", " "), description, scope, owner_id, created_by))
        db.commit()
        return c.lastrowid


def _search_names(q: str, headers: dict) -> list:
    resp = client.get(f"/api/skills/search?q={q}", headers=headers)
    assert resp.status_code == 200, resp.text
    return [s["name"] for s in resp.json()["skills"]]


@pytest.fixture(autouse=True)
def _env():
    from src.api.db_setup import init_database
    init_database()
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM skill WHERE skill_name LIKE 'issue6989%'")
        c.execute("DELETE FROM session_api_tokens WHERE session_key LIKE 's6989_%'")
        c.execute("DELETE FROM managed_repos WHERE repo_key IN (?,?)", (_REPO, _OTHER_REPO))
        c.execute("DELETE FROM user_repos WHERE repo_key IN (?,?)", (_REPO, _OTHER_REPO))
        c.execute("DELETE FROM grape_accounts WHERE username LIKE 't6989_%'")
        db.commit()
        c.execute("INSERT OR IGNORE INTO managed_repos (repo_key, repo_owner, repo_name) "
                  "VALUES (?, 'dev6989', 'repo-a')", (_REPO,))
        db.commit()
    yield
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM skill WHERE skill_name LIKE 'issue6989%'")
        c.execute("DELETE FROM session_api_tokens WHERE session_key LIKE 's6989_%'")
        c.execute("DELETE FROM managed_repos WHERE repo_key IN (?,?)", (_REPO, _OTHER_REPO))
        c.execute("DELETE FROM user_repos WHERE repo_key IN (?,?)", (_REPO, _OTHER_REPO))
        c.execute("DELETE FROM grape_accounts WHERE username LIKE 't6989_%'")
        db.commit()


def test_repo_scope_skill_hit_by_bound_repo_session():
    """repo 档技能按名称精确命中（修复前只查 official，恒不命中）。"""
    _seed_skill("issue6989-repo-skill", "repo", owner_id=_REPO)
    assert "issue6989-repo-skill" in _search_names("issue6989-repo-skill", _tk_headers(_REPO))


def test_repo_scope_skill_not_visible_to_other_repo_session():
    """他仓会话（tk_ 绑定另一仓库、非上传者、非成员）不得命中该仓库技能。"""
    _seed_skill("issue6989-repo-skill", "repo", owner_id=_REPO)
    assert _search_names("issue6989-repo-skill", _tk_headers(_OTHER_REPO)) == []


def test_repo_scope_skill_not_visible_to_unrelated_user():
    """无关登录用户（不在仓库成员名单）同样不命中。"""
    _seed_skill("issue6989-repo-skill", "repo", owner_id=_REPO)
    headers, _uid = _jwt_headers()
    assert _search_names("issue6989-repo-skill", headers) == []


def test_repo_scope_skill_hit_for_uploader():
    """上传者本人（created_by 档）命中自己上传的 repo 档技能。"""
    headers, uid = _jwt_headers()
    _seed_skill("issue6989-repo-skill", "repo", owner_id=_REPO, created_by=uid)
    assert "issue6989-repo-skill" in _search_names("issue6989-repo-skill", headers)


def test_user_scope_skill_only_hits_owner():
    """user 档：本人命中；他人与 tk_ 会话不命中。"""
    headers, uid = _jwt_headers()
    _seed_skill("issue6989-user-skill", "user", owner_id=uid)
    assert "issue6989-user-skill" in _search_names("issue6989-user-skill", headers)
    other, _other_uid = _jwt_headers()
    assert _search_names("issue6989-user-skill", other) == []
    assert _search_names("issue6989-user-skill", _tk_headers(_REPO)) == []


def test_official_skill_search_unchanged():
    """official 档：任意调用方按名命中（既有行为不回归）。"""
    _seed_skill("issue6989-official-skill", "official")
    assert "issue6989-official-skill" in _search_names(
        "issue6989-official-skill", _tk_headers(_REPO))
    headers, _uid = _jwt_headers()
    assert "issue6989-official-skill" in _search_names("issue6989-official-skill", headers)


def test_keyword_branch_covers_repo_scope_within_repo_boundary():
    """关键词分支（名称不精确匹配）同样覆盖 repo 档，且不越仓库边界。"""
    _seed_skill("issue6989-keyword-holder", "repo", owner_id=_REPO,
                description="回归定时任务 workspace materialize")
    hits = _search_names("materialize", _tk_headers(_REPO))
    assert "issue6989-keyword-holder" in hits
    assert _search_names("materialize", _tk_headers(_OTHER_REPO)) == []
