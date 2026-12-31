from __future__ import annotations

import contextlib
import os
import re
import sqlite3
import tempfile
import threading
import uuid

LOCK_STORE_PATH_ENV = "GRAPE_BRANCH_GUARD_LOCK_DB"
LOCK_STORE_READONLY_CODE = "lock_store_readonly"
LOCK_STORE_DEPENDENCY_CODE = "dependency-unavailable"
LOCK_STORE_PROBE_FAILED_CODE = "lock_store_probe_failed"
LOCK_STORE_DEPENDENCY_REPAIR = (
    "分支守卫锁库探测依赖未装配（kernel port 未绑定）：重新执行 "
    "contracts_wiring.ensure_bound()，仍失败时重装/升级 worker 包补齐 "
    "src/api/contracts_wiring.py 与 kernel ports")
LOCK_STORE_PROBE_FAILED_REPAIR = (
    "锁库探测失败：确认锁库路径存在且当前用户可访问，恢复后重新运行自检；"
    "仍失败时重装/升级 worker 包")
READONLY_CAUSE_PERMISSION = "path_not_writable"
READONLY_CAUSE_FILESYSTEM = "filesystem_readonly"
READONLY_CAUSE_TRANSACTION = "readonly_transaction"
READONLY_CAUSE_MYSQL = "mysql_read_only_instance"
READONLY_CAUSE_DATABASE = "database_readonly"
MYSQL_ER_OPTION_PREVENTS_STATEMENT = 1290
MYSQL_ER_CANT_EXECUTE_IN_READ_ONLY_TRANSACTION = 1792

_state_lock = threading.RLock()
_probe_lock = threading.RLock()
_degraded = False
_degraded_path = ""
_degraded_reason = ""
_degraded_exception_type = ""


def _debug(debug, message: str) -> None:
    if debug is not None:
        try:
            debug(message)
        except Exception:
            return


def is_readonly_error(exc: BaseException | None) -> bool:
    if exc is None:
        return False
    code = getattr(exc, "sqlite_errorcode", None)
    if isinstance(code, int) and (code & 0xFF) == 8:
        return True
    text = str(exc).lower()
    markers = (
        "attempt to write a readonly database",
        "attempt to write a read-only database",
        "readonly database",
        "read-only database",
        "sqlite_readonly",
        "cannot execute statement in a read only transaction",
        "mysql server is running with the --read-only option",
    )
    return any(marker in text for marker in markers)


def _native_temp_root() -> str:
    explicit = (os.environ.get("TASK_TMPDIR") or "").strip()
    for cand in (explicit, os.environ.get("TMPDIR"), os.environ.get("TEMP"),
                 os.environ.get("TMP")):
        cand = (cand or "").strip()
        if cand and os.path.isdir(cand):
            return cand
    return tempfile.gettempdir()


def fallback_path() -> str:
    explicit = (os.environ.get(LOCK_STORE_PATH_ENV) or "").strip()
    if explicit:
        return os.path.abspath(explicit)
    base = _native_temp_root().strip()
    uid = os.getuid() if hasattr(os, "getuid") else 0
    return os.path.join(base, "grape-branch-guard", f"locks-{uid}.db")


def backend_name() -> str:
    try:
        from src.kernel.session_manager import _is_mysql_backend
        return "mysql" if _is_mysql_backend() else "sqlite"
    except Exception:
        return "sqlite"


def main_store_path() -> str:
    if backend_name() == "mysql":
        return ""
    try:
        from src.kernel.session_manager import default_db_path
        return os.path.abspath(default_db_path())
    except Exception:
        return ""


def classify_readonly_cause(exc: BaseException | None = None,
                            path: str = "") -> str:
    args = getattr(exc, "args", ()) if exc is not None else ()
    err_code = args[0] if args and isinstance(args[0], int) else None
    if err_code == MYSQL_ER_CANT_EXECUTE_IN_READ_ONLY_TRANSACTION:
        return READONLY_CAUSE_TRANSACTION
    if err_code == MYSQL_ER_OPTION_PREVENTS_STATEMENT:
        return READONLY_CAUSE_MYSQL
    text = str(exc or "").lower()
    if "read only transaction" in text or "read-only transaction" in text:
        return READONLY_CAUSE_TRANSACTION
    if "mysql" in text or "--read-only" in text:
        return READONLY_CAUSE_MYSQL
    target = path or main_store_path()
    if target:
        if os.path.exists(target):
            statvfs = getattr(os, "statvfs", None)
            if statvfs is not None:
                try:
                    stv = statvfs(target)
                    st_rdonly = getattr(os, "ST_RDONLY", None)
                    if st_rdonly and (stv.f_flag & st_rdonly):
                        return READONLY_CAUSE_FILESYSTEM
                except (AttributeError, OSError):
                    pass
            if not os.access(target, os.W_OK):
                return READONLY_CAUSE_PERMISSION
        else:
            parent = os.path.dirname(target) or "."
            if os.path.isdir(parent) and not os.access(parent, os.W_OK):
                return READONLY_CAUSE_PERMISSION
    return READONLY_CAUSE_DATABASE


def repair_action(cause: str, path: str = "") -> str:
    target = path or main_store_path()
    at = f" {target}" if target else ""
    if cause == READONLY_CAUSE_PERMISSION:
        return (f"锁库路径{at} 对运行用户不可写：调整该文件及所在目录属主/权限"
                "（chown/chmod u+rw）后重试，或通过 DEVOPS_DB_PATH / "
                "GRAPE_BRANCH_GUARD_LOCK_DB 指向可写卷后重试")
    if cause == READONLY_CAUSE_FILESYSTEM:
        return (f"锁库所在文件系统{at} 为只读挂载：重新挂载为可写，或通过 "
                "DEVOPS_DB_PATH / GRAPE_BRANCH_GUARD_LOCK_DB 指向可写卷后重试")
    if cause == READONLY_CAUSE_TRANSACTION:
        return "当前数据库连接处于只读事务：结束只读会话后以可写连接重试"
    if cause == READONLY_CAUSE_MYSQL:
        return "远端数据库实例处于只读状态：解除实例 read_only 或切换到可写实例后重试"
    return ("锁库以只读方式打开或被标记只读：确认运行用户对锁库路径可写并以读写模式"
            "重新打开数据库；仍失败时重装/升级 worker 包")


def diagnostics(exc: BaseException | None = None, *, reason: str = "",
                exception_type: str = "", path: str = "",
                backend: str = "") -> dict:
    state = degraded_state()
    raw_reason = str(reason or state.get("reason") or (exc if exc is not None else ""))
    exc_type = str(exception_type or state.get("exception_type")
                   or (exc.__class__.__name__ if exc is not None else ""))
    target_path = path or main_store_path()
    backend_label = backend or backend_name()
    source = exc if exc is not None else (state.get("reason") or raw_reason)
    cause = classify_readonly_cause(source, target_path)
    return {
        "code": LOCK_STORE_READONLY_CODE,
        "writable": False,
        "readonly": True,
        "lock_store_path": target_path,
        "backend": backend_label,
        "lock_store_backend": backend_label,
        "readonly_reason": cause,
        "exception_type": exc_type,
        "repair_action": repair_action(cause, target_path),
        "degraded": bool(state.get("degraded")),
        "fallback_path": state.get("path", ""),
    }


def mark_degraded(reason: str = "", exception_type: str = "") -> None:
    global _degraded, _degraded_path, _degraded_reason, _degraded_exception_type
    with _state_lock:
        _degraded = True
        _degraded_path = fallback_path()
        _degraded_reason = str(reason or "")[:500]
        _degraded_exception_type = str(exception_type or "")


def is_degraded() -> bool:
    with _state_lock:
        return bool(_degraded)


def degraded_state() -> dict:
    with _state_lock:
        return {
            "degraded": _degraded,
            "path": _degraded_path,
            "reason": _degraded_reason,
            "exception_type": _degraded_exception_type,
        }


def _set_degraded_snapshot(state: dict) -> None:
    global _degraded, _degraded_path, _degraded_reason, _degraded_exception_type
    with _state_lock:
        _degraded = bool(state.get("degraded"))
        _degraded_path = str(state.get("path", "") or "")
        _degraded_reason = str(state.get("reason", "") or "")
        _degraded_exception_type = str(state.get("exception_type", "") or "")


def reset_degraded_state() -> None:
    global _degraded, _degraded_path, _degraded_reason, _degraded_exception_type
    with _state_lock:
        _degraded = False
        _degraded_path = ""
        _degraded_reason = ""
        _degraded_exception_type = ""


def _probe_call_kwargs(holder: str) -> dict:
    kwargs = {"holder": holder}
    try:
        from src.domains.runtime.engine.branch_guard_deps import lock_probe_ttl
        ttl = lock_probe_ttl()
    except Exception:
        ttl = None
    if ttl is not None:
        kwargs["ttl"] = ttl
    return kwargs


def _port_unbound_name(exc: BaseException) -> str:
    try:
        from src.kernel.ports._base import PortNotBound
        if isinstance(exc, PortNotBound):
            return str(getattr(exc, "name", "") or "")
    except Exception:
        pass
    m = re.search(r"kernel port ['\"]([^'\"]+)['\"] is not bound", str(exc or ""))
    return m.group(1) if m else ""


def _bind_probe_ports() -> BaseException | None:
    try:
        from src.api import contracts_wiring
    except Exception as e:
        return e
    try:
        contracts_wiring.ensure_bound()
    except Exception as e:
        return e
    return None


def _probe_result(*, path: str, backend: str, writable: bool = False,
                  readonly: bool = False, code: str = "",
                  readonly_reason: str = "", exception_type: str = "",
                  repair_action: str = "", error: str = "",
                  degraded: bool = False, fallback_path: str = "") -> dict:
    return {
        "code": code,
        "writable": writable,
        "readonly": readonly,
        "lock_store_path": path,
        "backend": backend,
        "lock_store_backend": backend,
        "readonly_reason": readonly_reason,
        "exception_type": exception_type,
        "repair_action": repair_action,
        "error": error,
        "degraded": degraded,
        "fallback_path": fallback_path,
    }


def _restore_prior_degraded(prior: dict) -> None:
    if prior.get("degraded"):
        _set_degraded_snapshot(prior)


def _probe_failure_result(exc: BaseException, path: str, backend: str, *,
                          dependency: bool) -> dict:
    code = LOCK_STORE_DEPENDENCY_CODE if dependency else LOCK_STORE_PROBE_FAILED_CODE
    repair = (LOCK_STORE_DEPENDENCY_REPAIR if dependency
              else LOCK_STORE_PROBE_FAILED_REPAIR)
    state = degraded_state()
    return _probe_result(
        path=path, backend=backend, code=code,
        exception_type=exc.__class__.__name__, repair_action=repair,
        error=str(exc)[:500], degraded=bool(state.get("degraded")),
        fallback_path=state.get("path", ""))


def probe_writable(debug=None) -> dict:
    with _probe_lock:
        return _probe_writable_locked(debug)


def _probe_writable_locked(debug=None) -> dict:
    prior = degraded_state()
    reset_degraded_state()
    path = main_store_path()
    backend = backend_name()
    token = uuid.uuid4().hex
    key = f"branch-guard-lock-probe-{token}"
    holder = f"branch-guard-probe:{token}"
    bind_exc = _bind_probe_ports()
    if bind_exc is not None:
        if is_readonly_error(bind_exc) or is_degraded():
            _debug(debug, f"lock store probe port binding hit readonly store "
                          f"({bind_exc.__class__.__name__}: {bind_exc})")
            if is_readonly_error(bind_exc):
                mark_degraded(str(bind_exc), bind_exc.__class__.__name__)
            elif not degraded_state().get("reason"):
                mark_degraded(str(bind_exc), bind_exc.__class__.__name__)
            return diagnostics(path=path, backend=backend,
                               exception_type=bind_exc.__class__.__name__)
        _restore_prior_degraded(prior)
        _debug(debug, f"lock store probe port binding failed "
                      f"({bind_exc.__class__.__name__}: {bind_exc})")
        return _probe_failure_result(bind_exc, path, backend, dependency=True)
    try:
        from src.kernel import lock as lock_mod
        acquired = lock_mod.acquire_lock(key, **_probe_call_kwargs(holder))
    except Exception as e:
        if is_readonly_error(e):
            _debug(debug, f"lock store probe acquire failed key={key} "
                          f"({e.__class__.__name__}: {e})")
            mark_degraded(str(e), e.__class__.__name__)
            return diagnostics(e, path=path, backend=backend)
        if is_degraded():
            _debug(debug, f"lock store probe acquire failed after degraded fallback "
                          f"key={key} ({e.__class__.__name__}: {e})")
            if not degraded_state().get("reason"):
                mark_degraded(str(e), e.__class__.__name__)
            return diagnostics(path=path, backend=backend,
                               exception_type=e.__class__.__name__)
        _restore_prior_degraded(prior)
        if _port_unbound_name(e):
            _debug(debug, f"lock store probe dependency unavailable key={key} "
                          f"({e.__class__.__name__}: {e})")
            return _probe_failure_result(e, path, backend, dependency=True)
        _debug(debug, f"lock store probe acquire failed key={key} "
                      f"({e.__class__.__name__}: {e})")
        return _probe_failure_result(e, path, backend, dependency=False)
    if acquired:
        try:
            lock_mod.release_lock(key, holder=holder)
        except Exception as e:
            _debug(debug, f"lock store probe release failed key={key} "
                          f"({e.__class__.__name__}: {e})")
            if is_readonly_error(e) or is_degraded():
                if is_readonly_error(e):
                    mark_degraded(str(e), e.__class__.__name__)
                elif not degraded_state().get("reason"):
                    mark_degraded(str(e), e.__class__.__name__)
                return diagnostics(path=path, backend=backend,
                                   exception_type=e.__class__.__name__)
            _restore_prior_degraded(prior)
            return _probe_failure_result(e, path, backend, dependency=False)
    state = degraded_state()
    if state.get("degraded"):
        diag = diagnostics(
            reason=state.get("reason", ""),
            exception_type=state.get("exception_type", ""),
            path=path, backend=backend)
        diag["writable"] = False
        diag["readonly"] = True
        return diag
    if not acquired:
        _restore_prior_degraded(prior)
        state = degraded_state()
        return _probe_result(
            path=path, backend=backend, code=LOCK_STORE_PROBE_FAILED_CODE,
            repair_action=LOCK_STORE_PROBE_FAILED_REPAIR,
            error="probe_lock_not_acquired", degraded=bool(state.get("degraded")),
            fallback_path=state.get("path", ""))
    return _probe_result(path=path, backend=backend, writable=True)


def ensure_tables(conn: sqlite3.Connection) -> None:
    from src.domains.runtime.schema_ddl import (
        BRANCH_GUARD_STATE_DDL, DISTRIBUTED_LOCKS_DDL)
    conn.execute(DISTRIBUTED_LOCKS_DDL)
    conn.execute(BRANCH_GUARD_STATE_DDL)
    conn.commit()


def ensure_main_tables() -> dict:
    path = main_store_path()
    if backend_name() == "mysql":
        return {"ok": True, "skipped": True, "lock_store_path": "",
                "backend": "mysql", "readonly": False, "writable": None,
                "repair_action": ""}
    if not path:
        return {"ok": False, "skipped": False, "lock_store_path": "",
                "backend": "sqlite", "readonly": False, "writable": False,
                "repair_action": "无法解析 worker 锁库路径"}
    target = path
    parent = os.path.dirname(target)
    try:
        uid = os.getuid() if hasattr(os, "getuid") else -1
        for fp, extra in ((parent, 0o700), (target, 0o600),
                          (target + "-wal", 0o600), (target + "-shm", 0o600)):
            if not fp or not os.path.exists(fp):
                continue
            if os.access(fp, os.W_OK | (os.X_OK if fp == parent else 0)):
                continue
            try:
                st = os.stat(fp)
                if uid < 0 or st.st_uid == uid:
                    os.chmod(fp, st.st_mode | extra)
            except OSError:
                pass
    except OSError:
        pass
    try:
        if parent:
            os.makedirs(parent, exist_ok=True)
        conn = sqlite3.connect(target, timeout=5)
        try:
            ensure_tables(conn)
        finally:
            conn.close()
    except Exception as e:
        if is_readonly_error(e):
            mark_degraded(str(e), e.__class__.__name__)
            diag = diagnostics(e, path=path)
            diag["ok"] = False
            diag["skipped"] = False
            return diag
        return {"ok": False, "skipped": False, "lock_store_path": path,
                "backend": "sqlite", "readonly": False, "writable": False,
                "exception_type": e.__class__.__name__, "error": str(e)[:500],
                "repair_action": ""}
    return {"ok": True, "skipped": False, "lock_store_path": path,
            "backend": "sqlite", "readonly": False, "writable": True,
            "repair_action": ""}


def _ensure_tables(conn: sqlite3.Connection) -> None:
    ensure_tables(conn)


@contextlib.contextmanager
def fallback_tx():
    path = fallback_path()
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    conn = sqlite3.connect(path, check_same_thread=False, timeout=5)
    try:
        with contextlib.suppress(Exception):
            conn.execute("PRAGMA busy_timeout=5000")
        with contextlib.suppress(Exception):
            conn.execute("PRAGMA journal_mode=WAL")
        _ensure_tables(conn)
        cur = conn.cursor()
        try:
            yield cur
            conn.commit()
        except Exception:
            with contextlib.suppress(Exception):
                conn.rollback()
            raise
    finally:
        conn.close()