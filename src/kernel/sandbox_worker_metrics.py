"""Worker 拉取式管理任务 / Provider 凭据校验的低基数 Prometheus 指标。

注册点唯一：``src.domains.insight.observability.worker_jobs.install(registry)``
（由 ``observability.__init__`` 调用）。业务侧只调 ``record_*`` / ``set_*``：
install 之前全部 no-op，因此 worker 包（不带 prometheus_client）也能安全 import。

标签基数（A13 要求）：只允许枚举维度——

- ``job_type``：台账既有枚举（probe/scan/check_template/kill_sandbox/cleanup/
  validate_cred），按 16 字符截断；``status``：入队/认领/完成/失败等固定枚举；
- provider 校验：只按 ``platform`` + 归一化后的 ``reason`` 两维；
- ``job_id`` / ``task_id`` / ``provider_id`` / 错误原文一律不进标签（无界基数，
  明细留在日志、审计与台账里）。

已知 job_type/status 在 install 时预置为 0：队列排空后 gauge 必须显式归零，
否则告警会挂在「上一次深度」上；计数器预置则让 rate() 从一开始就有分母。
"""
from __future__ import annotations

from typing import Any

from src.kernel.config import log

# ===== 收集器（install 前为 None，调用点全部 no-op）=====

_INSTALL_REGISTRY: Any = None
_JOBS: Any = None
_CLAIM: Any = None
_DURATION: Any = None
_QUEUED: Any = None
_LEASE_EXPIRED: Any = None
_RETRIES: Any = None
_DEAD_LETTER: Any = None
_PROVIDER_CHECK: Any = None

#: 台账 job_type 的已知枚举（worker_job_contract.declared_job_types 的并集）。
KNOWN_JOB_TYPES = ("probe", "scan", "check_template", "kill_sandbox",
                   "cleanup", "validate_cred")
#: 计数器 status 维度（同一 Counter 上区分生命周期阶段）。
KNOWN_STATUSES = ("enqueued", "claimed", "succeeded", "failed",
                  "retried", "redriven")
#: Provider 校验结果/原因（reason 由错误原文归一化，不落原文）。
PROVIDER_RESULTS = ("ok", "fail")
PROVIDER_REASONS = ("ok", "auth_rejected", "timeout", "network", "not_found",
                    "config_changed", "stale_result", "idempotent",
                    "other", "unknown")

_DURATION_BUCKETS = (0.5, 1, 2.5, 5, 10, 30, 60, 120, 300, 600, 1800)
_CLAIM_BUCKETS = (0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10)


def job_type_label(value) -> str:
    """job_type 归一：空值记 unknown，最长 16 字符（保持低基数）。"""
    return str(value or "unknown").strip()[:16] or "unknown"


def platform_label(value) -> str:
    """platform 归一：小写、最长 32 字符，空值记 unknown。"""
    return str(value or "").strip().lower()[:32] or "unknown"


def normalize_reason(error: str) -> str:
    """错误原文 → 固定枚举 reason（标签里绝不落原文/URL/状态码细节）。"""
    text = str(error or "").strip().lower()
    if not text:
        return "unknown"
    if any(key in text for key in ("401", "403", "unauthor", "forbidden",
                                   "credential", "api key", "apikey", "denied")):
        return "auth_rejected"
    if "timeout" in text or "timed out" in text:
        return "timeout"
    if any(key in text for key in ("connect", "network", "dns", "unreachable",
                                   "refused", "tls", "ssl")):
        return "network"
    if "not found" in text or "not_found" in text or "404" in text:
        return "not_found"
    return "other"


def install(registry: Any) -> None:
    """把 worker job / provider 校验指标注册进 CollectorRegistry（按 registry 幂等）。

    同一 registry 二次调用直接返回（保留已绑定的收集器）；换一个 registry
    （测试里常见）则重新绑定，避免旧 registry 上的计数继续被读到。
    """
    global _INSTALL_REGISTRY, _JOBS, _CLAIM, _DURATION, _QUEUED, _LEASE_EXPIRED
    global _RETRIES, _DEAD_LETTER, _PROVIDER_CHECK

    from prometheus_client import Counter, Gauge, Histogram

    if _INSTALL_REGISTRY is registry and _JOBS is not None:
        return
    try:
        jobs = Counter(
            "grape_sandbox_worker_jobs_total",
            "Sandbox worker jobs by job_type and lifecycle status (A13/§10.23).",
            ["job_type", "status"], registry=registry)
        claim = Histogram(
            "grape_sandbox_worker_job_claim_seconds",
            "Worker job claim round-trip latency by job_type (A13/§10.23).",
            ["job_type"], buckets=_CLAIM_BUCKETS, registry=registry)
        duration = Histogram(
            "grape_sandbox_worker_job_duration_seconds",
            "Worker job execution duration by job_type and status (A13/§10.23).",
            ["job_type", "status"], buckets=_DURATION_BUCKETS, registry=registry)
        queued = Gauge(
            "grape_sandbox_worker_jobs_queued",
            "Queued sandbox worker jobs by job_type (backlog depth).",
            ["job_type"], registry=registry)
        lease_expired = Gauge(
            "grape_sandbox_worker_jobs_lease_expired",
            "Running sandbox worker jobs whose lease expired by job_type.",
            ["job_type"], registry=registry)
        retries = Counter(
            "grape_sandbox_job_retries_total",
            "Sandbox worker jobs requeued after a retryable failure by job_type.",
            ["job_type"], registry=registry)
        dead_letter = Counter(
            "grape_sandbox_job_dead_letter_total",
            "Sandbox worker jobs parked in dead_letter by job_type.",
            ["job_type"], registry=registry)
        provider_check = Counter(
            "grape_provider_credential_check_total",
            "Provider credential validations by platform, result and reason.",
            ["platform", "result", "reason"], registry=registry)
    except ValueError:  # pragma: no cover - 同一 registry 重复注册（幂等）
        return

    # 预置零样本：gauge 排空后必须显式归零；counter 让 rate() 一开始就有分母。
    for _jt in KNOWN_JOB_TYPES:
        queued.labels(job_type=_jt).set(0)
        lease_expired.labels(job_type=_jt).set(0)
        for _st in KNOWN_STATUSES:
            jobs.labels(job_type=_jt, status=_st).inc(0)
        retries.labels(job_type=_jt).inc(0)
        dead_letter.labels(job_type=_jt).inc(0)
    for _reason in PROVIDER_REASONS:
        for _result in PROVIDER_RESULTS:
            provider_check.labels(platform="unknown", result=_result,
                                  reason=_reason).inc(0)

    _JOBS, _CLAIM, _DURATION = jobs, claim, duration
    _QUEUED, _LEASE_EXPIRED = queued, lease_expired
    _RETRIES, _DEAD_LETTER, _PROVIDER_CHECK = retries, dead_letter, provider_check
    _INSTALL_REGISTRY = registry


def record_job_event(job_type, status: str) -> None:
    """job 生命周期计数：status ∈ enqueued/claimed/succeeded/failed/retried/...。"""
    if _JOBS is None:
        return
    try:
        _JOBS.labels(job_type=job_type_label(job_type),
                     status=str(status or "unknown")[:16]).inc()
    except Exception as exc:  # noqa: BLE001 - 埋点失败绝不影响主流程
        log.debug("sandbox_worker_metrics job event inc failed: %s", exc)


def observe_claim(job_type, seconds: float) -> None:
    """claim 往返耗时（每次 claim 请求一条观察值）。"""
    if _CLAIM is None:
        return
    try:
        _CLAIM.labels(job_type=job_type_label(job_type)).observe(
            max(0.0, float(seconds or 0.0)))
    except Exception as exc:  # noqa: BLE001
        log.debug("sandbox_worker_metrics claim observe failed: %s", exc)


def observe_duration(job_type, status: str, seconds: float) -> None:
    """job 执行时长 histogram（claim → report；按 job_type + 终态）。"""
    if _DURATION is None:
        return
    try:
        _DURATION.labels(job_type=job_type_label(job_type),
                         status=str(status or "unknown")[:16]).observe(
                             max(0.0, float(seconds or 0.0)))
    except Exception as exc:  # noqa: BLE001 - 埋点失败绝不影响主流程
        log.debug("sandbox_worker_metrics duration observe failed: %s", exc)


def set_queue_depth(job_type, count) -> None:
    """队列积压深度（抓取时按 DB 现算；None/非法值按 0 计）。"""
    if _QUEUED is None:
        return
    try:
        _QUEUED.labels(job_type=job_type_label(job_type)).set(
            max(0, int(count or 0)))
    except Exception as exc:  # noqa: BLE001 - 埋点失败绝不影响主流程
        log.debug("sandbox_worker_metrics queue depth set failed: %s", exc)


def set_lease_expired(job_type, count) -> None:
    """过期租约（worker 崩溃/丢租约）job 数，按 job_type。"""
    if _LEASE_EXPIRED is None:
        return
    try:
        _LEASE_EXPIRED.labels(job_type=job_type_label(job_type)).set(
            max(0, int(count or 0)))
    except Exception as exc:  # noqa: BLE001 - 埋点失败绝不影响主流程
        log.debug("sandbox_worker_metrics lease expired set failed: %s", exc)


def record_retry(job_type) -> None:
    """可重试失败后重新入队的次数。"""
    if _RETRIES is None:
        return
    try:
        _RETRIES.labels(job_type=job_type_label(job_type)).inc()
    except Exception as exc:  # noqa: BLE001 - 埋点失败绝不影响主流程
        log.debug("sandbox_worker_metrics retry inc failed: %s", exc)


def record_dead_letter(job_type) -> None:
    """进入 dead_letter（退避超限/不可重试）的次数。"""
    if _DEAD_LETTER is None:
        return
    try:
        _DEAD_LETTER.labels(job_type=job_type_label(job_type)).inc()
    except Exception as exc:  # noqa: BLE001 - 埋点失败绝不影响主流程
        log.debug("sandbox_worker_metrics dead letter inc failed: %s", exc)


def record_provider_check(platform, *, ok: bool, reason: str = "",
                          error: str = "") -> None:
    """Provider 凭据校验结论（成功/失败 + 归一化原因）。

    ``reason`` 传固定枚举时直接使用；否则从 ``error`` 原文归一化。原文只进日志，
    绝不进标签。
    """
    if _PROVIDER_CHECK is None:
        return
    _reason = str(reason or "").strip().lower()
    if _reason not in PROVIDER_REASONS:
        _reason = "ok" if ok and not str(error or "").strip() else normalize_reason(error or reason)
    try:
        _PROVIDER_CHECK.labels(platform=platform_label(platform),
                               result="ok" if ok else "fail",
                               reason=_reason).inc()
    except Exception as exc:  # noqa: BLE001 - 埋点失败绝不影响主流程
        log.debug("sandbox_worker_metrics provider check inc failed: %s", exc)


__all__ = [
    "KNOWN_JOB_TYPES",
    "KNOWN_STATUSES",
    "PROVIDER_REASONS",
    "PROVIDER_RESULTS",
    "install",
    "job_type_label",
    "normalize_reason",
    "observe_claim",
    "observe_duration",
    "platform_label",
    "record_dead_letter",
    "record_job_event",
    "record_provider_check",
    "record_retry",
    "set_lease_expired",
    "set_queue_depth",
]