"""Issue #6160：托管 429 限流必须独立分档为「操作过于频繁，请 1 分钟后重试」。

根因：上游「协作者权限」接口对单账号限流（50 次/分钟），命中返回 429；
托管链路把 429 折叠成 502「托管服务暂时不可用」，用户误判平台宕机且不知等待时长。

本文件锁定：
1. `upstream_retry_after`：响应头（大小写不敏感）→ 文本内嵌 → 兜底 60s；边界 opt-in
   （未配置 env 即按上游原值）；
2. `rate_limited_message`：按 Retry-After 向上取整到分钟，60s →「请 1 分钟后重试」；
3. 三入口（托管 / 修复托管 / 创建并托管）429 均返回/展示同一频率文案且 `retryable=True`；
4. 真 5xx 仍为 502「托管服务暂时不可用，请稍后重试」；
5. 响应体/文案不含账号名、token、上游原始报文、内部地址。

复审补强（PR #3120 评审整改）：
6. 兜底 60s 是具名常量，钳制边界为 opt-in env（无代码内默认上下界），三条读路径共用同一实现；
7. `_RateLimitedError` 携带上游响应头，修复托管/创建并托管的等待时长能取到真实 `Retry-After`；
8. 修复托管的「查询 webhook」失败出口，限流时同样带 `retryable` / `retry_after`。

第 2 轮评审补强：
9. 静态诊断文案不再冻结分钟数（`_host_error_text("rate_limited")`），带分钟数的文案只来自本次异常；
10. 修复托管的「创建 webhook」限流出口补齐 `retryable`（与查询出口/创建并托管同字段集）；
11. 钳制边界是 opt-in env（未配置按上游原值），无依据的「经验上限」不作为生效值；
12. 429 被转成 `HTTPException` 后（只剩 detail dict）落库文案仍与响应体同源（读 detail 的
    `retry_after`），precheck 的限流落库口把本次异常一并传给回调；
13. 边界误配的告警按 (变量, 原值) 限频，不会在持续 429 时刷日志。
"""

import logging
import os
import sqlite3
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


def _raiser(err):
    """返回「调用即抛出 err」的替身（比内联生成器 `.throw()` 更易读，复审 CS2-04）。"""

    def _raise(*a, **kw):
        raise err

    return _raise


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
    # 未配置本地边界时不引入「经验上限」：按上游原值执行（复审 B2）
    assert upstream_retry_after(_err(429, {"Retry-After": "99999"})) == 99999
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


def test_no_local_bound_unless_env(monkeypatch):
    """缺上游实测依据时不得把「经验边界」写进生效值：默认按上游原值（复审 B2）。"""
    import inspect

    from src.domains.mgmt.routes import _vcs_error_map as M

    monkeypatch.delenv(M._RATE_LIMIT_MIN_ENV, raising=False)
    monkeypatch.delenv(M._RATE_LIMIT_MAX_ENV, raising=False)
    assert M._rate_limit_bounds() == (None, None)
    # 三条读路径共用同一（空）边界：大值原样透传，不再被 3600 截断
    assert M.upstream_retry_after(_err(429, {"Retry-After": "999999"})) == 999999
    assert M.host_rate_limited_detail("s", retry_after=999999)["retry_after"] == 999999
    assert M.rate_limited_message(999999) == "操作过于频繁，请 16667 分钟后重试"
    # 60s 是业务要求（缺头兜底），仍是具名常量且只出现在单点
    assert M._RATE_LIMIT_DEFAULT_SECONDS == M._SECONDS_PER_MINUTE == 60
    # 源码里不得再出现被否掉的硬编码边界
    src = inspect.getsource(M)
    assert "min(3600" not in src and "_RATE_LIMIT_MAX_SECONDS = " not in src, src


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
    from src.domains.mgmt.routes._vcs_error_map import (
        rate_limited_message, upstream_retry_after as _upstream_retry_after)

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
    # 诊断落 rate_limited，而非 upstream_unavailable；并把本次异常一并交给落库口
    assert calls[0][:3] == ("precheck_permission", "rate_limited", "partial")
    # 第 4 参是本次上游异常（不是包出来的 HTTPException），落库才能还原真实等待
    assert isinstance(calls[0][3], RuntimeError), calls
    assert _upstream_retry_after(calls[0][3]) == 120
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
    """GitLab 方言的成员权限接口限流同样走统一频率文案（与 GitCode 入口同源）。"""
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

def _patch_repair(monkeypatch, bot_err=None, find_err=None, setup_err=None):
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
        "find_webhook": _raiser(find_err) if find_err is not None else (lambda *a, **k: None),
        "setup_webhook": _raiser(setup_err) if setup_err is not None else (lambda *a, **k: 1),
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

    monkeypatch.setattr(
        "src.domains.mgmt.user.repo_manager.bot_is_maintainer",
        _raiser(bot_err) if bot_err is not None else (lambda *a, **k: True))
    # Issue #7632：未注册仓的 repair 要走认领闸门（上游探测 admin/owner）。这些用例验的是
    # 限流文案，不该被真实上游探测拦下——与 test_repos_host_provider.py 同口径直接放行。
    monkeypatch.setattr("src.domains.mgmt.routes.repos._claim_allowed",
                        lambda user, repo_key: True)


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


def test_repair_host_rate_limited_uses_upstream_retry_after_header(monkeypatch):
    """`_RateLimitedError` 必须携带上游响应头，否则「等待取 Retry-After」恒回落 60s。"""
    from fastapi import HTTPException
    from src.domains.mgmt.routes import repos as R
    from src.domains.mgmt.user.repo_manager import _RateLimitedError

    _patch_repair(monkeypatch, _RateLimitedError("GitCode API rate limited: too many",
                                                 headers={"Retry-After": "120"}))
    with pytest.raises(HTTPException) as ei:
        R.repair_host("owner", "repo", provider="gitcode", user={
            "id": 1, "username": "u", "auth_type": "jwt"})
    exc = ei.value
    assert exc.status_code == 429
    assert exc.headers == {"Retry-After": "120"}
    assert exc.detail["retry_after"] == 120
    assert exc.detail["message"] == "操作过于频繁，请 2 分钟后重试"


def test_rate_limited_error_carries_headers_from_upstream(monkeypatch):
    """重试耗尽抛 `_RateLimitedError` 时，把最后一次上游异常的 headers 一起带出。"""
    from src.domains.mgmt.routes._vcs_error_map import upstream_retry_after
    from src.domains.mgmt.user import repo_manager as RM

    monkeypatch.setattr(RM, "_req", _raiser(_err(429, {"Retry-After": "120"})))
    with pytest.raises(RM._RateLimitedError) as ei:
        RM.get_member_permission_status("tok", "o", "r", "u", _retries=1)
    assert upstream_retry_after(ei.value) == 120
    # 异常串只落服务端日志（沿用既有形态），用户文案由 `rate_limited_message` 生成



def test_repair_host_webhook_query_429_reports_retry_after(monkeypatch):
    """修复托管的「查询 webhook」出口限流时，返回统一文案 + retryable + retry_after。"""
    from fastapi import HTTPException
    from src.domains.mgmt.routes import repos as R

    _patch_repair(monkeypatch, None, find_err=_err(429, {"Retry-After": "120"}))
    # Issue #7632：失败走非 2xx，detail 字段集不变
    with pytest.raises(HTTPException) as ei:
        R.repair_host("owner", "repo", provider="gitcode", user={
            "id": 1, "username": "u", "auth_type": "jwt"})
    assert ei.value.status_code == 429, ei.value.detail
    out = ei.value.detail
    assert out["status"] == "error", out
    assert out["step"] == "query_webhook", out
    assert out["message"] == "操作过于频繁，请 2 分钟后重试", out
    assert out.get("retryable") is True, out
    assert out.get("retry_after") == 120, out
    dumped = repr(out)
    assert UPSTREAM_URL not in dumped and UPSTREAM_TOKEN not in dumped


def test_static_rate_limited_copy_never_fakes_minutes():
    """静态诊断文案不得携带分钟数；带分钟数的文案只来自本次异常的 Retry-After。"""
    from src.domains.mgmt.routes import repos as R

    static = R._host_error_text("rate_limited")
    assert "分钟" not in static, static
    assert R._host_error_text_for("rate_limited") == static
    assert R._host_error_text_for("rate_limited", _err(429, {"Retry-After": "120"})) == \
        "操作过于频繁，请 2 分钟后重试"


def test_persisted_copy_matches_detail_message_for_detail_dict_inputs():
    """429 已转成 `HTTPException` 后调用方只剩 detail dict——落库文案仍须与响应体同源。

    行为断言（复审 B2/CS8-03 第 4 轮）：detail dict 里没有 `headers`，只能靠已经算好的
    `retry_after` 字段还原等待时长；重算回落 60s 就会让台账写「请 1 分钟」而响应体写
    「请 2 分钟」（GitLab/GitHub 分支的 `_fail_record(..., _err=_he_detail)` 正是这条路径）。
    """
    from fastapi import HTTPException
    from src.domains.mgmt.routes import repos as R
    from src.domains.mgmt.routes._vcs_error_map import (
        host_rate_limited_detail, upstream_retry_after)

    err = _err(429, {"Retry-After": "120"})
    detail = host_rate_limited_detail(
        "gitlab_permission", err, retry_after=upstream_retry_after(err),
        step="precheck_permission")
    assert detail["retry_after"] == 120
    assert detail["message"] == "操作过于频繁，请 2 分钟后重试"
    # detail dict 无 headers：必须从 retry_after 字段还原，而不是回落 60s
    assert upstream_retry_after(detail) == 120
    assert R._host_error_text_for("rate_limited", detail) == detail["message"]
    # GitLab/GitHub 分支实际传进来的是 _he.detail（同形）
    he = HTTPException(status_code=429, detail=detail)
    assert R._host_error_text_for("rate_limited", he.detail) == detail["message"]


def test_repair_host_create_webhook_429_reports_retryable(monkeypatch):
    """修复托管的「创建 webhook」出口限流时，字段集与查询出口一致（复审 CS5-16）。"""
    from fastapi import HTTPException
    from src.domains.mgmt.routes import repos as R

    _patch_repair(monkeypatch, None, setup_err=_err(429, {"Retry-After": "120"}))
    # Issue #7632：失败走非 2xx，且与查询出口同字段集
    with pytest.raises(HTTPException) as ei:
        R.repair_host("owner", "repo", provider="gitcode", user={
            "id": 1, "username": "u", "auth_type": "jwt"})
    assert ei.value.status_code == 429, ei.value.detail
    out = ei.value.detail
    assert out["status"] == "error", out
    assert out["step"] == "create_webhook", out
    assert out["message"] == "操作过于频繁，请 2 分钟后重试", out
    assert out.get("retryable") is True, out
    assert out.get("retry_after") == 120, out
    dumped = repr(out)
    assert UPSTREAM_URL not in dumped and UPSTREAM_TOKEN not in dumped


def test_rate_limit_bounds_env_opt_in_and_guard(monkeypatch):
    """钳制边界是 opt-in：未配置不钳制，配置后生效，非法/矛盾值告警并忽略（复审 B2）。"""
    from src.domains.mgmt.routes import _vcs_error_map as M

    monkeypatch.delenv(M._RATE_LIMIT_MIN_ENV, raising=False)
    monkeypatch.delenv(M._RATE_LIMIT_MAX_ENV, raising=False)
    assert M._rate_limit_bounds() == (None, None)
    # 只设上界：下界仍然不钳制
    monkeypatch.setenv(M._RATE_LIMIT_MAX_ENV, "30")
    assert M._rate_limit_bounds() == (None, 30)
    assert M._clamp_retry_after(999) == 30
    assert M._clamp_retry_after(5) == 5
    monkeypatch.setenv(M._RATE_LIMIT_MIN_ENV, "5")
    assert M._rate_limit_bounds() == (5, 30)
    assert M._clamp_retry_after(1) == 5
    assert M.upstream_retry_after(_err(429, {"Retry-After": "999"})) == 30
    # 非法值：告警一次并忽略该方向，不静默用一个没依据的数字
    monkeypatch.setenv(M._RATE_LIMIT_MAX_ENV, "abc")
    assert M._rate_limit_bounds() == (5, None)
    # 矛盾配置：两个边界都忽略，按上游原值
    monkeypatch.setenv(M._RATE_LIMIT_MIN_ENV, "100")
    monkeypatch.setenv(M._RATE_LIMIT_MAX_ENV, "10")
    assert M._rate_limit_bounds() == (None, None)
    monkeypatch.undo()


def test_bound_warning_is_rate_limited(monkeypatch, caplog):
    """误配按 (变量, 原值) 只告警一次，反复 429 不会刷同一行（复审 Informational-3）。"""
    from src.domains.mgmt.routes import _vcs_error_map as M

    monkeypatch.setattr(M, "_RATE_LIMIT_ENV_WARNED", set())
    monkeypatch.setenv(M._RATE_LIMIT_MAX_ENV, "not-a-number")
    with caplog.at_level("WARNING", logger="devops-bot"):
        for _ in range(5):
            assert M._rate_limit_bounds() == (None, None)
    hits = [r for r in caplog.records if M._RATE_LIMIT_MAX_ENV in r.getMessage()]
    assert len(hits) == 1, [r.getMessage() for r in caplog.records]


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
        "find_webhook": _raiser(find_err),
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


def _patch_host_repo_gitlab(monkeypatch, marks, raise_exc):
    """把 `host_repo` 的 GitLab 预检打到「429 + detail」的真实接线点上。

    `_fail_record` 是 `host_repo` 内的闭包，只能通过驱动入口验证接线：
    `_gitlab_host_precheck` 抛出的 HTTPException 会走
    `_fail_record(..., "partial", _err=_he_detail)`，落库文案取自 detail 的 `retry_after`。
    """
    from src.domains.mgmt.routes import repos as R

    class _Cred:
        ok = True
        token = "api-token"
        source = "global"
        degraded = []

    monkeypatch.setattr(
        "src.domains.mgmt.auth.credential_resolver.resolve_credential_detailed",
        lambda *a, **k: _Cred())
    monkeypatch.setattr(R, "_host_owner_conflict", lambda *a, **k: None)
    monkeypatch.setattr(R, "get_user_token_for", lambda *a, **k: "legacy-user-token")
    monkeypatch.setattr(R, "_hosting_implemented_providers",
                        lambda: {"gitlab", "gitcode", "github", "gitee"})
    monkeypatch.setattr("src.domains.mgmt.user.db.get_webhook_url",
                        lambda: "http://localhost:8080/webhook/gitlab")
    monkeypatch.setattr("src.domains.mgmt.user.db._rebuild_webhook_url_for_provider",
                        lambda url, provider: url)
    monkeypatch.setattr(
        "src.domains.mgmt.user.repo_manager.get_hosting_provider_config",
        lambda provider: {
            "bot_token": "",
            "bot_username": "grape_bot",
            "find_webhook": lambda *a, **k: None,
            "setup_webhook": lambda *a, **k: 1,
            "remove_webhook": lambda *a, **k: None,
            "webhook_url_suffix": "/webhook/gitlab",
            "db_token_field": "gitlab_webhook_token",
            "db_bot_token_field": "bot_gitlab_token",
            "setup_webhook_kwargs": lambda secret, token, path_b: {},
            "webhook_dialect": "gitlab_v4",
        })
    monkeypatch.setattr("src.domains.mgmt.user.repo_manager._dialect_of",
                        lambda provider: "gitlab_v4")
    monkeypatch.setattr(R._host_identity, "resolve_owner_token", lambda *a, **k: "owner-token")
    monkeypatch.setattr(R, "_host_status_marker",
                        lambda *a, **k: (lambda status, step, text: marks.append((status, step, text))))
    monkeypatch.setattr(R, "_gitlab_host_precheck", _raiser(raise_exc))


def test_fail_record_persists_detail_minutes_via_gitlab_precheck(monkeypatch):
    """真实接线：GitLab 预检 429 → 落库 `host_error` 的分钟数 == 响应体 detail.message。"""
    from fastapi import HTTPException
    from src.domains.mgmt.routes import repos as R
    from src.domains.mgmt.routes._vcs_error_map import (
        host_rate_limited_detail, upstream_retry_after)

    err = _err(429, {"Retry-After": "120"})
    detail = host_rate_limited_detail(
        "gitlab_permission", err, retry_after=upstream_retry_after(err),
        step="precheck_permission")
    assert detail["message"] == "操作过于频繁，请 2 分钟后重试"
    marks = []
    _patch_host_repo_gitlab(monkeypatch, marks, HTTPException(status_code=429, detail=detail))

    with pytest.raises(HTTPException) as ei:
        R.host_repo(R.RepoAction(full_name="grp/sub/proj"),
                    user={"id": 1, "username": "u", "auth_type": "jwt"},
                    provider="gitlab")
    assert ei.value.status_code == 429
    assert marks, "host_repo 的落库口（_fail_record）未被调用"
    assert marks[-1][2] == detail["message"], marks
    dumped = repr(marks)
    assert UPSTREAM_URL not in dumped and UPSTREAM_TOKEN not in dumped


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
    # 修复托管 / 创建并托管共用的失败码 → 文案入口（有异常才有分钟数）
    assert R._host_error_text_for("rate_limited", _err(429)) == expected
    # 静态表不含等待时长（复审 CS2-05：import 期求值会冻结出与响应体不一致的分钟数）
    assert R._host_error_text("rate_limited") == "操作过于频繁，请稍后重试"
    assert R._host_error_text_for("rate_limited") == "操作过于频繁，请稍后重试"


def _clean_after_create():
    with db_lock:
        c = db.cursor()
        for table in ("managed_repos", "user_repos"):
            try:
                c.execute(f"DELETE FROM {table} WHERE repo_key=?",
                          ("gitcode:owner/newrepo6160",))
            except sqlite3.OperationalError as exc:  # 只吞「表未建」这类清理噪声，其余照抛
                logging.getLogger(__name__).warning(
                    "_clean_after_create: 跳过 %s 清理（%s）", table, exc)
        db.commit()
