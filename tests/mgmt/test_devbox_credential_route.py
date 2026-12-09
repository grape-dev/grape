"""[POST /api/devbox/credentials 路由行为级看护] 原子回归「行为级覆盖门
BLOCK 2」指认：该新写端点此前只有直调 create_runtime_credential 的函数级用例，
无任何路由级（TestClient POST）原子引用。本套件从 HTTP 面驱动全链——

覆盖（回归锚点按 devbox.py 实现序）：
- 200 正常链：relay 签发 Key → 探活 → 落凭据 → Provider extra_config 存
  relay_key_id 档案 → install 队列不可用时凭据照常交付。
- 409 每用户限一枚：先查后签，零外部调用（_relay_request 不得被触达）。
- 400 探活 401/403 回滚：relay Key 必须被回收（_relay_delete_key 恰一次），
  凭据不落地（防配额泄漏）。
- 502 签发响应缺 api_key：不落凭据、无回滚可做（key_id 缺失）。
- 404 relay 未配置门（_relay_base 抛 404）。
"""
import uuid

import pytest
from fastapi.testclient import TestClient

from src.api.grape_server import app as _mgmt_app
from src.kernel.auth_sdk.jwt_utils import create_access_token
from src.kernel.session_manager import db, db_lock

client = TestClient(_mgmt_app)


@pytest.fixture(autouse=True)
def _devbox_route_env(monkeypatch):
    """relay/AK-SK/探活全部 mock 成本地可判定桩；install 队列置不可用
    （凭据保留语义），避开与机器池状态耦合。"""
    from src.domains.mgmt.routes import devbox as dv
    monkeypatch.setattr(dv, "_relay_base", lambda: "https://relay.example.com")
    monkeypatch.setattr(dv, "_get_ak_sk", lambda user: ("AKTEST", "SKTEST"))
    monkeypatch.setattr(dv, "_existing_auto_credential", lambda owner: False)
    monkeypatch.setattr(dv, "_relay_delete_key", lambda ak, sk, key_id: True)
    from src.domains.mgmt.routes import install as _ir
    monkeypatch.setattr(_ir, "install_pool_available", lambda: False)
    yield


def _jwt(user):
    return {"Authorization": f"Bearer {create_access_token(user['id'], user['username'], 0)}"}


def _make_user():
    from src.domains.mgmt.auth import grape_account_db
    return grape_account_db.create_grape_account(
        f"dbxroute_{uuid.uuid4().hex[:8]}", email=None, password="pw")


def _body(name):
    return {"name": name, "scope": "user"}


def _cleanup(cred_id, name):
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM grape_t_sandbox_provider_config WHERE runtime_credential_id=?", (cred_id,))
        c.execute("DELETE FROM runtime_credentials WHERE name=?", (name,))
        db.commit()


def _provider_extra(cred_id):
    with db_lock:
        c = db.cursor()
        c.execute("SELECT extra_config FROM grape_t_sandbox_provider_config "
                  "WHERE runtime_credential_id=?", (cred_id,))
        row = c.fetchone()
    import json as _json
    raw = row[0] if row else None
    return (_json.loads(raw) if isinstance(raw, str) else (raw or {})) if row else None


def test_post_mints_and_archives_relay_key(monkeypatch):
    """200 全链：凭据生成、relay_key_id 档案进 Provider extra_config、
    install 不可用时 queued=False 且凭据照常交付。"""
    from src.domains.mgmt.routes import devbox as dv
    monkeypatch.setattr(dv, "_relay_request",
                        lambda m, p, ak, sk, body=None: {"api_key": "dbx-key-1", "id": "rk-1"})
    from src.domains.runtime.agents.sandbox.backends import devbox as _dbx_backend
    monkeypatch.setattr(_dbx_backend, "DevBoxAdapter", lambda: _Adapter([{"name": "t1"}]))
    user = _make_user()
    name = f"dbx-route-{uuid.uuid4().hex[:6]}"
    resp = client.post("/api/devbox/credentials", json=_body(name), headers=_jwt(user))
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert str(data["token"]).startswith("rta_")
    assert data["relay_key_name"].startswith("grape-devbox-")
    assert data["templates_detected"] == 1
    assert data["install"]["queued"] is False
    extra = _provider_extra(data["id"])
    assert extra and extra.get("relay_key_id") == "rk-1"
    _cleanup(data["id"], name)


def test_post_409_duplicate_gate_zero_external_calls(monkeypatch):
    """409 先查后签：已存在自动凭据时零 relay 外呼（防配额消耗）。"""
    from src.domains.mgmt.routes import devbox as dv
    monkeypatch.setattr(dv, "_existing_auto_credential", lambda owner: True)
    calls = []
    monkeypatch.setattr(dv, "_relay_request",
                        lambda *a, **k: calls.append(a) or {})
    user = _make_user()
    resp = client.post("/api/devbox/credentials", json=_body("dup"), headers=_jwt(user))
    assert resp.status_code == 409
    assert calls == []


def test_post_rollback_deletes_relay_key_on_probe_401(monkeypatch):
    """探活 401 → 400（未开通语义）且 relay Key 被回收恰一次、凭据不落地。"""
    from src.domains.mgmt.routes import devbox as dv
    monkeypatch.setattr(dv, "_relay_request",
                        lambda m, p, ak, sk, body=None: {"api_key": "dbx-key-2", "id": "rk-2"})
    from src.domains.runtime.agents.sandbox.backends import devbox as _dbx_backend
    monkeypatch.setattr(_dbx_backend, "DevBoxAdapter", lambda: _Adapter([{"name": "t"}], raise_on="401 Unauthorized"))
    deleted = []
    monkeypatch.setattr(dv, "_relay_delete_key",
                        lambda ak, sk, key_id: deleted.append(key_id) or True)
    user = _make_user()
    name = f"dbx-rb-{uuid.uuid4().hex[:6]}"
    resp = client.post("/api/devbox/credentials", json=_body(name), headers=_jwt(user))
    assert resp.status_code == 400
    assert deleted == ["rk-2"]
    with db_lock:
        c = db.cursor()
        c.execute("SELECT COUNT(*) FROM runtime_credentials WHERE name=?", (name,))
        assert c.fetchone()[0] == 0


def test_post_502_when_mint_response_missing_key(monkeypatch):
    """签发响应缺 api_key/id → 502，凭据不落地。"""
    from src.domains.mgmt.routes import devbox as dv
    monkeypatch.setattr(dv, "_relay_request", lambda m, p, ak, sk, body=None: {})
    from src.domains.runtime.agents.sandbox.backends import devbox as _dbx_backend
    monkeypatch.setattr(_dbx_backend, "DevBoxAdapter", lambda: _Adapter([{"name": "t"}]))
    user = _make_user()
    name = f"dbx-bad-{uuid.uuid4().hex[:6]}"
    resp = client.post("/api/devbox/credentials", json=_body(name), headers=_jwt(user))
    assert resp.status_code == 502
    with db_lock:
        c = db.cursor()
        c.execute("SELECT COUNT(*) FROM runtime_credentials WHERE name=?", (name,))
        assert c.fetchone()[0] == 0


def test_post_404_when_relay_not_configured(monkeypatch):
    """relay 端点未配置（管理面前置门）→ 404。"""
    from fastapi import HTTPException
    from src.domains.mgmt.routes import devbox as dv
    monkeypatch.setattr(dv, "_relay_base",
                        lambda: (_ for _ in ()).throw(HTTPException(status_code=404)))
    user = _make_user()
    resp = client.post("/api/devbox/credentials", json=_body("x"), headers=_jwt(user))
    assert resp.status_code == 404


class _Adapter:
    """DevBoxAdapter 探活桩：可注入异常文本（401/403 分支 vs 连接异常分支）。"""

    def __init__(self, templates, raise_on=None):
        self._templates = templates
        self._raise_on = raise_on

    def list_templates(self, cfg):
        if self._raise_on:
            raise RuntimeError(self._raise_on)
        return self._templates


def test_post_max_sandboxes_lands_in_provider_row(monkeypatch):
    """[max_sandboxes 通道] 第四卡表单输入的沙箱实例并发数上限必须落
    grape_t_sandbox_provider_config.max_sandboxes（运行期 pool 按此扩容/回收），
    缺省 10；越界值回落 10（同 sandbox-providers 面口径）。"""
    from src.domains.mgmt.routes import devbox as dv
    from src.domains.runtime.agents.sandbox.backends import devbox as _dbx_backend
    monkeypatch.setattr(dv, "_relay_request",
                        lambda m, p, ak, sk, body=None: {"api_key": "dbx-key-3", "id": "rk-3"})
    monkeypatch.setattr(_dbx_backend, "DevBoxAdapter", lambda: _Adapter([{"name": "t"}]))
    from src.domains.mgmt.routes import install as _ir
    monkeypatch.setattr(_ir, "install_pool_available", lambda: False)

    def _ms(cred_id):
        with db_lock:
            c = db.cursor()
            c.execute("SELECT max_sandboxes FROM grape_t_sandbox_provider_config "
                      "WHERE runtime_credential_id=?", (cred_id,))
            row = c.fetchone()
        return row[0] if row else None

    try:
        for sent, expect in [(5, 5), (99, 10), (0, 10), (None, 10)]:
            user = _make_user()
            name = f"dbx-ms-{uuid.uuid4().hex[:6]}"
            body = {"name": name, "scope": "user"}
            if sent is not None:
                body["max_sandboxes"] = sent
            resp = client.post("/api/devbox/credentials", json=body, headers=_jwt(user))
            assert resp.status_code == 200, resp.text
            data = resp.json()
            assert _ms(data["id"]) == expect, f"sent={sent} expect={expect}"
            _cleanup(data["id"], name)
    finally:
        pass
