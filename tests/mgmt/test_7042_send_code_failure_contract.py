"""Issue #7042：send-code 失败契约、结构化失败日志与进程内熔断。

三层断言：
1. **契约**：同一 verdict 在内测申请与 auth 各发码入口返回同状态码（503/503/429），
   5xx 带 `Retry-After`（默认 30，verdict 优先），429 仍带 `detail.retry_after`。
2. **结构化日志**：失败日志含 scene / error_code / reason / provider / downstream_status /
   异常类型，且不含客户端可控明文（邮箱）。
3. **熔断与并发闸**：连续失败达阈值后不再调用下游、冷却后单探测恢复、in-flight 超限快速失败。

使用独立测试库（同 `test_issue_4481_beta_apply_email.py` 口径），邮件与验证码全部 mock。
"""
import base64 as _b64
import logging
import os
import uuid
from unittest.mock import MagicMock, patch

import pytest

os.environ["DEVOPS_DB_BACKEND"] = "sqlite"
os.environ["DEVOPS_DB_PATH"] = "/tmp/test_issue_7042.db"
os.environ.setdefault("GRAPE_DB_ENCRYPTION_KEY",
                      _b64.urlsafe_b64encode(bytes(range(32))).decode())

if os.path.exists("/tmp/test_issue_7042.db"):
    os.remove("/tmp/test_issue_7042.db")

from fastapi import HTTPException
from fastapi.testclient import TestClient

from src.api.db_setup import _create_tables
from src.api.main import app
from src.domains.mgmt.auth import send_guard as sg
from src.domains.mgmt.auth import verification as v
from src.domains.mgmt.auth.email_service import SendOutcome

_create_tables()

client = TestClient(app)


@pytest.fixture(autouse=True)
def _reset_send_guard():
    """熔断状态是进程内的，用例之间必须隔离。"""
    v.get_send_guard().reset()
    yield
    v.get_send_guard().reset()


def _email(prefix: str = "apply") -> str:
    return f"t7042_{prefix}_{uuid.uuid4().hex[:8]}@example.com"


# ===========================================================================
# 1. 契约：同 verdict 同状态码 + Retry-After
# ===========================================================================

_VERDICTS = (
    ({"error_code": "CODE_SEND_FAILED", "message": "验证码发送失败"}, 503),
    ({"error_code": "CODE_STORE_FAILED", "message": "验证码发送失败，请重试"}, 503),
    ({"error_code": "RATE_LIMITED", "message": "太频繁", "retry_after": 7}, 429),
)


def _beta_apply_send_code(verdict):
    with patch("src.domains.mgmt.auth.email_service.is_email_configured", return_value=True), \
         patch("src.domains.mgmt.auth.verification.send_code",
               return_value={"ok": False, **verdict}):
        return client.post("/api/settings/beta-apply/send-code", json={"email": _email()})


def test_same_verdict_same_status_across_beta_apply_and_auth():
    """502→503 的核心断言：同一错误码在内测申请与 auth 发码入口必须同码同状态。"""
    from src.domains.mgmt.routes import grape_auth as ga

    for verdict, expected in _VERDICTS:
        with pytest.raises(HTTPException) as ei:
            ga._raise_send_code_failure(dict(verdict), "register")
        auth_exc = ei.value
        assert auth_exc.status_code == expected

        r = _beta_apply_send_code(verdict)
        assert r.status_code == expected, (
            f"beta-apply 与 auth 对同一 verdict 的状态码必须一致：verdict={verdict}")
        assert r.json()["detail"]["error_code"] == auth_exc.detail["error_code"]
        assert r.json()["detail"]["message"] == auth_exc.detail["message"]


def test_5xx_carries_retry_after_header_with_default_and_verdict_priority():
    """5xx 必须可重试：默认 30s；verdict 给出具体窗口时以 verdict 为准。"""
    from src.domains.mgmt.routes import grape_auth as ga

    r = _beta_apply_send_code({"error_code": "CODE_SEND_FAILED", "message": "x"})
    assert r.status_code == 503
    assert r.headers.get("Retry-After") == "30"

    with pytest.raises(HTTPException) as ei:
        ga._raise_send_code_failure(
            {"error_code": "CODE_SEND_FAILED", "message": "x", "retry_after": 12}, "register")
    assert ei.value.headers.get("Retry-After") == "12", "verdict 的 retry_after 优先于默认值"

    with patch("src.domains.mgmt.auth.email_service.is_email_configured", return_value=True), \
         patch("src.domains.mgmt.auth.verification.send_code",
               return_value={"ok": False, "error_code": "CODE_STORE_FAILED",
                             "message": "x", "retry_after": 45}):
        r = client.post("/api/settings/beta-apply/send-code", json={"email": _email()})
    assert r.headers.get("Retry-After") == "45"


def test_rate_limit_keeps_429_and_detail_retry_after():
    """限流语义不被熔断覆盖：429 仍带 detail.retry_after。"""
    from src.domains.mgmt.routes import grape_auth as ga

    with pytest.raises(HTTPException) as ei:
        ga._raise_send_code_failure(
            {"error_code": "IP_LIMITED", "message": "太频繁", "retry_after": 9}, "register")
    assert ei.value.status_code == 429
    assert ei.value.detail["retry_after"] == 9

    r = _beta_apply_send_code({"error_code": "RATE_LIMITED", "message": "太频繁",
                               "retry_after": 9})
    assert r.status_code == 429
    assert r.json()["detail"]["retry_after"] == 9


def test_register_send_code_endpoint_returns_503_with_retry_after():
    """auth 侧走真实 HTTP 路径（register）验证接线，不只验辅助函数。"""
    from src.domains.mgmt.routes import grape_auth as ga

    token = uuid.uuid4().hex[:8]
    with patch("src.domains.mgmt.auth.email_service.is_email_configured", return_value=True), \
         patch.object(ga, "is_username_taken", return_value=False), \
         patch.object(ga, "is_email_registered", return_value=False), \
         patch.object(ga.signup_policy, "check_signup_allowed", return_value=True), \
         patch.object(ga.auth_verification, "send_code",
                      return_value={"ok": False, "error_code": "CODE_SEND_FAILED",
                                    "message": "验证码发送失败"}):
        r = client.post("/api/auth/register/send-code",
                        json={"username": f"t7042_{token}", "email": _email("register")})
    assert r.status_code == 503
    assert r.json()["detail"]["error_code"] == "CODE_SEND_FAILED"
    assert r.headers.get("Retry-After") == "30"


def test_failure_reason_label_is_bounded():
    """日志/指标标签只能取封闭词表：外部写入的任意 reason 不得进入标签。"""
    assert v.send_failure_reason(
        {"error_code": "CODE_SEND_FAILED", "reason": "circuit_open"}) == "circuit_open"
    assert v.send_failure_reason(
        {"error_code": "CODE_SEND_FAILED", "reason": "arbitrary-label-<script>"}
    ) == "upstream_unavailable"
    assert set(v.SEND_FAILURE_REASONS) >= {"circuit_open", "inflight_saturated"}


# ===========================================================================
# 2. 结构化失败日志
# ===========================================================================

def test_failure_log_carries_downstream_fields_without_plaintext(caplog):
    """故障期不看日志就无从定位「哪个下游、什么状态、哪类异常」。"""
    outcome = SendOutcome(False, provider="resend", downstream_status=429,
                          error_type="HTTPError")
    email = _email("leak")

    with patch.object(v, "_rate_limit_rejection", return_value=None), \
         patch.object(v, "get_email_service",
                      return_value=MagicMock(send_verification_code=lambda *a, **k: outcome)), \
         caplog.at_level(logging.WARNING):
        verdict = v.send_code(email, "beta_apply")

    assert verdict["error_code"] == "CODE_SEND_FAILED"
    text = "\n".join(r.getMessage() for r in caplog.records)
    assert "scene=beta_apply" in text
    assert "error_code=CODE_SEND_FAILED" in text
    assert "reason=upstream_unavailable" in text
    assert "provider=resend" in text
    assert "downstream_status=429" in text
    assert "exception=HTTPError" in text
    assert email not in text, "失败日志不得包含收件邮箱（客户端可控明文）"


def test_resend_failure_reports_status_and_hides_response_body(caplog):
    """provider 响应原文不进日志：只留状态码。"""
    from src.domains.mgmt.auth import email_service as es

    resp = MagicMock(status_code=429, text="quota exceeded for key sk-live-7042")
    with patch.object(es, "_smtp_host", return_value=""), \
         patch.object(es, "_resend_api_key", return_value="k"), \
         patch("requests.post", return_value=resp), \
         caplog.at_level(logging.WARNING):
        outcome = es.get_email_service()._send_resend("a@example.com", "s", "<p>x</p>")

    assert outcome.ok is False
    assert outcome.provider == "resend"
    assert outcome.downstream_status == 429
    text = "\n".join(r.getMessage() for r in caplog.records)
    assert "sk-live-7042" not in text


# ===========================================================================
# 3. 熔断与并发闸
# ===========================================================================

def _send_code_with(guard, service_return):
    """在固定 guard 下调用 verification.send_code（跳过限流与存储）。"""
    with patch.object(v, "_rate_limit_rejection", return_value=None), \
         patch.object(v, "get_send_guard", return_value=guard), \
         patch.object(v, "get_email_service",
                      return_value=MagicMock(
                          send_verification_code=lambda *a, **k: service_return())):
        return v.send_code(_email(), "beta_apply")


def test_circuit_opens_after_threshold_and_skips_downstream(monkeypatch):
    """阈值后熔断打开：下游 mock 调用计数为 0。"""
    guard = sg.SendGuard(failure_threshold=3, cooldown_seconds=30, max_inflight=8)
    clock = [1000.0]
    monkeypatch.setattr(sg, "_now", lambda: clock[0])
    calls = []

    def _failing():
        calls.append(1)
        return SendOutcome(False, provider="smtp", error_type="SMTPConnectError")

    for _ in range(3):
        verdict = _send_code_with(guard, _failing)
        assert verdict["error_code"] == "CODE_SEND_FAILED"
    assert len(calls) == 3

    blocked = _send_code_with(guard, _failing)
    assert blocked["reason"] == "circuit_open"
    assert blocked["error_code"] == "CODE_SEND_FAILED"
    assert len(calls) == 3, "熔断打开后不得再调用下游"


def test_half_open_single_probe_recovers_then_closes(monkeypatch):
    """冷却后只放一个探测：成功关闭熔断，其余请求恢复放行。"""
    guard = sg.SendGuard(failure_threshold=2, cooldown_seconds=30, max_inflight=8)
    clock = [2000.0]
    monkeypatch.setattr(sg, "_now", lambda: clock[0])
    results = [False, False, True]
    calls = []

    def _next():
        calls.append(1)
        return SendOutcome(results.pop(0))

    for _ in range(2):
        _send_code_with(guard, _next)
    assert guard.snapshot()["open"] is True
    assert _send_code_with(guard, _next)["reason"] == "circuit_open"

    clock[0] += 31
    assert _send_code_with(guard, _next)["ok"] is True, "冷却后单探测应被放行并成功"
    assert len(calls) == 3
    assert guard.snapshot()["open"] is False, "探测成功必须关闭熔断"
    assert _send_code_with(guard, lambda: SendOutcome(True))["ok"] is True
    assert guard.snapshot()["failures"] == 0


def test_half_open_probe_failure_reopens(monkeypatch):
    """探测失败立即重开，下一个请求继续快速失败。"""
    guard = sg.SendGuard(failure_threshold=1, cooldown_seconds=30, max_inflight=8)
    clock = [3000.0]
    monkeypatch.setattr(sg, "_now", lambda: clock[0])
    calls = []

    def _failing():
        calls.append(1)
        return SendOutcome(False, provider="smtp")

    _send_code_with(guard, _failing)
    assert guard.snapshot()["open"] is True
    clock[0] += 31
    _send_code_with(guard, _failing)
    assert len(calls) == 2, "冷却后的首个请求是半开探测，确实调用下游"
    assert _send_code_with(guard, _failing)["reason"] == "circuit_open"
    assert len(calls) == 2


def test_inflight_cap_fails_fast_and_releases():
    """并发闸满 → inflight_saturated；结算后可再次占用。"""
    guard = sg.SendGuard(failure_threshold=99, cooldown_seconds=30, max_inflight=1)
    assert guard.acquire() == ""
    assert guard.acquire() == "inflight_saturated"
    guard.release(True)
    assert guard.acquire() == ""