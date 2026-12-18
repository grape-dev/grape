"""业务 API 注入守护探测指标（Issue #6536）。

`prompt_builder` 的业务 API 候选探测结果与回退次数在这里成为可查询计数器，
守护是否命中成功路径因此可巡检，不依赖日志检索。

    grape_business_api_probe_total{outcome,source}          Counter
        outcome = reachable   候选通过探测，命中注入基址
        outcome = unreachable 候选探测失败，回退到下一候选
        outcome = skipped     已命中可达候选，后续候选未探测
        outcome = guard_off   守护关闭（GRAPE_BUSINESS_API_GUARD=off）直接采用
    grape_business_api_guard_fallback_total{reason}          Counter
        reason = degraded               全部候选失败，显式 degraded、不再回退注入
        reason = unreachable_fallback  本机选择兜底到运维声明基址（guard=off 旧路径）
        reason = no_candidate          候选链为空（配置缺失）
        reason = strict_blocked         strict 模式无可用候选，阻断注入
        reason = exception_fallback     求值异常，走本机端口兜底
    grape_business_api_task_env_inject_fail_total{reason}    Counter
        reason = no_candidate          候选链为空，任务 env 无 GRAPE_SERVER_URL
        reason = candidates_rejected   候选全部被探测拒绝，注入显式空基址
        reason = missing               读取侧缺失且无 fallback，fail-closed
        reason = degraded              读取侧带 degraded 标记，不回填

标签基数有界：`outcome` / `source` / `reason` 均取自固定枚举，`source` 的运行时值
来自 `_business_candidate_chain` / `_select_local_business_base`，越界值折叠为 `unknown`。

install 前全部 no-op（worker 包不带 prometheus_client 也能 import），
口径与 ``src/kernel/issue_entry_metrics.py`` 一致。
"""
from __future__ import annotations

from typing import Any

# ===== 收集器（install 前为 None，调用点全部 no-op）=====

_PROBE: Any = None
_FALLBACK: Any = None
_INJECT_FAIL: Any = None
_INSTALL_REGISTRY: Any = None

# outcome 枚举（控基数）
OUTCOME_REACHABLE = "reachable"
OUTCOME_UNREACHABLE = "unreachable"
OUTCOME_SKIPPED = "skipped"
OUTCOME_GUARD_OFF = "guard_off"
_OUTCOMES = frozenset({
    OUTCOME_REACHABLE, OUTCOME_UNREACHABLE, OUTCOME_SKIPPED, OUTCOME_GUARD_OFF,
})

# fallback reason 枚举（控基数）
REASON_DEGRADED = "degraded"
REASON_UNREACHABLE_FALLBACK = "unreachable_fallback"
REASON_NO_CANDIDATE = "no_candidate"
REASON_STRICT_BLOCKED = "strict_blocked"
REASON_EXCEPTION_FALLBACK = "exception_fallback"
_REASONS = frozenset({
    REASON_DEGRADED, REASON_UNREACHABLE_FALLBACK, REASON_NO_CANDIDATE,
    REASON_STRICT_BLOCKED, REASON_EXCEPTION_FALLBACK,
})

# task env 注入失败 reason 枚举（控基数，Issue #6810）
REASON_CANDIDATES_REJECTED = "candidates_rejected"
REASON_MISSING = "missing"
_INJECT_FAIL_REASONS = frozenset({
    REASON_NO_CANDIDATE, REASON_CANDIDATES_REJECTED, REASON_MISSING, REASON_DEGRADED,
})

# source 枚举（与 `_business_candidate_chain` / `_select_local_business_base` 来源标签
# 保持一致，控基数）；`unreachable_fallback` 是本机选择全失败的兜底来源。
KNOWN_SOURCES = frozenset({
    "explicit_config", "local_business_port", "server_base_url",
    "worker_connect_url", "exception_fallback", "unreachable_fallback",
})


def install(registry: Any) -> None:
    """把业务 API 探测指标注册进 prometheus_client CollectorRegistry（按 registry 幂等）。"""
    global _PROBE, _FALLBACK, _INJECT_FAIL, _INSTALL_REGISTRY
    from prometheus_client import Counter

    if _INSTALL_REGISTRY is registry and _PROBE is not None:
        return
    try:
        _new_probe = Counter(
            "grape_business_api_probe_total",
            "Business API candidate probe outcomes (Issue #6536).",
            ["outcome", "source"],
            registry=registry,
        )
        _new_fallback = Counter(
            "grape_business_api_guard_fallback_total",
            "Business API injection guard fallbacks (Issue #6536).",
            ["reason"],
            registry=registry,
        )
        _new_inject_fail = Counter(
            "grape_business_api_task_env_inject_fail_total",
            "Task env GRAPE_SERVER_URL injection failures (Issue #6810).",
            ["reason"],
            registry=registry,
        )
    except ValueError:  # pragma: no cover - 同一 registry 重复注册（幂等）
        return
    _PROBE = _new_probe
    _FALLBACK = _new_fallback
    _INJECT_FAIL = _new_inject_fail
    _INSTALL_REGISTRY = registry


def _bounded(value: str, allowed: frozenset, fallback: str) -> str:
    text = str(value or "").strip()
    return text if text in allowed else fallback


def observe_probe(outcome: str, source: str) -> None:
    """记一次候选探测结果（reachable / unreachable / skipped / guard_off）。"""
    if _PROBE is None:
        return
    try:
        _PROBE.labels(
            outcome=_bounded(outcome, _OUTCOMES, "unknown"),
            source=_bounded(source, KNOWN_SOURCES, "unknown"),
        ).inc()
    except (ValueError, KeyError, AttributeError):
        return


def observe_fallback(reason: str) -> None:
    """记一次守护回退（degraded / unreachable_fallback / no_candidate / strict_blocked / exception_fallback）。"""
    if _FALLBACK is None:
        return
    try:
        _FALLBACK.labels(reason=_bounded(reason, _REASONS, "unknown")).inc()
    except (ValueError, KeyError, AttributeError):
        return


def observe_task_env_inject_fail(reason: str) -> None:
    """记一次任务 env 的 GRAPE_SERVER_URL 注入失败（Issue #6810）。

    reason 取 `no_candidate` / `candidates_rejected`（解析侧）或 `missing` /
    `degraded`（读取侧 fail-closed）。
    """
    if _INJECT_FAIL is None:
        return
    try:
        _INJECT_FAIL.labels(
            reason=_bounded(reason, _INJECT_FAIL_REASONS, "unknown")).inc()
    except (ValueError, KeyError, AttributeError):
        return
