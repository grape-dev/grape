"""Issue #5261: change-password 当前密码不匹配返回结构化 error_code=PASSWORD_INVALID。

背景：浏览器密码管理器把「保存的旧密码」代填进改密弹窗的当前密码框，前端只拿到裸
message「当前密码错误」，无法把它与「用户真填错」区分，也就给不出「清空重填」的引导。

约定（纯增量、向后兼容）：
  · 当前密码校验失败 → 400 + `{"code": 400, "error_code": "PASSWORD_INVALID", "message": ...}`
    （状态码与 message 不变，对齐 email_change.py 同语义码）；
  · 其它失败分支（新密码同值 / 弱密码）不带该码——语义不同，前端不得误映射；
  · 成功路径不受影响（仍签发新 token）。
"""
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
    """只挂 grape_auth 路由 + 打桩账号读写，登录态用依赖覆盖。"""
    monkeypatch.setattr(route, "get_grape_account_by_id", lambda uid: dict(_ACCOUNT, id=uid))
    # 只认 "correct" 为当前密码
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
    # 新增字段：前端据此给「清空重填」引导（浏览器代填旧密码是主因）
    assert detail["error_code"] == "PASSWORD_INVALID"
    # 状态码之外的既有契约不变（旧前端/其它消费者按 message 展示仍成立）
    assert detail["code"] == 400
    assert detail["message"] == "当前密码错误"


def test_missing_account_also_reports_password_invalid(client, monkeypatch):
    """账号读不到与密码不匹配同分支（保持既有行为），仍带同一个码、同一状态码。"""
    monkeypatch.setattr(route, "get_grape_account_by_id", lambda uid: None)
    r = client.post("/api/auth/change-password",
                    json={"current_password": "correct", "new_password": "BrandNew123"})
    assert r.status_code == 400
    assert r.json()["detail"]["error_code"] == "PASSWORD_INVALID"


def test_same_password_branch_has_no_password_invalid_code(client):
    """新密码与当前密码相同 → 仍是 400，但不得带 PASSWORD_INVALID（语义不同）。"""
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