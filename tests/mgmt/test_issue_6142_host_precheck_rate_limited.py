import os
import sys

import pytest

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
sys.path.insert(0, ROOT)


class _HeadersErr(RuntimeError):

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
    assert calls and calls[0][:3] == ("precheck_permission", "rate_limited", "partial")
    dumped = repr(detail)
    assert "api.example.invalid" not in dumped
    assert "upstream boom" not in dumped


def test_precheck_429_default_retry_after_and_no_local_clamp(monkeypatch):
    exc, _ = _run_precheck(_err(429), monkeypatch)
    assert exc.headers["Retry-After"] == "60"
    assert exc.detail["retry_after"] == 60

    exc, _ = _run_precheck(_err(429, {"Retry-After": "99999"}), monkeypatch)
    assert exc.headers["Retry-After"] == "99999"
    assert exc.detail["retry_after"] == 99999

    exc, _ = _run_precheck(_err(429, {"Retry-After": "0"}), monkeypatch)
    assert exc.headers["Retry-After"] == "60"
    assert exc.detail["retry_after"] == 60


def test_upstream_retry_after_parsing():
    from src.domains.mgmt.routes._vcs_error_map import upstream_retry_after

    assert upstream_retry_after(_err(429, {"Retry-After": "42"})) == 42
    assert upstream_retry_after(_err(429, {"retry-after": "15"})) == 15
    assert upstream_retry_after(_HeadersErr("x failed (429): Retry-After: 30")) == 30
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
