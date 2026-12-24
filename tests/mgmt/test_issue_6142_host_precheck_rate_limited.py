"""Issue #6142: 托管权限预检 429 限流必须归类为 429 + RATE_LIMITED + Retry-After。

背景：`_v5_host_precheck` 的 `except RuntimeError` 分支只显式处理 404/401/403，
其余状态码（含 429）统一落 `upstream_unavailable` + 502。同文件既有的
`_classify_host_error()`（429 → rate_limited）与 `_HOST_ERROR_TEXT["rate_limited"]`
因此从未被这条路径使用，用户看到「平台暂时不可用」并连续重试，继续消耗账号配额。

本组用例锁定：
1. 429 → HTTP 429 + error_code=RATE_LIMITED + Retry-After（取上游响应头，缺省 60s；
   默认按上游原值，仅当 GRAPE_HOST_RATE_LIMIT_{MIN,MAX}_SECONDS 配置时才收窄）；
2. host 诊断落 `rate_limited` / `precheck_permission` / `partial`；
3. 404/401/403/5xx 回归语义不变；
4. 响应体不含上游 URL/报文。
"""
import os
import sys

import pytest

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
sys.path.insert(0, ROOT)


class _HeadersErr(RuntimeError):
    """模拟携带响应头的 `UpstreamAPIError`（仅暴露本用例需要的 headers）。"""

    def __init__(self, message, headers=None):
        super().__init__(message)
        self.headers = headers


def _err(code, headers=None):
    return _HeadersErr(
        f"GitCode API GET https://api.example.invalid/x failed ({code}): upstream boom",
        headers=headers,
    )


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


def test_precheck_429_returns_429_with_upstream_retry_after(monkeypatch):
    from fastapi import HTTPException

    from src.domains.mgmt.routes._vcs_error_map import rate_limited_message

    exc, calls = _run_precheck(_err(429, {"Retry-After": "120"}), monkeypatch)
    assert isinstance(exc, HTTPException)
    assert exc.status_code == 429
    assert exc.headers == {"Retry-After": "120"}
    detail = exc.detail
    assert detail["code"] == 429
    assert detail["error_code"] == "RATE_LIMITED"
    assert detail["message"] == rate_limited_message(120)
    assert detail["retry_after"] == 120
    assert detail["retryable"] is True
    assert detail["host_status"] == "partial"
    assert detail["step"] == "precheck_permission"
    # 诊断落库：rate_limited，而不是 upstream_unavailable（第 4 参携带本次异常）
    assert calls and calls[0][:3] == ("precheck_permission", "rate_limited", "partial")
    # 不泄露上游内部 URL / 原始报文
    dumped = repr(detail)
    assert "api.example.invalid" not in dumped
    assert "upstream boom" not in dumped


def test_precheck_429_default_retry_after_and_no_local_clamp(monkeypatch):
    exc, _ = _run_precheck(_err(429), monkeypatch)
    assert exc.headers["Retry-After"] == "60"
    assert exc.detail["retry_after"] == 60

    # 无 env 边界时不引入本地「经验上限」：上游原值原样透出
    exc, _ = _run_precheck(_err(429, {"Retry-After": "99999"}), monkeypatch)
    assert exc.headers["Retry-After"] == "99999"
    assert exc.detail["retry_after"] == 99999

    exc, _ = _run_precheck(_err(429, {"Retry-After": "0"}), monkeypatch)
    assert exc.headers["Retry-After"] == "60"
    assert exc.detail["retry_after"] == 60


def test_upstream_retry_after_parsing():
    from src.domains.mgmt.routes._vcs_error_map import upstream_retry_after

    assert upstream_retry_after(_err(429, {"Retry-After": "42"})) == 42
    # 响应头键名大小写不敏感
    assert upstream_retry_after(_err(429, {"retry-after": "15"})) == 15
    # 异常文本内嵌 Retry-After
    assert upstream_retry_after(_HeadersErr("x failed (429): Retry-After: 30")) == 30
    # 缺省 60 / 非数字回落缺省 / 无 env 边界时上游原值透出
    assert upstream_retry_after(_err(429)) == 60
    assert upstream_retry_after(_err(429, {"Retry-After": "later"})) == 60
    assert upstream_retry_after(_err(429, {"Retry-After": "99999"})) == 99999
    assert upstream_retry_after(_err(429), default=15) == 15


def test_host_rate_limited_detail_shape():
    from src.domains.mgmt.routes._vcs_error_map import host_rate_limited_detail

    detail = host_rate_limited_detail("gitcode_user_permission", _err(429),
                                      retry_after=90)
    assert detail["code"] == 429
    assert detail["error_code"] == "RATE_LIMITED"
    assert detail["retry_after"] == 90
    assert detail["retryable"] is True
    assert detail["host_status"] == "partial"
    assert detail["missing"] == []
    assert detail["step"] == "precheck_permission"
    assert detail["upstream"] == {
        "stage": "gitcode_user_permission", "status": 429, "retryable": True}
    assert "api.example.invalid" not in repr(detail)


@pytest.mark.parametrize("code,status,expected_code", [
    (404, 404, None),
    (401, 403, "TOKEN_PERMISSION_INSUFFICIENT"),
    (403, 403, "TOKEN_PERMISSION_INSUFFICIENT"),
    (500, 502, None),
    (503, 502, None),
])
def test_precheck_status_regressions(monkeypatch, code, status, expected_code):
    from fastapi import HTTPException

    exc, calls = _run_precheck(_err(code), monkeypatch)
    assert isinstance(exc, HTTPException)
    assert exc.status_code == status
    assert calls and calls[0][0] == "precheck_permission"
    if status == 404:
        assert calls[0][1] == "repo_not_found"
    elif status == 403:
        assert calls[0][1] == "permission_denied"
        assert exc.detail.get("error_code") == expected_code
    else:
        assert calls[0][1] == "upstream_unavailable"
    assert "api.example.invalid" not in repr(getattr(exc, "detail", None))


def test_classify_host_error_429_is_rate_limited():
    from src.domains.mgmt.routes.repos import (
        _classify_host_error,
        _host_http_error_code,
    )

    assert _classify_host_error(_err(429)) == "rate_limited"
    assert _host_http_error_code({"error_code": "RATE_LIMITED"}) == "rate_limited"


@pytest.fixture(scope="module", autouse=True)
def _ensure_tables():
    from src.api import db_setup
    db_setup.init_database()


def test_host_endpoint_returns_429_for_rate_limited(monkeypatch):
    """端到端：预检 429 直达响应（状态码 + Retry-After 头不被中间层改写）。"""
    from fastapi.testclient import TestClient

    from src.api.deps import require_no_session_token
    from src.api.main import app
    from src.domains.mgmt.routes import repos as R

    app.dependency_overrides[require_no_session_token] = lambda: {
        "id": 9911, "username": "i6142", "auth_type": "jwt", "role": "user"}
    monkeypatch.setattr("src.domains.mgmt.user.db.get_webhook_url",
                        lambda: "http://test.local/webhook/gitcode")
    monkeypatch.setattr("src.domains.mgmt.routes.repos.get_user_token_for",
                        lambda *a, **k: "user-token")
    _raise429 = lambda *a, **k: (_ for _ in ()).throw(_err(429, {"Retry-After": "77"}))
    monkeypatch.setattr(R, "with_oauth_token", _raise429)
    # 本用例验的是「预检 429 直达」，认领闸门的上游探测另有用例覆盖，这里放行
    monkeypatch.setattr(R, "_claim_allowed", lambda *a, **k: True)
    try:
        r = TestClient(app).post("/api/repos/host?provider=gitcode",
                                 json={"full_name": "i6142/sample"})
    finally:
        app.dependency_overrides.pop(require_no_session_token, None)

    assert r.status_code == 429, r.text
    assert r.headers.get("Retry-After") == "77"
    body = r.json()
    detail = body.get("detail", body)
    assert detail.get("error_code") == "RATE_LIMITED"
    assert detail.get("retry_after") == 77
    assert "api.example.invalid" not in r.text