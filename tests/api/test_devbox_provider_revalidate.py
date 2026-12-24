"""[Provider 维度重新校验 + DevBox 凭据来源抽象] 路由行为级看护（文档 §10.22.0）。

覆盖：
1. admin + provider_id + 有效凭据（API key 已绑定）→ 202 / pending / validate_cred
   job queued，且全程不读 AK/SK（全局 Provider 只有 API key 也能重校验）。
2. 悬空 credential → 409 credential_missing，Provider validation_status='invalid'，
   enabled 不动（不阻断既有任务）、不建 job。
3. credential 存在但 Provider 无 API key → 409 api_key_missing，同样置 invalid。
4. 非 admin 带 provider_id → 403；未知 Provider → 404；非 devbox → 400。
5. 已 valid / 已有 queued 校验 job → 409（沿用既有 _val 判定），不重复入队。
6. 不带 provider_id（当前用户自助路径）行为不变：无自动凭据 404、invalid → 202、
   valid → 409。
7. 解析器两条来源：existing_api_key（复用既有 key，零 relay 外呼）与
   ak_sk_exchange（AK/SK 换发）。
8. 解析器三种缺失：credential_missing / api_key_missing / aksk_missing（+relay）。
"""
import base64
import json
import os
import uuid
from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient

# 测试用合成密钥（32 bytes，非真实 secret；同 tests/mgmt/test_install_pool.py 口径）
os.environ.setdefault("GRAPE_DB_ENCRYPTION_KEY",
                      base64.urlsafe_b64encode(bytes(range(32))).decode())

from src.api.deps import require_org_member_or_admin  # noqa: E402
from src.api.grape_server import app as _mgmt_app  # noqa: E402
from src.kernel.auth_sdk.jwt_utils import create_access_token  # noqa: E402
from src.kernel.session_manager import db, db_lock  # noqa: E402

client = TestClient(_mgmt_app)


# ── 夹具 ──────────────────────────────────────────────────────────────────

def _jwt(user):
    return {"Authorization": f"Bearer {create_access_token(user['id'], user['username'], 0)}"}


def _make_user():
    from src.domains.mgmt.auth import grape_account_db
    return grape_account_db.create_grape_account(
        f"pvadmin_{uuid.uuid4().hex[:8]}", email=None, password="pw")


def _admin_identity():
    return {"id": 9, "username": "console-admin", "token_type": "admin",
            "org_id": "", "org_role": "admin"}


@pytest.fixture()
def admin_ctx():
    """管理台身份：复用仓库既有做法（依赖覆写 require_org_member_or_admin）。"""
    _mgmt_app.dependency_overrides[require_org_member_or_admin] = _admin_identity
    try:
        yield
    finally:
        _mgmt_app.dependency_overrides.pop(require_org_member_or_admin, None)


@pytest.fixture()
def env(monkeypatch):
    """独立 Provider + credential；relay 门控放行、AK/SK 默认不可读。"""
    from src.domains.mgmt.routes import devbox as dv
    state = {"pid": "", "cids": []}

    def _insert(platform="devbox", api_key_enc="enc:test", validation_status="",
                credential=True, with_job=False, job_status="queued"):
        pid = f"prv-{uuid.uuid4().hex[:12]}"
        now = datetime.now(timezone.utc).isoformat()
        with db_lock:
            c = db.cursor()
            cid = 0
            if credential:
                c.execute(
                    "INSERT INTO runtime_credentials "
                    "(token_hash, name, cred_type, platform, status, scope, owner_name, "
                    "credential_uid) VALUES (?,?,?,?,?,?,?,?)",
                    (f"sha-{uuid.uuid4().hex}", f"cred-{uuid.uuid4().hex[:10]}",
                     "sandbox", "devbox", "active", "global", "admin:admin",
                     str(uuid.uuid4())))
                cid = int(c.lastrowid)
            c.execute(
                "INSERT INTO grape_t_sandbox_provider_config "
                "(id, name, platform, endpoint, api_key_enc, extra_config, enabled, "
                "max_sandboxes, runtime_credential_id, provider_uid, template_governance, "
                "created_at, updated_at, updated_by, validation_status, validation_error, "
                "validated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (pid, "prv-test", platform, "https://devbox.test", api_key_enc,
                 "{}", 1, 10, cid, str(uuid.uuid4()), "review", now, now, "tester",
                 validation_status, "", ""))
            if cid:
                c.execute(
                    "INSERT INTO grape_t_sandbox_provider_workers "
                    "(provider_id, credential_id, role, created_by, created_at) "
                    "VALUES (?,?,?,?,?)", (pid, cid, "primary", "tester", now))
            if with_job:
                pass  # 见下方 enqueue（避免手写 job 行漏 NOT NULL 列）
            db.commit()
        state["pid"] = pid
        if cid:
            state["cids"].append(cid)
        if with_job:
            from src.domains.mgmt.public import enqueue_sandbox_worker_job
            from src.domains.mgmt.provider_validation import validate_cred_payload
            # [P0] payload 带配置指纹：同指纹的 queued job 才允许幂等复用，
            # 配置变更后的旧指纹 job 会被作废重开。
            state["job_id"] = enqueue_sandbox_worker_job(
                pid, "validate_cred", created_by="tester",
                payload=validate_cred_payload(pid, cid))
            if job_status != "queued":
                with db_lock:
                    _c = db.cursor()
                    _lease = ""
                    if job_status == "running":
                        # [P0] running 需未过期租约才算活跃（否则视为 Worker 已失联）。
                        from datetime import timedelta
                        _lease = (datetime.now(timezone.utc)
                                  + timedelta(minutes=10)).isoformat()
                    _c.execute("UPDATE grape_t_sandbox_worker_jobs "
                               "SET status=?, lease_until=? WHERE id=?",
                               (job_status, _lease, state["job_id"]))
                    db.commit()
        return pid, cid

    monkeypatch.setattr(dv, "_relay_base", lambda: "https://relay.test")
    # AK/SK 默认不可读：全局 Provider 路径本就不该读它。
    monkeypatch.setattr(dv, "_ak_sk_or_empty", lambda user: ("", ""))
    try:
        yield _insert
    finally:
        with db_lock:
            c = db.cursor()
            for pid in {state["pid"]}:
                if not pid:
                    continue
                c.execute("DELETE FROM grape_t_sandbox_worker_jobs WHERE provider_id=?", (pid,))
                c.execute("DELETE FROM grape_t_sandbox_provider_workers WHERE provider_id=?", (pid,))
                c.execute("DELETE FROM grape_t_sandbox_provider_config WHERE id=?", (pid,))
            for cid in set(state["cids"]):
                c.execute("DELETE FROM runtime_credentials WHERE id=?", (cid,))
            db.commit()


def _provider(pid):
    with db_lock:
        c = db.cursor()
        c.execute("SELECT validation_status, validation_error, enabled "
                  "FROM grape_t_sandbox_provider_config WHERE id=?", (pid,))
        return c.fetchone()


def _jobs(pid):
    with db_lock:
        c = db.cursor()
        c.execute("SELECT id, status, job_type, payload_json FROM grape_t_sandbox_worker_jobs "
                  "WHERE provider_id=? AND job_type='validate_cred'", (pid,))
        return c.fetchall()


def _post(body, headers):
    return client.post("/api/devbox/credentials/revalidate", json=body, headers=headers)


# ── 1. 全局 Provider：只有 API key 也能重校验（不需要 AK/SK）────────────────

def test_admin_provider_revalidate_202_pending_and_job_queued(env, admin_ctx, monkeypatch):
    from src.domains.mgmt.routes import devbox as dv
    pid, cid = env()  # api_key_enc 非空、credential 存在、validation_status=''（legacy）

    def _boom(*a, **k):
        raise AssertionError("provider revalidate must not read AK/SK")

    monkeypatch.setattr(dv, "_get_ak_sk", _boom)
    monkeypatch.setattr(dv, "_exchange_devbox_credential", _boom)

    resp = _post({"provider_id": pid}, _jwt({"id": 9, "username": "console-admin"}))
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["provider_id"] == pid
    assert body["credential_id"] == cid
    assert body["validation_status"] == "pending"
    assert body["validation_job_id"]
    assert body["source"] == "existing_api_key"
    assert body["api_key_available"] is True
    assert body["validation"]["queued"] is True
    assert body["validation"]["status"] == "pending"

    row = _provider(pid)
    assert row[0] == "pending" and row[1] == "" and int(row[2]) == 1
    jobs = _jobs(pid)
    assert len(jobs) == 1 and jobs[0][1] == "queued" and jobs[0][2] == "validate_cred"
    payload = json.loads(jobs[0][3] or "{}")
    assert payload.get("provider_id") == pid
    assert int(payload.get("credential_id") or 0) == cid
    assert "api_key" not in json.dumps(payload).lower()

    # 读侧展示态：'' 已推进到 pending；legacy 的 unknown 映射见 provider_validation。
    from src.domains.mgmt.provider_validation import provider_state
    st = provider_state(pid)
    assert st["validation_status"] == "pending"
    assert st["validation_display"] == "pending"


# ── 2/3. 悬空凭据 / 无 key → 409 + invalid（不动 enabled，不建 job）─────────

def test_admin_provider_revalidate_409_credential_missing_sets_invalid(env, admin_ctx):
    # 无 provider key 且 credential 行不存在 -> credential_missing
    pid, cid = env(credential=False, api_key_enc="")
    with db_lock:
        c = db.cursor()
        c.execute("UPDATE grape_t_sandbox_provider_config SET runtime_credential_id=? "
                  "WHERE id=?", (999999, pid))
        db.commit()
    resp = _post({"provider_id": pid}, _jwt({"id": 9, "username": "console-admin"}))
    assert resp.status_code == 409, resp.text
    detail = resp.json()["detail"]
    assert detail["code"] == 409
    assert detail["reason"] == "credential_missing"
    row = _provider(pid)
    assert row[0] == "invalid"          # 悬空防护：不静默成 valid
    assert int(row[2]) == 1            # enabled 不动（不阻断既有任务）
    assert _jobs(pid) == []            # 没有可校验的凭据，不建 job


def test_admin_provider_revalidate_202_when_provider_key_present_row_absent(env, admin_ctx):
    # provider.api_key_enc 存在时，credential 行悬空不应阻止校验（执行权威来源是 key）。
    pid, _cid = env(credential=False, api_key_enc="enc:test")
    with db_lock:
        c = db.cursor()
        c.execute("UPDATE grape_t_sandbox_provider_config SET runtime_credential_id=? "
                  "WHERE id=?", (999999, pid))
        db.commit()
    resp = _post({"provider_id": pid}, _jwt({"id": 9, "username": "console-admin"}))
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["source"] == "existing_api_key"
    assert int(body["credential_id"]) == 0  # 悬空 999999 不透出
    assert body["validation"]["queued"] is True
    assert _jobs(pid)  # validate_cred queued


def test_admin_provider_revalidate_409_api_key_missing_sets_invalid(env, admin_ctx):
    pid, cid = env(api_key_enc="")
    resp = _post({"provider_id": pid}, _jwt({"id": 9, "username": "console-admin"}))
    assert resp.status_code == 409, resp.text
    detail = resp.json()["detail"]
    assert detail["reason"] == "api_key_missing"
    assert _provider(pid)[0] == "invalid"
    assert _jobs(pid) == []


# ── 4. 权限/存在性/平台门 ─────────────────────────────────────────────────

def test_admin_provider_revalidate_403_for_non_admin(env):
    pid, _cid = env()
    user = _make_user()
    resp = _post({"provider_id": pid}, _jwt(user))
    assert resp.status_code == 403, resp.text
    assert _provider(pid)[0] == ""      # 非 admin 不写状态
    assert _jobs(pid) == []


def test_admin_provider_revalidate_404_unknown_provider(env, admin_ctx):
    resp = _post({"provider_id": str(uuid.uuid4())},
                 _jwt({"id": 9, "username": "console-admin"}))
    assert resp.status_code == 404, resp.text


def test_admin_provider_revalidate_400_platform_not_devbox(env, admin_ctx):
    pid, _cid = env(platform="cube")
    resp = _post({"provider_id": pid}, _jwt({"id": 9, "username": "console-admin"}))
    assert resp.status_code == 400, resp.text
    assert resp.json()["detail"]["reason"] == "platform_not_supported"
    assert _jobs(pid) == []


# ── 5. 重复触发：valid / 已有校验任务 → 409 ────────────────────────────────

def test_admin_provider_revalidate_409_when_already_valid(env, admin_ctx):
    pid, _cid = env(validation_status="valid")
    resp = _post({"provider_id": pid}, _jwt({"id": 9, "username": "console-admin"}))
    assert resp.status_code == 409, resp.text
    assert resp.json()["detail"]["reason"] == "already_valid"
    assert _jobs(pid) == []


def test_admin_provider_revalidate_409_when_job_running(env, admin_ctx):
    """running 校验 job → 409 validation_in_progress（沿用现有 _val 判定）。"""
    pid, _cid = env(with_job=True, job_status="running")
    resp = _post({"provider_id": pid}, _jwt({"id": 9, "username": "console-admin"}))
    assert resp.status_code == 409, resp.text
    assert resp.json()["detail"]["reason"] == "validation_in_progress"
    assert len(_jobs(pid)) == 1  # 不重复入队


def test_admin_provider_revalidate_dedupes_queued_job(env, admin_ctx):
    """queued 校验 job → 202 且复用同一 job（already_queued，不新增行）。"""
    pid, _cid = env(with_job=True, job_status="queued")
    resp = _post({"provider_id": pid}, _jwt({"id": 9, "username": "console-admin"}))
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["validation"].get("deduplicated") is True
    assert body["validation"].get("reason") == "already_queued"
    assert len(_jobs(pid)) == 1


# ── 6. 不带 provider_id：原用户自助路径不变 ────────────────────────────────

def test_user_path_missing_credential_missing_aksk(env, monkeypatch):
    """无自动凭据 + 无 AK/SK：400 aksk_missing（指向 General Settings）。

    2026-12-22 口径：revalidate 对 personal/repo 允许首次换发，因此「无凭据」不再
    是 404；真正的缺口是用户没配 AK/SK，必须显式指向 General Settings。
    """
    from src.domains.mgmt.routes import devbox as dv
    monkeypatch.setattr(dv, "_existing_auto_credential_info", lambda owner: (None, ""))
    user = _make_user()
    resp = _post({}, _jwt(user))
    assert resp.status_code == 400, resp.text
    assert resp.json()["detail"]["reason"] == "aksk_missing"
    assert "General Settings" in resp.json()["detail"]["message"]
    assert "API key" not in resp.json()["detail"]["message"]
    resp2 = client.post("/api/devbox/credentials/revalidate", headers=_jwt(user))
    assert resp2.status_code == 400 and resp2.json()["detail"]["reason"] == "aksk_missing"


def test_user_path_202_and_409_branches_kept(env, monkeypatch):
    from src.domains.mgmt.routes import devbox as dv
    from src.domains.mgmt import provider_validation as pv
    pid, cid = env()
    user = _make_user()
    monkeypatch.setattr(dv, "_existing_auto_credential_info", lambda owner: (cid, ""))
    resp = _post({}, _jwt(user))
    assert resp.status_code == 200, resp.text
    assert resp.json()["source"] == "existing_api_key"
    assert _provider(pid)[0] == "pending"
    pv.apply_result(pid, ok=True, source="test")
    resp2 = _post({}, _jwt(user))
    assert resp2.status_code == 409
    assert "无需重复校验" in resp2.text


# ── 7/8. 解析器：两条来源 + 三种缺失 ─────────────────────────────────────

def test_resolver_existing_api_key_does_not_exchange(env, monkeypatch):
    from src.domains.mgmt.routes import devbox as dv
    pid, cid = env()

    def _boom(*a, **k):
        raise AssertionError("existing key must not trigger exchange")

    monkeypatch.setattr(dv, "_exchange_devbox_credential", _boom)
    ref = dv.resolve_devbox_credential_source(provider_id=pid, allow_exchange=True)
    assert ref.source == dv.SOURCE_EXISTING_KEY
    assert ref.credential_id == cid and ref.provider_id == pid
    assert ref.api_key_available is True and ref.scope == "global"


def test_resolver_ak_sk_exchange(env, monkeypatch):
    from src.domains.mgmt.routes import devbox as dv
    monkeypatch.setattr(dv, "_ak_sk_or_empty", lambda user: ("AK", "SK"))
    monkeypatch.setattr(dv, "_exchange_devbox_credential",
                        lambda user, spec, ak="", sk="": {
                            "credential_id": 4242, "provider_id": "p-4242",
                            "token": "rta_x", "name": "n", "scope": "user",
                            "relay_key_name": "grape-devbox-1"})
    ref = dv.resolve_devbox_credential_source(
        user={"id": 1, "username": "u1"}, allow_exchange=True,
        exchange_spec={"name": "x", "scope": "user"})
    assert ref.source == dv.SOURCE_AK_SK_EXCHANGE
    assert ref.credential_id == 4242 and ref.provider_id == "p-4242"
    assert ref.exchange["relay_key_name"] == "grape-devbox-1"


def test_resolver_missing_credential(env):
    from src.domains.mgmt.routes import devbox as dv
    # provider 无 key 且 credential 行不存在 -> credential_missing
    pid, _cid = env(credential=False, api_key_enc="")
    with db_lock:
        c = db.cursor()
        c.execute("UPDATE grape_t_sandbox_provider_config SET runtime_credential_id=? "
                  "WHERE id=?", (888888, pid))
        db.commit()
    ref = dv.resolve_devbox_credential_source(provider_id=pid, allow_exchange=False)
    assert ref.source == dv.SOURCE_MISSING
    assert ref.reason == "credential_missing"


def test_resolver_missing_api_key(env):
    from src.domains.mgmt.routes import devbox as dv
    pid, _cid = env(api_key_enc="")
    ref = dv.resolve_devbox_credential_source(provider_id=pid, allow_exchange=False)
    assert ref.source == dv.SOURCE_MISSING
    assert ref.reason == "api_key_missing"


def test_resolver_aksk_missing(env):
    from src.domains.mgmt.routes import devbox as dv
    ref = dv.resolve_devbox_credential_source(
        user={"id": 1, "username": "u-no-keys"}, allow_exchange=True)
    assert ref.source == dv.SOURCE_MISSING
    assert ref.reason == "aksk_missing"


def test_resolver_relay_unavailable(env, monkeypatch):
    from fastapi import HTTPException
    from src.domains.mgmt.routes import devbox as dv
    monkeypatch.setattr(dv, "_relay_base",
                        lambda: (_ for _ in ()).throw(HTTPException(status_code=404)))
    monkeypatch.setattr(dv, "_ak_sk_or_empty", lambda user: ("AK", "SK"))
    ref = dv.resolve_devbox_credential_source(
        user={"id": 1, "username": "u-relay-off"}, allow_exchange=True)
    assert ref.source == dv.SOURCE_MISSING
    assert ref.reason == "relay_unavailable"


# ── 9. 创建入口复用同一解析器：已有 key → 复用，零 relay 外呼 ───────────────

def test_create_reuses_existing_api_key_without_relay(env, monkeypatch):
    from src.domains.mgmt.routes import devbox as dv
    user = _make_user()
    # 该用户名下已有一枚 devbox 凭据（手动/历史），Provider 已绑定 API key。
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO runtime_credentials "
            "(token_hash, name, cred_type, platform, status, scope, owner_name, credential_uid) "
            "VALUES (?,?,?,?,?,?,?,?)",
            (f"sha-{uuid.uuid4().hex}", f"cred-{uuid.uuid4().hex[:10]}", "sandbox",
             "devbox", "active", "user", user["username"], str(uuid.uuid4())))
        cid = int(c.lastrowid)
        now = datetime.now(timezone.utc).isoformat()
        pid = f"prv-reuse-{uuid.uuid4().hex[:8]}"
        c.execute(
            "INSERT INTO grape_t_sandbox_provider_config "
            "(id, name, platform, endpoint, api_key_enc, extra_config, enabled, "
            "max_sandboxes, runtime_credential_id, provider_uid, template_governance, "
            "created_at, updated_at, updated_by, validation_status, validation_error, "
            "validated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (pid, "prv-reuse", "devbox", "https://devbox.test", "enc:existing",
             "{}", 1, 10, cid, str(uuid.uuid4()), "review", now, now, "tester", "", "", ""))
        db.commit()

    calls = []
    monkeypatch.setattr(dv, "_existing_auto_credential", lambda owner: False)
    monkeypatch.setattr(dv, "_relay_request", lambda *a, **k: calls.append(a) or {})
    try:
        resp = client.post("/api/devbox/credentials",
                           json={"name": "reuse", "scope": "user"},
                           headers=_jwt(user))
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["reused"] is True
        assert data["source"] == "existing_api_key"
        assert int(data["id"]) == cid
        assert calls == []            # 复用既有 key：不签发、不消耗 relay 配额
        assert data["install"]["queued"] is False
        assert _provider(pid)[0] == "pending"
    finally:
        with db_lock:
            c = db.cursor()
            c.execute("DELETE FROM grape_t_sandbox_worker_jobs WHERE provider_id=?", (pid,))
            c.execute("DELETE FROM grape_t_sandbox_provider_workers WHERE provider_id=?", (pid,))
            c.execute("DELETE FROM grape_t_sandbox_provider_config WHERE id=?", (pid,))
            c.execute("DELETE FROM runtime_credentials WHERE id=?", (cid,))
            db.commit()


def test_create_exchange_path_reports_source(env, monkeypatch):
    from src.domains.mgmt.routes import devbox as dv
    user = _make_user()
    monkeypatch.setattr(dv, "_existing_auto_credential", lambda owner: False)
    monkeypatch.setattr(dv, "_ak_sk_or_empty", lambda u: ("AK", "SK"))
    monkeypatch.setattr(dv, "_relay_request",
                        lambda m, p, ak, sk, body=None: {"api_key": "dbx-k", "id": "rk-9"})
    from src.domains.mgmt.routes import install as _ir
    monkeypatch.setattr(_ir, "install_pool_available", lambda: False)
    name = f"dbx-src-{uuid.uuid4().hex[:6]}"
    resp = client.post("/api/devbox/credentials", json={"name": name, "scope": "user"},
                       headers=_jwt(user))
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["source"] == "ak_sk_exchange" and data["reused"] is False
    assert str(data["token"]).startswith("rta_")
    assert data["validation_status"] == "pending" and data["validation_job_id"]
    try:
        cid = int(data["id"])
        row = _provider(data["provider_id"])
        assert row[0] == "pending"
        extra = None
        with db_lock:
            c = db.cursor()
            c.execute("SELECT extra_config FROM grape_t_sandbox_provider_config "
                      "WHERE id=?", (data["provider_id"],))
            r = c.fetchone()
            extra = json.loads(r[0]) if r and r[0] else {}
        assert extra.get("relay_key_id") == "rk-9"
    finally:
        with db_lock:
            c = db.cursor()
            c.execute("DELETE FROM grape_t_sandbox_worker_jobs WHERE provider_id=?",
                      (data.get("provider_id") or "",))
            c.execute("DELETE FROM grape_t_sandbox_provider_workers WHERE provider_id=?",
                      (data.get("provider_id") or "",))
            c.execute("DELETE FROM grape_t_sandbox_provider_config WHERE id=?",
                      (data.get("provider_id") or "",))
            c.execute("DELETE FROM runtime_credentials WHERE name=?", (name,))
            db.commit()


# ── 10. 旧数据：'' → unknown（不伪造 valid）───────────────────────────────

def test_legacy_empty_status_maps_to_unknown(env):
    from src.domains.mgmt.provider_validation import display_status, provider_state
    pid, _cid = env(validation_status="")
    st = provider_state(pid)
    assert st["validation_status"] == ""     # DB 语义不变
    assert st["validation_display"] == "unknown"
    assert display_status("") == "unknown"
    assert display_status("valid") == "valid"
    assert display_status("weird-value") == "unknown"