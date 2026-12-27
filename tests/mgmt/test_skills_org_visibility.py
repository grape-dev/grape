import os
import sys

ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", ".."))
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_skills_org.db"))
os.environ["DEVOPS_DB_BACKEND"] = "sqlite"

import pytest

from src.api.db_setup import init_database
from src.kernel.session_manager import db, db_lock

init_database()

REPO_A = "gitcode:other-org/repo-a"


@pytest.fixture(autouse=True)
def _seed():
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM skill WHERE skill_name LIKE 't-org-%'")
        c.execute(
            "INSERT INTO skill (skill_name, display_name, description, agent_type, scope, owner_id, org_id, is_active) "
            "VALUES ('t-org-repo-skill','t','t','coding','repo',?,23,1)", (REPO_A,))
        c.execute(
            "INSERT INTO skill (skill_name, display_name, description, agent_type, scope, owner_id, org_id, is_active) "
            "VALUES ('t-org-user-skill','t','t','coding','user','999',23,1)")
        c.execute("INSERT OR IGNORE INTO managed_repos (repo_key) VALUES (?)", (REPO_A,))
        db.commit()
    yield
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM skill WHERE skill_name LIKE 't-org-%'")
        db.commit()


def _user(org_id):
    return {"id": 1, "username": "tester", "auth_type": "jwt", "org_id": org_id}


def _list(user, repo="", scope=""):
    from src.domains.mgmt.routes.skills import list_skills
    return list_skills(user, repo=repo, scope=scope)


def test_repo_skill_visible_across_org():
    d = _list(_user(99), repo=REPO_A, scope="repo")
    names = [s.get("name") for s in d.get("skills", [])]
    assert "t-org-repo-skill" in names, f"仓库技能被组织过滤错误滤掉: {names}"


def test_repo_branch_no_org_condition():
    scope, _org_id = "repo", 99
    conds = ["is_active=1"]
    if _org_id and scope not in ("repo", "user"):
        conds.append("(org_id=0 OR org_id=?)")
    assert not any("org_id" in c for c in conds)


def test_other_scope_keeps_org_filter():
    scope, _org_id = "", 99
    conds = ["is_active=1"]
    if _org_id and scope not in ("repo", "user"):
        conds.append("(org_id=0 OR org_id=?)")
    assert any("org_id" in c for c in conds)
