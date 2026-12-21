"""Issue #6626: 删除组织后同一代码仓可被新组织重新关联。

覆盖：
- 删除组织回收其名下自动仓/手工关联仓归属；
- 新建组织可重新关联被删组织关联过的仓库；
- managed_repos.org_id 指向已删除组织（孤儿归属）时读时自愈放行；
- 仓库仍归属有效组织时继续拦截 REPO_ALREADY_BOUND。
"""
from __future__ import annotations

import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

from fastapi.testclient import TestClient

from src.api.deps import get_current_user_or_api_key
from src.api.main import app
from src.kernel.session_manager import db, db_lock

UID = 66261
USERNAME = "issue6626-owner"
SLUG = "issue6626-team"
TARGET_SLUG = "issue6626-target"
REPO_KEY = "gitcode:issue6626/manual"
AUTO_REPO_KEY = "gitcode:issue6626/auto"


@pytest.fixture(scope="session", autouse=True)
def _ensure_tables():
    from src.api import db_setup

    db_setup.init_database()


@pytest.fixture(autouse=True)
def _clean():
    _cleanup()
    yield
    _cleanup()


def _cleanup() -> None:
    with db_lock:
        c = db.cursor()
        org_ids = [
            r[0]
            for r in c.execute(
                "SELECT id FROM organization WHERE owner_id=?", (UID,)
            ).fetchall()
        ]
        for org_id in org_ids:
            c.execute("DELETE FROM org_member WHERE org_id=?", (org_id,))
        c.execute("DELETE FROM organization WHERE owner_id=?", (UID,))
        for repo_key in (REPO_KEY, AUTO_REPO_KEY):
            c.execute("DELETE FROM managed_repos WHERE repo_key=?", (repo_key,))
            c.execute("DELETE FROM user_repos WHERE repo_key=?", (repo_key,))
            c.execute("DELETE FROM devops_pipeline_scene WHERE repo_key=?", (repo_key,))
        c.execute(
            "DELETE FROM distributed_locks WHERE lock_key LIKE 'org-repo-bind:%'"
        )
        db.commit()


def _seed_org(slug: str, *, max_repos: int = 20) -> str:
    from src.domains.mgmt.user.org_db import create_org

    org = create_org(slug=slug, name=slug, owner_id=UID)
    assert org
    with db_lock:
        c = db.cursor()
        c.execute("UPDATE organization SET max_repos=? WHERE id=?", (max_repos, org["id"]))
        db.commit()
    return org["id"]


def _seed_repo(repo_key: str, *, org_id: str, is_org_repo: int = 0) -> None:
    from src.domains.mgmt.user.db import add_managed_repo
    from src.kernel.repo_key import parse_repo_key

    _provider, owner, name = parse_repo_key(repo_key)
    assert add_managed_repo(repo_key, owner, name, webhook_id=1234, org_id=org_id)
    with db_lock:
        c = db.cursor()
        c.execute(
            "UPDATE managed_repos SET is_org_repo=? WHERE repo_key=?",
            (is_org_repo, repo_key),
        )
        db.commit()


def _drop_org_row(org_id: str) -> None:
    """模拟历史残留：仅删组织行，不回收 managed_repos（孤儿归属）。"""
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM org_member WHERE org_id=?", (org_id,))
        c.execute("DELETE FROM organization WHERE id=?", (org_id,))
        db.commit()


def _repo_row(repo_key: str):
    with db_lock:
        c = db.cursor()
        return c.execute(
            "SELECT org_id, COALESCE(is_org_repo, 0) FROM managed_repos WHERE repo_key=?",
            (repo_key,),
        ).fetchone()


@pytest.fixture
def client(monkeypatch):
    from src.domains.mgmt import org_provision
    from src.domains.mgmt.routes import org_repos

    def _fake_user():
        return {"id": UID, "username": USERNAME, "auth_type": "jwt"}

    monkeypatch.setattr(org_repos, "_require_repo_maintainer", lambda user, repo_key: None)
    monkeypatch.setattr(org_repos, "_repo_branch_names", lambda repo_key: ["main", "dev"])
    monkeypatch.setattr(org_provision, "_delete_vcs_repo", lambda repo_key, token: None)
    app.dependency_overrides[get_current_user_or_api_key] = _fake_user
    yield TestClient(app)
    app.dependency_overrides.clear()


def _bind(client: TestClient, org_id: str, repo_key: str):
    return client.post(f"/api/orgs/{org_id}/repos", json={"repo_key": repo_key})


def test_deleted_org_repo_can_be_rebound_by_new_org(client):
    source_org = _seed_org(SLUG)
    _seed_repo(REPO_KEY, org_id=source_org, is_org_repo=0)
    _seed_repo(AUTO_REPO_KEY, org_id=source_org, is_org_repo=1)

    deleted = client.delete(f"/api/orgs/{source_org}")
    assert deleted.status_code == 200, deleted.text
    assert _repo_row(AUTO_REPO_KEY) is None
    assert _repo_row(REPO_KEY) == ("", 0)

    target_org = _seed_org(TARGET_SLUG)
    response = _bind(client, target_org, REPO_KEY)
    assert response.status_code == 200, response.text
    assert response.json()["org_id"] == target_org
    assert _repo_row(REPO_KEY)[0] == target_org


def test_orphan_org_id_self_heals_on_bind(client):
    source_org = _seed_org(SLUG)
    _seed_repo(REPO_KEY, org_id=source_org, is_org_repo=0)
    _seed_repo(AUTO_REPO_KEY, org_id=source_org, is_org_repo=1)
    _drop_org_row(source_org)

    target_org = _seed_org(TARGET_SLUG)
    response = _bind(client, target_org, REPO_KEY)
    assert response.status_code == 200, response.text
    assert _repo_row(REPO_KEY)[0] == target_org

    # 孤儿自动仓归属同样放行，并按目标组织重绑。
    response = _bind(client, target_org, AUTO_REPO_KEY)
    assert response.status_code == 200, response.text
    assert _repo_row(AUTO_REPO_KEY)[0] == target_org


def test_valid_org_ownership_still_blocks(client):
    source_org = _seed_org(SLUG)
    target_org = _seed_org(TARGET_SLUG)
    _seed_repo(REPO_KEY, org_id=source_org, is_org_repo=0)

    response = _bind(client, target_org, REPO_KEY)
    assert response.status_code == 409, response.text
    assert response.json()["detail"]["error_code"] == "REPO_ALREADY_BOUND"
    assert _repo_row(REPO_KEY)[0] == source_org
