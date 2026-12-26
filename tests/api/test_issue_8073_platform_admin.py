from __future__ import annotations

import os

import pytest
from fastapi import HTTPException

os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(
    os.path.dirname(__file__), "..", "..", "data", "test_sessions.db"))

from src.kernel.session_manager import db, db_lock

MARK = "t8073"


@pytest.fixture
def admin_account():
    username = f"{MARK}_platform_admin"
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM admin_accounts WHERE username=?", (username,))
        c.execute(
            "INSERT INTO admin_accounts (username, password_hash, is_super) VALUES (?,?,1)",
            (username, "x"))
        db.commit()
    yield username
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM admin_accounts WHERE username=?", (username,))
        db.commit()


def test_shared_platform_admin_recognizes_admin_account(admin_account):
    from src.domains.mgmt.auth.platform_admin import is_platform_admin_user

    assert is_platform_admin_user({"username": admin_account}) is True
    assert is_platform_admin_user({"username": f"{MARK}_ordinary"}) is False
    assert is_platform_admin_user({}) is False


def test_shared_platform_admin_recognizes_dependency_flags():
    from src.domains.mgmt.auth.platform_admin import is_platform_admin_user

    assert is_platform_admin_user({"token_type": "admin"}) is True
    assert is_platform_admin_user({"is_platform_admin": True}) is True
    assert is_platform_admin_user({"is_admin": 1}) is True


def _create_grape_user(username):
    from src.domains.mgmt.auth.grape_account_db import (
        create_grape_account,
        get_grape_account_by_username,
    )
    return get_grape_account_by_username(username) or create_grape_account(
        username, f"{username}@example.com", "Test123456")


def _jwt_headers(user):
    from src.kernel.auth_sdk.jwt_utils import create_access_token
    return {"Authorization": f"Bearer {create_access_token(user['id'], user['username'], user.get('token_version', 0) or 0)}"}


def test_admin_sandbox_route_accepts_platform_admin_account(admin_account):
    from fastapi.testclient import TestClient
    from src.api.grape_server import app

    admin_user = _create_grape_user(admin_account)
    ordinary_user = _create_grape_user(f"{MARK}_route_ordinary")
    client = TestClient(app)
    r = client.get("/admin/sandbox/whitelist", headers=_jwt_headers(admin_user))
    assert r.status_code == 200, r.text
    ordinary = client.get("/admin/sandbox/whitelist", headers=_jwt_headers(ordinary_user))
    assert ordinary.status_code == 403, ordinary.text
    assert ordinary.json().get("detail") == {"code": 403, "message": "admin only"}


def test_sandbox_admin_requires_platform_admin(admin_account):
    from src.domains.mgmt.routes.sandbox_admin import _require_admin

    assert _require_admin({"username": admin_account}) is None
    assert _require_admin({"token_type": "admin"}) is None
    with pytest.raises(HTTPException) as exc:
        _require_admin({"username": f"{MARK}_ordinary"})
    assert exc.value.status_code == 403
    assert exc.value.detail == {"code": 403, "message": "admin only"}
    with pytest.raises(HTTPException) as exc:
        _require_admin({})
    assert exc.value.status_code == 403


def test_runtime_engine_sandbox_config_platform_admin(admin_account):
    from src.domains.runtime.routes.runtime import (
        _is_platform_admin_user,
        get_engine_sandbox_config,
    )

    assert _is_platform_admin_user({"username": admin_account}) is True
    assert _is_platform_admin_user({"token_type": "admin"}) is True
    assert _is_platform_admin_user({"username": f"{MARK}_ordinary"}) is False

    result = get_engine_sandbox_config({"username": admin_account})
    assert isinstance(result, dict)
    assert "global_sandbox_on" in result and "engines" in result

    with pytest.raises(HTTPException) as exc:
        get_engine_sandbox_config({"username": f"{MARK}_ordinary"})
    assert exc.value.status_code == 403
    assert exc.value.detail.get("error_code") == "ADMIN_ONLY"
    with pytest.raises(HTTPException) as exc:
        get_engine_sandbox_config({})
    assert exc.value.status_code == 403