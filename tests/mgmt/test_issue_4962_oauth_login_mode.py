"""Issue #4962：/auth/login/{p} 的「显式登录 vs 自动绑定」判定回归。

背景（开发期实测）：登录页点 OAuth 时若浏览器里仍留着有效 JWT，后端会把它当「绑定」
（state 里带 binding_user_id → 回调走 bind → 回 ?bind_success=），用户表现为「点登录进不去」。
修复方式：登录入口显式传 mode=login；后端仅在该模式下跳过「有效 JWT → 绑定」的自动转换。

本测试锁定三条边界（都不依赖真实 OAuth）：
1. 无 JWT（首次登录）→ 登录流程，不带 binding_user_id；
2. 有效 JWT + mode=login → 登录流程（显式意图优先，不再被当绑定）；
3. 有效 JWT、无 mode（老调用方/兼容路径）→ 保持原有绑定转换；
4. 失效 JWT（验签失败/版本不匹配）→ 登录流程，永不转绑定。
"""
import importlib
import os
import sys

import pytest

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_sessions.db"))

from starlette.requests import Request

UID = "2ec8bad0-8ea1-4f71-9416-e508dc36f97e"


def _request(token: str = "") -> Request:
    headers = []
    if token:
        headers.append((b"authorization", b"Bearer " + token.encode()))
    headers.append((b"host", b"testserver"))
    scope = {
        "type": "http", "method": "GET", "path": "/api/auth/login/gitcode",
        "headers": headers, "query_string": b"", "scheme": "http",
        "server": ("testserver", 80), "client": ("127.0.0.1", 12345),
        "root_path": "",
    }
    return Request(scope)


@pytest.fixture()
def captured(monkeypatch):
    """把渠道策略与配置桩掉，只观察落到 state 里的字段。"""
    import src.domains.mgmt.routes.grape_auth as ga
    from src.domains.mgmt.auth import providers as prov_mod
    from src.kernel.auth_sdk import channel_strategy as cs_mod

    seen = {}

    class _Eng:
        needs_oauth_client = True

        def initiate_auth(self, state, redirect_uri, cfg, extra_state=None):
            seen.update(extra_state or {})
            return {"redirect_url": "https://example.invalid/oauth?state=" + state}

    monkeypatch.setattr(cs_mod, "build_channel_strategy", lambda provider: _Eng())
    monkeypatch.setattr(prov_mod, "get_provider", lambda p: {"name": "GitCode", "type": "oauth2"})
    monkeypatch.setattr(prov_mod, "is_channel_enabled", lambda p: True)
    monkeypatch.setattr(prov_mod, "get_redirect_uri", lambda request, p: "https://x/cb")
    monkeypatch.setattr(prov_mod, "_get_client_id", lambda p: "cid")

    class _Throttle:
        OAUTH_LOGIN_LIMIT, OAUTH_LOGIN_WINDOW = 999, 60

        @staticmethod
        def check_oauth_rate_limit(*a, **kw):
            return True

    monkeypatch.setattr(ga, "login_throttle", _Throttle())
    monkeypatch.setattr(ga.OAuthStateStore, "add", lambda resp, request, nonce: None)
    return seen


def _patch_jwt(monkeypatch, payload):
    from src.kernel.auth_sdk import jwt_utils
    monkeypatch.setattr(jwt_utils, "verify_access_token", lambda token: payload)


def _patch_status(monkeypatch, ver, status):
    import src.api.deps as deps
    monkeypatch.setattr(deps, "get_user_status_cached", lambda uid: (ver, status, None))


def test_first_login_without_jwt_is_login_flow(captured, monkeypatch):
    import src.domains.mgmt.routes.grape_auth as ga
    ga.oauth_login("gitcode", request=_request(""))
    assert "login_flow" in captured, captured
    assert "binding_user_id" not in captured, f"无 JWT 不得转绑定: {captured}"
    assert captured.get("session_nonce"), "登录流程必须带 nonce（login CSRF 防护）"


def test_valid_jwt_with_mode_login_stays_login(captured, monkeypatch):
    import src.domains.mgmt.routes.grape_auth as ga
    _patch_jwt(monkeypatch, {"sub": UID, "ver": 28})
    _patch_status(monkeypatch, 28, 1)
    ga.oauth_login("gitcode", request=_request("fake.jwt"), mode="login")
    assert "binding_user_id" not in captured, f"显式 mode=login 不得转绑定: {captured}"
    assert captured.get("login_flow") is True


def test_valid_jwt_without_mode_keeps_legacy_bind(captured, monkeypatch):
    """老调用方（不带 mode）行为不变：有效 JWT → 绑定。"""
    import src.domains.mgmt.routes.grape_auth as ga
    _patch_jwt(monkeypatch, {"sub": UID, "ver": 28})
    _patch_status(monkeypatch, 28, 1)
    ga.oauth_login("gitcode", request=_request("fake.jwt"))
    assert captured.get("binding_user_id") == UID, f"兼容路径应保持绑定转换: {captured}"


def test_stale_or_invalid_jwt_never_binds(captured, monkeypatch):
    import src.domains.mgmt.routes.grape_auth as ga
    # ① 验签失败
    _patch_jwt(monkeypatch, None)
    ga.oauth_login("gitcode", request=_request("expired.jwt"))
    assert "binding_user_id" not in captured, f"验签失败不得转绑定: {captured}"
    captured.clear()
    # ② 验签通过但 token_version 陈旧
    _patch_jwt(monkeypatch, {"sub": UID, "ver": 3})
    _patch_status(monkeypatch, 28, 1)
    ga.oauth_login("gitcode", request=_request("old.jwt"))
    assert "binding_user_id" not in captured, f"版本不匹配不得转绑定: {captured}"
    captured.clear()
    # ③ 账号非 active
    _patch_jwt(monkeypatch, {"sub": UID, "ver": 28})
    _patch_status(monkeypatch, 28, 4)
    ga.oauth_login("gitcode", request=_request("frozen.jwt"))
    assert "binding_user_id" not in captured, f"账号非 active 不得转绑定: {captured}"