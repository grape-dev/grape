"""灰度上线口径：业务面 shadow 只观察、auth 管理面始终按能力校验。

- 业务写闸门（check_repo_write_access）随 GRAPE_AUTHZ_MODE：shadow 放行并落流水，enforce 才 403。
- auth 管理面 /api/authz/* 保持 fail_closed；读写能力映射修正后：
  member 可读角色能力但不能授权；admin 可读可改；个人空间 owner 可设置。
- shadow 默认不再把写操作提升为 enforce。
"""

from __future__ import annotations

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

ORG = "org-rollout"
PERSONAL = "org-personal"


def _init_authz(tmp_path, monkeypatch):
    monkeypatch.setenv("GRAPE_AUTHZ_DB", str(tmp_path / "authz.sqlite"))
    from src.domains.authz import db as authz_db, membership_sync, service

    authz_db.reset()
    authz_db.init()
    service.seed_min()
    membership_sync.sync_owner(ORG, "u1")
    membership_sync.sync_member(ORG, "u2", "member")
    membership_sync.sync_member(ORG, "u3", "admin")
    membership_sync.sync_owner(PERSONAL, "u1")
    return authz_db


def test_business_write_gate_shadow_allows_and_logs_decision(tmp_path, monkeypatch):
    """shadow：只读成员写接口不拦，判定流水留痕（allow=0）；enforce 仍 403。"""
    authz_db = _init_authz(tmp_path, monkeypatch)
    monkeypatch.setenv("GRAPE_AUTHZ_MODE", "shadow")
    monkeypatch.setattr("src.domains.mgmt.repo_hosting.is_repo_hosted", lambda *a, **k: True)
    from src.api.deps import check_repo_write_access

    user = {"id": "u2", "auth_type": "jwt"}
    try:
        check_repo_write_access(user, "gitcode:acme/demo", "repo.settings.write")
        row = authz_db.conn().execute(
            "SELECT allow FROM grape_t_auth_decision_log"
            " WHERE capability='repo.settings.write' ORDER BY ts DESC LIMIT 1"
        ).fetchone()
        assert row is not None and row[0] == 0

        monkeypatch.setenv("GRAPE_AUTHZ_MODE", "enforce")
        with pytest.raises(HTTPException) as ei:
            check_repo_write_access(user, "gitcode:acme/demo", "repo.settings.write")
        assert ei.value.status_code == 403
        assert ei.value.detail["error_code"] == "PERMISSION_DENIED"
    finally:
        authz_db.reset()


def test_business_write_gate_rejects_unhosted_in_shadow(tmp_path, monkeypatch):
    authz_db = _init_authz(tmp_path, monkeypatch)
    monkeypatch.setenv("GRAPE_AUTHZ_MODE", "shadow")
    monkeypatch.setattr("src.domains.mgmt.repo_hosting.is_repo_hosted", lambda *a, **k: False)
    from src.api.deps import check_repo_write_access

    user = {"id": "u2", "auth_type": "jwt"}
    try:
        with pytest.raises(HTTPException) as ei:
            check_repo_write_access(user, "gitcode:acme/demo", "repo.settings.write")
        assert ei.value.status_code == 403
        assert ei.value.detail["code"] == "unhosted"
    finally:
        authz_db.reset()


def test_authz_admin_read_and_write_capability_mapping(tmp_path, monkeypatch):
    """auth 管理面：member 可读角色能力但写 403；admin 可读可改；个人 owner 可设置。"""
    authz_db = _init_authz(tmp_path, monkeypatch)
    from src.api import authz_config
    from src.api.deps import get_current_user_or_api_key

    holder = {"user": {"id": "u2", "auth_type": "jwt"}}
    app = FastAPI()
    app.include_router(authz_config.router)
    app.dependency_overrides[get_current_user_or_api_key] = lambda: holder["user"]
    try:
        with TestClient(app) as client:
            # member：读角色能力（org.member.read）200；写角色/授权 403
            caps = client.get("/api/authz/roles/org-member/capabilities", params={"org_id": ORG})
            assert caps.status_code == 200
            put = client.put("/api/authz/roles/r1", json={"code": "r1", "org_id": ORG})
            assert put.status_code == 403
            assert put.json()["detail"]["error_code"] == "PERMISSION_DENIED"
            grant = client.post("/api/authz/bindings", json={
                "op": "grant", "subject": "grape:u2", "bundle": "org-owner",
                "scope": f"org:{ORG}", "org_id": ORG,
            })
            assert grant.status_code == 403

            # admin：读角色能力 200（补 org.member.read 后不再 403）
            holder["user"] = {"id": "u3", "auth_type": "jwt"}
            admin_caps = client.get("/api/authz/roles/org-admin/capabilities", params={"org_id": ORG})
            assert admin_caps.status_code == 200
            admin_put = client.put("/api/authz/roles/r1", json={"code": "r1", "org_id": ORG})
            assert admin_put.status_code == 200

            # 个人空间 owner：同样可读可设
            holder["user"] = {"id": "u1", "auth_type": "jwt"}
            personal_caps = client.get("/api/authz/roles/org-owner/capabilities",
                                       params={"org_id": PERSONAL})
            assert personal_caps.status_code == 200
            personal_put = client.put("/api/authz/roles/r2", json={"code": "r2", "org_id": PERSONAL})
            assert personal_put.status_code == 200
    finally:
        authz_db.reset()


def test_shadow_default_does_not_promote_writes(monkeypatch):
    """strict-write 默认空：shadow 纯观察；显式配置才提升写拦截。"""
    from src.api.authz_global import _is_strict_write, _strict_write_modules

    monkeypatch.delenv("GRAPE_AUTHZ_FAIL_CLOSED_WRITES", raising=False)
    assert _strict_write_modules() == set()
    assert _is_strict_write("repo.issue.create", "POST") is False

    monkeypatch.setenv("GRAPE_AUTHZ_FAIL_CLOSED_WRITES", "repo.issue")
    assert _is_strict_write("repo.issue.create", "POST") is True
    assert _is_strict_write("repo.issue.read", "GET") is False
