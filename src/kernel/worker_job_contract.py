from __future__ import annotations

import os

from src.kernel.env_values import env_int


def _env_int(name: str, default: int) -> int | None:
    raw = os.environ.get(name, "")
    if raw is None or str(raw).strip() == "":
        return None
    try:
        return int(str(raw).strip())
    except (TypeError, ValueError):
        return None


def _env_int_list(name: str, default: tuple[int, ...],
                  minimum: int = 1) -> tuple[int, ...]:
    raw = os.environ.get(name)
    if raw is None or str(raw).strip() == "":
        return default
    out: list[int] = []
    for part in str(raw).split(","):
        part = part.strip()
        if part == "":
            return default
        try:
            out.append(max(minimum, int(part)))
        except (TypeError, ValueError):
            return default
    return tuple(out) if out else default


def claim_limit_max() -> int:
    return env_int("WORKER_CLAIM_LIMIT_MAX", CLAIM_LIMIT_MAX, minimum=1)


SYNC_REPLY_WAIT_SEC_DEFAULT = 5
SYNC_REPLY_WAIT_SEC_FLOOR = 0


def sync_reply_wait_sec() -> int:
    return env_int("WORKER_SYNC_REPLY_WAIT_SEC", SYNC_REPLY_WAIT_SEC_DEFAULT,
                   minimum=SYNC_REPLY_WAIT_SEC_FLOOR)


def max_attempts_default() -> int:
    return env_int("WORKER_JOB_MAX_ATTEMPTS", MAX_ATTEMPTS_DEFAULT, minimum=1)


def max_attempts_max() -> int:
    return env_int("WORKER_JOB_MAX_ATTEMPTS_MAX", MAX_ATTEMPTS_MAX, minimum=1)


def retry_backoff_schedule() -> tuple[int, ...]:
    return _env_int_list("WORKER_JOB_RETRY_BACKOFF_SEC", RETRY_BACKOFF_SCHEDULE)


def retry_backoff_cap_seconds() -> int:
    return env_int("WORKER_JOB_RETRY_BACKOFF_CAP_SEC", RETRY_BACKOFF_CAP_SEC, minimum=1)


WORKER_HEARTBEAT_SEC_DEFAULT = 120
WORKER_HEARTBEAT_SEC_FLOOR = 15
WORKER_LEASE_HEARTBEAT_MULTIPLIER = 5

CLAIM_LIMIT_DEFAULT = 1
CLAIM_LIMIT_MAX = 100
CLAIM_LEASE_MIN_SEC = 30
CLAIM_LEASE_MAX_SEC = 3600

MAX_ATTEMPTS_DEFAULT = 5
MAX_ATTEMPTS_MAX = 20
RETRY_BACKOFF_SCHEDULE = (5, 15, 60, 300)
RETRY_BACKOFF_CAP_SEC = 600

LEGACY_JOB_TYPES = ("probe", "health", "scan", "observe", "cleanup")
CAPABILITY_JOB_TYPES = ("check_template", "kill_sandbox", "validate_cred")
ALL_JOB_TYPES = LEGACY_JOB_TYPES + CAPABILITY_JOB_TYPES

TERMINAL_JOB_STATUSES = ("succeeded", "failed", "cancelled", "dead_letter")
RETRYABLE_JOB_STATUSES = ("queued", "running")

_REASON_NO_CAPABLE_JOB = "NO_CAPABLE_JOB"
_REASON_REQUIRES_VERSION = "WORKER_CAPABILITY_REQUIRES_VERSION"


def worker_heartbeat_seconds() -> int:
    for name in ("WORKER_HEARTBEAT_SEC", "PROBE_EXECUTOR_TTL_SEC"):
        val = _env_int(name, 0)
        if val is not None:
            return max(WORKER_HEARTBEAT_SEC_FLOOR, val)
    return WORKER_HEARTBEAT_SEC_DEFAULT


def worker_claim_lease_seconds(override=None) -> int:
    val = None
    if override is not None:
        try:
            val = int(override)
        except (TypeError, ValueError):
            val = None
    if val is None:
        val = _env_int("WORKER_CLAIM_LEASE_SEC", 0)
    if val is None:
        val = _env_int("PROBE_LEASE_SECONDS", 0)
    if val is None:
        val = worker_heartbeat_seconds() * WORKER_LEASE_HEARTBEAT_MULTIPLIER
    return max(CLAIM_LEASE_MIN_SEC, min(CLAIM_LEASE_MAX_SEC, int(val)))


def claim_limit(value=None) -> int:
    val = None
    if value is not None:
        try:
            val = int(value)
        except (TypeError, ValueError):
            val = None
    if val is None:
        return CLAIM_LIMIT_DEFAULT
    return max(1, min(claim_limit_max(), int(val)))


def retry_backoff_seconds(attempt) -> int:
    try:
        n = max(1, int(attempt or 1))
    except (TypeError, ValueError):
        n = 1
    schedule = retry_backoff_schedule()
    if n <= len(schedule):
        return schedule[n - 1]
    return retry_backoff_cap_seconds()


def max_attempts_value(value=None) -> int:
    if value is not None:
        try:
            return max(1, min(max_attempts_max(), int(value)))
        except (TypeError, ValueError):
            return max_attempts_default()
    return max_attempts_default()


def normalize_capabilities(raw) -> dict:
    out = {"job_types": [], "engine_types": []}
    if isinstance(raw, dict):
        jt, et = raw.get("job_types"), raw.get("engine_types")
    elif isinstance(raw, (list, tuple, set)):
        jt, et = raw, None
    else:
        return out
    for key, val in (("job_types", jt), ("engine_types", et)):
        if not isinstance(val, (list, tuple, set)):
            continue
        for item in val:
            name = str(item or "").strip().lower()
            if name and name not in out[key]:
                out[key].append(name)
    return out


def declared_job_types(capabilities, worker_version: str = ""):
    caps = normalize_capabilities(capabilities)
    declared = caps["job_types"]
    if not declared:
        return list(LEGACY_JOB_TYPES), ""
    allowed = [t for t in declared if t in ALL_JOB_TYPES]
    if not allowed:
        return [], _REASON_NO_CAPABLE_JOB
    dropped_new = [t for t in allowed if t in CAPABILITY_JOB_TYPES
                   and not str(worker_version or "").strip()]
    if dropped_new:
        allowed = [t for t in allowed if t not in dropped_new]
        return allowed, _REASON_REQUIRES_VERSION
    return allowed, ""


def retry_decision(attempt, max_attempts=None, retryable: bool = True):
    try:
        n = max(0, int(attempt or 0))
    except (TypeError, ValueError):
        n = 0
    limit = max_attempts_value(max_attempts)
    if not retryable or n >= limit:
        return "dead_letter", 0
    return "queued", retry_backoff_seconds(n)


def _normalize_platforms(raw) -> list:
    if isinstance(raw, str):
        vals = [raw]
    elif isinstance(raw, (list, tuple, set)):
        vals = list(raw)
    else:
        vals = []
    out, seen = [], set()
    for x in vals:
        s = str(x or "").strip()[:64]
        if s and s not in seen:
            seen.add(s)
            out.append(s)
        if len(out) >= 16:
            break
    return out


def claim_request_options(body) -> dict:
    b = body if isinstance(body, dict) else {}
    caps = normalize_capabilities(b.get("capabilities") if "capabilities" in b
                                  else b.get("job_types"))
    version = str(b.get("worker_version") or "")[:64]
    allowed, reason = declared_job_types(caps, version)
    return {
        "limit": claim_limit(b.get("limit")),
        "lease_seconds": (worker_claim_lease_seconds(b.get("timeout_s"))
                          if b.get("timeout_s") not in (None, "") else
                          worker_claim_lease_seconds()),
        "capabilities": caps,
        "platforms": _normalize_platforms(b.get("platforms")),
        "worker_version": version,
        "worker_name": str(b.get("worker_name") or "").strip()[:191],
        "allowed_job_types": allowed,
        "capability_reason": reason,
    }


def claim_reason(queued_types, allowed_types, reason: str = "") -> str:
    if reason:
        return reason
    queued = [str(t or "").strip().lower() for t in (queued_types or []) if str(t or "").strip()]
    if not queued:
        return ""
    allowed = {str(t or "").strip().lower() for t in (allowed_types or [])}
    if all(t not in allowed for t in queued):
        return _REASON_NO_CAPABLE_JOB
    return ""
