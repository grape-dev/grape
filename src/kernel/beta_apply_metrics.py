"""内测申请邮箱链路的业务计数器（Issue #4481，架构闸 A13）。

背景：本特性新增「发码 → 校验 → 留痕 → OAuth 建号/登录同步」链路，其判定结果
（同步成功 / 冲突 / 待定）与发码故障（限流 / 发信失败 / 落库失败）此前只落日志。
所有权闸是账号安全敏感判定，冲突率与发码故障率是「这道闸是否误伤真实用户」的
直接运维信号，只能 grep 日志就等于不可观测（同 Issue #4219 的教训：10 分钟
2,353 条 WARNING、控制台与巡检都看不见）。

本模块提供三个计数器（收集器定义在 kernel：kernel 不依赖 domains，由 insight 域
registry 调 ``install(registry)`` 注入，口径与 ``src/kernel/claim_metrics.py`` /
``src/kernel/comment_metrics.py`` 一致）：

    grape_beta_apply_send_code_total{result}        Counter  申请页发码结果
    grape_beta_apply_send_code_failure_total{reason} Counter 申请页发码失败原因（Issue #7042）
    grape_beta_apply_submit_total{result}           Counter  申请提交结果（含转发失败）
    grape_beta_apply_sync_total{action,reason}      Counter  建号/登录后的申请邮箱同步结果

标签基数有界：``result`` 与 ``action``/``reason`` 都取自固定枚举（见下方常量与
``auth/beta_apply_email.py`` 的 ``STATUS_*``/``REASON_*`` 常量）。

install 前全部 no-op（worker 包不带 prometheus_client 也能 import）。
"""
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

SEND_CODE_FAILURE_REASONS = (
    "rate_limited",
    "store_unavailable",
    "upstream_unavailable",
    "circuit_open",
    "inflight_saturated",
)


_SEND_CODE: Any = None
_SEND_CODE_FAILURE: Any = None
_SUBMIT: Any = None
_SYNC: Any = None
_CHECK: Any = None
_VERIFY: Any = None
_INSTALL_REGISTRY: Any = None


def install(registry: Any) -> None:
    """把内测申请计数器注册到 prometheus_client CollectorRegistry（按 registry 幂等）。

    同一 registry 二次调用捕获 ``ValueError`` 直接返回（保留已绑定的收集器）；
    换一个 registry（测试里常见）则重新绑定，避免旧 registry 的计数继续被读到
    （与 ``claim_metrics.install`` 同口径）。
    """
    global _SEND_CODE, _SEND_CODE_FAILURE, _SUBMIT, _SYNC, _CHECK, _VERIFY, _INSTALL_REGISTRY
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
    """记一次申请页发码结果（result 取 ``SEND_CODE_RESULTS`` 之一）。"""
    _inc(_SEND_CODE, result=str(result or "failed"))


def record_send_code_failure(reason: str) -> None:
    """记一次申请页发码失败原因（reason 取 ``SEND_CODE_FAILURE_REASONS`` 之一）。"""
    _inc(_SEND_CODE_FAILURE, reason=str(reason or "upstream_unavailable"))


def record_submit(result: str) -> None:
    """记一次申请提交结果（result 取 ``SUBMIT_RESULTS`` 之一）。"""
    _inc(_SUBMIT, result=str(result or "failed"))


def record_check(result: str) -> None:
    """记一次匿名账号存在性探测结果（result 取 ``CHECK_RESULTS`` 之一）。"""
    _inc(_CHECK, result=str(result or "unknown"))

def record_verify(result: str) -> None:
    """记一次归属核验凭据结果（result 取 ``VERIFY_RESULTS`` 之一，Issue #6300）。"""
    _inc(_VERIFY, result=str(result or "invalid"))


def record_sync(action: str, reason: str = "") -> None:
    """记一次建号/登录后的申请邮箱同步结果（action 取 ``SYNC_ACTIONS`` 之一）。"""
    _inc(_SYNC, action=str(action or "failed"), reason=str(reason or "none"))


_SEND_CODE_ERROR_RESULTS = {
    "RATE_LIMITED": "rate_limited",
    "IP_LIMITED": "rate_limited",
    "CODE_SEND_FAILED": "send_failed",
    "CODE_STORE_FAILED": "store_failed",
    "EMAIL_INVALID": "email_invalid",
}


def send_code_result_from_verdict(verdict: dict | None) -> str:
    """把验码服务返回的 verdict 归一成 ``SEND_CODE_RESULTS`` 里的标签。"""
    verdict = verdict or {}
    if verdict.get("ok"):
        return "ok"
    return _SEND_CODE_ERROR_RESULTS.get(str(verdict.get("error_code") or ""), "failed")