"""Admin 全局 Worker / Provider 管理端点的 401/403/越权 404 用例。

背景（独立测试审查指出的覆盖缺口）：publish/scan/check/kill/redrive/validate_cred/
reissue/revoke/provider create/update/delete 的既有测试全部用 ``admin=`` 直传或
``app.dependency_overrides[require_admin]`` 旁路鉴权，**没有一个真实权限失败用例**；
跨账号 404 只覆盖 kill 与 runtime task 族。

本文件刻意不 override 任何依赖，直接打真实 FastAPI app：
- 401：不带 ``Authorization`` → 真实 ``require_admin`` 抛 NOT_LOGGED_IN；
- 403：普通用户 JWT（真实 grape_accounts 行）→ 真实 ``require_admin`` 抛 Admin only；
- 管理员：真实 admin_accounts 行 + ``role=admin`` JWT → 2xx 或既有业务错误码
  （不得是 401/403）；
- 跨账号 404：管理员访问 user scope 凭据名下的 Provider → PROVIDER_NOT_FOUND
  （不泄露存在性，也不落到 403）。

错误体形状（与现有 API 约定一致，逐条断言）：
- 401：``{"detail": {"code": 401, "error_code": "NOT_LOGGED_IN", "message": ...}}``
- 403：``{"detail": {"code": 403, "message": "Admin only"}}``
  （管理端 require_admin 的历史 403 形状不带 error_code；本文件按现状断言）
- 业务错误：``{"detail": {"code": <http_status|error_code>, "error_code": ..., ...}}``
- 404：``{"detail": {"code": 404, "error_code": "PROVIDER_NOT_FOUND", ...}}``

为什么 validate_cred 用 mgmt 入口 app：``/api/devbox/*`` 路由只挂在四进程 mgmt 入口
（``src.api.grape_server``），legacy 单进程入口 ``src.api.main`` 不挂载它（main 里
``include_router`` 列表没有 devbox；契约里该组由 openapi 合并渲染，所以只看
``app.openapi()`` 会误判）。两个 app 都使用真实依赖，没有任何 override。
"""
from __future__ import annotations

import hashlib
import os
from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient

os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(
    os.path.dirname(__file__), "..", "..", "data", "test_sessions.db"))

from src.api.main import app
from src.domains.mgmt.auth import grape_account_db
from src.kernel.auth_sdk.jwt_utils import create_access_token
from src.kernel.db_registry import cursor_for
from src.kernel.session_manager import db, db_lock

MARK = "gwauthz"
NOW = datetime.now(timezone.utc).isoformat()

ADMIN_NAME = f"{MARK}-admin"
USER_NAME = f"{MARK}-user"
OWNER_NAME = f"{MARK}-owner"

GLOBAL_PID = f"{MARK}-pid-global"
HIDDEN_PID = f"{MARK}-pid-hidden"
DEVBOX_PID = f"{MARK}-pid-devbox"
DELETE_PID = f"{MARK}-pid-delete"

PUB_TID = f"{MARK}-tpl-pub"
DIS_TID = f"{MARK}-tpl-disable"
DEL_TID = f"{MARK}-tpl-delete"
PROBE_TID = f"{MARK}-tpl-probe"
CLEAN_TID = f"{MARK}-tpl-cleanup"
HIDDEN_TID = f"{MARK}-tpl-hidden"

DL_JOB = f"{MARK}-job-deadletter"
HIDDEN_JOB = f"{MARK}-job-hidden"

HIDDEN_CRED = 991301
ONLINE_CRED = 991302
REISSUE_CRED = 991401
REVOKE_CRED = 991402

ADMIN_PREFIX = "/api/admin"


# ---------------------------------------------------------------- DB seeding

def _cleanup():
    with cursor_for("mgmt", write=True) as c:
        for pid in (GLOBAL_PID, HIDDEN_PID, DEVBOX_PID, DELETE_PID):
            c.execute("DELETE FROM grape_t_sandbox_worker_jobs WHERE provider_id=?", (pid,))
            c.execute("DELETE FROM grape_t_engine_template_binding WHERE provider_id=?", (pid,))
            c.execute("DELETE FROM grape_t_sandbox_templates WHERE provider_id=?", (pid,))
            c.execute("DELETE FROM grape_t_sandbox_provider_workers WHERE provider_id=?", (pid,))
            c.execute("DELETE FROM grape_t_sandbox_provider_config WHERE id=?", (pid,))
        for jid in (DL_JOB, HIDDEN_JOB):
            c.execute("DELETE FROM grape_t_sandbox_worker_jobs WHERE id=?", (jid,))
    with cursor_for("runtime", write=True) as c:
        for cid in (HIDDEN_CRED, ONLINE_CRED, REISSUE_CRED, REVOKE_CRED):
            c.execute("DELETE FROM runtime_credentials WHERE id=?", (cid,))
    with db_lock:
        db.execute("DELETE FROM admin_accounts WHERE username=?", (ADMIN_NAME,))
        db.execute("DELETE FROM grape_accounts WHERE username=?", (USER_NAME,))
        db.commit()


def _insert_cred(cid: int, *, scope: str, owner: str, platform: str = "cubesandbox",
                 status: str = "active", cred_type: str = "sandbox",
                 last_seen_at: str = "") -> None:
    with cursor_for("runtime", write=True) as c:
        c.execute("DELETE FROM runtime_credentials WHERE id=?", (cid,))
        c.execute(
            "INSERT INTO runtime_credentials "
            "(id, token_hash, name, device_name, scope, owner_name, cred_type, platform, "
            " status, last_seen_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (cid, hashlib.sha256(f"{MARK}-{cid}".encode()).hexdigest(),
             f"{MARK}-cred-{cid}", f"{MARK}-device-{cid}", scope, owner,
             cred_type, platform, status, last_seen_at or None))


def _insert_provider(pid: str, *, platform: str = "cubesandbox",
                     cred_id: int = 0) -> None:
    with cursor_for("mgmt", write=True) as c:
        c.execute("DELETE FROM grape_t_sandbox_provider_config WHERE id=?", (pid,))
        c.execute(
            "INSERT INTO grape_t_sandbox_provider_config "
            "(id, name, platform, endpoint, api_key_enc, extra_config, enabled, "
            " max_sandboxes, runtime_credential_id, updated_by) "
            "VALUES (?,?,?,?,?,?,?,?,?,?)",
            (pid, pid, platform, f"https://{pid}.example.test", "", "{}", 1,
             10, int(cred_id or 0), MARK))


def _bind_worker(pid: str, cred_id: int) -> None:
    with cursor_for("mgmt", write=True) as c:
        c.execute(
            "INSERT INTO grape_t_sandbox_provider_workers "
            "(provider_id, credential_id, role, created_by, created_at) "
            "VALUES (?,?,?,?,?)", (pid, int(cred_id), "primary", MARK, NOW))


def _insert_template(tid: str, pid: str, *, template_ref: str,
                     probe: str = "pending", review: str = "draft",
                     source: str = "ready", engines: str = "[]") -> None:
    with cursor_for("mgmt", write=True) as c:
        c.execute("DELETE FROM grape_t_sandbox_templates WHERE id=?", (tid,))
        c.execute(
            "INSERT INTO grape_t_sandbox_templates "
            "(id, provider_id, name, template_id, alias, description, engines, "
            " preinstalled, disk_size_mb, enabled, created_at, updated_at, created_by, "
            " updated_by, review_status, source_status, probe_status) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (tid, pid, tid, template_ref, "", "", engines, "{}", 0, 1,
             NOW, NOW, MARK, MARK, review, source, probe))


def _insert_dead_letter_job(job_id: str, pid: str) -> None:
    with cursor_for("mgmt", write=True) as c:
        c.execute("DELETE FROM grape_t_sandbox_worker_jobs WHERE id=?", (job_id,))
        c.execute(
            "INSERT INTO grape_t_sandbox_worker_jobs "
            "(id, provider_id, template_db_id, status, attempt, max_attempts, error, "
            " created_at, updated_at, executor, job_type, payload_json, dead_letter_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (job_id, pid, "", "dead_letter", 3, 3, "authz fixture dead letter",
             NOW, NOW, "worker", "probe", "{}", NOW))


def _touch_online_worker() -> None:
    """在线 Worker 心跳刷新到当前时刻（executor TTL 窗口内）。"""
    with cursor_for("runtime", write=True) as c:
        c.execute("UPDATE runtime_credentials SET last_seen_at=? WHERE id=?",
                  (datetime.now(timezone.utc).isoformat(), ONLINE_CRED))


def _seed():
    _cleanup()
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO admin_accounts (username, password_hash, is_super, token_version) "
            "VALUES (?,?,1,0)", (ADMIN_NAME, ""))
        db.commit()
        admin_id = int(c.lastrowid)
    user = grape_account_db.create_grape_account(USER_NAME, email=None, password="pw-authz")
    assert isinstance(user, dict), user
    user_id = str(user["id"])

    # global（管理台可见）Provider + 在线 global Worker：过执行器预检，进入业务分支
    _insert_cred(ONLINE_CRED, scope="global", owner="admin", last_seen_at=NOW)
    _insert_provider(GLOBAL_PID)
    _bind_worker(GLOBAL_PID, ONLINE_CRED)
    _insert_provider(DELETE_PID)
    _insert_provider(DEVBOX_PID, platform="devbox")

    # user scope 凭据名下的 Provider：管理台不可见 → 跨账号 404
    _insert_cred(HIDDEN_CRED, scope="user", owner=OWNER_NAME)
    _insert_provider(HIDDEN_PID, cred_id=HIDDEN_CRED)
    _bind_worker(HIDDEN_PID, HIDDEN_CRED)

    # global active Worker 凭据（reissue / revoke 目标）
    _insert_cred(REISSUE_CRED, scope="global", owner="admin")
    _insert_cred(REVOKE_CRED, scope="global", owner="admin")

    _insert_template(PUB_TID, GLOBAL_PID, template_ref="ref-pub")
    _insert_template(DIS_TID, GLOBAL_PID, template_ref="ref-disable")
    _insert_template(DEL_TID, GLOBAL_PID, template_ref="ref-delete",
                     review="draft", source="missing")
    _insert_template(PROBE_TID, GLOBAL_PID, template_ref="ref-probe",
                     probe="ok", source="ready", engines='[{"engine": "hermes"}]')
    _insert_template(CLEAN_TID, GLOBAL_PID, template_ref="ref-cleanup",
                     review="draft", source="missing")
    _insert_template(HIDDEN_TID, HIDDEN_PID, template_ref="ref-hidden")

    _insert_dead_letter_job(DL_JOB, GLOBAL_PID)
    _insert_dead_letter_job(HIDDEN_JOB, HIDDEN_PID)

    return {"admin_id": admin_id, "user_id": user_id}


@pytest.fixture(scope="module")
def auth():
    seeded = _seed()
    admin_token = create_access_token(str(seeded["admin_id"]), ADMIN_NAME, 0, role="admin")
    user_token = create_access_token(seeded["user_id"], USER_NAME, 0)
    headers = {
        "admin": {"Authorization": f"Bearer {admin_token}"},
        "user": {"Authorization": f"Bearer {user_token}"},
        "anon": {},
    }
    from src.api.grape_server import app as mgmt_app  # devbox 只挂 mgmt 入口
    clients = {"main": TestClient(app), "mgmt": TestClient(mgmt_app)}
    _touch_online_worker()
    try:
        yield {"clients": clients, **headers}
    finally:
        _cleanup()


@pytest.fixture(autouse=True)
def _fresh_online_worker(auth):
    """每个用例前刷新执行器心跳：模块级 fixture 的 NOW 不能跨过心跳 TTL。

    用例矩阵里 scan/check/kill 的「管理员」态要过执行器预检，若模块整体耗时超过
    ``WORKER_HEARTBEAT_SEC``（默认 120s），预检会退化成 409，造成与实现无关的抖动。
    """
    _touch_online_worker()


# ---------------------------------------------------------------- case matrix

def _endpoint_specs():
    """(name, client_key, method, path, json_body)：每个端点的管理员可执行请求。"""
    dst = f"{ADMIN_PREFIX}/global-workers"
    dbx = f"{ADMIN_PREFIX}/sandbox-providers"
    return [
        ("publish", "main", "POST",
         f"{dst}/{GLOBAL_PID}/templates/{PUB_TID}/publish",
         {"engine_types": ["hermes"], "force": True}),
        ("disable", "main", "POST", f"{dst}/{GLOBAL_PID}/templates/{DIS_TID}/disable", None),
        ("delete", "main", "DELETE", f"{dst}/{GLOBAL_PID}/templates/{DEL_TID}", None),
        ("cleanup", "main", "POST", f"{dst}/{GLOBAL_PID}/templates/cleanup-missing", None),
        ("scan", "main", "POST", f"{dst}/{GLOBAL_PID}/scan-templates", None),
        ("check", "main", "POST",
         f"{dst}/{GLOBAL_PID}/templates/{PROBE_TID}/probe-jobs", {}),
        ("kill", "main", "POST", f"{dst}/{GLOBAL_PID}/sandboxes/sbx-authz-none/kill", None),
        ("redrive", "main", "POST", f"{dst}/dead-letter-jobs/{DL_JOB}/redrive", None),
        ("validate_cred", "mgmt", "POST", "/api/devbox/credentials/revalidate",
         {"provider_id": DEVBOX_PID}),
        ("reissue", "main", "POST", f"{dst}/{REISSUE_CRED}/reissue-command", {}),
        ("revoke", "main", "POST", f"{dst}/{REVOKE_CRED}/revoke", {}),
        ("provider_create", "main", "POST", dbx,
         {"name": f"{MARK}-created", "platform": "cubesandbox",
          "endpoint": "https://cube-authz.example.test", "api_key": "k-authz",
          "max_sandboxes": 3}),
        ("provider_update", "main", "PUT", f"{dbx}/{GLOBAL_PID}", {"max_sandboxes": 7}),
        ("provider_delete", "main", "DELETE", f"{dbx}/{DELETE_PID}", {"confirm": True}),
    ]


ROLES = ("anon", "user", "admin")


def _build_cases():
    cases = []
    for name, client_key, method, path, body in _endpoint_specs():
        for role in ROLES:
            cases.append({"name": name, "client": client_key, "role": role,
                          "method": method, "path": path, "json": body})
    return cases


CASES = _build_cases()

# 管理员态期望：2xx（ADMIN_OK）或该端点既有的业务错误码（ADMIN_BIZ）。
ADMIN_OK = {
    "publish": {200},
    "disable": {200},
    "delete": {200},
    "cleanup": {200},
    "scan": {200},
    "check": {200, 202},
    "kill": {200},
    "redrive": {200},
    "validate_cred": {200, 409},
    "reissue": {200},
    "revoke": {200},
    "provider_create": {200},
    "provider_update": {200},
    "provider_delete": {200},
}

# 业务错误码态：status -> 期望 error_code（None = 端点只保证业务码，不锁定具体码）。
ADMIN_BIZ = {
    "scan": {409: "NO_SCAN_EXECUTOR"},
    "check": {409: "NO_PROBE_EXECUTOR"},
    "kill": {404: "SANDBOX_NOT_FOUND", 409: "NO_KILL_EXECUTOR"},
    "redrive": {404: "JOB_NOT_FOUND"},
    "validate_cred": {400: None, 404: None, 409: None},
}


def _request(auth, case, headers):
    client = auth["clients"][case["client"]]
    return client.request(case["method"], case["path"], json=case["json"],
                          headers=headers)


def _detail(resp):
    body = resp.json()
    detail = body.get("detail") if isinstance(body, dict) else None
    return detail if isinstance(detail, dict) else body


def _assert_admin_body(name, resp):
    """管理员态的业务响应断言（证明请求真的穿过了鉴权进了业务分支）。"""
    body = resp.json()
    detail = _detail(resp)
    if name == "publish":
        assert body.get("review_status") == "published", body
        assert body.get("engines") == ["hermes"], body
    elif name == "disable":
        assert body.get("review_status") == "disabled" and body.get("enabled") is False, body
    elif name == "delete":
        assert body.get("deleted") is True and body.get("template_id") == DEL_TID, body
    elif name == "cleanup":
        assert int(body.get("deleted") or 0) >= 1, body
        assert {t["template_id"] for t in body.get("templates") or []} >= {CLEAN_TID}, body
    elif name == "scan":
        assert body.get("status") == "queued" and body.get("worker_job_id"), body
    elif name == "check":
        if resp.status_code == 202:
            assert body.get("job_id"), body
        else:
            assert body.get("cached") is True and body.get("engines"), body
    elif name == "redrive":
        assert body.get("redriven") is True and body.get("status") == "queued", body
    elif name == "validate_cred":
        assert detail.get("reason") in ("credential_missing", "api_key_missing"), body
    elif name == "reissue":
        assert str(body.get("token") or "").startswith("rta_"), body
    elif name == "revoke":
        assert body.get("revoked") is True and body.get("credential_deleted") is True, body
    elif name == "provider_update":
        assert int(body.get("max_sandboxes") or 0) == 7, body
    elif name == "provider_delete":
        assert body.get("deleted") is True and body.get("provider_id") == DELETE_PID, body


@pytest.mark.parametrize("case", CASES, ids=[f"{c['name']}-{c['role']}" for c in CASES])
def test_endpoint_authz_matrix(auth, case):
    """端点 × 三态：未认证 401 / 非管理员 403 / 管理员 2xx(或业务码)。"""
    resp = _request(auth, case, auth[case["role"]])

    if case["role"] == "anon":
        assert resp.status_code == 401, f"{case['name']} anon -> {resp.status_code}: {resp.text}"
        detail = _detail(resp)
        assert detail.get("code") == 401, detail
        assert detail.get("error_code") == "NOT_LOGGED_IN", detail
        assert detail.get("message"), detail
        return

    if case["role"] == "user":
        assert resp.status_code == 403, f"{case['name']} user -> {resp.status_code}: {resp.text}"
        detail = _detail(resp)
        assert detail.get("code") == 403, detail
        # 管理端 403 的既有形状：只有 code + message（无 error_code）。
        assert "error_code" not in detail, detail
        if case["name"] == "validate_cred":
            assert "管理员" in str(detail.get("message") or ""), detail
        else:
            assert detail.get("message") == "Admin only", detail
        return

    assert resp.status_code not in (401, 403), \
        f"{case['name']} admin must not be 401/403: {resp.status_code} {resp.text}"
    biz = ADMIN_BIZ.get(case["name"], {})
    expected_ok = ADMIN_OK[case["name"]]
    assert resp.status_code in expected_ok or resp.status_code in biz, \
        f"{case['name']} admin unexpected status {resp.status_code}: {resp.text}"

    if resp.status_code not in expected_ok:
        detail = _detail(resp)
        expect_code = biz[resp.status_code]
        if expect_code:
            assert detail.get("error_code") == expect_code, detail
        # 执行器预检错误把 string 码放在 detail.code；普通 HTTPException 放数字状态。
        assert detail.get("code") in (resp.status_code, expect_code), detail
        if case["name"] == "validate_cred":
            _assert_admin_body(case["name"], resp)
    else:
        _assert_admin_body(case["name"], resp)
    if case["name"] == "provider_create":
        created = str(resp.json().get("provider_id") or "")
        assert len(created) == 36, resp.text  # UUIDv7（new_row_uid）
        with cursor_for("mgmt", write=True) as c:
            c.execute("DELETE FROM grape_t_sandbox_provider_config WHERE id=?", (created,))


# ------------------------------------------------------- 跨账号 404（不泄露）

CROSS_ACCOUNT = [
    ("publish", "POST",
     f"{ADMIN_PREFIX}/global-workers/{HIDDEN_PID}/templates/{HIDDEN_TID}/publish",
     {"engine_types": ["hermes"], "force": True}),
    ("scan", "POST", f"{ADMIN_PREFIX}/global-workers/{HIDDEN_PID}/scan-templates", None),
    ("check", "POST",
     f"{ADMIN_PREFIX}/global-workers/{HIDDEN_PID}/templates/{HIDDEN_TID}/probe-jobs", {}),
]

CROSS_ACCOUNT_REDRIVE = (
    "POST", f"{ADMIN_PREFIX}/global-workers/dead-letter-jobs/{HIDDEN_JOB}/redrive")


def test_dead_letter_list_filters_hidden_provider_jobs(auth):
    _insert_dead_letter_job(DL_JOB, GLOBAL_PID)
    _insert_dead_letter_job(HIDDEN_JOB, HIDDEN_PID)
    resp = auth["clients"]["main"].get(
        f"{ADMIN_PREFIX}/global-workers/dead-letter-jobs", headers=auth["admin"])
    assert resp.status_code == 200, resp.text
    ids = {str(j.get("job_id") or "") for j in resp.json().get("jobs") or []}
    assert DL_JOB in ids, resp.text
    assert HIDDEN_JOB not in ids, "user scope Provider 的 job 不得出现在管理台列表"


def test_dead_letter_detail_hidden_provider_is_404(auth):
    resp = auth["clients"]["main"].get(
        f"{ADMIN_PREFIX}/global-workers/{HIDDEN_PID}/jobs/{HIDDEN_JOB}",
        headers=auth["admin"])
    assert resp.status_code != 403 and resp.status_code == 404, resp.text
    detail = _detail(resp)
    assert detail.get("code") == 404 and detail.get("error_code") == "JOB_NOT_FOUND", detail


def test_dead_letter_detail_visible_provider_ok(auth):
    _insert_dead_letter_job(DL_JOB, GLOBAL_PID)
    resp = auth["clients"]["main"].get(
        f"{ADMIN_PREFIX}/global-workers/{GLOBAL_PID}/jobs/{DL_JOB}",
        headers=auth["admin"])
    assert resp.status_code == 200, resp.text
    assert resp.json().get("job_id") == DL_JOB


@pytest.mark.parametrize("name,method,path,body", CROSS_ACCOUNT,
                         ids=[c[0] for c in CROSS_ACCOUNT])
def test_cross_account_provider_is_404(auth, name, method, path, body):
    """user scope 凭据名下的 Provider：管理台操作 → 404，不泄露存在性、不落 403。"""
    resp = auth["clients"]["main"].request(method, path, json=body, headers=auth["admin"])
    assert resp.status_code != 403, f"{name} 不得以 403 泄露归属: {resp.text}"
    assert resp.status_code == 404, f"{name} expected 404: {resp.status_code} {resp.text}"
    detail = _detail(resp)
    assert detail.get("code") == 404, detail
    assert detail.get("error_code") == "PROVIDER_NOT_FOUND", detail


def test_cross_account_redrive_is_404(auth):
    """redrive 的 job 归属同样不得跨 user scope Provider。

    归属闸已前置：``admin_redrive_job`` 先解析 job 的 Provider，再走
    ``_require_global_provider`` 三态判定；不可见一律按 404 JOB_NOT_FOUND 处理，
    不泄露跨账号 job 的存在性。
    """
    method, path = CROSS_ACCOUNT_REDRIVE
    resp = auth["clients"]["main"].request(method, path, json=None, headers=auth["admin"])
    assert resp.status_code != 200, ("跨账号 redrive 不得成功: " + resp.text)
    assert resp.status_code != 403, resp.text
    assert resp.status_code == 404, f"redrive expected 404: {resp.status_code} {resp.text}"
    detail = _detail(resp)
    assert detail.get("code") == 404, detail
    assert detail.get("error_code") == "JOB_NOT_FOUND", detail
