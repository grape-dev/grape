from __future__ import annotations

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.domains.mgmt.routes import grape_auth as route

_ACCOUNT = {
    "id": "u-7",
    "username": "alice",
    "email": "alice@example.com",
    "password_hash": "hashed",
    "status": 1,
}


@pytest.fixture()
def client(monkeypatch):
    monkeypatch.setattr(route, "get_grape_account_by_id", lambda uid: dict(_ACCOUNT, id=uid))
    monkeypatch.setattr(route.auth_password, "verify_password",
                        lambda plain, hashed: plain == "correct")
    monkeypatch.setattr(route.auth_password, "check_password_strength",
                        lambda pwd, username, email: "" if len(pwd) >= 8 else "密码太弱")
    monkeypatch.setattr(route, "update_password", lambda uid, pwd: None)
    monkeypatch.setattr(route, "increment_token_version", lambda uid: 2)
    monkeypatch.setattr(route, "invalidate_user_cache", lambda uid: None)
    monkeypatch.setattr(route, "get_token_version", lambda uid: 2)
    monkeypatch.setattr(route, "auth_audit", type("_Audit", (), {"log_audit": staticmethod(lambda *a, **k: None)}))
    monkeypatch.setattr(route, "_issue_jwt", lambda *a, **k: ("access-token", "refresh-token"))

    app = FastAPI()
    app.include_router(route.router)
    app.dependency_overrides[route.require_jwt_only] = lambda: {"id": _ACCOUNT["id"], "username": "alice"}
    return TestClient(app, raise_server_exceptions=False)


def test_wrong_current_password_carries_password_invalid_code(client):
    r = client.post("/api/auth/change-password",
                    json={"current_password": "stale-old-password", "new_password": "BrandNew123"})
    assert r.status_code == 400
    detail = r.json()["detail"]
    assert detail["error_code"] == "PASSWORD_INVALID"
    assert detail["code"] == 400
    assert detail["message"] == "当前密码错误"


def test_missing_account_also_reports_password_invalid(client, monkeypatch):
    monkeypatch.setattr(route, "get_grape_account_by_id", lambda uid: None)
    r = client.post("/api/auth/change-password",
                    json={"current_password": "correct", "new_password": "BrandNew123"})
    assert r.status_code == 400
    assert r.json()["detail"]["error_code"] == "PASSWORD_INVALID"


def test_same_password_branch_has_no_password_invalid_code(client):
    r = client.post("/api/auth/change-password",
                    json={"current_password": "correct", "new_password": "correct"})
    assert r.status_code == 400
    detail = r.json()["detail"]
    assert "error_code" not in detail
    assert detail["message"] == "新密码不可与当前密码相同"


def test_weak_password_branch_has_no_password_invalid_code(client):
    r = client.post("/api/auth/change-password",
                    json={"current_password": "correct", "new_password": "short"})
    assert r.status_code == 400
    detail = r.json()["detail"]
    assert "error_code" not in detail
    assert detail["message"] == "密码太弱"


def test_success_path_still_issues_token(client):
    r = client.post("/api/auth/change-password",
                    json={"current_password": "correct", "new_password": "BrandNew123"})
    assert r.status_code == 200
    assert r.json()["token"] == "access-token"
