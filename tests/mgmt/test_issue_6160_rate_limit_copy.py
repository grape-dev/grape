"""Issue #6160：托管 429 限流必须独立分档为「操作过于频繁，请 1 分钟后重试」。

根因：上游「协作者权限」接口对单账号限流（50 次/分钟），命中返回 429；
托管链路把 429 折叠成 502「托管服务暂时不可用」，用户误判平台宕机且不知等待时长。

本文件锁定：
1. `upstream_retry_after`：响应头（大小写不敏感）→ 文本内嵌 → 兜底 60s，钳制 1–3600；
2. `rate_limited_message`：按 Retry-After 向上取整到分钟，60s →「请 1 分钟后重试」；
3. 三入口（托管 / 修复托管 / 创建并托管）429 均返回/展示同一频率文案且 `retryable=True`；
4. 真 5xx 仍为 502「托管服务暂时不可用，请稍后重试」；
5. 响应体/文案不含账号名、token、上游原始报文、内部地址。
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

import pytest  # noqa: E402

from src.api.db_setup import init_database  # noqa: E402
from src.kernel.session_manager import db, db_lock  # noqa: E402


@pytest.fixture(scope="module", autouse=True)
def _init_db():
    init_database()


class _HeadersErr(RuntimeError):
    """模拟携带响应头的 `UpstreamAPIError`（仅暴露本用例需要的 headers）。"""

    def __init__(self, message, headers=None):
        super().__init__(message)
        self.headers = headers


UPSTREAM_URL = "https://api.internal.example/secret/path"
UPSTREAM_ACCOUNT = "account-should-not-leak"
UPSTREAM_TOKEN = "token-should-not-leak-123"


def _err(code, headers=None):
    return _HeadersErr(
        f"GitCode API GET {UPSTREAM_URL} failed ({code}): "
        f"login={UPSTREAM_ACCOUNT} Authorization: Bearer {UPSTREAM_TOKEN}",
        headers=headers)


# === 1. Retry-After 解析 / 文案 ===

def test_upstream_retry_after_parsing():
    from src.domains.mgmt.routes._vcs_error_map import upstream_retry_after

    assert upstream_retry_after(_err(429, {"Retry-After": "42"})) == 42
    # 响应头键名大小写不敏感
    assert upstream_retry_after(_err(429, {"retry-after": "15"})) == 15
    # 错误文本内嵌形态（部分链路只把报文拼进异常串）
    assert upstream_retry_after(_HeadersErr(f"x failed (429): Retry-After: 30")) == 30
    # 缺省 60 / 非数字回落缺省 / 越界钳制 / 自定义 default
    assert upstream_retry_after(_err(429)) == 60
    assert upstream_retry_after(_err(429, {"Retry-After": "later"})) == 60
    assert upstream_retry_after(_err(429, {"Retry-After": "0"})) == 60
    assert upstream_retry_after(_err(429, {"Retry-After": "99999"})) == 3600
    assert upstream_retry_after(_err(429), default=15) == 15


def test_rate_limited_message_rounds_up_to_minutes():
    from src.domains.mgmt.routes._vcs_error_map import rate_limited_message

    assert rate_limited_message(60) == "操作过于频繁，请 1 分钟后重试"
    assert rate_limited_message(30) == "操作过于频繁，请 1 分钟后重试"
    assert rate_limited_message(61) == "操作过于频繁，请 2 分钟后重试"
    assert rate_limited_message(120) == "操作过于频繁，请 2 分钟后重试"
    assert rate_limited_message(3600) == "操作过于频繁，请 60 分钟后重试"
    assert rate_limited_message(0) == "操作过于频繁，请 1 分钟后重试"
    # 文案不得拼接上游账号/凭据
    msg = rate_limited_message(60)
    assert UPSTREAM_ACCOUNT not in msg and UPSTREAM_TOKEN not in msg and "https://" not in msg


def test_host_rate_limited_detail_shape():
    from src.domains.mgmt.routes._vcs_error_map import host_rate_limited_detail

    detail = host_rate_limited_detail("gitcode_user_permission", _err(429),
                                      retry_after=120)
    assert detail["code"] == 429
    assert detail["error_code"] == "RATE_LIMITED"
    assert detail["message"] == "操作过于频繁，请 2 分钟后重试"
    assert detail["retry_after"] == 120
    assert detail["retryable"] is True
    assert detail["host_status"] == "partial"
    assert detail["missing"] == []
    assert detail["step"] == "precheck_permission"
    assert detail["upstream"] == {
        "stage": "gitcode_user_permission", "status": 429, "retryable": True}
    dumped = repr(detail)
    assert UPSTREAM_URL not in dumped
    assert UPSTREAM_ACCOUNT not in dumped
    assert UPSTREAM_TOKEN not in dumped


# === 2. 入口一：托管（预检 + 托管失败分层）===

def _run_precheck(exc, monkeypatch):
    from src.domains.mgmt.routes import repos as R

    calls = []

    def _raise(*a, **k):
        raise exc

    monkeypatch.setattr(R, "with_oauth_token", _raise)
    with pytest.raises(Exception) as ei:
        R._v5_host_precheck("gitcode", "o", "r", "tok", {"id": 1},
                            lambda *a: calls.append(a))
    return ei.value, calls


def test_host_precheck_429_is_rate_limited_with_retry_after(monkeypatch):
    from fastapi import HTTPException
    from src.domains.mgmt.routes._vcs_error_map import rate_limited_message

    exc, calls = _run_precheck(_err(429, {"Retry-After": "120"}), monkeypatch)
    assert isinstance(exc, HTTPException)
    assert exc.status_code == 429
    assert exc.headers == {"Retry-After": "120"}
    detail = exc.detail
    assert detail["error_code"] == "RATE_LIMITED"
    assert detail["message"] == rate_limited_message(120) == "操作过于频繁，请 2 分钟后重试"
    assert detail["retry_after"] == 120
    assert detail["retryable"] is True
    assert detail["step"] == "precheck_permission"
    # 诊断落 rate_limited，而非 upstream_unavailable
    assert calls == [("precheck_permission", "rate_limited", "partial")]
    dumped = repr(detail)
    assert UPSTREAM_URL not in dumped and UPSTREAM_TOKEN not in dumped


def test_host_precheck_429_defaults_to_one_minute(monkeypatch):
    exc, _ = _run_precheck(_err(429), monkeypatch)
    assert exc.status_code == 429
    assert exc.headers == {"Retry-After": "60"}
    assert exc.detail["message"] == "操作过于频繁，请 1 分钟后重试"
    assert exc.detail["retry_after"] == 60


def test_host_precheck_500_keeps_502_copy(monkeypatch):
    exc, calls = _run_precheck(_err(500), monkeypatch)
    assert exc.status_code == 502
    assert exc.detail["message"] == "托管服务暂时不可用，请稍后重试"
    assert "RATE_LIMITED" != exc.detail.get("error_code", "")
    assert calls == [("precheck_permission", "upstream_unavailable", "partial")]
    dumped = repr(exc.detail)
    assert UPSTREAM_URL not in dumped and UPSTREAM_TOKEN not in dumped


def test_gitlab_precheck_429_is_rate_limited(monkeypatch):
    """GitLab 方言的成员权限接口限流同样走统一频率文案（鲲鹏口径）。"""
    from fastapi import HTTPException
    from src.domains.mgmt.routes import repos as R

    class _Prov:
        def verify_token(self, token):
            return {"username": "gl-user"}

        def get_collaborator_permission(self, token, owner, repo, login):
            raise _err(429, {"Retry-After": "120"})

    monkeypatch.setattr("src.domains.mgmt.vcs.create_provider", lambda p: _Prov())
    with pytest.raises(HTTPException) as ei:
        R._gitlab_host_precheck("gitlab", "owner", "repo", "tok")
    exc = ei.value
    assert exc.status_code == 429
    assert exc.headers == {"Retry-After": "120"}
    assert exc.detail["message"] == "操作过于频繁，请 2 分钟后重试"
    assert exc.detail["retryable"] is True
    dumped = repr(exc.detail)
    assert UPSTREAM_URL not in dumped and UPSTREAM_TOKEN not in dumped


def test_host_failure_exception_429_is_rate_limited():
    from fastapi import HTTPException
    from src.domains.mgmt.routes import repos as R

    exc = R._host_failure_exception("host_setup", _err(429, {"Retry-After": "120"}),
                                    "rate_limited")
    assert isinstance(exc, HTTPException)
    assert exc.status_code == 429
    assert exc.headers == {"Retry-After": "120"}
    assert exc.detail["message"] == "操作过于频繁，请 2 分钟后重试"
    assert exc.detail["retry_after"] == 120
    assert exc.detail["retryable"] is True


def test_host_failure_exception_5xx_keeps_502_copy():
    from src.domains.mgmt.routes import repos as R

    exc = R._host_failure_exception("host_setup", _err(503), "upstream_unavailable")
    assert exc.status_code == 502
    # 既有 5xx 文案保持不变（本单只改 429 分档）
    assert exc.detail["message"] == "代码托管平台暂时不可用，请稍后重试"


# === 3. 入口二：修复托管（bot 权限查询限流）===

def _patch_repair(monkeypatch, bot_err):
    from src.domains.mgmt.routes import repos as R

    monkeypatch.setattr(
        "src.domains.mgmt.repo_key_resolve.resolve_repo_key",
        lambda full_name, provider="": (f"gitcode:{full_name}", []))
    monkeypatch.setattr(
        "src.domains.mgmt.user.db.resolve_managed_repo_key", lambda o, r: None)
    monkeypatch.setattr("src.api.deps.check_repo_access", lambda *a, **k: None)
    monkeypatch.setattr(R, "get_user_token_for",
                        lambda username, user_id=0, provider="": "tok-user")
    monkeypatch.setattr(R, "_host_status_marker",
                        lambda *a, **k: (lambda *x, **y: None))
    monkeypatch.setattr("src.domains.mgmt.user.db.get_webhook_url",
                        lambda: "http://localhost:8080/webhook/gitcode")
    cfg = {
        "bot_token": "bot-token",
        "bot_username": "grape_bot",
        "find_webhook": lambda *a, **k: None,
        "setup_webhook": lambda *a, **k: 1,
        "remove_webhook": lambda *a, **k: None,
        "webhook_url_suffix": "/webhook/gitcode",
        "db_token_field": "gitcode_webhook_token",
        "db_bot_token_field": "bot_gitcode_token",
        "setup_webhook_kwargs": lambda secret, token, path_b: {},
        "webhook_dialect": "",
    }
    monkeypatch.setattr(
        "src.domains.mgmt.user.repo_manager.get_hosting_provider_config",
        lambda provider: cfg)

    def _boom(*a, **k):
        raise bot_err

    monkeypatch.setattr("src.domains.mgmt.user.repo_manager.bot_is_maintainer", _boom)


def test_repair_host_429_is_rate_limited(monkeypatch):
    from fastapi import HTTPException
    from src.domains.mgmt.routes import repos as R
    from src.domains.mgmt.user.repo_manager import _RateLimitedError

    _patch_repair(monkeypatch, _RateLimitedError(
        f"GitCode API rate limited: GET {UPSTREAM_URL} failed (429): login={UPSTREAM_ACCOUNT}"))
    with pytest.raises(HTTPException) as ei:
        R.repair_host("owner", "repo", provider="gitcode", user={
            "id": 1, "username": "u", "auth_type": "jwt"})
    exc = ei.value
    assert exc.status_code == 429
    assert exc.headers == {"Retry-After": "60"}
    assert exc.detail["error_code"] == "RATE_LIMITED"
    assert exc.detail["message"] == "操作过于频繁，请 1 分钟后重试"
    assert exc.detail["retry_after"] == 60
    assert exc.detail["retryable"] is True
    assert exc.detail["host_status"] == "bot_missing"
    assert exc.detail["missing"] == ["bot"]
    assert exc.detail["step"] == "check_bot"
    dumped = repr(exc.detail)
    assert UPSTREAM_URL not in dumped and UPSTREAM_ACCOUNT not in dumped


# === 4. 入口三：创建并托管（host_after_create）===

def _patch_after_create(monkeypatch, find_err):
    from src.domains.mgmt.routes import repos as R

    monkeypatch.setattr(
        "src.domains.mgmt.routes.repos.get_user_token_for",
        lambda username, user_id=0, provider="": "tok-user")

    class _StubProv:
        def create_repo(self, api_token="", name="", description="", private=False, **kw):
            return {"full_name": "owner/newrepo6160", "owner": "owner", "name": name}

    monkeypatch.setattr("src.domains.mgmt.vcs.create_provider",
                        lambda provider="": _StubProv())
    monkeypatch.setattr("src.domains.mgmt.user.db.get_webhook_url",
                        lambda: "http://localhost:8080/webhook/gitcode")
    monkeypatch.setattr("src.domains.mgmt.routes.repos._fetch_and_cache",
                        lambda *a, **kw: [])
    monkeypatch.setattr("src.api.session_store.ensure_default_agent_sessions",
                        lambda *a, **kw: None)
    cfg = {
        "bot_token": "",
        "bot_username": "grape_bot",
        "find_webhook": lambda *a, **kw: (_ for _ in ()).throw(find_err),
        "setup_webhook": lambda *a, **kw: 1,
        "remove_webhook": lambda *a, **kw: None,
        "webhook_url_suffix": "/webhook/gitcode",
        "db_token_field": "gitcode_webhook_token",
        "db_bot_token_field": "bot_gitcode_token",
        "setup_webhook_kwargs": lambda secret, token, path_b: {},
        "webhook_dialect": "",
    }
    monkeypatch.setattr(
        "src.domains.mgmt.user.repo_manager.get_hosting_provider_config",
        lambda provider: cfg)
    monkeypatch.setattr(R, "_host_after_create_sleep", lambda s: None)


def _call_after_create():
    from src.domains.mgmt.routes.repos import create_new_repo, CreateRepoBody
    user = {"id": 1, "username": "u6160", "auth_type": "jwt"}
    body = CreateRepoBody(name="newrepo6160", provider="gitcode", host_after_create=True)
    return create_new_repo(body, user)


def test_create_and_host_429_shows_rate_limited_copy(monkeypatch):
    _clean_after_create()
    _patch_after_create(monkeypatch, _err(429))
    out = _call_after_create()
    assert out.get("hosted") is False, out
    err = out.get("host_error") or ""
    assert err == "操作过于频繁，请 1 分钟后重试", err
    # 限流不追加「已重试 N 次」（该后缀会污染等待口径）
    assert "已重试" not in err
    assert out.get("retryable") is True
    assert out.get("retry_after") == 60
    dumped = repr(out)
    assert UPSTREAM_URL not in dumped and UPSTREAM_TOKEN not in dumped
    _clean_after_create()


def test_create_and_host_5xx_keeps_502_copy(monkeypatch):
    _clean_after_create()
    _patch_after_create(monkeypatch, _err(503))
    out = _call_after_create()
    assert out.get("hosted") is False, out
    err = out.get("host_error") or ""
    # 既有 5xx 文案保持不变（本单只改 429 分档）
    assert "代码托管平台暂时不可用" in err, err
    assert "操作过于频繁" not in err
    assert out.get("retryable") is None
    _clean_after_create()


# === 5. 三入口话术一致 ===

def test_three_entry_copy_consistent():
    """托管 / 修复托管 / 创建并托管共用同一文案生成函数（默认 60s → 1 分钟）。"""
    from src.domains.mgmt.routes import repos as R
    from src.domains.mgmt.routes._vcs_error_map import rate_limited_message

    expected = "操作过于频繁，请 1 分钟后重试"
    assert rate_limited_message(60) == expected
    # 托管（失败分层）
    assert R._host_failure_exception("host_setup", _err(429),
                                     "rate_limited").detail["message"] == expected
    # 修复托管 / 创建并托管共用的失败码 → 文案入口
    assert R._host_error_text_for("rate_limited", _err(429)) == expected
    # 诊断文案同样不回落旧口径
    assert R._host_error_text("rate_limited") == expected


def _clean_after_create():
    with db_lock:
        c = db.cursor()
        for table in ("managed_repos", "user_repos"):
            try:
                c.execute(f"DELETE FROM {table} WHERE repo_key=?",
                          ("gitcode:owner/newrepo6160",))
            except Exception:
                pass
        db.commit()