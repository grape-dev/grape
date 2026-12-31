from __future__ import annotations

import json
import os
import threading
import time
from typing import Callable

from src.kernel.config import log


class SchemaState:

    RETRY_INTERVAL = 60.0

    def __init__(self):
        self._degraded = False
        self._last_retry_ts = 0.0
        self._lock = threading.Lock()

    def mark_degraded(self, reason: str = "") -> None:
        with self._lock:
            self._degraded = True
            self._last_retry_ts = time.time()
        log.error(f"sandbox schema degraded: {reason}")

    def is_degraded(self) -> bool:
        return self._degraded

    def try_recover(self, ensure_fn: Callable[[], None]) -> bool:
        if not self._degraded:
            return False

        now = time.time()
        with self._lock:
            if not self._degraded:
                return False
            if now - self._last_retry_ts < self.RETRY_INTERVAL:
                return False
            self._last_retry_ts = now

        try:
            ensure_fn()
        except Exception as e:
            from src.domains.runtime.agents.sandbox.schema import SchemaError
            if isinstance(e, SchemaError):
                log.error(f"schema conflict at runtime (needs restart): {e}")
            return False

        with self._lock:
            self._degraded = False
        log.error("sandbox schema recovered from degraded mode")
        return True

    def reset(self) -> None:
        with self._lock:
            self._degraded = False
            self._last_retry_ts = 0.0


_default_state = SchemaState()


def get_schema_state() -> SchemaState:
    return _default_state


_initialized = False
_sandbox_audit = None
_external_api_audit = None


def _resolve_audit_path(path: str, default_path: str) -> str:
    path = path or default_path
    audit_dir = os.path.dirname(path)

    candidates = [
        path,
        os.path.expanduser("~/.grape/logs/") + os.path.basename(path),
        "/tmp/grape-audit/" + os.path.basename(path),
    ]

    for candidate in candidates:
        try:
            d = os.path.dirname(candidate)
            os.makedirs(d, exist_ok=True)
            with open(candidate + ".test", "w", encoding="utf-8") as f:
                f.write("test")
            os.unlink(candidate + ".test")
            if candidate != path:
                log.error(f"audit path fallback: {path} not writable, using {candidate}")
            return candidate
        except (PermissionError, OSError):
            continue

    log.error(f"CRITICAL: no writable audit path, using /tmp fallback")
    return "/tmp/grape-audit/" + os.path.basename(default_path)


AUDIT_SANDBOX = "sandbox"
AUDIT_EXTERNAL = "ext"

_AUDIT_LOG_SPEC = {
    AUDIT_SANDBOX: ("audit_path", "/var/log/grape/sandbox-audit.jsonl"),
    AUDIT_EXTERNAL: ("ext_audit_path", "/var/log/grape/external-api-audit.jsonl"),
}


def _audit_log_path(kind: str) -> str:
    cs_key, default = _AUDIT_LOG_SPEC[kind]
    from src.domains.runtime.agents.sandbox.config_sync import get_config_sync
    return _resolve_audit_path(get_config_sync().get(cs_key), default)


AUDIT_PATH_FACT_DIR_ENV = "GRAPE_AUDIT_PATH_FACT_DIR"
_AUDIT_PATH_FACT_FILENAME = "sandbox-audit-paths.json"


class AuditPathUnpublished(Exception):
    pass


def _audit_path_fact_file() -> str:
    explicit = os.environ.get(AUDIT_PATH_FACT_DIR_ENV, "").strip()
    if explicit:
        return os.path.join(explicit, _AUDIT_PATH_FACT_FILENAME)
    from src.kernel.config import LOG_DIR
    return os.path.join(os.path.dirname(LOG_DIR), "state", _AUDIT_PATH_FACT_FILENAME)


def _publish_audit_paths(paths: dict) -> None:
    target = _audit_path_fact_file()
    tmp = f"{target}.{os.getpid()}.tmp"
    try:
        os.makedirs(os.path.dirname(target), exist_ok=True)
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(paths, f, sort_keys=True)
        os.replace(tmp, target)
    except OSError as e:
        log.warning(f"audit path fact publish failed: {e}")


def _read_published_audit_path(kind: str) -> str:
    target = _audit_path_fact_file()
    try:
        with open(target, encoding="utf-8") as f:
            facts = json.load(f)
    except FileNotFoundError:
        raise AuditPathUnpublished(f"audit path unpublished: {target}")
    except (OSError, ValueError) as e:
        raise AuditPathUnpublished(
            f"audit path fact unreadable ({type(e).__name__}): {target}")
    path = facts.get(kind) if isinstance(facts, dict) else None
    if not path:
        raise AuditPathUnpublished(f"audit path unpublished for {kind}: {target}")
    return path


def init_sandbox_components() -> tuple:
    global _initialized, _sandbox_audit, _external_api_audit
    from src.domains.runtime.agents.sandbox.schema import ensure_sandbox_tables
    _state = get_schema_state()
    if _initialized:
        if _state.try_recover(lambda: ensure_sandbox_tables()):
            _initialized = False
        else:
            return _sandbox_audit, _external_api_audit

    try:
        from src.domains.runtime.agents.sandbox.schema import SchemaError, TransientError
        import time as _time
        _ensure_ok = False
        for _attempt in range(3):
            try:
                ensure_sandbox_tables()
                _ensure_ok = True
                break
            except SchemaError as e:
                log.error(f"SCHEMA ERROR (fail-fast): {e}")
                raise
            except TransientError as e:
                log.warning(f"DB transient error (attempt {_attempt+1}/3): {e}")
                if _attempt < 2:
                    _time.sleep(1)
        if not _ensure_ok:
            _state.mark_degraded("DB unavailable after 3 retries")

        import src.domains.runtime.agents.sandbox as _sb
        from src.domains.runtime.agents.sandbox.audit import FileAuditLogger
        from src.domains.runtime.agents.common.audit import NullAuditLogger
        from src.domains.runtime.agents.sandbox.isolation.seccomp import NullSeccompProgram
        from src.domains.runtime.agents.sandbox.alert import AlertEngine, wrap_streaming_audit

        _audit_path = _audit_log_path(AUDIT_SANDBOX)
        _sandbox_audit = wrap_streaming_audit(FileAuditLogger(_audit_path))

        _sb.sandbox_manager = _sb.SandboxManager(
            audit=_sandbox_audit, seccomp=NullSeccompProgram(), alert_engine=AlertEngine())

        _ext_audit_path = _audit_log_path(AUDIT_EXTERNAL)
        _external_api_audit = FileAuditLogger(_ext_audit_path)

        _publish_audit_paths({
            AUDIT_SANDBOX: _audit_path,
            AUDIT_EXTERNAL: _ext_audit_path,
        })

        log.info(f"sandbox audit logger initialized: {_audit_path}")
        log.info(f"external API audit logger initialized: {_ext_audit_path}")

        if isinstance(_sb.sandbox_manager._audit, NullAuditLogger):
            log.error(
                "PRODUCTION RISK: sandbox audit is NullAuditLogger — no audit logging!")

        from src.domains.runtime.agents.policy import PolicyManager
        from src.domains.runtime.agents.policy.guard.prompt_injection import RuleBasedDetector
        from src.domains.runtime.agents.policy.guard.command_guard import RegexCommandGuard
        import src.domains.runtime.agents.policy as _pol
        _pol.policy_manager = PolicyManager(
            detector=RuleBasedDetector(),
            guard=RegexCommandGuard(),
            audit=_sandbox_audit,
        )
        if _pol.policy_manager.is_null:
            log.warning(
                "policy running in Null mode — no injection detection, no command guard")

        import src.domains.runtime.agents.executor as _exec
        _exec._audit = _sandbox_audit

        _initialized = True
        return _sandbox_audit, _external_api_audit

    except Exception as e:
        log.error(f"sandbox/policy init failed (fail-closed): {e}")
        _initialized = False
        raise


_readonly_audit_logged_path: dict = {}
_readonly_audit_lock = threading.Lock()


def _readonly_audit(kind: str):
    from src.domains.runtime.agents.sandbox.audit import ReadOnlyAuditLog
    path = _read_published_audit_path(kind)
    with _readonly_audit_lock:
        if _readonly_audit_logged_path.get(kind) != path:
            _readonly_audit_logged_path[kind] = path
            log.info(f"{kind} audit log opened read-only: {path}")
    return ReadOnlyAuditLog(path)


def get_readonly_sandbox_audit():
    if _sandbox_audit is not None:
        return _sandbox_audit
    return _readonly_audit(AUDIT_SANDBOX)


def get_readonly_external_api_audit():
    if _external_api_audit is not None:
        return _external_api_audit
    return _readonly_audit(AUDIT_EXTERNAL)
