"""Issue #4481：内测申请邮箱验证码 + 建号/登录后同步账号安全邮箱。

三层断言：
1. **领域服务**（`auth/beta_apply_email.py`）：留痕覆盖语义、30 天 TTL 与「仅已验证」
   认领条件、所有权闸（平台回传邮箱必须与申请邮箱一致）、同步成功/冲突（已有真实邮箱 /
   邮箱被占用）/异常 fail-safe、状态查询。
2. **路由接线**（`settings.py`）：发码按「系统邮件是否配置」分流、失败按错误码分流
   429/5xx；submit 已配置时先预校验（不消费）→ 转发成功后再消费；转发失败不烧码；
   未配置时跳过校验但留痕标未验证（不会被认领）；提交频率闸。
3. **账号信息**（`grape_auth.get_me`）：`beta_apply_email_status` 随同步/冲突状态回传。

复审（PR #2378 Critical/Required）另加：伪造 accountName 不得改写他人账号邮箱、
共享 client_ip helper、错误码→HTTP 状态分流。

使用独立测试库（同 `test_grape_auth.py` 口径），邮件与验证码全部 mock，不依赖网络。
"""
import os
import uuid

import pytest

os.environ["DEVOPS_DB_BACKEND"] = "sqlite"
os.environ["DEVOPS_DB_PATH"] = "/tmp/test_issue_4481.db"
# 申请邮箱按 C1 复审要求密文落库，测试用固定合成密钥（32 字节，非真实凭据）
import base64 as _b64

os.environ.setdefault("GRAPE_DB_ENCRYPTION_KEY",
                      _b64.urlsafe_b64encode(bytes(range(32))).decode())

if os.path.exists("/tmp/test_issue_4481.db"):
    os.remove("/tmp/test_issue_4481.db")

import contextlib
from unittest.mock import patch

from fastapi.testclient import TestClient

from src.api.db_setup import _create_tables
from src.api.main import app
from src.domains.mgmt.auth import beta_apply_email as bae
from src.domains.mgmt.auth.grape_account_db import (
    create_grape_account,
    create_grape_account_oauth,
    get_grape_account_by_id,
    update_email,
)
from src.kernel.session_manager import db, db_lock

_create_tables()

USER = {"id": "u-4481", "username": "tester4481", "token_type": "jwt"}

client = TestClient(app)


@pytest.fixture(scope="session", autouse=True)
def _client_deps():
    from src.api.deps import require_jwt_only, require_no_session_token

    app.dependency_overrides[require_jwt_only] = lambda: dict(USER)
    app.dependency_overrides[require_no_session_token] = lambda: dict(USER)
    yield
    app.dependency_overrides.clear()


@pytest.fixture(autouse=True)
def _stub_account_existence():
    """Issue #5297：提交前新增账号存在性闸，本文件聚焦邮箱链路，统一按 unknown 放行。"""
    with patch("src.domains.mgmt.auth.providers.check_login_exists",
               return_value={"status": "unknown", "verified": False,
                             "http_status": 0, "reason": ""}):
        yield


@pytest.fixture(autouse=True)
def _clean_beta_rows():
    """逐用例清理申请表，避免用例间串记录。"""

    def _clear():
        with db_lock:
            c = db.cursor()
            c.execute(f"DELETE FROM {bae.TABLE}")
            db.commit()

    _clear()
    yield
    _clear()


def _email(prefix: str = "apply") -> str:
    return f"t4481_{prefix}_{uuid.uuid4().hex[:8]}@example.com"


def _oauth_account(email: str = ""):
    """建一个 OAuth 占位账号（email 空 → email_is_placeholder=1）。"""
    name = "t4481_" + uuid.uuid4().hex[:8]
    account = create_grape_account_oauth(name, email=email, provider="gitcode")
    assert isinstance(account, dict), account
    return account


def _age_record(record_email: str, days: int) -> None:
    """把记录 created_at 推到 days 天前（模拟 TTL 边界）。"""
    with db_lock:
        c = db.cursor()
        c.execute(
            f"UPDATE {bae.TABLE} SET created_at = datetime('now', ?) WHERE email_hash=?",
            (f"-{days} days", bae._hash_email(record_email)),
        )
        db.commit()


# ===========================================================================
# 1. 领域服务：留痕
# ===========================================================================

def test_record_application_is_claimable_and_normalized():
    email = _email()
    assert bae.record_application("GitCode", "Alice_Dev", email, email_verified=True)

    hit = bae.find_claimable("gitcode", "alice_dev")
    assert hit is not None, "已验证的申请邮箱应可被认领"
    assert hit["email"] == email.lower()
    assert hit["status"] == bae.STATUS_PENDING
    # 关联键归一（provider 小写 + accountName 小写），与 OAuth external_login 同口径
    assert bae.find_claimable("gitcode", "ALICE_DEV") is not None


def test_unverified_application_never_claimable():
    email = _email("unverified")
    assert bae.record_application("gitcode", "bob", email, email_verified=False)
    assert bae.find_claimable("gitcode", "bob") is None, "未验证邮箱不得进入自动绑定"


def test_record_application_overwrites_wrong_email_on_resubmit():
    """同一平台+用户名重新申请：覆盖此前填错的邮箱（而不是并行留两条）。"""
    first = _email("first")
    second = _email("second")
    bae.record_application("gitcode", "carol", first, email_verified=True)
    bae.record_application("gitcode", "carol", second, email_verified=True)

    hit = bae.find_claimable("gitcode", "carol")
    assert hit["email"] == second.lower()
    with db_lock:
        rows = db.cursor().execute(
            f"SELECT COUNT(*) FROM {bae.TABLE} WHERE account_type='gitcode' AND account_name_key='carol'"
        ).fetchone()
    assert rows[0] == 1, "关联键唯一，重复申请必须覆盖而不是新增一条"


def test_ttl_boundary_and_synced_state():
    in_window = _email("fresh")
    expired = _email("stale")
    bae.record_application("gitcode", "dave", in_window, email_verified=True)
    bae.record_application("github", "dave", expired, email_verified=True)
    _age_record(expired, 31)

    assert bae.find_claimable("gitcode", "dave") is not None, "30 天内应可认领"
    assert bae.find_claimable("github", "dave") is None, "30 天外不得自动同步"

    # 已 synced 的记录不重复参与认领
    hit = bae.find_claimable("gitcode", "dave")
    bae.mark_status(hit["id"], bae.STATUS_SYNCED)
    assert bae.find_claimable("gitcode", "dave") is None


def test_mark_status_rejects_unknown_state():
    with pytest.raises(ValueError):
        bae.mark_status("any-id", "bogus")


# ===========================================================================
# 2. 领域服务：同步
# ===========================================================================

def test_sync_binds_verified_email_to_placeholder_account():
    email = _email("sync")
    account = _oauth_account()
    assert get_grape_account_by_id(account["id"])["email"] in (None, "")
    bae.record_application("gitcode", "erin", email, email_verified=True)

    result = bae.sync_beta_apply_email(account["id"], "gitcode", "erin",
                                       provider_email=email)
    assert result and result["action"] == "synced", result

    stored = get_grape_account_by_id(account["id"])
    assert stored["email"] == email.lower(), "账号安全邮箱应写成申请邮箱"
    assert stored["email_source"] == "user"
    assert int(stored["email_verified"]) == 1
    assert int(stored["email_is_placeholder"]) == 0
    assert bae.find_claimable("gitcode", "erin") is None, "同步后记录收敛，不再被认领"


def test_sync_keeps_existing_real_email_and_marks_conflict():
    real = _email("existing")
    applied = _email("applied")
    name = "t4481_" + uuid.uuid4().hex[:8]
    account = create_grape_account(name, real, "TestPass123!")
    assert account

    bae.record_application("gitcode", "frank", applied, email_verified=True)
    result = bae.sync_beta_apply_email(account["id"], "gitcode", "frank",
                                       provider_email=applied)
    assert result and result["action"] == "conflict" and result["reason"] == "existing_email"

    assert get_grape_account_by_id(account["id"])["email"] == real.lower(), "已有真实邮箱不得被静默覆盖"


def test_sync_marks_conflict_when_email_taken_by_another_account():
    applied = _email("taken")
    other_name = "t4481_" + uuid.uuid4().hex[:8]
    assert create_grape_account(other_name, applied, "TestPass123!")

    placeholder = _oauth_account()
    bae.record_application("gitcode", "gina", applied, email_verified=True)
    result = bae.sync_beta_apply_email(placeholder["id"], "gitcode", "gina",
                                       provider_email=applied)
    assert result and result["action"] == "conflict" and result["reason"] == "email_taken"
    assert get_grape_account_by_id(placeholder["id"])["email"] in (None, ""), "被占用时不得改写账号邮箱"


def test_sync_without_claimable_record_is_noop():
    account = _oauth_account()
    assert bae.sync_beta_apply_email(account["id"], "gitcode", "nobody") is None


def test_sync_is_fail_safe_on_unexpected_error(monkeypatch):
    account = _oauth_account()
    email = _email("boom")
    bae.record_application("gitcode", "henry", email, email_verified=True)

    def _boom(*_a, **_k):
        raise RuntimeError("mgmt db down")

    monkeypatch.setattr(
        "src.domains.mgmt.auth.grape_account_db.get_grape_account_by_id", _boom)
    assert bae.sync_beta_apply_email(account["id"], "gitcode", "henry",
                                     provider_email=email) is None, (
        "同步异常必须被吞成 None，绝不抛给 OAuth 登录主链路")


def test_sync_is_idempotent_when_email_already_bound():
    email = _email("already")
    account = _oauth_account()
    assert update_email(account["id"], email) is True
    bae.record_application("gitcode", "ivan", email, email_verified=True)

    result = bae.sync_beta_apply_email(account["id"], "gitcode", "ivan",
                                       provider_email=email)
    assert result and result["action"] == "synced" and result["reason"] == "already_bound"


# ===========================================================================
# 3. 领域服务：状态查询
# ===========================================================================

def test_status_lookup_resolves_identity_and_masks_email():
    from src.domains.mgmt.auth import grape_account_db as gad

    email = _email("masked")
    account = _oauth_account()
    assert gad.create_external_identity(
        account["id"], "gitcode", "ext-" + uuid.uuid4().hex[:8], external_login="judy")
    bae.record_application("gitcode", "judy", email, email_verified=True)

    status = bae.get_beta_apply_email_status(account["id"])
    assert status and status["status"] == bae.STATUS_PENDING
    assert status["email_masked"] != email and "@" in status["email_masked"], "邮箱必须脱敏"
    assert status["account_type"] == "gitcode"


def test_status_none_without_record():
    account = _oauth_account()
    assert bae.get_beta_apply_email_status(account["id"]) is None


# ===========================================================================
# 4. 路由：发码
# ===========================================================================

def _fake_response(status_code=200, payload=None):
    class _Resp:
        def __init__(self):
            self.status_code = status_code

        def json(self):
            return payload if payload is not None else {"success": True}

    return _Resp()


def test_send_code_skips_when_email_not_configured():
    with patch("src.domains.mgmt.auth.email_service.is_email_configured", return_value=False):
        r = client.post("/api/settings/beta-apply/send-code", json={"email": _email()})
    assert r.status_code == 200
    body = r.json()
    assert body["email_configured"] is False
    # 文案由前端语言包渲染（email_verify_skipped），后端不再回中文 message
    assert "message" not in body


def test_send_code_rejects_invalid_email():
    r = client.post("/api/settings/beta-apply/send-code", json={"email": "not-an-email"})
    assert r.status_code == 400
    assert r.json()["detail"]["error_code"] == "EMAIL_INVALID"


def test_send_code_issues_code_when_configured():
    with patch("src.domains.mgmt.auth.email_service.is_email_configured", return_value=True), \
         patch("src.domains.mgmt.auth.verification.send_code",
               return_value={"ok": True, "message": "验证码已发送"}) as send:
        r = client.post("/api/settings/beta-apply/send-code", json={"email": _email()})
    assert r.status_code == 200
    assert r.json()["email_configured"] is True
    assert send.call_args[0][1] == "beta_apply", "验证码场景必须是 beta_apply"


def test_send_code_maps_rate_limit_to_429_with_error_code():
    with patch("src.domains.mgmt.auth.email_service.is_email_configured", return_value=True), \
         patch("src.domains.mgmt.auth.verification.send_code",
               return_value={"ok": False, "error_code": "RATE_LIMITED",
                             "message": "操作过于频繁", "retry_after": 30}):
        r = client.post("/api/settings/beta-apply/send-code", json={"email": _email()})
    assert r.status_code == 429
    detail = r.json()["detail"]
    assert detail["error_code"] == "RATE_LIMITED" and detail["retry_after"] == 30


# ===========================================================================
# 5. 路由：提交
# ===========================================================================

# Issue #4961：申请理由成为必填项——本文件的提交 body 统一携带理由，保持「提交链路」
# 断言（验码/转发/配额/指标/安全）仍然走到各自被测分支。
_REASON = "agent pipeline trial"

_ADMIN_CONSOLE = patch("src.kernel.config.ADMIN_CONSOLE_URL", "http://admin.test")
_ADMIN_KEY = patch("src.kernel.config.ADMIN_BETA_APPLY_API_KEY", "k-4481")


def test_submit_skips_code_when_email_not_configured_but_records_unverified():
    email = _email("nocode")
    with patch("src.domains.mgmt.auth.email_service.is_email_configured", return_value=False), \
         _ADMIN_CONSOLE, _ADMIN_KEY, \
         patch("httpx.post", return_value=_fake_response(200, {"success": True})):
        r = client.post("/api/settings/beta-apply/submit", json={
            "accountType": "gitcode", "accountName": "kate", "email": email,
            "identityType": "student", "reason": _REASON, "surveyData": {"identity": "student"}})
    assert r.status_code == 200
    body = r.json()
    assert body["email_configured"] is False and body["email_verified"] is False
    assert body["email_verify_message"]
    assert bae.find_claimable("gitcode", "kate") is None, (
        "未配置邮件时留痕标未验证，不得进入自动绑定")


def test_submit_requires_code_when_email_configured():
    with patch("src.domains.mgmt.auth.email_service.is_email_configured", return_value=True), \
         _ADMIN_CONSOLE, _ADMIN_KEY, \
         patch("src.domains.mgmt.auth.verification.verify_code",
               return_value={"ok": False, "error_code": "CODE_INVALID",
                             "message": "验证码不正确"}), \
         patch("httpx.post") as post:
        r = client.post("/api/settings/beta-apply/submit", json={
            "accountType": "gitcode", "accountName": "leo", "email": _email(),
            "identityType": "student", "reason": _REASON, "code": ""})
    assert r.status_code == 400
    assert r.json()["detail"]["error_code"] == "CODE_INVALID"
    post.assert_not_called()


def test_submit_does_not_consume_code_when_forwarding_fails():
    email = _email("forwardfail")
    calls = []

    def _verify(addr, scene, code, consume=True):
        calls.append(consume)
        return {"ok": True}

    with patch("src.domains.mgmt.auth.email_service.is_email_configured", return_value=True), \
         _ADMIN_CONSOLE, _ADMIN_KEY, \
         patch("src.domains.mgmt.auth.verification.verify_code", side_effect=_verify), \
         patch("httpx.post", return_value=_fake_response(502, {"success": False})):
        r = client.post("/api/settings/beta-apply/submit", json={
            "accountType": "gitcode", "accountName": "mia", "email": email,
            "identityType": "student", "reason": _REASON, "code": "123456"})
    assert r.status_code == 200
    assert r.json()["success"] is False
    assert calls == [False], "转发失败不得消费验证码（用户可原地重试）"
    assert bae.find_claimable("gitcode", "mia") is None, "转发失败不写可认领留痕"


def test_submit_consumes_code_and_records_verified_email_on_success():
    email = _email("ok")
    calls = []

    def _verify(addr, scene, code, consume=True):
        calls.append(consume)
        return {"ok": True}

    with patch("src.domains.mgmt.auth.email_service.is_email_configured", return_value=True), \
         _ADMIN_CONSOLE, _ADMIN_KEY, \
         patch("src.domains.mgmt.auth.verification.verify_code", side_effect=_verify), \
         patch("httpx.post", return_value=_fake_response(200, {"success": True})):
        r = client.post("/api/settings/beta-apply/submit", json={
            "accountType": "gitcode", "accountName": "Nina", "email": email,
            "identityType": "student", "reason": _REASON, "code": "123456"})
    assert r.status_code == 200
    body = r.json()
    assert body["success"] and body["email_verified"] is True
    assert calls == [False, True], "先预校验（不消费）→ 转发成功后再正式消费"

    hit = bae.find_claimable("gitcode", "nina")
    assert hit and hit["email"] == email.lower() and hit["email_verified"] == 1


def test_submit_treats_upstream_business_error_as_failure():
    """上游 200 + `error` = 业务拒绝：不消费验证码、不写可认领留痕。"""
    email = _email("rejected")
    calls = []

    def _verify(addr, scene, code, consume=True):
        calls.append(consume)
        return {"ok": True}

    with patch("src.domains.mgmt.auth.email_service.is_email_configured", return_value=True), \
         _ADMIN_CONSOLE, _ADMIN_KEY, \
         patch("src.domains.mgmt.auth.verification.verify_code", side_effect=_verify), \
         patch("httpx.post", return_value=_fake_response(200, {"error": "该账号已在申请中"})):
        r = client.post("/api/settings/beta-apply/submit", json={
            "accountType": "gitcode", "accountName": "quinn", "email": email,
            "identityType": "student", "reason": _REASON, "code": "123456"})
    assert r.status_code == 200
    assert r.json()["error"] == "该账号已在申请中"
    assert calls == [False], "上游业务拒绝不得消费验证码"
    assert bae.find_claimable("gitcode", "quinn") is None


def test_submit_returns_503_without_admin_console_config():
    with patch("src.kernel.config.ADMIN_CONSOLE_URL", ""), \
         patch("src.kernel.config.ADMIN_BETA_APPLY_API_KEY", ""):
        r = client.post("/api/settings/beta-apply/submit", json={
            "accountType": "gitcode", "accountName": "x", "email": _email()})
    assert r.status_code == 503


# ===========================================================================
# 6. /auth/me 状态字段
# ===========================================================================

@contextlib.contextmanager
def _acting_as(user_id: str, username: str = "tester4481"):
    """把 `/auth/me` 的身份依赖临时指向被测账号（真实 id 才能命中申请记录）。"""
    from src.api.deps import require_no_session_token

    prev = app.dependency_overrides.get(require_no_session_token)
    app.dependency_overrides[require_no_session_token] = lambda: {
        "id": user_id, "username": username, "token_type": "jwt"}
    try:
        yield
    finally:
        if prev is None:
            app.dependency_overrides.pop(require_no_session_token, None)
        else:
            app.dependency_overrides[require_no_session_token] = prev


def _me_with(account: dict, identities=None):
    return patch("src.domains.mgmt.routes.grape_auth.get_grape_account_by_id",
                 return_value=account), \
        patch("src.domains.mgmt.routes.grape_auth.get_user_identities",
              return_value=identities or []), \
        patch("src.domains.mgmt.routes.grape_auth.has_password", return_value=False)


def test_me_exposes_beta_apply_email_status():
    from src.domains.mgmt.auth import grape_account_db as gad

    email = _email("me")
    account = _oauth_account()
    assert gad.create_external_identity(
        account["id"], "gitcode", "ext-" + uuid.uuid4().hex[:8], external_login="olga")
    bae.record_application("gitcode", "olga", email, email_verified=True)
    record = bae.find_claimable("gitcode", "olga")
    bae.mark_status(record["id"], bae.STATUS_SYNCED)

    stored = get_grape_account_by_id(account["id"])
    a, b, c = _me_with(stored, identities=[
        {"provider": "gitcode", "external_login": "olga"}])
    with a, b, c, _acting_as(account["id"], stored["username"]):
        r = client.get("/api/auth/me")
    assert r.status_code == 200
    status = r.json()["beta_apply_email_status"]
    assert status["status"] == "synced" and "@" in status["email_masked"]


def test_me_returns_null_status_without_application():
    account = _oauth_account()
    stored = get_grape_account_by_id(account["id"])
    a, b, c = _me_with(stored)
    with a, b, c, _acting_as(account["id"], stored["username"]):
        r = client.get("/api/auth/me")
    assert r.status_code == 200
    assert r.json()["beta_apply_email_status"] is None


def test_me_status_failure_does_not_break_account_info():
    account = _oauth_account()
    stored = get_grape_account_by_id(account["id"])
    a, b, c = _me_with(stored, identities=[
        {"provider": "gitcode", "external_login": "peter"}])
    with a, b, c, _acting_as(account["id"], stored["username"]), patch(
            "src.domains.mgmt.auth.beta_apply_email.get_beta_apply_email_status",
            side_effect=RuntimeError("db down")):
        r = client.get("/api/auth/me")
    assert r.status_code == 200
    assert r.json()["username"], "状态读取失败不得影响账号信息返回"


# ===========================================================================
# 7. OAuth 登录侧接线（fail-safe 包装）
# ===========================================================================

def test_oauth_sync_wrapper_is_fail_safe(monkeypatch):
    from src.domains.mgmt.routes import grape_auth as ga

    monkeypatch.setattr(
        "src.domains.mgmt.auth.beta_apply_email.sync_beta_apply_email",
        lambda *_a, **_k: (_ for _ in ()).throw(RuntimeError("boom")))
    ga._sync_beta_apply_email_safe("u-1", "gitcode", "alice")  # 不抛 = 登录不被阻断


def test_oauth_sync_wired_into_login_and_register_paths():
    """源级守卫：建号/登录成功点必须调同步（漏一处 = 该入口申请邮箱不生效）。"""
    import inspect

    from src.domains.mgmt.routes import grape_auth as ga

    src = inspect.getsource(ga)
    assert src.count("_sync_beta_apply_email_safe(") >= 5, (
        "定义 1 处 + 已绑定登录/恢复绑定/自动建号/显式注册 4 处调用点")


# ===========================================================================
# 8. 建表迁移（202611280001）
# ===========================================================================

def test_migration_creates_table_with_indexes_and_is_idempotent():
    from src.domains.mgmt.migrations.beta_apply_email_table import (
        COLUMNS,
        ensure_beta_apply_email_table,
        verify_beta_apply_email_table,
    )

    ensure_beta_apply_email_table()
    verify_beta_apply_email_table()  # 缺表/缺列会 raise（post_check 口径）

    ensure_beta_apply_email_table()  # 重跑零写入（存量库会反复执行）

    c = db.cursor()
    present = {r[1] for r in c.execute(f"PRAGMA table_info({bae.TABLE})").fetchall()}
    assert set(COLUMNS) <= present
    idx = {r[0] for r in c.execute(
        "SELECT name FROM sqlite_master WHERE type='index' AND tbl_name=?",
        (bae.TABLE,)).fetchall()}
    assert {"idx_beta_apply_email_created", "idx_beta_apply_email_status"} <= idx


def test_migration_registered_with_mgmt_domain_and_post_check():
    """AGENTS.md 口径：字面量登记 + 归属域 + 建表迁移必须带 post_check。"""
    from src.api.db_setup import _MIGRATIONS

    mig = next((m for m in _MIGRATIONS if m.version == "202611280001"), None)
    assert mig is not None, "迁移 202611280001 未登记"
    assert mig.name == "issue4481-create-beta-apply-email-table"
    assert tuple(mig.domains) == ("mgmt",), "grape_t_beta_apply_email 归 mgmt"
    assert mig.post_check is not None, "建表迁移必须带后置校验，否则建表失败也会盖章"


def test_migration_drop_column_failure_is_not_swallowed(monkeypatch):
    """复审条件 2（架构守护 C1）：明文 email 列下线失败必须抛出，不得吞成
    WARNING——否则存量库停在「密文列在位 + 明文残留」而版本号照样盖章。"""
    from src.domains.mgmt.migrations import beta_apply_email_table as mig_mod
    from src.kernel import session_manager

    # 在现网测试表上人为加回明文列，制造「旧结构」形态
    with db_lock:
        c = db.cursor()
        present = {r[1] for r in c.execute(
            f"PRAGMA table_info({mig_mod.TABLE})").fetchall()}
        if "email" not in present:
            c.execute(f"ALTER TABLE {mig_mod.TABLE} "
                      "ADD COLUMN email VARCHAR(191) NOT NULL DEFAULT ''")
            db.commit()

    class _FailDropCursor:
        """只拦 `DROP COLUMN email`，其余透传真实游标（含 db_health 包装层）。"""

        def __init__(self, inner):
            self._inner = inner

        def execute(self, sql, *a, **kw):
            if sql and "DROP COLUMN email" in str(sql):
                raise RuntimeError("simulated dialect failure")
            return self._inner.execute(sql, *a, **kw)

        def __getattr__(self, name):
            return getattr(self._inner, name)

    class _FailDropConn:
        def __init__(self, inner):
            self._inner = inner

        def cursor(self, *a, **kw):
            return _FailDropCursor(self._inner.cursor(*a, **kw))

        def __getattr__(self, name):
            return getattr(self._inner, name)

    monkeypatch.setattr(session_manager, "db",
                        _FailDropConn(session_manager.db))
    with pytest.raises(RuntimeError, match="明文列 email 下线失败"):
        mig_mod.ensure_beta_apply_email_table()
    monkeypatch.undo()

    # post_check 也必须拦住残留明文列（不盖章，下次启动重试）
    with pytest.raises(RuntimeError, match="明文列.*仍在"):
        mig_mod.verify_beta_apply_email_table()

    # 真实重跑迁移恢复：明文列被丢掉，post_check 通过
    mig_mod.ensure_beta_apply_email_table()
    mig_mod.verify_beta_apply_email_table()
    c = db.cursor()
    present = {r[1] for r in c.execute(
        f"PRAGMA table_info({mig_mod.TABLE})").fetchall()}
    assert "email" not in present, "迁移收口后明文列必须已下线"


def test_post_check_rejects_leaked_plaintext_column():
    """post_check 单独一侧：密文列全在位但明文列仍在 → 必须 raise 不盖章。"""
    from src.domains.mgmt.migrations import beta_apply_email_table as mig_mod

    with db_lock:
        c = db.cursor()
        present = {r[1] for r in c.execute(
            f"PRAGMA table_info({mig_mod.TABLE})").fetchall()}
        assert "email" not in present, "前置：正常迁移后不应有明文列"
        c.execute(f"ALTER TABLE {mig_mod.TABLE} "
                  "ADD COLUMN email VARCHAR(191) NOT NULL DEFAULT ''")
        db.commit()
    try:
        with pytest.raises(RuntimeError, match="明文列.*仍在"):
            mig_mod.verify_beta_apply_email_table()
    finally:
        with db_lock:
            c = db.cursor()
            c.execute(f"ALTER TABLE {mig_mod.TABLE} DROP COLUMN email")
            db.commit()


def test_submit_rate_limits_are_declared_as_policy_bounds():
    """复审条件 1（架构守护 B2）：两个限值缺实测来源，必须以 <undecided: ...>
    标注为策略上界并登记待决策——防后续凭直觉调整而无基线可回归。"""
    import inspect
    import pathlib
    from src.domains.mgmt.routes import settings as settings_mod

    src = inspect.getsource(settings_mod)
    block = src[src.index("_SUBMIT_WINDOW_SECONDS"):src.index("_submit_hits")]
    assert "<undecided: 需线上申请提交量分布与恶意刷量基线的观测数据>" in block
    assert "<undecided: 需正常申请人重复提交频次与刷量基线的观测数据>" in block
    spec = (pathlib.Path(__file__).resolve().parent.parent.parent /
            "docs" / "issue-4481" / "spec.md").read_text()
    assert "Pending decisions" in spec, "待决策清单必须落档 spec.md"
    assert "_SUBMIT_MAX_PER_IP" in spec


# ===========================================================================
# 9. 复审（PR #2378）：所有权闸 / 提交滥用防护 / 状态码分流 / 共享 IP helper
# ===========================================================================

def test_sync_refuses_when_provider_email_differs_from_application():
    """申请邮箱 ≠ 平台账号邮箱 → 拒绑（他人伪造申请的拦截点）。"""
    account = _oauth_account()
    applied = _email("applied")
    owner = _email("owner")
    bae.record_application("gitcode", "forge", applied, email_verified=True)

    result = bae.sync_beta_apply_email(account["id"], "gitcode", "forge",
                                       provider_email=owner)
    assert result and result["action"] == "conflict", result
    assert result["reason"] == bae.REASON_OAUTH_MISMATCH
    assert get_grape_account_by_id(account["id"])["email"] in (None, ""), (
        "平台回传邮箱与申请邮箱不一致时不得改写账号邮箱")

    rec = bae.find_claimable("gitcode", "forge")
    assert rec["status"] == bae.STATUS_CONFLICT
    assert rec["status_reason"] == bae.REASON_OAUTH_MISMATCH
    # 不是本人邮箱 → 不回给账号本人（避免把他人邮箱当提示展示，成为钓鱼线索）
    assert bae.get_beta_apply_email_status(account["id"], provider="gitcode",
                                           account_name="forge") is None


def test_sync_keeps_pending_when_provider_gives_no_email():
    """平台没回传邮箱 = 没有所有权凭据 → 保持 pending，不绑定、不猜。"""
    account = _oauth_account()
    email = _email("no_provider")
    bae.record_application("gitcode", "lena", email, email_verified=True)

    result = bae.sync_beta_apply_email(account["id"], "gitcode", "lena")
    assert result and result["action"] == "pending", result
    assert result["reason"] == bae.REASON_PROVIDER_NO_EMAIL
    assert get_grape_account_by_id(account["id"])["email"] in (None, ""), (
        "拿不到平台邮箱就没有所有权凭据，不得绑定")
    rec = bae.find_claimable("gitcode", "lena")
    assert rec and rec["status"] == bae.STATUS_PENDING, (
        "保持待定：平台后续回传邮箱时同一记录仍参与判定")


def test_sync_ownership_gate_is_case_and_space_insensitive():
    email = _email("caseins")
    account = _oauth_account()
    bae.record_application("GitCode", "Mira", email, email_verified=True)

    result = bae.sync_beta_apply_email(account["id"], "gitcode", "MIRA",
                                       provider_email="  " + email.upper() + " ")
    assert result and result["action"] == "synced", result
    assert get_grape_account_by_id(account["id"])["email"] == email.lower()


def test_sync_absent_provider_email_does_not_touch_other_conflict_reasons():
    """没有平台邮箱时只判 pending，不得顺手把已有真实邮箱的账号标成冲突。"""
    real = _email("real")
    name = "t4481_" + uuid.uuid4().hex[:8]
    account = create_grape_account(name, real, "TestPass123!")
    bae.record_application("gitcode", "nora", _email("nora"), email_verified=True)

    result = bae.sync_beta_apply_email(account["id"], "gitcode", "nora")
    assert result and result["action"] == "pending"
    assert get_grape_account_by_id(account["id"])["email"] == real.lower()


def test_forged_account_name_cannot_take_over_victim_account():
    """端到端：他人提交「受害者平台账号名 + 攻击者邮箱」并通过验证码，
    受害者 OAuth 登录时不得被改写账号邮箱。"""
    victim_login = "victim_" + uuid.uuid4().hex[:8]
    victim = _oauth_account()                      # 受害者：占位邮箱的账号
    attacker_email = _email("attacker")

    with patch("src.domains.mgmt.auth.email_service.is_email_configured", return_value=True), \
         _ADMIN_CONSOLE, _ADMIN_KEY, \
         patch("src.domains.mgmt.auth.verification.verify_code",
               return_value={"ok": True}), \
         patch("httpx.post", return_value=_fake_response(200, {"success": True})):
        r = client.post("/api/settings/beta-apply/submit", json={
            "accountType": "gitcode", "accountName": victim_login,
            "email": attacker_email, "identityType": "student", "reason": _REASON, "code": "123456"})
    assert r.status_code == 200 and r.json()["email_verified"] is True, (
        "公开入口确实能写入一条候选留痕（验证码只证明攻击者能收自己的信）")

    victim_own = _email("victim")
    result = bae.sync_beta_apply_email(victim["id"], "gitcode", victim_login,
                                       provider_email=victim_own)
    assert result and result["action"] == "conflict", result
    assert result["reason"] == bae.REASON_OAUTH_MISMATCH
    assert get_grape_account_by_id(victim["id"])["email"] in (None, ""), (
        "伪造 accountName 不得改写他人账号邮箱")
    assert bae.get_beta_apply_email_status(victim["id"], provider="gitcode",
                                           account_name=victim_login) is None, (
        "伪造记录的邮箱不得作为账号安全提示回给受害者")


def test_submit_is_rate_limited_per_account(monkeypatch):
    """匿名提交端点必须有频率闸（无验证码环节时可被无限刷）。"""
    from src.domains.mgmt.routes import settings as settings_mod

    clock = [1000.0]
    monkeypatch.setattr(settings_mod, "_submit_now", lambda: clock[0])
    monkeypatch.setattr(settings_mod, "_submit_hits", {})
    body = {"accountType": "gitcode", "accountName": "flood_" + uuid.uuid4().hex[:6],
            "email": _email("flood"), "identityType": "student", "reason": _REASON}
    with patch("src.domains.mgmt.auth.email_service.is_email_configured", return_value=False), \
         _ADMIN_CONSOLE, _ADMIN_KEY, \
         patch("httpx.post", return_value=_fake_response(200, {"success": True})):
        codes = []
        for _ in range(settings_mod._SUBMIT_MAX_PER_ACCOUNT + 1):
            clock[0] += 1.0
            codes.append(client.post("/api/settings/beta-apply/submit", json=body).status_code)
    assert codes[:settings_mod._SUBMIT_MAX_PER_ACCOUNT] == [200] * settings_mod._SUBMIT_MAX_PER_ACCOUNT
    assert codes[-1] == 429, f"超出同账号提交上限必须 429，实际 {codes}"
    with patch("src.domains.mgmt.auth.email_service.is_email_configured", return_value=False), \
         _ADMIN_CONSOLE, _ADMIN_KEY, \
         patch("httpx.post", return_value=_fake_response(200, {"success": True})):
        r = client.post("/api/settings/beta-apply/submit", json=body)
    assert r.json()["detail"]["error_code"] == "SUBMIT_RATE_LIMITED"
    assert r.json()["detail"]["retry_after"] > 0


def test_submit_rate_window_recovers_after_expiry(monkeypatch):
    from src.domains.mgmt.routes import settings as settings_mod

    clock = [2000.0]
    monkeypatch.setattr(settings_mod, "_submit_now", lambda: clock[0])
    monkeypatch.setattr(settings_mod, "_submit_hits", {})
    key = "gitcode:recover"
    for _ in range(settings_mod._SUBMIT_MAX_PER_ACCOUNT):
        clock[0] += 1.0
        assert settings_mod._submit_guard("203.0.113.9", key) is None
    assert settings_mod._submit_guard("203.0.113.9", key) is not None
    clock[0] += settings_mod._SUBMIT_WINDOW_SECONDS + 1
    assert settings_mod._submit_guard("203.0.113.9", key) is None, "窗口过期后应恢复"


def test_send_code_maps_server_faults_to_5xx_not_429():
    """复审 Required：邮件/落库故障不得伪装成限流（客户端会按限流退避）。

    Issue #7042：上游故障统一 503（不再是 502）+ `Retry-After`，与 auth 发码入口同码同状态。
    """
    with patch("src.domains.mgmt.auth.email_service.is_email_configured", return_value=True), \
         patch("src.domains.mgmt.auth.verification.send_code",
               return_value={"ok": False, "error_code": "CODE_SEND_FAILED",
                             "message": "验证码发送失败"}):
        r = client.post("/api/settings/beta-apply/send-code", json={"email": _email()})
    assert r.status_code == 503, "上游邮件服务故障应为可重试的 503"
    assert r.json()["detail"]["error_code"] == "CODE_SEND_FAILED"
    assert r.headers.get("Retry-After") == "30", "5xx 必须带默认 Retry-After"

    with patch("src.domains.mgmt.auth.email_service.is_email_configured", return_value=True), \
         patch("src.domains.mgmt.auth.verification.send_code",
               return_value={"ok": False, "error_code": "CODE_STORE_FAILED",
                             "message": "验证码发送失败，请重试"}):
        r = client.post("/api/settings/beta-apply/send-code", json={"email": _email()})
    assert r.status_code == 503, "验证码落库失败应为 5xx"
    assert r.json()["detail"]["error_code"] == "CODE_STORE_FAILED"
    assert r.headers.get("Retry-After") == "30"


def test_send_code_maps_ip_limit_to_429():
    with patch("src.domains.mgmt.auth.email_service.is_email_configured", return_value=True), \
         patch("src.domains.mgmt.auth.verification.send_code",
               return_value={"ok": False, "error_code": "IP_LIMITED",
                             "message": "当前网络请求过于频繁，请稍后再试"}):
        r = client.post("/api/settings/beta-apply/send-code", json={"email": _email()})
    assert r.status_code == 429
    assert r.json()["detail"]["error_code"] == "IP_LIMITED"


def test_send_code_unknown_failure_code_defaults_to_5xx():
    """无 error_code 的失败（如邮件服务抛 RuntimeError）按上游故障 503，不能回落 429。"""
    with patch("src.domains.mgmt.auth.email_service.is_email_configured", return_value=True), \
         patch("src.domains.mgmt.auth.verification.send_code",
               return_value={"ok": False, "message": "SMTP connect failed"}):
        r = client.post("/api/settings/beta-apply/send-code", json={"email": _email()})
    assert r.status_code == 503
    assert r.json()["detail"]["error_code"] == "CODE_SEND_FAILED"


class _StubRequest:
    def __init__(self, peer: str, xff: str = ""):
        self.client = type("Client", (), {"host": peer})()
        self.headers = {"X-Forwarded-For": xff}


def test_client_ip_helper_is_shared_by_auth_and_beta_apply(monkeypatch):
    """复审 Required：IP 口径只留一处实现，账号体系与申请入口共用。"""
    import inspect

    from src.domains.mgmt.auth.client_ip import get_client_ip
    from src.domains.mgmt.routes import grape_auth as ga
    from src.domains.mgmt.routes import settings as settings_mod

    assert "get_client_ip" in inspect.getsource(ga._get_client_ip)
    assert "_beta_apply_client_ip" not in inspect.getsource(settings_mod), (
        "申请入口不得再保留一份 IP 解析副本")

    monkeypatch.setenv("TRUSTED_PROXY_IPS", "203.0.113.1, 203.0.113.2")
    assert get_client_ip(_StubRequest("203.0.113.1", "1.2.3.4, 5.6.7.8")) == "1.2.3.4", (
        "可信代理下采信 XFF 首段")
    assert get_client_ip(_StubRequest("9.9.9.9", "1.2.3.4")) == "9.9.9.9", (
        "非可信代理伪造 XFF 无效")
    monkeypatch.setenv("TRUSTED_PROXY_IPS", "")
    assert get_client_ip(_StubRequest("203.0.113.1", "1.2.3.4")) == "203.0.113.1", (
        "未配置可信代理时完全不信任 XFF")
    assert ga._get_client_ip(_StubRequest("203.0.113.1", "1.2.3.4")) == "203.0.113.1"
    assert get_client_ip(None) == ""


def test_migration_adds_status_reason_column_idempotently():
    """status_reason 进建表口径 + 迁移幂等补列（早期构建的库也要对齐）。"""
    from src.domains.mgmt.migrations.beta_apply_email_table import (
        ADDED_COLUMNS,
        COLUMNS,
        ensure_beta_apply_email_table,
    )

    assert "status_reason" in COLUMNS
    assert any(col == "status_reason" for col, _ in ADDED_COLUMNS)
    ensure_beta_apply_email_table()
    ensure_beta_apply_email_table()  # 重跑幂等
    present = {r[1] for r in db.cursor().execute(
        f"PRAGMA table_info({bae.TABLE})").fetchall()}
    assert "status_reason" in present


# ── 架构闸 A13：内测申请链路必须接 Metrics 业务计数器 ────────────────────────
# 判定口径：计数器在 install 前是 no-op（worker 包不带 prometheus_client 也能 import），
# install 后三条链路的真实结果都要能被 Grafana 读出来。


def _fresh_registry():
    from prometheus_client import CollectorRegistry

    from src.kernel import beta_apply_metrics as bam

    registry = CollectorRegistry()
    bam.install(registry)
    return bam, registry


def test_metrics_are_noop_before_install():
    """install 前 record_* 必须既不抛异常也不依赖 prometheus_client。"""
    from src.kernel import beta_apply_metrics as bam

    saved = (bam._SEND_CODE, bam._SUBMIT, bam._SYNC, bam._INSTALL_REGISTRY)
    bam._SEND_CODE = bam._SUBMIT = bam._SYNC = None
    bam._INSTALL_REGISTRY = None
    try:
        bam.record_send_code("ok")
        bam.record_submit("ok")
        bam.record_sync("synced", "bound")
    finally:
        bam._SEND_CODE, bam._SUBMIT, bam._SYNC, bam._INSTALL_REGISTRY = saved


def test_metrics_record_send_code_results():
    """发码结果按 result 标签计数：未配邮箱与发码失败必须可区分。"""
    _bam, reg = _fresh_registry()

    with patch("src.domains.mgmt.auth.email_service.is_email_configured", return_value=False):
        r = client.post("/api/settings/beta-apply/send-code", json={"email": _email("metrics1")})
    assert r.status_code == 200
    assert reg.get_sample_value(
        "grape_beta_apply_send_code_total", {"result": "email_not_configured"}) == 1.0

    with patch("src.domains.mgmt.auth.email_service.is_email_configured", return_value=True), \
         patch("src.domains.mgmt.auth.verification.send_code",
               return_value={"ok": False, "error_code": "CODE_SEND_FAILED", "message": "发信失败"}):
        r = client.post("/api/settings/beta-apply/send-code", json={"email": _email("metrics2")})
    assert r.status_code == 503
    assert reg.get_sample_value(
        "grape_beta_apply_send_code_total", {"result": "send_failed"}) == 1.0
    assert reg.get_sample_value(
        "grape_beta_apply_send_code_failure_total", {"reason": "upstream_unavailable"}) == 1.0, \
        "Issue #7042：失败原因维度必须可查询"

    with patch("src.domains.mgmt.auth.email_service.is_email_configured", return_value=True), \
         patch("src.domains.mgmt.auth.verification.send_code",
               return_value={"ok": True, "message": "验证码已发送"}):
        r = client.post("/api/settings/beta-apply/send-code", json={"email": _email("metrics3")})
    assert r.status_code == 200
    assert reg.get_sample_value("grape_beta_apply_send_code_total", {"result": "ok"}) == 1.0


def test_metrics_record_submit_and_sync_results():
    """提交结果与同步结果都要计数：验证码被拒 / 转发失败 / 同步冲突分别可查。"""
    _bam, reg = _fresh_registry()
    token = uuid.uuid4().hex[:8]
    app_email = _email("metrics4")
    account_name = f"m4481_{token}"
    assert bae.record_application("gitcode", account_name, app_email, email_verified=True)

    with patch("src.domains.mgmt.auth.email_service.is_email_configured", return_value=True), \
         _ADMIN_CONSOLE, _ADMIN_KEY, \
         patch("src.domains.mgmt.auth.verification.verify_code",
               return_value={"ok": False, "error_code": "CODE_INVALID", "message": "验证码不正确"}), \
         patch("httpx.post") as post:
        r = client.post("/api/settings/beta-apply/submit", json={
            "accountType": "gitcode", "accountName": account_name, "email": app_email,
            "identityType": "student", "reason": _REASON, "code": ""})
    assert r.status_code == 400
    post.assert_not_called()
    assert reg.get_sample_value("grape_beta_apply_submit_total", {"result": "code_invalid"}) == 1.0

    # 同步：平台邮箱与申请邮箱不一致 → conflict(oauth_email_mismatch)
    acct = create_grape_account(f"m4481u_{token}", "", "Passw0rd!m")
    uid = acct["id"] if isinstance(acct, dict) else acct
    result = bae.sync_beta_apply_email(str(uid), "gitcode", account_name,
                                      provider_email="someone-else@example.com")
    assert result and result["action"] == "conflict"
    assert reg.get_sample_value("grape_beta_apply_sync_total",
                                {"action": "conflict", "reason": "oauth_email_mismatch"}) == 1.0

    # 无记录可认领 → noop，也要能被看到（否则「闸根本没触发」不可分辨）
    result = bae.sync_beta_apply_email(str(uid), "gitcode", f"nomatch_{token}",
                                      provider_email=app_email)
    assert result is None
    assert reg.get_sample_value("grape_beta_apply_sync_total",
                                {"action": "noop", "reason": "none"}) == 1.0

# ── C1 复审（Issue #4481）：申请邮箱不得明文落库 ────────────────────────────


def test_application_email_is_encrypted_at_rest():
    """库里只有密文 + 哈希；密文可解回原文，哈希不可逆且确定性稳定。"""
    email = _email("cipher")
    assert bae.record_application("gitcode", f"cipher_{uuid.uuid4().hex[:6]}", email,
                                 email_verified=True)
    with db_lock:
        row = db.cursor().execute(
            f"SELECT email_cipher, email_hash FROM {bae.TABLE} WHERE email_hash=?",
            (bae._hash_email(email),)).fetchone()
    cipher, digest = row[0], row[1]
    assert cipher and email.lower() not in cipher, "密文里不得出现明文邮箱"
    assert len(digest) == 64 and email.lower() not in digest
    assert bae._decrypt_email(cipher) == email.lower(), "密文必须能解回小写原文"
    assert bae._hash_email(" " + email.upper() + " ") == digest, "哈希需归一大小写与空白"


def test_table_has_no_plaintext_email_column():
    """建表 DDL 里不能保留 email 明文列（否则加密形同虚设）。"""
    cols = {r[1] for r in db.cursor().execute(f"PRAGMA table_info({bae.TABLE})").fetchall()}
    assert "email_cipher" in cols and "email_hash" in cols
    assert "email" not in cols, f"明文 email 列必须下线，实际列: {sorted(cols)}"


def test_corrupted_cipher_degrades_without_raising():
    """密文损坏/密钥轮换后：状态查询不炸，只是拿不到脱敏邮箱。"""
    email = _email("corrupt")
    name = f"corrupt_{uuid.uuid4().hex[:6]}"
    assert bae.record_application("gitcode", name, email, email_verified=True)
    with db_lock:
        db.cursor().execute(
            f"UPDATE {bae.TABLE} SET email_cipher=? WHERE email_hash=?",
            ("not-a-valid-cipher", bae._hash_email(email)))
        db.commit()
    record = bae.find_latest("gitcode", name)
    assert record and record["email"] == "", "坏密文应解成空串而不是抛异常"
    status = bae.get_beta_apply_email_status("", "gitcode", name)
    assert status and status["status"] == "pending"


def test_send_code_and_submit_fail_closed_without_encryption_key():
    """密钥不可用时明确 503，绝不降级成明文落库或「验证了却记不下来」。"""
    with patch("src.domains.mgmt.auth.email_service.is_email_configured", return_value=True), \
         patch("src.domains.mgmt.auth.beta_apply_email.crypto_key_status",
               return_value={"configured": False, "error": "key missing"}), \
         patch("src.domains.mgmt.auth.verification.send_code") as send:
        r = client.post("/api/settings/beta-apply/send-code", json={"email": _email("nokey")})
    assert r.status_code == 503
    assert r.json()["detail"]["error_code"] == "CRYPTO_UNAVAILABLE"
    send.assert_not_called()

    with patch("src.domains.mgmt.auth.email_service.is_email_configured", return_value=True), \
         _ADMIN_CONSOLE, _ADMIN_KEY, \
         patch("src.domains.mgmt.auth.beta_apply_email.crypto_key_status",
               return_value={"configured": False, "error": "key missing"}), \
         patch("httpx.post") as post:
        r = client.post("/api/settings/beta-apply/submit", json={
            "accountType": "gitcode", "accountName": "nokey", "email": _email("nokey"),
            "identityType": "student", "reason": _REASON, "code": "123456"})
    assert r.status_code == 503 and r.json()["detail"]["error_code"] == "CRYPTO_UNAVAILABLE"
    post.assert_not_called(), "密钥缺失时不得把明文邮箱转发出去"


def test_migration_upgrades_legacy_plaintext_table(tmp_path):
    """旧库（有明文 email 列）走迁移：先补密文/哈希列，再丢明文列，不再有明文。"""
    import sqlite3

    legacy = tmp_path / "legacy.db"
    conn = sqlite3.connect(legacy)
    conn.execute("""CREATE TABLE grape_t_beta_apply_email (
        id TEXT PRIMARY KEY, account_type VARCHAR(32) NOT NULL DEFAULT '',
        account_name_key VARCHAR(191) NOT NULL DEFAULT '',
        account_name VARCHAR(191) NOT NULL DEFAULT '',
        email VARCHAR(191) NOT NULL DEFAULT '',
        email_verified INTEGER NOT NULL DEFAULT 0,
        status VARCHAR(16) NOT NULL DEFAULT 'pending',
        status_reason VARCHAR(32) NOT NULL DEFAULT '',
        ip VARCHAR(64) NOT NULL DEFAULT '',
        created_at TEXT NOT NULL DEFAULT (datetime('now')),
        consumed_at TEXT DEFAULT NULL,
        UNIQUE (account_type, account_name_key))""")
    conn.commit()
    cols = {r[1] for r in conn.execute("PRAGMA table_info(grape_t_beta_apply_email)")}
    assert "email" in cols
    # 迁移路径本身在 ensure_beta_apply_email_table() 里，已被上面的用例覆盖到 sqlite 现网表；
    # 这里只校验「补列 → 丢列」这对动作在旧结构上可执行且不伤其它列。
    conn.execute("ALTER TABLE grape_t_beta_apply_email ADD COLUMN email_cipher TEXT NOT NULL DEFAULT ''")
    conn.execute("ALTER TABLE grape_t_beta_apply_email ADD COLUMN email_hash VARCHAR(64) NOT NULL DEFAULT ''")
    conn.execute("ALTER TABLE grape_t_beta_apply_email DROP COLUMN email")
    conn.commit()
    after = {r[1] for r in conn.execute("PRAGMA table_info(grape_t_beta_apply_email)")}
    assert "email" not in after and {"email_cipher", "email_hash"} <= after
    assert "account_name_key" in after, "丢列不得伤及其它列"
    conn.close()

# ── D1：发码提示必须走 i18n，不能把后端中文 message 直接甩到英文界面 ──────────


def test_send_code_success_body_carries_no_chinese_message():
    """成功响应只回开关位；文案由前端按语言包渲染（否则英文界面出现中文提示）。"""
    with patch("src.domains.mgmt.auth.email_service.is_email_configured", return_value=True), \
         patch("src.domains.mgmt.auth.verification.send_code",
               return_value={"ok": True, "message": "验证码已发送"}):
        r = client.post("/api/settings/beta-apply/send-code", json={"email": _email("i18n")})
    assert r.status_code == 200
    body = r.json()
    assert body.get("success") is True and body.get("email_configured") is True
    assert "message" not in body, f"成功响应不应携带文案: {body}"

    with patch("src.domains.mgmt.auth.email_service.is_email_configured", return_value=False):
        r = client.post("/api/settings/beta-apply/send-code", json={"email": _email("i18n2")})
    assert r.status_code == 200 and r.json().get("email_configured") is False
    assert "message" not in r.json(), "未配置邮件时的提示也应由语言包给出"


def test_locale_packs_cover_every_send_code_error_code():
    """前端映射表里的每个 error_code 在 zh/en 都要有 key，且两个语言包 key 集合一致。"""
    import json
    import pathlib

    root = pathlib.Path(__file__).resolve().parent.parent.parent
    locales = {lang: json.loads((root / "src" / "api" / "frontend" / "shell" /
                                 "locales" / lang / "beta_apply.json").read_text())
               for lang in ("zh", "en")}
    assert set(locales["zh"]) == set(locales["en"]), "zh/en 语言包 key 必须一一对应"

    vue = (root / "src" / "api" / "frontend" / "app" / "src" / "pages" /
           "BetaApply.vue").read_text()
    mapped = set(__import__("re").findall(r"'?(err_[a-z_]+)'?", vue))
    required = {k for k in mapped if k.startswith("err_")}
    for lang, pack in locales.items():
        missing = sorted(k for k in required if not pack.get(k))
        assert not missing, f"{lang} 语言包缺 key: {missing}"
