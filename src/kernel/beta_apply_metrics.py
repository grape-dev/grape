from __future__ import annotations

from typing import Any


SEND_CODE_RESULTS = (
    "ok",
    "email_not_configured",
    "email_invalid",
    "rate_limited",
    "send_failed",
    "store_failed",
    "crypto_unavailable",
    "failed",
)

SUBMIT_RESULTS = (
    "ok",
    "reason_required",
    "username_not_found",
    "code_invalid",
    "rate_limited",
    "verify_invalid",
    "crypto_unavailable",
    "forward_failed",
    "not_configured",
    "failed",
)

SYNC_ACTIONS = (
    "synced",
    "conflict",
    "pending",
    "noop",
    "failed",
)

CHECK_RESULTS = (
    "found",
    "not_found",
    "unknown",
    "rate_limited",
    "invalid",
)

VERIFY_RESULTS = (
    "issued",
    "invalid",
    "expired",
    "reused",
    "mismatch",
    "accepted",
    "crypto_unavailable",
    "present",
)


_SEND_CODE: Any = None
_SEND_CODE_FAILURE: Any = None
_SUBMIT: Any = None
_SYNC: Any = None
_CHECK: Any = None
_VERIFY: Any = None
_INSTALL_REGISTRY: Any = None


def install(registry: Any) -> None:
    global _SEND_CODE, _SUBMIT, _SYNC, _CHECK, _VERIFY, _INSTALL_REGISTRY
    from prometheus_client import Counter

    if _INSTALL_REGISTRY is registry and _SEND_CODE is not None:
        return
    try:
        _new_send_code = Counter(
            "grape_beta_apply_send_code_total",
            "Beta apply e-mail verification code requests by result (Issue #4481).",
            ["result"],
            registry=registry,
        )
        # Issue #7042：``result`` 只回答「成功/失败」，故障期看不出是下游发信、落库
        # 还是熔断——排障要靠原因维度，且原因取自封闭词表，标签基数有界。
        _new_send_code_failure = Counter(
            "grape_beta_apply_send_code_failure_total",
            "Beta apply e-mail verification code failures by reason (Issue #7042).",
            ["reason"],
            registry=registry,
        )
        _new_submit = Counter(
            "grape_beta_apply_submit_total",
            "Beta apply submissions by result (Issue #4481).",
            ["result"],
            registry=registry,
        )
        _new_sync = Counter(
            "grape_beta_apply_sync_total",
            "Beta apply e-mail synchronisation after signup/login (Issue #4481).",
            ["action", "reason"],
            registry=registry,
        )
        _new_check = Counter(
            "grape_beta_apply_check_total",
            "Beta apply account existence checks by result (Issue #5297).",
            ["result"],
            registry=registry,
        )
        _new_verify = Counter(
            "grape_beta_apply_verify_total",
            "Beta apply ownership verify credential results (Issue #6300).",
            ["result"],
            registry=registry,
        )
    except ValueError:
        return
    _SEND_CODE = _new_send_code
    _SEND_CODE_FAILURE = _new_send_code_failure
    _SUBMIT = _new_submit
    _SYNC = _new_sync
    _CHECK = _new_check
    _VERIFY = _new_verify
    _INSTALL_REGISTRY = registry


def _inc(metric: Any, **labels: str) -> None:
    if metric is None:
        return
    try:
        metric.labels(**labels).inc()
    except Exception:
        return


def record_send_code(result: str) -> None:
    _inc(_SEND_CODE, result=str(result or "failed"))


def record_send_code_failure(reason: str) -> None:
    """记一次申请页发码失败原因（reason 取 ``SEND_CODE_FAILURE_REASONS`` 之一）。"""
    _inc(_SEND_CODE_FAILURE, reason=str(reason or "upstream_unavailable"))


def record_submit(result: str) -> None:
    _inc(_SUBMIT, result=str(result or "failed"))


def record_check(result: str) -> None:
    _inc(_CHECK, result=str(result or "unknown"))

def record_verify(result: str) -> None:
    _inc(_VERIFY, result=str(result or "invalid"))


def record_sync(action: str, reason: str = "") -> None:
    _inc(_SYNC, action=str(action or "failed"), reason=str(reason or "none"))


_SEND_CODE_ERROR_RESULTS = {
    "RATE_LIMITED": "rate_limited",
    "IP_LIMITED": "rate_limited",
    "CODE_SEND_FAILED": "send_failed",
    "CODE_STORE_FAILED": "store_failed",
    "EMAIL_INVALID": "email_invalid",
}


def send_code_result_from_verdict(verdict: dict | None) -> str:
    verdict = verdict or {}
    if verdict.get("ok"):
        return "ok"
    return _SEND_CODE_ERROR_RESULTS.get(str(verdict.get("error_code") or ""), "failed")