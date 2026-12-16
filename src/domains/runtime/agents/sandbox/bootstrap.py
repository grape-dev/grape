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


# 审计日志两类（ConfigSync 键名，默认路径）——写入方与只读取用共用同一解析
AUDIT_SANDBOX = "sandbox"
AUDIT_EXTERNAL = "ext"

_AUDIT_LOG_SPEC = {
    AUDIT_SANDBOX: ("audit_path", "/var/log/grape/sandbox-audit.jsonl"),
    AUDIT_EXTERNAL: ("ext_audit_path", "/var/log/grape/external-api-audit.jsonl"),
}


def _audit_log_path(kind: str) -> str:
    """审计日志最终路径（写侧）——ConfigSync 配置 + 可写性 fallback。

    只由写入方（init_sandbox_components）调用并把结果发布为路径事实。可写性探测随
    进程权限/挂载/用户变化：读侧在这里再解析一次会落到另一份文件，把「读不到」
    伪装成「无记录」。
    """
    cs_key, default = _AUDIT_LOG_SPEC[kind]
    from src.domains.runtime.agents.sandbox.config_sync import get_config_sync
    return _resolve_audit_path(get_config_sync().get(cs_key), default)


# 审计路径事实文件——写在两侧都能看到的位置（默认 <data>/state/，容器化时随 data 卷
# 共享）。读侧只消费它；事实缺失说明读写两侧不在同一文件系统，此时查询必须显式失败。
AUDIT_PATH_FACT_DIR_ENV = "GRAPE_AUDIT_PATH_FACT_DIR"
_AUDIT_PATH_FACT_FILENAME = "sandbox-audit-paths.json"


class AuditPathUnpublished(Exception):
    """写侧尚未发布审计路径事实。

    读侧不能自行猜路径：猜出来的路径可能是另一份文件，查询会静默返回空集。
    """


def _audit_path_fact_file() -> str:
    explicit = os.environ.get(AUDIT_PATH_FACT_DIR_ENV, "").strip()
    if explicit:
        return os.path.join(explicit, _AUDIT_PATH_FACT_FILENAME)
    from src.kernel.config import LOG_DIR
    return os.path.join(os.path.dirname(LOG_DIR), "state", _AUDIT_PATH_FACT_FILENAME)


def _publish_audit_paths(paths: dict) -> None:
    """写侧发布审计最终路径（临时文件 + 原子替换）。

    发布失败只告警不抛：审计写入已就绪，读侧缺事实时返回「未发布」而非空集。
    """
    target = _audit_path_fact_file()
    tmp = f"{target}.{os.getpid()}.tmp"
    try:
        os.makedirs(os.path.dirname(target), exist_ok=True)
        with open(tmp, "w") as f:
            json.dump(paths, f, sort_keys=True)
        os.replace(tmp, target)
    except OSError as e:
        log.warning(f"audit path fact publish failed: {e}")


def _read_published_audit_path(kind: str) -> str:
    """读侧消费写侧发布的路径事实。

    缺失、损坏或不含该 kind 一律抛 AuditPathUnpublished——三种情况都不能退化成空集。
    """
    target = _audit_path_fact_file()
    try:
        with open(target) as f:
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

        # P0: 审计日志路径——从 ConfigSync 读（审计路径强约束）
        _audit_path = _audit_log_path(AUDIT_SANDBOX)
        _sandbox_audit = FileAuditLogger(_audit_path)

        _sb.sandbox_manager = _sb.SandboxManager(
            audit=_sandbox_audit, seccomp=NullSeccompProgram(), alert_engine=AlertEngine())

        # external-api-audit（proxy + git_repo_api 共用）
        _ext_audit_path = _audit_log_path(AUDIT_EXTERNAL)
        _external_api_audit = FileAuditLogger(_ext_audit_path)

        # 路径即成事实：只读查询侧只消费本事实，不重复解析（见 _read_published_audit_path）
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


# 只读访问器——mgmt 进程只查审计，不建 sandbox 组件：init_sandbox_components
# 会 ensure_sandbox_tables（runtime 属主表）并构造 manager/policy，属越权。
# 句柄只持有路径、构造不碰盘，因此不缓存：写入方重启后审计路径可能改变（权限/挂载/
# fallback），缓存旧路径会一直读另一份文件，把「读错文件」伪装成「该任务无事件」。
_readonly_audit_logged_path: dict = {}
_readonly_audit_lock = threading.Lock()


def _readonly_audit(kind: str):
    """只读取用审计句柄——每轮按写侧最新发布的路径事实开 ReadOnlyAuditLog。

    已 init 的模块单例优先（同进程即写入方，读同一份哈希链）；否则每次重读事实。
    事实缺失抛 AuditPathUnpublished——取不到路径属调用侧要看到的状态，不在本层
    吞成一个空集。
    """
    from src.domains.runtime.agents.sandbox.audit import ReadOnlyAuditLog
    path = _read_published_audit_path(kind)
    with _readonly_audit_lock:
        if _readonly_audit_logged_path.get(kind) != path:
            _readonly_audit_logged_path[kind] = path
            log.info(f"{kind} audit log opened read-only: {path}")
    return ReadOnlyAuditLog(path)


def get_readonly_sandbox_audit():
    """沙箱审计只读实例。"""
    if _sandbox_audit is not None:
        return _sandbox_audit
    return _readonly_audit(AUDIT_SANDBOX)


def get_readonly_external_api_audit():
    """外部 API 审计只读实例。"""
    if _external_api_audit is not None:
        return _external_api_audit
    return _readonly_audit(AUDIT_EXTERNAL)
