from __future__ import annotations

from typing import Any

from src.kernel.config import log


_INSTALL_REGISTRY: Any = None
_JOBS: Any = None
_CLAIM: Any = None
_DURATION: Any = None
_QUEUED: Any = None
_LEASE_EXPIRED: Any = None
_RETRIES: Any = None
_DEAD_LETTER: Any = None
_PROVIDER_CHECK: Any = None

KNOWN_JOB_TYPES = ("probe", "scan", "check_template", "kill_sandbox",
                   "cleanup", "validate_cred")
KNOWN_STATUSES = ("enqueued", "claimed", "succeeded", "failed",
                  "retried", "redriven")
PROVIDER_RESULTS = ("ok", "fail")
PROVIDER_REASONS = ("ok", "auth_rejected", "timeout", "network", "not_found",
                    "config_changed", "stale_result", "idempotent",
                    "other", "unknown")

_DURATION_BUCKETS = (0.5, 1, 2.5, 5, 10, 30, 60, 120, 300, 600, 1800)
_CLAIM_BUCKETS = (0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10)


def job_type_label(value) -> str:
    return str(value or "unknown").strip()[:16] or "unknown"


def platform_label(value) -> str:
    return str(value or "").strip().lower()[:32] or "unknown"


def normalize_reason(error: str) -> str:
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
    except ValueError:
        return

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
    if _JOBS is None:
        return
    try:
        _JOBS.labels(job_type=job_type_label(job_type),
                     status=str(status or "unknown")[:16]).inc()
    except Exception as exc:
        log.debug("sandbox_worker_metrics job event inc failed: %s", exc)


def observe_claim(job_type, seconds: float) -> None:
    if _CLAIM is None:
        return
    try:
        _CLAIM.labels(job_type=job_type_label(job_type)).observe(
            max(0.0, float(seconds or 0.0)))
    except Exception as exc:
        log.debug("sandbox_worker_metrics claim observe failed: %s", exc)


def observe_duration(job_type, status: str, seconds: float) -> None:
    if _DURATION is None:
        return
    try:
        _DURATION.labels(job_type=job_type_label(job_type),
                         status=str(status or "unknown")[:16]).observe(
                             max(0.0, float(seconds or 0.0)))
    except Exception as exc:
        log.debug("sandbox_worker_metrics duration observe failed: %s", exc)


def set_queue_depth(job_type, count) -> None:
    if _QUEUED is None:
        return
    try:
        _QUEUED.labels(job_type=job_type_label(job_type)).set(
            max(0, int(count or 0)))
    except Exception as exc:
        log.debug("sandbox_worker_metrics queue depth set failed: %s", exc)


def set_lease_expired(job_type, count) -> None:
    if _LEASE_EXPIRED is None:
        return
    try:
        _LEASE_EXPIRED.labels(job_type=job_type_label(job_type)).set(
            max(0, int(count or 0)))
    except Exception as exc:
        log.debug("sandbox_worker_metrics lease expired set failed: %s", exc)


def record_retry(job_type) -> None:
    if _RETRIES is None:
        return
    try:
        _RETRIES.labels(job_type=job_type_label(job_type)).inc()
    except Exception as exc:
        log.debug("sandbox_worker_metrics retry inc failed: %s", exc)


def record_dead_letter(job_type) -> None:
    if _DEAD_LETTER is None:
        return
    try:
        _DEAD_LETTER.labels(job_type=job_type_label(job_type)).inc()
    except Exception as exc:
        log.debug("sandbox_worker_metrics dead letter inc failed: %s", exc)


def record_provider_check(platform, *, ok: bool, reason: str = "",
                          error: str = "") -> None:
    if _PROVIDER_CHECK is None:
        return
    _reason = str(reason or "").strip().lower()
    if _reason not in PROVIDER_REASONS:
        _reason = "ok" if ok and not str(error or "").strip() else normalize_reason(error or reason)
    try:
        _PROVIDER_CHECK.labels(platform=platform_label(platform),
                               result="ok" if ok else "fail",
                               reason=_reason).inc()
    except Exception as exc:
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
