from __future__ import annotations

import logging
import threading
import time
from typing import Any

log = logging.getLogger(__name__)

METRIC_RUNS = "grape_security_rotation_runs_total"
METRIC_ERRORS = "grape_security_rotation_errors_total"
METRIC_DURATION = "grape_security_rotation_duration_seconds"
METRIC_LAST_SUCCESS = "grape_security_rotation_last_success_timestamp_seconds"
METRIC_KEYRING_WRITES = "grape_security_keyring_writes_total"
METRIC_KEYS_PRUNED = "grape_security_rotation_keys_pruned_total"
METRIC_PENDING_AGE = "grape_security_rotation_pending_age_seconds"

_DOMAINS = ("jwt", "admin_jwt", "llm_broker", "all")
_OPERATIONS = ("rotate", "prune", "run_due", "status", "import_db", "scrub")
_OUTCOMES = ("applied", "planned", "noop", "skipped")
_MODES = ("single_host", "shared", "manual", "unknown")
_DURATION_BUCKETS = (0.01, 0.05, 0.1, 0.5, 1.0, 5.0, 30.0)

_LOCK = threading.Lock()
_INSTALLS: list[dict] = []


def _norm(value: Any, allowed: tuple[str, ...], default: str) -> str:
    s = str(value or "").strip()
    return s if s in allowed else default


def install(registry: Any) -> bool:
    with _LOCK:
        for inst in _INSTALLS:
            try:
                if inst["registry"] is registry:
                    return False
            except Exception:
                continue
        try:
            from prometheus_client import Counter, Gauge, Histogram
        except ImportError:
            return False
        try:
            runs = Counter(
                METRIC_RUNS, "Security key rotation/prune attempts",
                ("domain", "operation", "outcome", "mode"), registry=registry)
            errors = Counter(
                METRIC_ERRORS, "Security key rotation failures",
                ("operation", "error_type"), registry=registry)
            duration = Histogram(
                METRIC_DURATION, "Security key rotation operation duration (seconds)",
                ("operation", "domain"), registry=registry,
                buckets=(0.01, 0.05, 0.1, 0.5, 1.0, 5.0, 30.0))
            last_success = Gauge(
                METRIC_LAST_SUCCESS,
                "Unix timestamp of last applied security key rotation per domain",
                ("domain",), registry=registry)
            keyring = Counter(
                METRIC_KEYRING_WRITES, "Security keyring config writes",
                ("source",), registry=registry)
            pruned = Counter(
                METRIC_KEYS_PRUNED, "Security rotation keys pruned",
                ("domain",), registry=registry)
            pending_age = Gauge(
                METRIC_PENDING_AGE,
                "Age in seconds of shared-mode pending rotation (0 when no pending)",
                ("domain",), registry=registry)
        except ValueError:
            return False
        _INSTALLS.append({
            "registry": registry, "runs": runs, "errors": errors,
            "duration": duration, "last_success": last_success,
            "keyring": keyring, "pruned": pruned,
            "pending_age": pending_age,
        })
        return True


def reset_for_tests() -> None:
    with _LOCK:
        _INSTALLS.clear()


def _snapshot() -> list[dict]:
    with _LOCK:
        return list(_INSTALLS)


def record_run(domain: Any, operation: Any, outcome: Any, mode: Any = "") -> None:
    d = _norm(domain, _DOMAINS, "all")
    op = _norm(operation, _OPERATIONS, "rotate")
    oc = _norm(outcome, _OUTCOMES, "noop")
    m = _norm(mode, _MODES, "manual")
    for inst in _snapshot():
        try:
            inst["runs"].labels(domain=d, operation=op, outcome=oc, mode=m).inc()
            if oc == "applied":
                inst["last_success"].labels(domain=d).set(time.time())
        except Exception as e:
            log.debug(f"security_rotation metric run skipped: {e}")


def record_error(operation: Any, error: BaseException | str) -> None:
    op = _norm(operation, _OPERATIONS, "rotate")
    et = error if isinstance(error, str) else type(error).__name__
    et = _norm(et, ("RotationError", "ValueError", "TimeoutError", "LockError",
                    "RuntimeError", "OSError", "ImportError"), "Other")
    for inst in _snapshot():
        try:
            inst["errors"].labels(operation=op, error_type=et).inc()
        except Exception as e:
            log.debug(f"security_rotation metric error skipped: {e}")


def record_duration(operation: Any, domain: Any, seconds: float) -> None:
    op = _norm(operation, _OPERATIONS, "rotate")
    d = _norm(domain, _DOMAINS, "all")
    try:
        val = max(0.0, float(seconds))
    except Exception:
        return
    for inst in _snapshot():
        try:
            inst["duration"].labels(operation=op, domain=d).observe(val)
        except Exception as e:
            log.debug(f"security_rotation metric duration skipped: {e}")


def record_keyring_write(source: Any = "rotation") -> None:
    src = _norm(source, ("rotation", "import_db", "migration", "manual"), "manual")
    for inst in _snapshot():
        try:
            inst["keyring"].labels(source=src).inc()
        except Exception as e:
            log.debug(f"security_keyring metric write skipped: {e}")


def record_pruned_count(domain: Any, count: int) -> None:
    d = _norm(domain, _DOMAINS, "all")
    try:
        n = int(count)
    except Exception:
        return
    if n <= 0:
        return
    for inst in _snapshot():
        try:
            inst["pruned"].labels(domain=d).inc(n)
        except Exception as e:
            log.debug(f"security_rotation metric prune skipped: {e}")


def record_pending_status(status: dict, now: Any = None) -> None:
    import datetime as _dt
    if not isinstance(status, dict):
        return
    now_ts = None
    if isinstance(now, _dt.datetime):
        now_ts = now.timestamp()
    else:
        try:
            now_ts = _dt.datetime.fromisoformat(
                str(status.get("now")).replace("Z", "+00:00")).timestamp()
        except Exception:
            now_ts = time.time()
    pending = status.get("pending") if isinstance(status.get("pending"), dict) else {}
    for inst in _snapshot():
        for d in ("jwt", "admin_jwt", "llm_broker"):
            age = 0.0
            raw = (pending.get(d) or {}).get("since") if isinstance(pending.get(d), dict) else None
            if raw:
                try:
                    since = _dt.datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
                    if since.tzinfo is None and isinstance(now, _dt.datetime) and now.tzinfo:
                        since = since.replace(tzinfo=now.tzinfo)
                    age = max(0.0, now_ts - since.timestamp())
                except Exception:
                    age = 0.0
            try:
                inst["pending_age"].labels(domain=d).set(age)
            except Exception:
                pass
