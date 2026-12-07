"""admin 权限总览 · join / 过滤 / 失败语义 / platform 判定点。"""

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.api import authz_admin, authz_bff, authz_pep
from src.api.authz_pep import AuthzUnavailable
from src.api.deps import require_admin

SUBJECTS = [
    {"external_ref": "grape:u1", "kind": "human", "status": "active"},
    {"external_ref": "service:ci", "kind": "service", "status": "active"},
]
BINDINGS = [
    {"subject_ref": "grape:u1", "bundle_code": "org-owner",
     "scope_ref": "org:acme", "status": "active", "valid_until": None},
    {"subject_ref": "service:ci", "bundle_code": "repo-writer",
     "scope_ref": "org:acme/repo:A", "status": "active", "valid_until": None},
    {"subject_ref": "grape:u2", "bundle_code": "org-member",
     "scope_ref": "org:other", "status": "active", "valid_until": None},
]
ROLES = [
    {"code": "org-owner", "name_zh": "组织所有者"},
    {"code": "repo-writer", "name_zh": "开发者（可推送代码）"},
]


def _app():
    app = FastAPI()
    app.include_router(authz_admin.router)
    app.dependency_overrides[require_admin] = lambda: {"id": 1, "username": "admin"}
    return app


@pytest.fixture()
def stub(monkeypatch):
    monkeypatch.setenv("GRAPE_AUTHZ_MODE", "off")
    monkeypatch.setattr(authz_bff, "list_subjects", lambda: SUBJECTS)
    monkeypatch.setattr(authz_bff, "list_bindings", lambda: BINDINGS)
    monkeypatch.setattr(authz_bff, "list_roles", lambda org_id="": ROLES)
    monkeypatch.setattr(authz_bff, "list_capabilities", lambda domain="": [{"code": "x.y.z"}] * 3)


def test_overview_joins_with_chinese_bundle_names(stub):
    res = TestClient(_app()).get("/api/admin/authz/overview")
    assert res.status_code == 200
    body = res.json()
    assert body["total"] == 2
    u1 = next(x for x in body["items"] if x["subject"] == "grape:u1")
    assert u1["grants"][0]["bundle_name_zh"] == "组织所有者"
    ci = next(x for x in body["items"] if x["kind"] == "service")
    assert ci["grants"][0]["scope"] == "org:acme/repo:A"


def test_overview_filters_org_kind_and_query(stub):
    client = TestClient(_app())
    org = client.get("/api/admin/authz/overview?org=acme").json()
    assert {x["subject"] for x in org["items"]} == {"grape:u1", "service:ci"}
    only_service = client.get("/api/admin/authz/overview?kind=service").json()
    assert [x["subject"] for x in only_service["items"]] == ["service:ci"]
    q = client.get("/api/admin/authz/overview?q=org-owner").json()
    assert [x["subject"] for x in q["items"]] == ["grape:u1"]


def test_invalid_kind_is_400(stub):
    res = TestClient(_app()).get("/api/admin/authz/overview?kind=robot")
    assert res.status_code == 400
    assert res.json()["error_code"] == "INVALID_KIND"


def test_authz_unavailable_is_503(stub, monkeypatch):
    def boom():
        raise AuthzUnavailable("connection refused")

    monkeypatch.setattr(authz_bff, "list_subjects", boom)
    res = TestClient(_app()).get("/api/admin/authz/overview")
    assert res.status_code == 503
    assert res.json()["error_code"] == "AUTHZ_UNAVAILABLE"


def test_enforce_without_platform_audit_is_403(stub, monkeypatch):
    monkeypatch.setenv("GRAPE_AUTHZ_MODE", "enforce")
    monkeypatch.setattr(authz_pep, "authorize",
                        lambda **kw: (False, {"reason": "NOT_MEMBER"}))
    res = TestClient(_app()).get("/api/admin/authz/overview")
    assert res.status_code == 403
    assert res.json()["detail"]["reason"] == "NOT_MEMBER"
    assert res.json()["detail"]["capability"] == "platform.audit.read"