
import logging
import os
import sqlite3
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

import pytest

from src.api.db_setup import init_database
from src.kernel.session_manager import db, db_lock


@pytest.fixture(scope="module", autouse=True)
def _init_db():
    init_database()


class _HeadersErr(RuntimeError):

    def __init__(self, message, headers=None):
        super().__init__(message)
        self.headers = headers


UPSTREAM_URL = "https://api.internal.example/secret/path"
UPSTREAM_ACCOUNT = "account-should-not-leak"
UPSTREAM_TOKEN = "token-should-not-leak-123"


def _raiser(err):

    def _raise(*a, **kw):
        raise err

    return _raise


def _err(code, headers=None):
    return _HeadersErr(
        f"GitCode API GET {UPSTREAM_URL} failed ({code}): "
        f"login={UPSTREAM_ACCOUNT} Authorization: Bearer {UPSTREAM_TOKEN}",
        headers=headers)



def test_upstream_retry_after_parsing():
    from src.domains.mgmt.routes._vcs_error_map import upstream_retry_after

    assert upstream_retry_after(_err(429, {"Retry-After": "42"})) == 42
    assert upstream_retry_after(_err(429, {"retry-after": "15"})) == 15
    assert upstream_retry_after(_HeadersErr(f"x failed (429): Retry-After: 30")) == 30
    assert upstream_retry_after(_err(429)) == 60
    assert upstream_retry_after(_err(429, {"Retry-After": "later"})) == 60
    assert upstream_retry_after(_err(429, {"Retry-After": "0"})) == 60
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
    msg = rate_limited_message(60)
    assert UPSTREAM_ACCOUNT not in msg and UPSTREAM_TOKEN not in msg and "https://" not in msg


def test_no_local_bound_unless_env(monkeypatch):
    import inspect

    from src.domains.mgmt.routes import _vcs_error_map as M

    monkeypatch.delenv(M._RATE_LIMIT_MIN_ENV, raising=False)
    monkeypatch.delenv(M._RATE_LIMIT_MAX_ENV, raising=False)
    assert M._rate_limit_bounds() == (None, None)
    assert M.upstream_retry_after(_err(429, {"Retry-After": "999999"})) == 999999
    assert M.host_rate_limited_detail("s", retry_after=999999)["retry_after"] == 999999
    assert M.rate_limited_message(999999) == "操作过于频繁，请 16667 分钟后重试"
    assert M._RATE_LIMIT_DEFAULT_SECONDS == M._SECONDS_PER_MINUTE == 60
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
    assert calls[0][:3] == ("precheck_permission", "rate_limited", "partial")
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
    assert exc.detail["message"] == "代码托管平台暂时不可用，请稍后重试"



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
    monkeypatch.setattr("src.domains.mgmt.routes.repos._claim_allowed",
                        lambda user, repo_key: True)


def test_repair_host_429_is_rate_limited(monkeypatch):
    from fastapi import HTTPException
    from src.domains.mgmt.routes import repos as R
    from src.domains.mgmt.user.repo_manager import _PermissionProbeError

    _patch_repair(monkeypatch, _PermissionProbeError(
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
    from fastapi import HTTPException
    from src.domains.mgmt.routes import repos as R
    from src.domains.mgmt.user.repo_manager import _PermissionProbeError

    _patch_repair(monkeypatch, _PermissionProbeError("GitCode API rate limited: too many",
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
    from src.domains.mgmt.routes._vcs_error_map import upstream_retry_after
    from src.domains.mgmt.user import repo_manager as RM

    monkeypatch.setattr(RM, "_req", _raiser(_err(429, {"Retry-After": "120"})))
    with pytest.raises(RM._PermissionProbeError) as ei:
        RM.get_member_permission_status("tok", "o", "r", "u", _retries=1)
    assert upstream_retry_after(ei.value) == 120



def test_repair_host_webhook_query_429_reports_retry_after(monkeypatch):
    from fastapi import HTTPException
    from src.domains.mgmt.routes import repos as R

    _patch_repair(monkeypatch, None, find_err=_err(429, {"Retry-After": "120"}))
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
    from src.domains.mgmt.routes import repos as R

    static = R._host_error_text("rate_limited")
    assert "分钟" not in static, static
    assert R._host_error_text_for("rate_limited") == static
    assert R._host_error_text_for("rate_limited", _err(429, {"Retry-After": "120"})) == \
        "操作过于频繁，请 2 分钟后重试"


def test_persisted_copy_matches_detail_message_for_detail_dict_inputs():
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
    assert upstream_retry_after(detail) == 120
    assert R._host_error_text_for("rate_limited", detail) == detail["message"]
    he = HTTPException(status_code=429, detail=detail)
    assert R._host_error_text_for("rate_limited", he.detail) == detail["message"]


def test_repair_host_create_webhook_429_reports_retryable(monkeypatch):
    from fastapi import HTTPException
    from src.domains.mgmt.routes import repos as R

    _patch_repair(monkeypatch, None, setup_err=_err(429, {"Retry-After": "120"}))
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
    from src.domains.mgmt.routes import _vcs_error_map as M

    monkeypatch.delenv(M._RATE_LIMIT_MIN_ENV, raising=False)
    monkeypatch.delenv(M._RATE_LIMIT_MAX_ENV, raising=False)
    assert M._rate_limit_bounds() == (None, None)
    monkeypatch.setenv(M._RATE_LIMIT_MAX_ENV, "30")
    assert M._rate_limit_bounds() == (None, 30)
    assert M._clamp_retry_after(999) == 30
    assert M._clamp_retry_after(5) == 5
    monkeypatch.setenv(M._RATE_LIMIT_MIN_ENV, "5")
    assert M._rate_limit_bounds() == (5, 30)
    assert M._clamp_retry_after(1) == 5
    assert M.upstream_retry_after(_err(429, {"Retry-After": "999"})) == 30
    monkeypatch.setenv(M._RATE_LIMIT_MAX_ENV, "abc")
    assert M._rate_limit_bounds() == (5, None)
    monkeypatch.setenv(M._RATE_LIMIT_MIN_ENV, "100")
    monkeypatch.setenv(M._RATE_LIMIT_MAX_ENV, "10")
    assert M._rate_limit_bounds() == (None, None)
    monkeypatch.undo()


def test_bound_warning_is_rate_limited(monkeypatch, caplog):
    from src.domains.mgmt.routes import _vcs_error_map as M

    monkeypatch.setattr(M, "_RATE_LIMIT_ENV_WARNED", set())
    monkeypatch.setenv(M._RATE_LIMIT_MAX_ENV, "not-a-number")
    with caplog.at_level("WARNING", logger="devops-bot"):
        for _ in range(5):
            assert M._rate_limit_bounds() == (None, None)
    hits = [r for r in caplog.records if M._RATE_LIMIT_MAX_ENV in r.getMessage()]
    assert len(hits) == 1, [r.getMessage() for r in caplog.records]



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
    assert "代码托管平台暂时不可用" in err, err
    assert "操作过于频繁" not in err
    assert out.get("retryable") is None
    _clean_after_create()


def _patch_host_repo_gitlab(monkeypatch, marks, raise_exc):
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



def test_three_entry_copy_consistent():
    from src.domains.mgmt.routes import repos as R
    from src.domains.mgmt.routes._vcs_error_map import rate_limited_message

    expected = "操作过于频繁，请 1 分钟后重试"
    assert rate_limited_message(60) == expected
    assert R._host_failure_exception("host_setup", _err(429),
                                     "rate_limited").detail["message"] == expected
    assert R._host_error_text_for("rate_limited", _err(429)) == expected
    assert R._host_error_text("rate_limited") == "操作过于频繁，请稍后重试"
    assert R._host_error_text_for("rate_limited") == "操作过于频繁，请稍后重试"


def _clean_after_create():
    with db_lock:
        c = db.cursor()
        for table in ("managed_repos", "user_repos"):
            try:
                c.execute(f"DELETE FROM {table} WHERE repo_key=?",
                          ("gitcode:owner/newrepo6160",))
            except sqlite3.OperationalError as exc:
                logging.getLogger(__name__).warning(
                    "_clean_after_create: 跳过 %s 清理（%s）", table, exc)
        db.commit()
