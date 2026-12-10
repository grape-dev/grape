from __future__ import annotations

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
            # TransientError 或其他——保持降级态等下次重试
            return False

        with self._lock:
            self._degraded = False
        log.error("sandbox schema recovered from degraded mode")
        return True

    def reset(self) -> None:
        with self._lock:
            self._degraded = False
            self._last_retry_ts = 0.0


# 模块级单例——Worker 和 main 共用（app.state 覆盖不到 Worker）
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
            with open(candidate + ".test", "w") as f:
                f.write("test")
            os.unlink(candidate + ".test")
            if candidate != path:
                log.error(f"audit path fallback: {path} not writable, using {candidate}")
            return candidate
        except (PermissionError, OSError):
            continue

    # 所有路径都不可写——最后兜底
    log.error(f"CRITICAL: no writable audit path, using /tmp fallback")
    return "/tmp/grape-audit/" + os.path.basename(default_path)


def init_sandbox_components() -> tuple:
    global _initialized, _sandbox_audit, _external_api_audit
    from src.domains.runtime.agents.sandbox.schema import ensure_sandbox_tables
    _state = get_schema_state()
    if _initialized:
        # 降级态懒重试——已初始化但之前降级了，检查是否可恢复
        if _state.try_recover(lambda: ensure_sandbox_tables()):
            _initialized = False
        else:
            return _sandbox_audit, _external_api_audit

    try:
        # P0: 先确保 DB 表存在（schema 独立模块，bootstrap 只调用）
        from src.domains.runtime.agents.sandbox.schema import SchemaError, TransientError
        import time as _time
        _ensure_ok = False
        for _attempt in range(3):
            try:
                ensure_sandbox_tables()
                _ensure_ok = True
                break
            except SchemaError as e:
                # schema 冲突——不可重试，fail-fast
                log.error(f"SCHEMA ERROR (fail-fast): {e}")
                raise
            except TransientError as e:
                # DB 临时不可用——重试
                log.warning(f"DB transient error (attempt {_attempt+1}/3): {e}")
                if _attempt < 2:
                    _time.sleep(1)
        if not _ensure_ok:
            # 重试 3 次仍失败——安全降级（deny-all）
            _state.mark_degraded("DB unavailable after 3 retries")

        import src.domains.runtime.agents.sandbox as _sb
        from src.domains.runtime.agents.sandbox.audit import FileAuditLogger
        from src.domains.runtime.agents.common.audit import NullAuditLogger
        from src.domains.runtime.agents.sandbox.isolation.seccomp import NullSeccompProgram
        from src.domains.runtime.agents.sandbox.alert import AlertEngine
        from src.domains.runtime.agents.sandbox.config_sync import get_config_sync

        # P0: 审计日志路径——从 ConfigSync 读（审计路径强约束）
        _cs = get_config_sync()
        _audit_path = _resolve_audit_path(
            _cs.get("audit_path"), "/var/log/grape/sandbox-audit.jsonl")
        _sandbox_audit = FileAuditLogger(_audit_path)

        _sb.sandbox_manager = _sb.SandboxManager(
            audit=_sandbox_audit, seccomp=NullSeccompProgram(), alert_engine=AlertEngine())

        _ext_audit_path = _resolve_audit_path(
            _cs.get("ext_audit_path"), "/var/log/grape/external-api-audit.jsonl")
        _external_api_audit = FileAuditLogger(_ext_audit_path)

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

        # executor 持有同一审计实例
        import src.domains.runtime.agents.executor as _exec
        _exec._audit = _sandbox_audit

        _initialized = True
        return _sandbox_audit, _external_api_audit

    except Exception as e:
        log.error(f"sandbox/policy init failed (fail-closed): {e}")
        # P0-11 修复：初始化失败时不标记 _initialized=True（was True → fail-open）
        # 系统在无审计/无沙箱/无策略下不应继续运行
        _initialized = False
        raise
