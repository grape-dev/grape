"""分支守卫锁库只读判定与 worker 本地可写降级库。

本模块承担两件事：

1. 只读异常判定（SQLite READONLY / 只读挂载 / 只读事务），与「缺表」
   （#7196 的 schema 类故障）区分开，避免两个根因混用同一原因；
2. worker 本地可写降级库：主锁库只读时，租约与守卫状态落到一个**不依赖挂载
   可写**的本地 SQLite 文件（默认 ``$TMPDIR/grape-branch-guard/locks-<uid>.db``，
   可用 ``GRAPE_BRANCH_GUARD_LOCK_DB`` 覆盖）。该路径在工作树/数据卷之外，
   configs 挂载只读时仍可用。

降级库只承载 guard 租约与 ``branch_guard_state`` 两表，不替代共享平台库；
跨 worker 互斥在降级期内退化为 worker 本地互斥，因此调用方必须把降级原因码
（``lock_store_readonly``）显式写入推送结果与审计事件，不得静默。
"""
from __future__ import annotations

import contextlib
import os
import sqlite3
import tempfile
import threading

LOCK_STORE_PATH_ENV = "GRAPE_BRANCH_GUARD_LOCK_DB"

_state_lock = threading.Lock()
_degraded = False
_degraded_path = ""
_degraded_reason = ""
_degraded_exception_type = ""


def is_readonly_error(exc: BaseException | None) -> bool:
    """是否「锁库只读」类异常（SQLite READONLY / 只读事务 / 只读权限）。"""
    if exc is None:
        return False
    code = getattr(exc, "sqlite_errorcode", None)
    if isinstance(code, int) and (code & 0xFF) == 8:  # SQLITE_READONLY 家族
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
    """原生可读临时根（Issue #7595）：跳过 MSYS `/tmp` 等本机 python3 读不到的路径。"""
    explicit = (os.environ.get("TASK_TMPDIR") or "").strip()
    for cand in (explicit, os.environ.get("TMPDIR"), os.environ.get("TEMP"),
                 os.environ.get("TMP")):
        cand = (cand or "").strip()
        if cand and os.path.isdir(cand):
            return cand
    return tempfile.gettempdir()


def fallback_path() -> str:
    """worker 本地可写降级库路径（不依赖平台数据卷/工作树挂载可写）。"""
    explicit = (os.environ.get(LOCK_STORE_PATH_ENV) or "").strip()
    if explicit:
        return os.path.abspath(explicit)
    base = _native_temp_root().strip()
    uid = os.getuid() if hasattr(os, "getuid") else 0
    return os.path.join(base, "grape-branch-guard", f"locks-{uid}.db")


def mark_degraded(reason: str = "", exception_type: str = "") -> None:
    global _degraded, _degraded_path, _degraded_reason, _degraded_exception_type
    with _state_lock:
        _degraded = True
        _degraded_path = fallback_path()
        _degraded_reason = str(reason or "")[:500]
        _degraded_exception_type = str(exception_type or "")


def is_degraded() -> bool:
    return bool(_degraded)


def degraded_state() -> dict:
    return {
        "degraded": _degraded,
        "path": _degraded_path,
        "reason": _degraded_reason,
        "exception_type": _degraded_exception_type,
    }


def reset_degraded_state() -> None:
    """重置进程内降级态（每次 hook_main / 租约获取入口调用，防跨调用/测试泄漏）。"""
    global _degraded, _degraded_path, _degraded_reason, _degraded_exception_type
    with _state_lock:
        _degraded = False
        _degraded_path = ""
        _degraded_reason = ""
        _degraded_exception_type = ""


def _ensure_tables(conn: sqlite3.Connection) -> None:
    from src.domains.runtime.schema_ddl import (
        BRANCH_GUARD_STATE_DDL, DISTRIBUTED_LOCKS_DDL)
    conn.execute(DISTRIBUTED_LOCKS_DDL)
    conn.execute(BRANCH_GUARD_STATE_DDL)
    conn.commit()


@contextlib.contextmanager
def fallback_tx():
    """降级库事务游标（建表幂等，WAL + busy_timeout 与主库同口径）。"""
    path = fallback_path()
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    # timeout=5 为 sqlite3 默认值；busy_timeout=5000 与 session_manager.py 主库同口径（既有实现同值，五源登记）。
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
