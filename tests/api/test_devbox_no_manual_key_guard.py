"""[P1-7] DevBox 个人/仓库凭据禁止手填 API Key（只能 AK/SK 换发）。

不变式：
- scope=user/personal/repo + platform=devbox + 非空 platform_api_key，且 Provider
  没有 relay_key_id 换发档案 → 400，且在写任何 credential/Provider 之前拒绝；
- 自动换发路径（devbox.py 带 relay_key_id 档案）不受影响；
- global 由管理员配置 key → 允许；
- Cube 等其它平台手填 key → 仍允许（回归）；
- 自动 DevBox Provider（extra_config 含 relay_key_id）用 PUT 覆盖 api_key → 400，
  DB 中 api_key_enc / relay 档案保持不变。
"""
import base64 as _b64
import json
import os
import uuid

# 测试用合成密钥（32 bytes，非真实 secret；同 tests/mgmt/test_devbox_credential_route.py）
os.environ.setdefault("GRAPE_DB_ENCRYPTION_KEY",
                      _b64.urlsafe_b64encode(bytes(range(32))).decode())

import pytest
from fastapi import HTTPException


@pytest.fixture()
def devbox_enabled():
    """与 test_devbox_credential_platform_fields 同款保险网：清空显式下架环境变量，
    reload registry，用例后还原。"""
    from src.domains.runtime.agents.sandbox import backends as _b
    orig = os.environ.get("GRAPESANDBOX_DISABLED_PLATFORMS")
    os.environ["GRAPESANDBOX_DISABLED_PLATFORMS"] = ""
    _b.reload_registries()
    yield
    if orig is None:
        os.environ.pop("GRAPESANDBOX_DISABLED_PLATFORMS", None)
    else:
        os.environ["GRAPESANDBOX_DISABLED_PLATFORMS"] = orig
    _b.reload_registries()


def _user():
    return {"id": 9971, "username": f"p17-manual-{uuid.uuid4().hex[:6]}", "role": "user"}


def _admin():
    return {"id": 9972, "username": f"p17-admin-{uuid.uuid4().hex[:6]}",
            "role": "admin", "token_type": "admin"}


def _body(name, **kw):
    from src.domains.mgmt.routes.settings import RuntimeCredBody
    base = {"name": name, "scope": "user", "cred_type": "sandbox", "platform": "devbox"}
    base.update(kw)
    return RuntimeCredBody(**base)


def _credential_count(name):
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        c.execute("SELECT COUNT(*) FROM runtime_credentials WHERE name=?", (name,))
        return int(c.fetchone()[0] or 0)


def _provider_count(endpoint):
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        c.execute("SELECT COUNT(*) FROM grape_t_sandbox_provider_config WHERE endpoint=?",
                  (endpoint,))
        return int(c.fetchone()[0] or 0)


def _provider_row(cred_id):
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        c.execute("SELECT id, api_key_enc, extra_config, platform "
                  "FROM grape_t_sandbox_provider_config WHERE runtime_credential_id=?",
                  (cred_id,))
        return c.fetchone()


def _cleanup(cred_id, name=""):
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        c.execute("SELECT id FROM grape_t_sandbox_provider_config "
                  "WHERE runtime_credential_id=?", (cred_id,))
        pids = [r[0] for r in (c.fetchall() or [])]
        for pid in pids:
            c.execute("DELETE FROM grape_t_sandbox_provider_workers WHERE provider_id=?", (pid,))
            c.execute("DELETE FROM grape_t_sandbox_provider_config WHERE id=?", (pid,))
        c.execute("DELETE FROM runtime_credentials WHERE id=?", (cred_id,))
        if name:
            c.execute("DELETE FROM runtime_credentials WHERE name=?", (name,))
        db.commit()


@pytest.mark.parametrize("scope", ["user", "personal", "repo"])
def test_personal_repo_manual_key_rejected_before_write(scope, devbox_enabled):
    """user/personal/repo 手填 key → 400 且不落凭据/Provider。"""
    from src.domains.mgmt.routes.settings import create_runtime_credential
    name = f"p17-manual-{scope}-{uuid.uuid4().hex[:6]}"
    endpoint = f"https://p17-{uuid.uuid4().hex[:8]}.devbox.example.com"
    with pytest.raises(HTTPException) as ei:
        create_runtime_credential(
            _body(name, scope=scope, repo_key="owner/repo",
                  platform_endpoint=endpoint, platform_api_key="sk-hand-filled"),
            user=_user())
    assert ei.value.status_code == 400
    detail = ei.value.detail
    assert detail.get("error_code") == "DEVBOX_MANUAL_KEY_FORBIDDEN"
    assert "AK/SK" in detail.get("message", "")
    assert "不支持手填 API Key" in detail.get("message", "")
    assert _credential_count(name) == 0, "rejection must happen before credential insert"
    assert _provider_count(endpoint) == 0, "rejection must happen before provider insert"


def test_auto_exchange_archive_still_allowed(devbox_enabled):
    """devbox.py 自动换发路径（带 relay_key_id 档案）不受 400 影响。"""
    from src.domains.mgmt.routes.settings import create_runtime_credential
    user = _user()
    name = f"p17-auto-{uuid.uuid4().hex[:6]}"
    endpoint = "https://devbox.example.com"
    resp = create_runtime_credential(
        _body(name, platform_endpoint=endpoint,
              platform_api_key="rk-issued-live-key",
              platform_extra_config={"relay_key_id": "rk-p17", "relay_key_name": name}),
        user=user)
    try:
        assert str(resp.get("token") or "").startswith("rta_")
        row = _provider_row(resp["id"])
        assert row is not None and row[3] == "devbox"
        extra = json.loads(row[2] or "{}")
        assert extra.get("relay_key_id") == "rk-p17"
        assert str(row[1] or ""), "relay-issued key must still be encrypted into provider"
    finally:
        _cleanup(resp["id"], name)


def test_global_provider_manual_key_by_admin_allowed(devbox_enabled):
    """global 由 admin 配置 key → 允许（不在 personal/repo 守卫范围）。"""
    from src.domains.mgmt.routes.settings import create_runtime_credential
    admin = _admin()
    name = f"p17-global-{uuid.uuid4().hex[:6]}"
    endpoint = "https://devbox-global.example.com"
    resp = create_runtime_credential(
        _body(name, scope="global", platform_endpoint=endpoint,
              platform_api_key="sk-admin-configured"),
        user=admin)
    try:
        assert resp.get("scope") == "global"
        row = _provider_row(resp["id"])
        assert row is not None and row[3] == "devbox"
        assert str(row[1] or ""), "admin global key must be encrypted into provider"
        assert "relay_key_id" not in json.loads(row[2] or "{}")
    finally:
        _cleanup(resp["id"], name)


def test_cube_manual_key_still_allowed(devbox_enabled):
    """Cube 手填 key 回归：不能把 DevBox 规则泛化到其它平台。"""
    from src.domains.mgmt.routes.settings import create_runtime_credential
    name = f"p17-cube-{uuid.uuid4().hex[:6]}"
    endpoint = "https://cube.example.com"
    resp = create_runtime_credential(
        _body(name, platform="cubesandbox", platform_endpoint=endpoint,
              platform_api_key="sk-cube-hand-filled"),
        user=_user())
    try:
        row = _provider_row(resp["id"])
        assert row is not None and row[3] == "cubesandbox"
        assert str(row[1] or ""), "cube manual key must still be encrypted"
    finally:
        _cleanup(resp["id"], name)


def test_auto_devbox_provider_rejects_api_key_override(devbox_enabled):
    """extra_config 含 relay_key_id 的 Provider：PUT api_key → 400，档案/密钥不变。"""
    from src.domains.mgmt.routes.settings import (
        create_runtime_credential, update_sandbox_provider)
    user = _user()
    name = f"p17-immutable-{uuid.uuid4().hex[:6]}"
    endpoint = "https://devbox-immutable.example.com"
    resp = create_runtime_credential(
        _body(name, platform_endpoint=endpoint,
              platform_api_key="rk-original-key",
              platform_extra_config={"relay_key_id": "rk-keep", "relay_key_name": name}),
        user=user)
    try:
        before = _provider_row(resp["id"])
        assert before is not None
        with pytest.raises(HTTPException) as ei:
            update_sandbox_provider(
                str(before[0]),
                {"endpoint": endpoint, "api_key": "sk-hijack",
                 "extra_config": {"relay_key_id": "rk-keep", "relay_key_name": name},
                 "max_sandboxes": 10},
                user=user)
        assert ei.value.status_code == 400
        detail = ei.value.detail
        assert detail.get("error_code") == "DEVBOX_RELAY_KEY_IMMUTABLE"
        assert "不支持手工覆盖" in detail.get("message", "")
        after = _provider_row(resp["id"])
        assert after[1] == before[1], "api_key_enc must not be overwritten"
        assert json.loads(after[2] or "{}").get("relay_key_id") == "rk-keep"

        # 表单留空（api_key=""）不得清空自动换发密钥：保留原值。
        out = update_sandbox_provider(
            str(before[0]),
            {"endpoint": endpoint, "api_key": "",
             "extra_config": {"relay_key_id": "rk-keep", "relay_key_name": name},
             "max_sandboxes": 10},
            user=user)
        assert out.get("message")
        untouched = _provider_row(resp["id"])
        assert untouched[1] == before[1], "blank api_key must keep relay-issued key"
    finally:
        _cleanup(resp["id"], name)