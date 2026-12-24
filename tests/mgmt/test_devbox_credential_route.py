"""[POST /api/devbox/credentials 路由行为级看护] 延迟校验（文档 §10.22.0）。

DevBox 签发不再直连沙箱平台探活（最后一处 mgmt 直连白名单已删除）：
- 202 正常链：relay 签发 Key → 只加密落库 → Provider pending → 立即入队
  validate_cred job（payload 带 provider/credential id，不含明文 key）
  → 安装队列不可用时凭据照常交付；全程零 DevBoxAdapter 调用。
- 409 每用户限一枚：先查后签，零外部调用（_relay_request 不得被触达）。
- 签发响应缺 api_key → 502，凭据不落地。
- relay 未配置 → 404。
- max_sandboxes 通道：落 provider 行（与 sandbox-providers 面同口径钳制）。

Worker ok/invalid 的状态机推进见 tests/mgmt/test_devbox_deferred_validation.py。
"""
import json
import uuid

# 测试用合成密钥（32 bytes，非真实 secret；同 tests/mgmt/test_install_pool.py 口径）
import base64 as _b64
import os as _os
_os.environ.setdefault("GRAPE_DB_ENCRYPTION_KEY",
                       _b64.urlsafe_b64encode(bytes(range(32))).decode())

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
        c.execute("SELECT id FROM grape_t_sandbox_provider_config "
                  "WHERE runtime_credential_id=?", (cred_id,))
        pids = [r[0] for r in (c.fetchall() or [])]
        for pid in pids:
            c.execute("DELETE FROM grape_t_sandbox_worker_jobs WHERE provider_id=?", (pid,))
            c.execute("DELETE FROM grape_t_sandbox_provider_workers WHERE provider_id=?", (pid,))
            c.execute("DELETE FROM grape_t_sandbox_provider_config WHERE id=?", (pid,))
        c.execute("DELETE FROM runtime_credentials WHERE name=?", (name,))
        db.commit()


def _provider_row(cred_id):
    with db_lock:
        c = db.cursor()
        c.execute("SELECT id, validation_status, validation_error, enabled, max_sandboxes "
                  "FROM grape_t_sandbox_provider_config "
                  "WHERE runtime_credential_id=?", (cred_id,))
        return c.fetchone()


def _provider_extra(cred_id):
    with db_lock:
        c = db.cursor()
        c.execute("SELECT extra_config FROM grape_t_sandbox_provider_config "
                  "WHERE runtime_credential_id=?", (cred_id,))
        row = c.fetchone()
    raw = row[0] if row else None
    return (json.loads(raw) if isinstance(raw, str) else (raw or {})) if row else None


def _validate_job(provider_id):
    with db_lock:
        c = db.cursor()
        c.execute("SELECT id, status, job_type, payload_json FROM grape_t_sandbox_worker_jobs "
                  "WHERE provider_id=? AND job_type='validate_cred' "
                  "ORDER BY created_at DESC LIMIT 1", (provider_id,))
        return c.fetchone()


def test_post_202_pending_enqueues_validate_job_without_platform_call(monkeypatch):
    """202 全链：pending 落库 + validate job queued + 零平台直连（Adapter 一旦被
    实例化就测试失败）；relay_key_id 档案进 Provider extra_config。"""
    from src.domains.mgmt.routes import devbox as dv
    monkeypatch.setattr(dv, "_relay_request",
                        lambda m, p, ak, sk, body=None: {"api_key": "dbx-key-1", "id": "rk-1"})
    from src.domains.runtime.agents.sandbox.backends import devbox as _dbx_backend

    class _BoomAdapter:
        def __init__(self, *a, **k):
            raise AssertionError("control plane must not instantiate DevBoxAdapter")

        def list_templates(self, cfg):
            raise AssertionError("control plane must not call list_templates")

    monkeypatch.setattr(_dbx_backend, "DevBoxAdapter", _BoomAdapter)
    user = _make_user()
    name = f"dbx-route-{uuid.uuid4().hex[:6]}"
    resp = client.post("/api/devbox/credentials", json=_body(name), headers=_jwt(user))
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert str(data["token"]).startswith("rta_")
    assert data["relay_key_name"].startswith("grape-devbox-")
    assert data["validation_status"] == "pending"
    assert data["validation"]["queued"] is True
    assert data["validation_job_id"]
    # A14 兼容：弃用字段保留、类型保持 int 并固定返回 0，新调用方读 job_id/validation_status。
    assert data["templates_detected"] == 0, "A14：字段保留但类型保持 int，固定 0"
    assert data["job_id"] == data["validation_job_id"] and data["job_id"]
    assert data["status"] in ("queued", "running", "valid", "invalid", "pending")
    assert data["install"]["queued"] is False
    extra = _provider_extra(data["id"])
    assert extra and extra.get("relay_key_id") == "rk-1"
    row = _provider_row(data["id"])
    assert row is not None
    pid, vstatus, verr, enabled, _max = row
    assert vstatus == "pending" and verr == ""
    assert int(enabled) == 1  # 保留 enabled 以便 Worker 取配置进行校验
    job = _validate_job(pid)
    assert job and job[1] == "queued" and job[2] == "validate_cred"
    payload = json.loads(job[3] or "{}")
    assert payload.get("provider_id") == pid
    assert int(payload.get("credential_id") or 0) == int(data["id"])
    assert "api_key" not in json.dumps(payload).lower()
    _cleanup(data["id"], name)


def test_post_409_already_valid_gate_zero_external_calls(monkeypatch):
    """已探测为 valid 的既有 appkey：409 且零 relay 外呼（防配额消耗）。

    2026-12-22 口径：已有凭据不再一律 409——invalid 会先回收再换发；只有
    valid 才拒绝重复生成，pending/legacy 复用并重新入队探测。
    """
    from src.domains.mgmt.routes import devbox as dv
    monkeypatch.setattr(dv, "_existing_auto_credential", lambda owner: True)
    monkeypatch.setattr(dv, "_existing_auto_credential_info", lambda owner: (9006, "rk-9"))
    monkeypatch.setattr(dv, "_validation_status_for_credential", lambda cid: "valid")
    calls = []
    monkeypatch.setattr(dv, "_relay_request",
                        lambda *a, **k: calls.append(a) or {})
    user = _make_user()
    resp = client.post("/api/devbox/credentials", json=_body("dup"), headers=_jwt(user))
    assert resp.status_code == 409
    assert resp.json()["detail"]["reason"] == "already_valid"
    assert calls == []


def test_post_rollback_deletes_relay_key_on_credential_write_failure(monkeypatch):
    """落库失败 → 回收 relay Key 恰一次、凭据不落地（防配额泄漏）。"""
    from src.domains.mgmt.routes import devbox as dv
    from fastapi import HTTPException
    monkeypatch.setattr(dv, "_relay_request",
                        lambda m, p, ak, sk, body=None: {"api_key": "dbx-key-2", "id": "rk-2"})
    deleted = []
    monkeypatch.setattr(dv, "_relay_delete_key",
                        lambda ak, sk, key_id: deleted.append(key_id) or True)

    def _fail(*a, **k):
        raise HTTPException(status_code=409, detail={"code": 409, "message": "conflict"})

    monkeypatch.setattr("src.domains.mgmt.routes.settings.create_runtime_credential", _fail)
    user = _make_user()
    name = f"dbx-rb-{uuid.uuid4().hex[:6]}"
    resp = client.post("/api/devbox/credentials", json=_body(name), headers=_jwt(user))
    assert resp.status_code == 409
    assert deleted == ["rk-2"]
    with db_lock:
        c = db.cursor()
        c.execute("SELECT COUNT(*) FROM runtime_credentials WHERE name=?", (name,))
        assert c.fetchone()[0] == 0


def test_post_502_when_mint_response_missing_key(monkeypatch):
    """签发响应缺 api_key/id → 502，凭据不落地。"""
    from src.domains.mgmt.routes import devbox as dv
    monkeypatch.setattr(dv, "_relay_request", lambda m, p, ak, sk, body=None: {})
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


def test_post_max_sandboxes_lands_in_provider_row(monkeypatch):
    """[max_sandboxes 通道] 第四卡表单输入的沙箱实例并发数上限必须落
    grape_t_sandbox_provider_config.max_sandboxes（运行期 pool 按此扩容/回收），
    缺省 10；越界值回落 10（同 sandbox-providers 面口径）。"""
    from src.domains.mgmt.routes import devbox as dv
    monkeypatch.setattr(dv, "_relay_request",
                        lambda m, p, ak, sk, body=None: {"api_key": "dbx-key-3", "id": "rk-3"})
    from src.domains.mgmt.routes import install as _ir
    monkeypatch.setattr(_ir, "install_pool_available", lambda: False)

    def _ms(cred_id):
        with db_lock:
            c = db.cursor()
            c.execute("SELECT max_sandboxes FROM grape_t_sandbox_provider_config "
                      "WHERE runtime_credential_id=?", (cred_id,))
            row = c.fetchone()
        return row[0] if row else None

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


def test_status_endpoint_exposes_pending_validation(monkeypatch):
    """GET /api/devbox/credentials/status 带 validation_status/effective_state，
    让第四卡显示「待校验」而不是让用户误以为已可用。"""
    from src.domains.mgmt.routes import devbox as dv
    monkeypatch.setattr(dv, "_relay_request",
                        lambda m, p, ak, sk, body=None: {"api_key": "dbx-key-4", "id": "rk-4"})
    user = _make_user()
    name = f"dbx-st-{uuid.uuid4().hex[:6]}"
    resp = client.post("/api/devbox/credentials", json=_body(name), headers=_jwt(user))
    assert resp.status_code == 200
    # 路由内部按 owner 查「自动换发凭据」；这里直接放行该用户的判定，聚焦字段。
    monkeypatch.setattr(dv, "_existing_auto_credential_info",
                        lambda owner: (int(resp.json()["id"]), "grape-devbox-x"))
    st = client.get("/api/devbox/credentials/status", headers=_jwt(user))
    assert st.status_code == 200, st.text
    cred = st.json()["credential"]
    assert cred["validation_status"] == "pending"
    assert cred["validation_effective_state"] == "blocked_pending_validation"
    _cleanup(resp.json()["id"], name)

def test_revalidate_invalid_reclaims_then_remints(monkeypatch):
    """invalid：先回收旧 relay Key，再 mint 新 Key/落库，再 pending+入队。

    口径（§10.22.0「换发限额与幂等」）：已有 appkey 探测为 invalid 才换发；
    顺序必须是 revoke(旧) → mint(新)，避免平台 Key 配额被旧 Key 占满。
    """
    from src.domains.mgmt.routes import devbox as dv
    from src.domains.mgmt import provider_validation as pv
    calls = []
    mint = {"key": "dbx-key-old", "id": "rk-old"}

    def _request(m, p, ak, sk, body=None):
        calls.append(("mint", body))
        return {"api_key": mint["key"], "id": mint["id"]}

    monkeypatch.setattr(dv, "_relay_request", _request)
    deleted = []
    monkeypatch.setattr(dv, "_relay_delete_key",
                        lambda ak, sk, key_id: deleted.append(key_id) or True)
    user = _make_user()
    name = f"dbx-rv-{uuid.uuid4().hex[:6]}"
    resp = client.post("/api/devbox/credentials", json=_body(name), headers=_jwt(user))
    assert resp.status_code == 200
    old_cid = int(resp.json()["id"])
    pid = _provider_row(old_cid)[0]
    pv.apply_result(pid, ok=False, error="401", source="test")
    assert _provider_row(old_cid)[1] == "invalid"
    mint.update({"key": "dbx-key-new", "id": "rk-new"})
    calls.clear()
    monkeypatch.setattr(dv, "_existing_auto_credential_info",
                        lambda owner: (old_cid, "grape-devbox-x"))
    rv = client.post("/api/devbox/credentials/revalidate", headers=_jwt(user))
    assert rv.status_code == 200, rv.text
    body = rv.json()
    assert body["reissued"] is True and body["source"] == "ak_sk_exchange"
    assert body["validation_status"] == "pending" and body["validation_job_id"]
    assert deleted == ["rk-old"], "旧 Key 必须先回收且只回收一次"
    assert [c[0] for c in calls] == ["mint"], "回收后只 mint 一次"
    assert int(body["id"]) != old_cid
    assert _provider_row(int(body["id"]))[1] == "pending"
    _cleanup(old_cid, name)
    _cleanup(int(body["id"]), "")


def test_revalidate_without_credential_asks_aksk_when_missing(monkeypatch):
    """无凭据 + 无 AK/SK：400 aksk_missing（指向 General Settings），不 404。"""
    from src.domains.mgmt.routes import devbox as dv
    monkeypatch.setattr(dv, "_existing_auto_credential_info", lambda owner: (None, ""))
    monkeypatch.setattr(dv, "_ak_sk_or_empty", lambda user: ("", ""))
    user = _make_user()
    resp = client.post("/api/devbox/credentials/revalidate", headers=_jwt(user))
    assert resp.status_code == 400, resp.text
    assert resp.json()["detail"]["reason"] == "aksk_missing"
    assert "General Settings" in resp.json()["detail"]["message"]
    assert "API key" not in resp.json()["detail"]["message"]

def test_openapi_contract_200_job_id_and_deprecated_templates():
    """A14 契约不变：OpenAPI 声明 200 + additive job_id/status，templates_detected deprecated。

    仅断言契约形状，不触库：``app.openapi()`` 走 custom_openapi 渲染。
    """
    from src.api.grape_server import app

    spec = app.openapi()
    op = spec["paths"]["/api/devbox/credentials"]["post"]
    assert "200" in op["responses"], "建凭据必须保持已发布的 200"
    assert "202" not in op["responses"], "不得把 200 改成 202（契约 break）"
    schema = op["responses"]["200"]["content"]["application/json"]["schema"]
    ref = schema.get("$ref")
    if ref:
        schema = spec["components"]["schemas"][ref.rsplit("/", 1)[-1]]
    props = schema["properties"]
    assert {"job_id", "status"} <= set(props), "200 响应需声明 additive job_id/status"
    field = props["templates_detected"]
    assert field.get("deprecated") is True, "templates_detected 必须标 deprecated"
    assert "2.4.0" in (field.get("description") or ""), "弃用说明需给出评估版本"
