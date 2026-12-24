"""Issue #2090: organization provisioning state machine tests."""
from __future__ import annotations

import json
import os
import sys
import time

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

from src.kernel.session_manager import db, db_lock

UID = 22090
USERNAME = "issue2090-owner"
SLUG = "issue2090-team"
REPO_KEY = "gitcode:issue2090/org-team"
BLOCKER_REPO_KEY = "gitcode:issue2090/quota-blocker"


@pytest.fixture(scope="session", autouse=True)
def _ensure_tables():
    from src.api import db_setup
    db_setup.init_database()


@pytest.fixture(autouse=True)
def _clean():
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM org_member WHERE org_id IN (SELECT id FROM organization WHERE owner_id=?)", (UID,))
        c.execute("DELETE FROM organization WHERE owner_id=?", (UID,))
        c.execute(
            "DELETE FROM managed_repos WHERE repo_key IN (?, ?)",
            (REPO_KEY, BLOCKER_REPO_KEY),
        )
        c.execute("DELETE FROM devops_pipeline_scene WHERE repo_key=?", (REPO_KEY,))
        c.execute(
            "DELETE FROM distributed_locks WHERE lock_key LIKE 'org-provision:%' "
            "OR lock_key LIKE 'org-repo-bind:%' OR lock_key LIKE 'repo-dispatch:%'"
        )
        db.commit()
    yield
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM org_member WHERE org_id IN (SELECT id FROM organization WHERE owner_id=?)", (UID,))
        c.execute("DELETE FROM organization WHERE owner_id=?", (UID,))
        c.execute(
            "DELETE FROM managed_repos WHERE repo_key IN (?, ?)",
            (REPO_KEY, BLOCKER_REPO_KEY),
        )
        c.execute("DELETE FROM devops_pipeline_scene WHERE repo_key=?", (REPO_KEY,))
        c.execute(
            "DELETE FROM distributed_locks WHERE lock_key LIKE 'org-provision:%' "
            "OR lock_key LIKE 'org-repo-bind:%' OR lock_key LIKE 'repo-dispatch:%'"
        )
        db.commit()


def _seed_team_org(*, is_personal: int = 0, max_repos: int = 20) -> int:
    from src.domains.mgmt.user.org_db import create_org

    org = create_org(
        name="Issue 2090 Team",
        slug=f"{SLUG}-{'personal' if is_personal else 'team'}",
        owner_id=UID,
        description="provisioning test",
        is_personal=is_personal,
    )
    assert org
    with db_lock:
        c = db.cursor()
        c.execute("UPDATE organization SET max_repos=? WHERE id=?", (max_repos, org["id"]))
        db.commit()
    return org["id"]


def test_schema_has_provisioning_columns():
    from src.api import db_setup

    db_setup.init_database()
    with db_lock:
        c = db.cursor()
        org_cols = {r[1] for r in c.execute("PRAGMA table_info(organization)").fetchall()}
        repo_cols = {r[1] for r in c.execute("PRAGMA table_info(managed_repos)").fetchall()}
    assert {"org_repo_key", "org_scene_id", "provision_status", "provision_error",
            "provisioned_at", "max_repos", "provision_attempt"} <= org_cols
    assert {"is_org_repo", "linked_by", "linked_at"} <= repo_cols
    with db_lock:
        c = db.cursor()
        task_indexes = {r[1] for r in c.execute("PRAGMA index_list(agent_tasks)").fetchall()}
    assert "idx_agent_tasks_repo_status" in task_indexes


def test_team_org_create_sets_pending_and_schedules(monkeypatch):
    from fastapi.testclient import TestClient

    from src.api.deps import get_current_user_or_api_key
    from src.api.main import app
    from src.domains.mgmt.routes import orgs as orgs_route

    scheduled = []
    monkeypatch.setattr(orgs_route, "start_provision", lambda org_id: scheduled.append(org_id))
    app.dependency_overrides[get_current_user_or_api_key] = lambda: {
        "id": UID, "username": USERNAME, "auth_type": "jwt"
    }
    try:
        response = TestClient(app).post("/api/orgs", json={
            "name": "Issue 2090 Team",
            "slug": SLUG,
            "description": "team org",
        })
    finally:
        app.dependency_overrides.clear()

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["is_personal"] is False
    assert body["provision_status"] == "pending"
    assert scheduled == [body["id"]]


def test_personal_org_is_skipped():
    from src.domains.mgmt.org_provision import provision_org

    org_id = _seed_team_org(is_personal=1)
    result = provision_org(org_id)
    assert result["skipped"] is True
    assert result["provision_status"] == "none"


def _patch_successful_vcs(monkeypatch):
    import src.domains.mgmt.org_provision as provision

    calls = {"create": 0, "host": 0}

    def _fake_create_new_repo(body, user):
        calls["create"] += 1
        return {
            "repo": {"full_name": "issue2090/org-team", "name": "org-team"},
            "full_name": "issue2090/org-team",
            "owner": "issue2090",
            "name": "org-team",
            "provider": "gitcode",
            "hosted": False,
        }

    def _fake_host_repo(body, user, request=None, provider=""):
        calls["host"] += 1
        from src.domains.mgmt.user.db import add_managed_repo, set_host_status

        add_managed_repo(
            REPO_KEY,
            "issue2090",
            "org-team",
            webhook_id=4242,
            org_id=user["org_id"],
        )
        # Issue #7632：真实 host 成功出口会清掉托管诊断（_apply_credential_gate →
        # _mark("")）；fake 必须同口径，否则第二次 provision 会把残留的
        # webhook_pending 误判成「未就绪」再托管一次（幂等用例的基线上语义）。
        set_host_status(REPO_KEY, "")
        return {"message": "hosted", "webhook_id": 4242}

    monkeypatch.setattr(provision, "create_new_repo", _fake_create_new_repo)
    monkeypatch.setattr(provision, "host_repo", _fake_host_repo)
    # 分支同步涉及真实 git/网络；单元用例只验证 provisioning 编排。
    monkeypatch.setattr(provision, "_ensure_org_repo_branches",
                        lambda org, repo_key, **kwargs: None)
    return calls


def test_provision_reaches_ready_and_is_idempotent(monkeypatch):
    from src.domains.mgmt.org_provision import provision_org
    from src.domains.mgmt.user.org_db import get_org

    calls = _patch_successful_vcs(monkeypatch)
    org_id = _seed_team_org()

    first = provision_org(org_id)
    assert first["provision_status"] == "ready"
    assert calls == {"create": 1, "host": 1}

    org = get_org(org_id)
    assert org["org_repo_key"] == REPO_KEY
    assert org["org_scene_id"].startswith("custom-org-")
    assert org["provisioned_at"]

    with db_lock:
        c = db.cursor()
        repo = c.execute(
            "SELECT org_id, is_org_repo, linked_by, linked_at FROM managed_repos WHERE repo_key=?",
            (REPO_KEY,),
        ).fetchone()
        scene = c.execute(
            "SELECT nodes_json, advanced_options, org_id FROM devops_pipeline_scene "
            "WHERE scene_id=? AND repo_key=?",
            (org["org_scene_id"], REPO_KEY),
        ).fetchone()
    assert repo and repo[0] == org_id and repo[1] == 1 and str(repo[2]) == str(UID) and repo[3]
    assert scene
    nodes = json.loads(scene[0])
    assert [n["id"] for n in nodes] == ["org_vod", "org_intake", "org_dispatch", "org_aggregate"]
    assert [n["skill"] for n in nodes] == ["vod-cli", "org-intake-cli", "org-dispatch-cli", "org-aggregate-cli"]
    from src.domains.mgmt.org_context_repo import ORG_REPO_DEFAULT_BRANCH

    from src.domains.mgmt.org_context_repo import ORG_REPO_COMBINED_BRANCH

    assert json.loads(scene[1])["work_branch"] == ORG_REPO_COMBINED_BRANCH
    assert scene[2] == org_id

    second = provision_org(org_id)
    assert second["provision_status"] == "ready"
    assert calls == {"create": 1, "host": 1}


def test_provision_failure_is_retryable(monkeypatch):
    import src.domains.mgmt.org_provision as provision
    from src.domains.mgmt.user.org_db import get_org

    def _fail_create(body, user):
        raise RuntimeError("mock VCS unavailable")

    monkeypatch.setattr(provision, "create_new_repo", _fail_create)
    org_id = _seed_team_org()

    failed = provision.provision_org(org_id)
    assert failed["provision_status"] == "failed"
    assert "mock VCS unavailable" in failed["provision_error"]
    assert get_org(org_id)["provision_status"] == "failed"

    _patch_successful_vcs(monkeypatch)
    retried = provision.provision_org(org_id)
    assert retried["provision_status"] == "ready"


def test_branch_failure_goes_pending_then_retries(monkeypatch):
    """分支/token 瞬时失败降级 branches_pending，重试成功后可收敛到 ready。"""
    import src.domains.mgmt.org_provision as provision
    from src.domains.mgmt.user.org_db import get_org

    _patch_successful_vcs(monkeypatch)

    def _fail_branches(org, repo_key, **kwargs):
        raise RuntimeError("VCS token missing after hosting")

    monkeypatch.setattr(provision, "_ensure_org_repo_branches", _fail_branches)
    org_id = _seed_team_org()

    pending = provision.provision_org(org_id)
    assert pending["provision_status"] == "branches_pending"
    assert "VCS token missing" in pending["provision_error"]
    assert get_org(org_id)["provision_status"] == "branches_pending"

    monkeypatch.setattr(provision, "_ensure_org_repo_branches",
                        lambda org, repo_key, **kwargs: None)
    retried = provision.provision_org(org_id)
    assert retried["provision_status"] == "ready"


def test_provision_host_binding_enforces_org_quota(monkeypatch):
    from src.domains.mgmt.org_provision import provision_org
    from src.domains.mgmt.user.db import add_managed_repo
    from src.domains.mgmt.user.org_db import get_org

    _patch_successful_vcs(monkeypatch)
    org_id = _seed_team_org(max_repos=1)
    add_managed_repo(
        BLOCKER_REPO_KEY,
        "issue2090",
        "quota-blocker",
        webhook_id=1111,
        org_id=org_id,
    )

    result = provision_org(org_id)

    assert result["provision_status"] == "failed"
    assert "ORG_REPO_QUOTA_EXCEEDED" in result["provision_error"]
    assert get_org(org_id)["org_scene_id"] == ""
    with db_lock:
        c = db.cursor()
        row = c.execute(
            "SELECT org_id, COALESCE(is_org_repo, 0) FROM managed_repos WHERE repo_key=?",
            (REPO_KEY,),
        ).fetchone()
    assert row == ("", 0)


def _patch_claim_probe(monkeypatch, existing: dict, calls: dict):
    import src.domains.mgmt.org_provision as provision

    def _provider(username, login_provider="", user_id=0):
        return "gitcode", "test-token"

    def _check(name, user):
        calls.setdefault("probe", []).append(name)
        return existing

    monkeypatch.setattr(provision, "_get_user_provider_and_token", _provider)
    monkeypatch.setattr(provision, "check_repo_name", _check)


def _patch_failing_create(monkeypatch, calls: dict):
    import src.domains.mgmt.org_provision as provision

    def _fail_create(body, user):
        calls["create"] += 1
        raise RuntimeError("repository already exists")

    monkeypatch.setattr(provision, "create_new_repo", _fail_create)


def _patch_claim_host(monkeypatch, calls: dict):
    import src.domains.mgmt.org_provision as provision

    def _host(body, user, request=None, provider=""):
        calls["host"] += 1
        from src.domains.mgmt.user.db import add_managed_repo

        add_managed_repo(
            REPO_KEY,
            "issue2090",
            "org-team",
            webhook_id=4242,
            org_id=user["org_id"],
        )
        return {"message": "hosted", "webhook_id": 4242}

    monkeypatch.setattr(provision, "host_repo", _host)
    monkeypatch.setattr(provision, "_ensure_org_repo_branches",
                        lambda org, repo_key, **kwargs: None)


def test_retry_claims_repo_created_before_crash(monkeypatch):
    from src.domains.mgmt.org_provision import provision_org
    from src.domains.mgmt.user.org_db import get_org

    calls = {"create": 0, "host": 0}
    _patch_failing_create(monkeypatch, calls)
    _patch_claim_probe(monkeypatch, {
        "exists": True,
        "full_name": "issue2090/org-team",
        "private": True,
        "description": "Managed repository for organization Issue 2090 Team",
    }, calls)
    _patch_claim_host(monkeypatch, calls)

    org_id = _seed_team_org()
    result = provision_org(org_id)

    assert result["provision_status"] == "ready"
    assert calls == {"create": 1, "host": 1, "probe": ["issue2090-team-team"]}
    assert get_org(org_id)["org_repo_key"] == REPO_KEY


def test_retry_claim_miss_keeps_original_error(monkeypatch):
    from src.domains.mgmt.org_provision import provision_org
    from src.domains.mgmt.user.org_db import get_org

    calls = {"create": 0, "host": 0}
    _patch_failing_create(monkeypatch, calls)
    _patch_claim_probe(monkeypatch, {"exists": False}, calls)
    _patch_claim_host(monkeypatch, calls)

    org_id = _seed_team_org()
    result = provision_org(org_id)

    assert result["provision_status"] == "failed"
    assert "repository already exists" in result["provision_error"]
    assert calls == {"create": 1, "host": 0, "probe": ["issue2090-team-team"]}
    assert get_org(org_id)["org_repo_key"] == ""


def test_retry_claim_rejects_repo_without_ownership_evidence(monkeypatch):
    from src.domains.mgmt.org_provision import provision_org
    from src.domains.mgmt.user.org_db import get_org

    calls = {"create": 0, "host": 0}
    _patch_failing_create(monkeypatch, calls)
    _patch_claim_probe(monkeypatch, {
        "exists": True,
        "full_name": "issue2090/org-team",
        "private": False,
        "description": "user owned repo",
    }, calls)
    _patch_claim_host(monkeypatch, calls)

    org_id = _seed_team_org()
    result = provision_org(org_id)

    assert result["provision_status"] == "failed"
    assert "repository already exists" in result["provision_error"]
    assert calls == {"create": 1, "host": 0, "probe": ["issue2090-team-team"]}
    assert get_org(org_id)["org_repo_key"] == ""


def test_lease_lost_marks_attempt_failed(monkeypatch):
    import src.domains.mgmt.org_provision as provision
    from src.domains.mgmt.user.org_db import get_org

    calls = _patch_successful_vcs(monkeypatch)
    renew_calls = {"count": 0}

    def _renew_then_lose(key, ttl=0):
        renew_calls["count"] += 1
        return renew_calls["count"] < 3

    monkeypatch.setattr(provision, "renew_lock", _renew_then_lose)

    org_id = _seed_team_org()
    result = provision.provision_org(org_id)

    assert result["provision_status"] == "failed"
    assert result["provision_error"] == "ORG_PROVISION_LEASE_LOST"
    org = get_org(org_id)
    assert org["provision_status"] == "failed"
    assert org["provision_error"] == "ORG_PROVISION_LEASE_LOST"
    assert org["provision_attempt"]
    assert calls["create"] == 1
    assert calls["host"] == 0


def test_host_failure_retry_does_not_recreate_repo(monkeypatch):
    import src.domains.mgmt.org_provision as provision

    calls = {"create": 0, "host": 0}

    def _create(body, user):
        calls["create"] += 1
        return {
            "repo": {"full_name": "issue2090/org-team", "name": "org-team"},
            "full_name": "issue2090/org-team",
            "owner": "issue2090",
            "name": "org-team",
            "provider": "gitcode",
            "hosted": False,
        }

    def _fail_host(body, user, request=None, provider=""):
        calls["host"] += 1
        raise RuntimeError("hosting unavailable")

    monkeypatch.setattr(provision, "create_new_repo", _create)
    monkeypatch.setattr(provision, "host_repo", _fail_host)
    org_id = _seed_team_org()

    first = provision.provision_org(org_id)
    assert first["provision_status"] == "failed"
    assert calls == {"create": 1, "host": 1}

    def _host(body, user, request=None, provider=""):
        calls["host"] += 1
        from src.domains.mgmt.user.db import add_managed_repo

        add_managed_repo(
            REPO_KEY,
            "issue2090",
            "org-team",
            webhook_id=4242,
            org_id=user["org_id"],
        )
        return {"message": "hosted", "webhook_id": 4242}

    monkeypatch.setattr(provision, "host_repo", _host)
    monkeypatch.setattr(provision, "_ensure_org_repo_branches",
                        lambda org, repo_key, **kwargs: None)
    second = provision.provision_org(org_id)

    assert second["provision_status"] == "ready"
    assert calls == {"create": 1, "host": 2}


def test_host_retry_preserves_existing_target_binding(monkeypatch):
    import src.domains.mgmt.org_provision as provision
    from src.domains.mgmt.user.db import add_managed_repo

    _patch_successful_vcs(monkeypatch)
    org_id = _seed_team_org(max_repos=1)
    add_managed_repo(
        REPO_KEY,
        "issue2090",
        "org-team",
        webhook_id=0,
        org_id=org_id,
    )
    add_managed_repo(
        BLOCKER_REPO_KEY,
        "issue2090",
        "quota-blocker",
        webhook_id=1111,
        org_id=org_id,
    )
    with db_lock:
        c = db.cursor()
        c.execute("UPDATE managed_repos SET is_org_repo=1 WHERE repo_key=?", (REPO_KEY,))
        db.commit()

    result = provision.provision_org(org_id)

    assert result["provision_status"] == "ready"
    with db_lock:
        c = db.cursor()
        row = c.execute(
            "SELECT org_id, COALESCE(is_org_repo, 0) FROM managed_repos WHERE repo_key=?",
            (REPO_KEY,),
        ).fetchone()
    assert row == (org_id, 1)


def test_provision_respects_db_lease(monkeypatch):
    import src.domains.mgmt.org_provision as provision
    from src.domains.mgmt.user.org_db import get_org

    calls = _patch_successful_vcs(monkeypatch)
    org_id = _seed_team_org()
    provision.update_org_provision_fields(org_id, provision_status="pending")
    monkeypatch.setattr(provision, "acquire_lock", lambda key, ttl=0: False)

    result = provision.provision_org(org_id)

    assert result["provision_status"] == "pending"
    assert calls == {"create": 0, "host": 0}
    assert get_org(org_id)["provision_status"] == "pending"


def test_start_provision_runs_in_background(monkeypatch):
    import src.domains.mgmt.org_provision as provision

    seen = []

    def _fake(org_id):
        time.sleep(0.02)
        seen.append(org_id)
        return {"provision_status": "ready"}

    monkeypatch.setattr(provision, "provision_org", _fake)
    provision.start_provision(str(UID + 1))
    deadline = time.time() + 1
    while time.time() < deadline and not seen:
        time.sleep(0.01)
    assert seen == [str(UID + 1)]


def test_provision_and_retry_endpoints(monkeypatch):
    from fastapi.testclient import TestClient

    from src.api.deps import get_current_user_or_api_key
    from src.api.main import app
    from src.domains.mgmt.routes import orgs as orgs_route

    org_id = _seed_team_org()
    scheduled = []
    monkeypatch.setattr(orgs_route, "start_provision", lambda oid: scheduled.append(oid))
    app.dependency_overrides[get_current_user_or_api_key] = lambda: {
        "id": UID, "username": USERNAME, "auth_type": "jwt"
    }
    client = TestClient(app)
    try:
        response = client.get(f"/api/orgs/{org_id}/provision")
        assert response.status_code == 200, response.text
        assert response.json()["provision_status"] in ("none", "pending", "failed", "ready")

        retry = client.post(f"/api/orgs/{org_id}/provision/retry")
        assert retry.status_code == 200, retry.text
        assert retry.json()["provision_status"] == "pending"
        assert scheduled == [org_id]
    finally:
        app.dependency_overrides.clear()


def test_retry_ready_does_not_reset_status(monkeypatch):
    from fastapi.testclient import TestClient

    from src.api.deps import get_current_user_or_api_key
    from src.api.main import app
    from src.domains.mgmt.routes import orgs as orgs_route
    from src.domains.mgmt.user.org_db import update_org_provision_fields

    org_id = _seed_team_org()
    update_org_provision_fields(org_id, provision_status="ready")
    scheduled = []
    # 只有「ready 且中枢能力完整」才允许直接返回；本用例只验证不重置状态。
    monkeypatch.setattr(orgs_route, "org_hub_capabilities",
                        lambda org: {"upgrade_required": False})
    monkeypatch.setattr(orgs_route, "start_provision", lambda oid: scheduled.append(oid))
    app.dependency_overrides[get_current_user_or_api_key] = lambda: {
        "id": UID, "username": USERNAME, "auth_type": "jwt"
    }
    client = TestClient(app)
    try:
        response = client.post(f"/api/orgs/{org_id}/provision/retry")
    finally:
        app.dependency_overrides.clear()

    assert response.status_code == 200, response.text
    assert response.json()["provision_status"] == "ready"
    assert scheduled == []


def test_default_org_repo_name_has_no_prefix():
    """新建组织仓库默认名 = slug，不再自动加 org- 前缀。"""
    from src.domains.mgmt.org_provision import _repo_name

    assert _repo_name({"slug": "123", "id": "uuid-1"}) == "123"
    assert _repo_name({"slug": "Test Team", "id": "uuid-2"}) == "test-team"
    assert _repo_name({"slug": "", "id": "42"}) == "repo-42"


def test_provision_creates_branches_before_ready(monkeypatch):
    """provisioning 必须先创建默认分支 + 分析分支，再置 ready。"""
    import src.domains.mgmt.org_provision as provision
    from src.domains.mgmt.org_provision import provision_org
    from src.domains.mgmt.org_context_repo import (
        ORG_REPO_COMBINED_BRANCH,
        ORG_REPO_DEFAULT_BRANCH,
    )

    calls = []
    _patch_successful_vcs(monkeypatch)
    monkeypatch.setattr(
        provision, "_ensure_org_repo_branches",
        lambda org, repo_key, **kwargs: calls.append(
            (str(org["id"]), repo_key, kwargs.get("enforce_default"))))
    org_id = _seed_team_org()

    result = provision_org(org_id)
    assert result["provision_status"] == "ready"
    assert calls == [(str(org_id), REPO_KEY, True)]
    assert ORG_REPO_DEFAULT_BRANCH == "main"
    assert ORG_REPO_COMBINED_BRANCH == "grape-org"


def test_legacy_org_capabilities_requires_upgrade():
    from src.domains.mgmt.org_provision import org_hub_capabilities

    org_id = _seed_team_org()
    from src.domains.mgmt.user.org_db import get_org

    caps = org_hub_capabilities(get_org(org_id))
    assert caps["org_mode"] == "legacy"
    assert caps["upgrade_required"] is True
    assert caps["capabilities"]["org_pipeline"] is False
    assert caps["capabilities"]["repo_map_analysis"] is False


def test_retry_ready_without_hub_repairs(monkeypatch):
    """ready 只说明当时流程跑完，不代表已有组织中枢；缺仓库必须转 pending。"""
    from fastapi.testclient import TestClient

    from src.api.deps import get_current_user_or_api_key
    from src.api.main import app
    from src.domains.mgmt.routes import orgs as orgs_route
    from src.domains.mgmt.user.org_db import get_org, update_org_provision_fields

    org_id = _seed_team_org()
    update_org_provision_fields(org_id, provision_status="ready")
    scheduled = []
    monkeypatch.setattr(orgs_route, "start_provision", lambda oid: scheduled.append(oid))
    app.dependency_overrides[get_current_user_or_api_key] = lambda: {
        "id": UID, "username": USERNAME, "auth_type": "jwt"
    }
    client = TestClient(app)
    try:
        response = client.post(f"/api/orgs/{org_id}/provision/retry")
    finally:
        app.dependency_overrides.clear()

    assert response.status_code == 200, response.text
    assert response.json()["provision_status"] == "pending"
    assert response.json()["upgrade_required"] is True
    assert scheduled == [org_id]
    assert (get_org(org_id) or {}).get("provision_status") == "pending"


def test_upgrade_endpoint_starts_provision_for_legacy_ready(monkeypatch):
    from fastapi.testclient import TestClient

    from src.api.deps import get_current_user_or_api_key
    from src.api.main import app
    from src.domains.mgmt.routes import orgs as orgs_route
    from src.domains.mgmt.user.org_db import get_org, update_org_provision_fields

    org_id = _seed_team_org()
    update_org_provision_fields(org_id, provision_status="ready")
    scheduled = []
    monkeypatch.setattr(orgs_route, "start_provision", lambda oid: scheduled.append(oid))
    app.dependency_overrides[get_current_user_or_api_key] = lambda: {
        "id": UID, "username": USERNAME, "auth_type": "jwt"
    }
    client = TestClient(app)
    try:
        response = client.post(f"/api/orgs/{org_id}/provision/upgrade")
    finally:
        app.dependency_overrides.clear()

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["upgrade_started"] is True
    assert body["provision_status"] == "pending"
    assert scheduled == [org_id]
    assert (get_org(org_id) or {}).get("provision_status") == "pending"


def test_upgrade_personal_org_rejected(monkeypatch):
    from fastapi.testclient import TestClient

    from src.api.deps import get_current_user_or_api_key
    from src.api.main import app

    org_id = _seed_team_org(is_personal=1)
    app.dependency_overrides[get_current_user_or_api_key] = lambda: {
        "id": UID, "username": USERNAME, "auth_type": "jwt"
    }
    client = TestClient(app)
    try:
        response = client.post(f"/api/orgs/{org_id}/provision/upgrade")
    finally:
        app.dependency_overrides.clear()

    assert response.status_code == 400
    assert response.json()["detail"]["error_code"] == "INVALID_ORG_CONTEXT"


def test_legacy_org_analysis_is_gated(monkeypatch):
    from fastapi.testclient import TestClient

    from src.api.deps import get_current_user_or_api_key
    from src.api.main import app

    org_id = _seed_team_org()
    app.dependency_overrides[get_current_user_or_api_key] = lambda: {
        "id": UID, "username": USERNAME, "auth_type": "jwt"
    }
    client = TestClient(app)
    try:
        response = client.post(f"/api/orgs/{org_id}/repo-analysis/run",
                               json={"mode": "all"})
    finally:
        app.dependency_overrides.clear()

    assert response.status_code == 409, response.text
    assert response.json()["detail"]["error_code"] == "ORG_HUB_MISSING"


def test_full_org_capabilities_enabled(monkeypatch):
    from src.domains.mgmt import org_provision
    from src.domains.mgmt.user.org_db import get_org, update_org_provision_fields

    org_id = _seed_team_org()
    update_org_provision_fields(
        org_id,
        org_repo_key=REPO_KEY,
        org_scene_id="scene-org",
        provision_status="ready",
    )
    monkeypatch.setattr(org_provision, "get_managed_repo_binding", lambda key: {
        "repo_key": key, "org_id": org_id, "is_org_repo": 1, "webhook_id": 1,
    })
    monkeypatch.setattr(
        "src.domains.mgmt.pipeline_config.get_pipeline_config",
        lambda scene_id, repo_key="", use_cache=True: {
            "scene_id": scene_id, "scene_type": "org", "nodes": [],
        },
    )
    caps = org_provision.org_hub_capabilities(get_org(org_id))
    assert caps["org_mode"] == "full"
    assert caps["upgrade_required"] is False
    assert caps["capabilities"]["org_pipeline"] is True
    assert caps["capabilities"]["repo_map_analysis"] is True


def test_legacy_org_with_old_null_columns_is_compatible():
    """arch-weekly-11 之前老组织行可能是 NULL 列；能力视图必须安全降级。"""
    from src.domains.mgmt.org_provision import org_hub_capabilities
    from src.domains.mgmt.user.org_db import get_org

    org_id = _seed_team_org()
    with db_lock:
        c = db.cursor()
        c.execute(
            "UPDATE organization SET org_repo_key=NULL, org_scene_id=NULL, "
            "provision_status=NULL, provision_error=NULL WHERE id=?",
            (org_id,),
        )
        db.commit()
    caps = org_hub_capabilities(get_org(org_id))
    assert caps["org_mode"] == "legacy"
    assert caps["upgrade_required"] is True
    assert caps["capabilities"]["org_repo"] is False


def test_legacy_org_link_does_not_schedule_analysis(monkeypatch):
    from src.domains.mgmt.routes import org_repos
    from src.domains.mgmt import org_analysis

    org_id = _seed_team_org()
    called = []
    monkeypatch.setattr(org_analysis, "schedule_all_analysis",
                        lambda *a, **k: called.append(1))
    org_repos._schedule_repo_map_analysis(org_id, REPO_KEY, UID)
    assert called == []


def test_ready_without_hub_does_not_short_circuit_provision(monkeypatch):
    """ready 但缺中枢时，provision 必须真正进入补缺口流程，而不是直接返回。"""
    from src.domains.mgmt import org_provision
    from src.domains.mgmt.user.org_db import get_org, update_org_provision_fields

    org_id = _seed_team_org()
    update_org_provision_fields(org_id, provision_status="ready")
    called = []

    def _stop(org):
        called.append(org_id)
        raise RuntimeError("stop-before-vcs")

    monkeypatch.setattr(org_provision, "_create_org_repo", _stop)
    result = org_provision._provision_org_impl(org_id)
    assert called == [org_id]
    assert result["provision_status"] == "failed"
    assert (get_org(org_id) or {}).get("provision_status") == "failed"


def test_ready_path_does_not_block_on_content_sync():
    """2026-12-06：ready 只等建仓+托管+分支；组织上下文/仓库地图同步必须异步。

    这两个同步各是一次 git clone+commit+push（2-4s），留在同步路径会把建组织
    拖回 10s+；用源码断言锁住拆分（同 tests 既有 source-order 守卫口径）。
    """
    import inspect

    from src.domains.mgmt import org_provision

    branches_src = inspect.getsource(org_provision._ensure_org_repo_branches)
    # 快路径：API 建 grape-org（auto_init 已保证 main），不再 clone/空提交/push；
    # 仅存量空仓才回退 git bare 引导。
    assert "create_branch" in branches_src
    assert "ensure_org_repo_branches_bare" in branches_src
    assert "sync_org_context_to_repo(org_id)" not in branches_src
    assert "sync_org_analysis_to_repo(org_id)" not in branches_src

    impl_src = inspect.getsource(org_provision._provision_org_impl)
    ready_at = impl_src.find('provision_status="ready"')
    kick_at = impl_src.find("_kick_content_sync(org_id)")
    assert ready_at != -1 and kick_at != -1 and ready_at < kick_at, "ready 后必须异步 kick"
    assert "_refresh_org_overview(org_id)\n            _kick" not in impl_src

    kick_src = inspect.getsource(org_provision._kick_content_sync)
    assert "threading.Thread" in kick_src
    assert "sync_org_context_to_repo" in kick_src and "sync_org_analysis_to_repo" in kick_src


def test_org_host_parallel_writes_same_binding_fields(monkeypatch):
    """组织托管快路径（v5 方言）终态与 host_repo 一致：webhook/bot/绑定字段。

    只验证组织专用函数；共享 host_repo 不受影响（非 v5/无 bot/已有 hook 均回退）。
    """
    import src.domains.mgmt.org_provision as provision
    from src.domains.mgmt.routes import repos as repos_route

    captured = {}
    calls = {"find": 0, "invite": 0, "precheck": 0}

    monkeypatch.setattr(provision, "_owner_user", lambda org: {"id": "u1", "org_id": "", "username": "u"})
    monkeypatch.setattr(provision, "_resolve_repo_provider", lambda org, user: ("gitcode", "owner-token"))
    monkeypatch.setattr(provision, "get_managed_repo_binding", lambda key: None)
    monkeypatch.setattr(provision, "_renew_org_lease", lambda oid: None)
    monkeypatch.setattr(provision, "_bind_org_repo", lambda org, key: captured.setdefault("bound", (org["id"], key)))
    monkeypatch.setattr(repos_route, "_v5_host_precheck",
                        lambda *a, **k: calls.__setitem__("precheck", calls["precheck"] + 1))

    from src.domains.runtime import public as rt_public
    from src.domains.mgmt.user import db as user_db
    from src.domains.mgmt.user import repo_manager

    class _Card:
        webhook_dialect = "gitee_v5"

    monkeypatch.setattr(rt_public, "get_platform_card", lambda p: _Card())
    monkeypatch.setattr(user_db, "get_webhook_url", lambda: "https://g.example/webhook/gitcode")
    monkeypatch.setattr(user_db, "_rebuild_webhook_url_for_provider", lambda url, p: url)
    monkeypatch.setattr(user_db, "get_webhook_secret", lambda key: "")
    monkeypatch.setattr(user_db, "mark_user_repo_join", lambda *a, **k: None)
    monkeypatch.setattr(user_db, "invalidate_user_repos", lambda uid: None)

    def _add(repo_key, owner, name, **kw):
        captured["managed"] = dict(kw, repo_key=repo_key)
        return True

    monkeypatch.setattr(user_db, "add_managed_repo", _add)

    def _find(token, owner, name, url):
        calls["find"] += 1
        return 0

    def _setup(token, owner, name, url, **kw):
        captured["setup"] = {"token": token, "kw": kw}
        return 777

    bot_token = "bot-token"
    hcfg = {
        "bot_token": bot_token, "bot_username": "grape-bot",
        "find_webhook": _find, "setup_webhook": _setup,
        "setup_webhook_kwargs": lambda secret, token, path_b: {"secret": secret, "path_b": path_b},
        "db_token_field": "webhook_token", "db_bot_token_field": "bot_token",
    }
    monkeypatch.setattr(repo_manager, "get_hosting_provider_config", lambda p: dict(hcfg))
    monkeypatch.setattr(repo_manager, "add_collaborator",
                        lambda *a, **k: (calls.__setitem__("invite", calls["invite"] + 1), (True, ""))[1])
    monkeypatch.setattr(repo_manager, "accept_invite_for_repo", lambda *a, **k: True)
    monkeypatch.setattr(repo_manager, "get_member_permission",
                        lambda *a, **k: {"access_level": 40})
    monkeypatch.setattr(repo_manager, "_RateLimitedError", RuntimeError)

    import src.domains.runtime.onboarding as onboarding
    import src.api.session_store as session_store

    monkeypatch.setattr(onboarding, "cleanup_stale_repo_data", lambda key: None)
    monkeypatch.setattr(session_store, "ensure_default_agent_sessions", lambda key: None)

    provision._host_org_repo_parallel({"id": "org-1", "owner_id": "u1"}, "gitcode:acme/org-repo")

    assert calls == {"find": 1, "invite": 1, "precheck": 1}
    assert captured["setup"]["token"] == bot_token
    m = captured["managed"]
    assert m["webhook_id"] == 777
    assert m["bot_username"] == "grape-bot"
    assert m["org_id"] == ""
    assert m["webhook_token"] == bot_token
    assert m["bot_token"] == bot_token
    assert captured["bound"] == ("org-1", "gitcode:acme/org-repo")


def _run_parallel_host(monkeypatch, *, dialect="gitee_v5", bot="bot-token", find_result=0,
                       invite=(True, ""), perm=40, find_raises=False):
    """跑一次组织托管快路径，返回 (captured, fallback_calls)。"""
    import src.domains.mgmt.org_provision as provision
    import src.domains.runtime.onboarding as onboarding
    import src.api.session_store as session_store
    from src.domains.mgmt.routes import repos as repos_route
    from src.domains.mgmt.user import db as user_db, repo_manager
    from src.domains.runtime import public as rt_public

    captured = {"fallback": 0, "managed": None, "setup": None}

    def _fallback(org, key):
        captured["fallback"] += 1

    monkeypatch.setattr(provision, "_host_org_repo", _fallback)
    monkeypatch.setattr(provision, "_owner_user", lambda org: {"id": "u1", "username": "u"})
    monkeypatch.setattr(provision, "_resolve_repo_provider", lambda org, user: ("gitcode", "owner-token"))
    monkeypatch.setattr(provision, "get_managed_repo_binding", lambda key: None)
    monkeypatch.setattr(provision, "_renew_org_lease", lambda oid: None)
    monkeypatch.setattr(provision, "_bind_org_repo", lambda org, key: None)
    monkeypatch.setattr(repos_route, "_v5_host_precheck", lambda *a, **k: None)
    monkeypatch.setattr(user_db, "get_webhook_url", lambda: "https://g/webhook/gitcode")
    monkeypatch.setattr(user_db, "_rebuild_webhook_url_for_provider", lambda u, p: u)
    monkeypatch.setattr(user_db, "mark_user_repo_join", lambda *a, **k: None)
    monkeypatch.setattr(user_db, "invalidate_user_repos", lambda uid: None)
    monkeypatch.setattr(onboarding, "cleanup_stale_repo_data", lambda key: None)
    monkeypatch.setattr(session_store, "ensure_default_agent_sessions", lambda key: None)

    def _add(repo_key, owner, name, **kw):
        captured["managed"] = kw
        return True

    monkeypatch.setattr(user_db, "add_managed_repo", _add)

    def _find(*a, **k):
        if find_raises:
            raise RuntimeError("hook query failed")
        return find_result

    def _setup(token, owner, name, url, **kw):
        captured["setup"] = {"token": token, "kw": kw}
        return 777

    monkeypatch.setattr(repo_manager, "get_hosting_provider_config", lambda p: {
        "bot_token": bot, "bot_username": "grape-bot" if bot else "",
        "find_webhook": _find, "setup_webhook": _setup,
        "setup_webhook_kwargs": lambda secret, token, path_b: {"secret": secret, "path_b": path_b},
        "db_token_field": "webhook_token", "db_bot_token_field": "bot_token",
    })
    monkeypatch.setattr(repo_manager, "add_collaborator", lambda *a, **k: invite)
    monkeypatch.setattr(repo_manager, "accept_invite_for_repo", lambda *a, **k: True)
    monkeypatch.setattr(repo_manager, "get_member_permission", lambda *a, **k: {"access_level": perm})
    monkeypatch.setattr(repo_manager, "_RateLimitedError", RuntimeError)

    class _Card:
        webhook_dialect = dialect

    monkeypatch.setattr(rt_public, "get_platform_card", lambda p: _Card())
    provision._host_org_repo_parallel({"id": "org-1", "owner_id": "u1"}, "gitcode:acme/org-repo")
    return captured


def test_parallel_host_falls_back_on_non_v5_dialect(monkeypatch):
    captured = _run_parallel_host(monkeypatch, dialect="github_web")
    assert captured["fallback"] == 1 and captured["managed"] is None


def test_parallel_host_falls_back_without_global_bot(monkeypatch):
    captured = _run_parallel_host(monkeypatch, bot="")
    assert captured["fallback"] == 1 and captured["managed"] is None


def test_parallel_host_falls_back_on_existing_webhook(monkeypatch):
    captured = _run_parallel_host(monkeypatch, find_result=5)
    assert captured["fallback"] == 1 and captured["managed"] is None


def test_parallel_host_falls_back_on_find_webhook_error(monkeypatch):
    captured = _run_parallel_host(monkeypatch, find_raises=True)
    assert captured["fallback"] == 1 and captured["managed"] is None


def test_parallel_host_path_b_when_bot_not_maintainer(monkeypatch):
    captured = _run_parallel_host(monkeypatch, invite=(False, "denied"), perm=0)
    assert captured["fallback"] == 0
    assert captured["setup"]["token"] == "owner-token"
    assert captured["setup"]["kw"]["path_b"] is True
    assert captured["managed"]["webhook_token"] == ""
    assert captured["managed"]["bot_token"] == ""


def test_upgrade_reclaims_dangling_org_repo_binding(monkeypatch):
    """存量组织升级：托管行归属的组织已不存在，属历史残留，应复用该行继续补齐。"""
    import src.domains.mgmt.org_provision as provision
    from src.domains.mgmt.user.db import add_managed_repo

    calls = _patch_successful_vcs(monkeypatch)
    org_id = _seed_team_org()
    add_managed_repo(REPO_KEY, "issue2090", "org-team", webhook_id=999,
                     org_id="org-gone-6639")
    with db_lock:
        c = db.cursor()
        c.execute("UPDATE managed_repos SET is_org_repo=1 WHERE repo_key=?", (REPO_KEY,))
        db.commit()

    result = provision.provision_org(org_id)

    assert result["provision_status"] == "ready", result
    assert calls == {"create": 1, "host": 1}
    with db_lock:
        c = db.cursor()
        rows = c.execute(
            "SELECT org_id, COALESCE(is_org_repo, 0), webhook_id FROM managed_repos "
            "WHERE repo_key=?", (REPO_KEY,)
        ).fetchall()
    assert len(rows) == 1
    assert rows[0][0] == org_id and rows[0][1] == 1 and rows[0][2] == 4242
    with db_lock:
        audit = db.cursor().execute(
            "SELECT COUNT(*) FROM audit_logs WHERE event_type='org_repo_bind_reclaim' "
            "AND detail LIKE '%org-gone-6639%'").fetchone()
    assert audit and audit[0] == 1, "归属回收必须落审计行（含前归属方）"


def test_upgrade_after_repo_deleted_does_not_report_already_bound(monkeypatch):
    """删除远端仓库后重试：残留托管行不得再把升级挡成 REPO_ALREADY_BOUND。"""
    import src.domains.mgmt.org_provision as provision
    from src.domains.mgmt.user.db import add_managed_repo

    org_id = _seed_team_org()
    add_managed_repo(REPO_KEY, "issue2090", "org-team", webhook_id=999,
                     org_id="org-gone-6639")
    with db_lock:
        c = db.cursor()
        c.execute("UPDATE managed_repos SET is_org_repo=1 WHERE repo_key=?", (REPO_KEY,))
        db.commit()

    calls = {"create": 0, "host": 0}
    _patch_failing_create(monkeypatch, calls)
    _patch_claim_probe(monkeypatch, {
        "exists": True, "full_name": "issue2090/org-team", "private": True,
        "description": "user owned repo",
    }, calls)
    _patch_claim_host(monkeypatch, calls)
    failed = provision.provision_org(org_id)
    assert failed["provision_status"] == "failed"
    assert "repository already exists" in failed["provision_error"]

    calls = _patch_successful_vcs(monkeypatch)
    retried = provision.provision_org(org_id)

    assert retried["provision_status"] == "ready", retried
    assert "REPO_ALREADY_BOUND" not in retried["provision_error"]
    assert calls == {"create": 1, "host": 1}


def test_upgrade_reports_real_occupying_org(monkeypatch):
    """仓库仍是其它活跃组织的组织仓库：给明确原因，且不动对方的绑定。"""
    import src.domains.mgmt.org_provision as provision
    from src.domains.mgmt.user.db import add_managed_repo
    from src.domains.mgmt.user.org_db import create_org, delete_org, get_org, update_org_provision_fields

    _patch_successful_vcs(monkeypatch)
    org_id = _seed_team_org()
    occupant = create_org(name="Occupant Team", slug="issue6639-occupant",
                          owner_id=663903, description="occupant")
    occupant_id = occupant["id"]
    try:
        update_org_provision_fields(occupant_id, org_repo_key=REPO_KEY)
        add_managed_repo(REPO_KEY, "issue2090", "org-team", webhook_id=4242,
                         org_id=occupant_id)
        with db_lock:
            c = db.cursor()
            c.execute("UPDATE managed_repos SET is_org_repo=1 WHERE repo_key=?", (REPO_KEY,))
            db.commit()

        result = provision.provision_org(org_id)

        assert result["provision_status"] == "failed"
        assert "REPO_ALREADY_BOUND" in result["provision_error"]
        assert "Occupant Team" in result["provision_error"]
        with db_lock:
            c = db.cursor()
            row = c.execute("SELECT org_id FROM managed_repos WHERE repo_key=?",
                            (REPO_KEY,)).fetchone()
        assert row[0] == occupant_id
    finally:
        with db_lock:
            c = db.cursor()
            c.execute("DELETE FROM managed_repos WHERE repo_key=?", (REPO_KEY,))
            db.commit()
        delete_org(occupant_id)


def test_upgrade_is_idempotent_and_keeps_members_and_linked_repos(monkeypatch):
    """重复升级幂等；成员、关联仓库与历史上下文零删除。"""
    import src.domains.mgmt.org_provision as provision
    from src.domains.mgmt.user.db import add_managed_repo
    from src.domains.mgmt.user.org_db import add_org_member, get_org

    calls = _patch_successful_vcs(monkeypatch)
    org_id = _seed_team_org()
    linked_key = "gitcode:issue2090/linked-repo"
    add_managed_repo(linked_key, "issue2090", "linked-repo", webhook_id=77, org_id=org_id)
    add_org_member(org_id, UID + 1, "member")
    add_managed_repo(REPO_KEY, "issue2090", "org-team", webhook_id=999,
                     org_id="org-gone-6639")
    with db_lock:
        c = db.cursor()
        c.execute("UPDATE managed_repos SET is_org_repo=1 WHERE repo_key=?", (REPO_KEY,))
        db.commit()

    try:
        first = provision.provision_org(org_id)
        assert first["provision_status"] == "ready", first
        second = provision.provision_org(org_id)
        assert second["provision_status"] == "ready", second
        assert calls == {"create": 1, "host": 1}

        with db_lock:
            c = db.cursor()
            member_rows = c.execute(
                "SELECT user_id FROM org_member WHERE org_id=?", (org_id,)
            ).fetchall()
            linked = c.execute(
                "SELECT org_id, is_org_repo FROM managed_repos WHERE repo_key=?",
                (linked_key,)
            ).fetchall()
            org_rows = c.execute(
                "SELECT COUNT(*) FROM managed_repos WHERE repo_key=?", (REPO_KEY,)
            ).fetchone()[0]
        assert str(UID + 1) in [str(r[0]) for r in member_rows]
        assert linked == [(org_id, 0)]
        assert org_rows == 1
        assert get_org(org_id)["provision_status"] == "ready"
    finally:
        with db_lock:
            c = db.cursor()
            c.execute("DELETE FROM managed_repos WHERE repo_key=?", (linked_key,))
            db.commit()
