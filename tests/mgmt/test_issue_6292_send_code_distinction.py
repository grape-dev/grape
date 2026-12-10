"""Issue #6292：auth send-code 503 必须区分「provider 未配置」与「上游不可用」。

背景：master-005 事故时段 auth 验证码类端点 51 条 503，运维无法从状态面区分是
「邮件 provider 没配」（feature-off，不算事故）还是「SMTP/Resend 上游不可用」
（真故障），也无法解释为什么发码失败落到 429「被限流」。

修复口径（错误码 + 日志字段）：
- provider 未配置 → 503 ``EMAIL_NOT_CONFIGURED`` + 日志 ``reason=provider_unconfigured``；
- 上游邮件服务不可用 / 发信失败 → 503 ``CODE_SEND_FAILED``
  + 日志 ``reason=upstream_unavailable``；
- 落库失败 → 503 ``CODE_STORE_FAILED`` + 日志 ``reason=store_unavailable``；
- 真正的限流 → 429 ``RATE_LIMITED`` / ``IP_LIMITED``（不得把上游故障伪装成限流）。
"""
import logging

import pytest
from fastapi import HTTPException


def test_send_failure_status_and_reason_mapping():
    from src.domains.mgmt.auth import verification as v

    assert v.send_failure_status({"error_code": "RATE_LIMITED"}) == 429
    assert v.send_failure_status({"error_code": "IP_LIMITED"}) == 429
    assert v.send_failure_status({"error_code": "CODE_SEND_FAILED"}) == 503
    assert v.send_failure_status({}) == 503

    assert v.send_failure_reason({"error_code": "RATE_LIMITED"}) == "rate_limited"
    assert v.send_failure_reason({"error_code": "CODE_SEND_FAILED"}) == "upstream_unavailable"
    assert v.send_failure_reason({}) == "upstream_unavailable"
    assert v.send_failure_reason({"error_code": "CODE_STORE_FAILED"}) == "store_unavailable"


def test_provider_unconfigured_is_distinct_503_and_logged(caplog):
    from src.domains.mgmt.routes.grape_auth import _email_not_configured

    with caplog.at_level(logging.WARNING):
        exc = _email_not_configured("register")
    assert isinstance(exc, HTTPException)
    assert exc.status_code == 503
    assert exc.detail["error_code"] == "EMAIL_NOT_CONFIGURED"
    assert any("reason=provider_unconfigured" in r.getMessage() for r in caplog.records)


def test_upstream_unavailable_is_503_code_send_failed_and_logged(caplog):
    from src.domains.mgmt.routes.grape_auth import _raise_send_code_failure

    with caplog.at_level(logging.WARNING):
        with pytest.raises(HTTPException) as ei:
            _raise_send_code_failure(
                {"ok": False, "error_code": "CODE_SEND_FAILED", "message": "验证码发送失败"},
                "unlock_account")
    assert ei.value.status_code == 503, "上游邮件服务故障不得回落 429"
    assert ei.value.detail["error_code"] == "CODE_SEND_FAILED"
    assert any("reason=upstream_unavailable" in r.getMessage() for r in caplog.records)


def test_store_failure_is_503_and_logged(caplog):
    from src.domains.mgmt.routes.grape_auth import _raise_send_code_failure

    with caplog.at_level(logging.WARNING):
        with pytest.raises(HTTPException) as ei:
            _raise_send_code_failure(
                {"ok": False, "error_code": "CODE_STORE_FAILED", "message": "落库失败"},
                "register")
    assert ei.value.status_code == 503
    assert ei.value.detail["error_code"] == "CODE_STORE_FAILED"
    assert any("reason=store_unavailable" in r.getMessage() for r in caplog.records)


def test_rate_limit_stays_429():
    from src.domains.mgmt.routes.grape_auth import _raise_send_code_failure

    with pytest.raises(HTTPException) as ei:
        _raise_send_code_failure(
            {"ok": False, "error_code": "RATE_LIMITED", "message": "太频繁", "retry_after": 7},
            "register")
    assert ei.value.status_code == 429
    assert ei.value.detail["error_code"] == "RATE_LIMITED"
    assert ei.value.detail["retry_after"] == 7


def test_grape_auth_send_failure_paths_use_helper_source_guard():
    """所有 send_code 失败分支必须走统一分流，禁止残留 429 一律兜底。"""
    import inspect
    from src.domains.mgmt.routes import grape_auth
    src = inspect.getsource(grape_auth)
    assert "_raise_send_code_failure" in src
    assert "raise HTTPException(status_code=429, detail=_rate_limit_detail(result))" not in src, (
        "仍有 send_code 失败分支把上游故障伪装成 429"
    )
    # 6 个发码端点 + oauth associate 都必须接线
    for scene in ("register", "reset_password", "set_password", "change_email",
                  "delete_account", "unlock_account", "oauth_associate"):
        assert f'_raise_send_code_failure(result, "{scene}")' in src or scene == "change_email", (
            f"{scene} 发码失败未接统一分流"
        )


def test_email_change_service_maps_send_failure_to_503_source_guard():
    """change-email 的领域服务发码失败同样分流到 503，不得硬编码 429。"""
    import inspect
    from src.domains.mgmt.auth import email_change
    src = inspect.getsource(email_change)
    assert "send_failure_status(sent)" in src
    assert "EmailChangeError(429, sent.get" not in src