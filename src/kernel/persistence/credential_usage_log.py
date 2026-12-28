from __future__ import annotations

import queue
import threading
import time
import uuid

from sqlalchemy import Column, Table, Text
from sqlalchemy import insert, select

from src.kernel.persistence.base import Base
from src.kernel.persistence.masking import masked_repr
from src.kernel.id_gen import uuid7_str
from src.kernel.ports import tokens as _tokens
from src.kernel.ports._base import PortNotBound as _PortNotBound
from src.kernel.ports._base import on_bind as _register_post_bind_hook


_DDL = """
CREATE TABLE IF NOT EXISTS grape_t_credential_usage_log (
    id TEXT PRIMARY KEY,               -- UUID（铁律 1）
    credential_id TEXT NOT NULL,       -- 软引用（无外键级联——铁律 6）
    credential_kind TEXT NOT NULL DEFAULT 'repo_credentials',
                                       -- D100 值域：external_identities |
                                       -- user_credentials | grape_t_repo_credentials |
                                       -- grape_t_system_credentials（upc kind 已退役，
                                       -- 存量行保留）
    user_id TEXT NOT NULL,             -- 凭据归属者（P-5a 归属者语义；D105 第二批 UUIDv7/TEXT）
    initiating_actor_id TEXT DEFAULT '',  -- 触发者（''=系统/定时，非用户触发；UUID TEXT）
    executor_context TEXT DEFAULT '',  -- 执行上下文：webhook | task | chat | manual | use | resolve
    operation TEXT DEFAULT '',         -- 操作名（可选补充语义）
    created_at TEXT DEFAULT ''         -- 只增不改（审计行禁 update）
)
"""

core_table = Table(
    "grape_t_credential_usage_log", Base.metadata,
    Column("id", Text, primary_key=True),
    Column("credential_id", Text, nullable=False),
    Column("credential_kind", Text, nullable=False, default="repo_credentials"),
    Column("user_id", Text),
    Column("repo_key", Text, default=""),
    Column("initiating_actor_id", Text, default=""),
    Column("executor_context", Text, default=""),
    Column("operation", Text, default=""),
    Column("created_at", Text, default=""),
    extend_existing=True,
)


def ensure_table() -> None:
    from src.kernel.owner_db import owner_db as _owner_db
    db = _owner_db("runtime")
    db.execute(_DDL)


def log_usage(credential_id: str, user_id: "str | int",
              credential_kind: str = "repo_credentials",
              initiating_actor_id: "str | int" = "", executor_context: str = "",
              operation: str = "", repo_key: str = "",
              flush: bool = False, **_extra) -> str:
    """记一条凭据使用审计（只增不改）。返回审计行 UUID。

    N4-p3：默认异步——入有界队列（10000），后台线程攒批（≤50）刷写；
    洪峰丢最旧（审计可容忍，主流程零阻塞）。flush=True 同步直写
    （测试/回填用）。失败不抛（审计失败不阻断业务）。
    """
    from src.kernel.config import log
    row_id = uuid7_str()
    now = time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime())
    item = {"id": row_id, "credential_id": credential_id,
            "credential_kind": credential_kind, "user_id": user_id,
            "repo_key": repo_key, "initiating_actor_id": initiating_actor_id,
            "executor_context": executor_context, "operation": operation,
            "created_at": now}
    if flush:
        try:
            _flush_batch([item])
            return row_id
        except Exception as e:
            log.warning(f"credential_usage_log insert failed (non-blocking): {e}")
            return ""
    try:
        _ensure_worker()
        q = _get_queue()
        try:
            q.put_nowait(item)
        except queue.Full:
            try:
                q.get_nowait()
                q.put_nowait(item)
            except (queue.Empty, queue.Full):
                pass
        maybe_cleanup_expired_retention()
        return row_id
    except Exception as e:
        log.warning(f"credential_usage_log enqueue failed (non-blocking): {e}")
        return ""



RETENTION_DAYS = 180
CLEANUP_INTERVAL_DAYS = 30
_DELETE_BATCH = 1000

_cleanup_last_mono = 0.0
_cleanup_lock = threading.Lock()


def cleanup_expired_retention(force: bool = False) -> int:
    global _cleanup_last_mono
    import datetime
    now_mono = time.monotonic()
    if not force:
        with _cleanup_lock:
            if (now_mono - _cleanup_last_mono) < CLEANUP_INTERVAL_DAYS * 86400:
                return 0
    cutoff = (datetime.datetime.now()
              - datetime.timedelta(days=RETENTION_DAYS)).strftime("%Y-%m-%d %H:%M:%S")
    total = 0
    try:
        total = _tokens.credential_usage_log_prune(cutoff, _DELETE_BATCH)
        with _cleanup_lock:
            _cleanup_last_mono = time.monotonic()
        return total
    except _PortNotBound as e:
        from src.kernel.config import log
        from src.kernel.startup_metrics import record_startup_degraded
        record_startup_degraded("credential_usage_log", "port_not_bound")
        log.debug(f"usage_log retention cleanup deferred (kernel port not bound yet): {e}")
        return total
    except Exception as e:
        from src.kernel.config import log
        log.warning(f"usage_log retention cleanup failed: {e}")
        return total


def maybe_cleanup_expired_retention() -> int:
    try:
        return cleanup_expired_retention()
    except Exception:
        return 0



_startup_prune_done = False
_startup_prune_lock = threading.Lock()
_startup_hook_registered = False


def reset_startup_prune_state() -> None:
    global _startup_prune_done, _cleanup_last_mono
    with _startup_prune_lock:
        _startup_prune_done = False
    with _cleanup_lock:
        _cleanup_last_mono = 0.0


def _run_startup_prune_once() -> int:
    global _startup_prune_done
    with _startup_prune_lock:
        if _startup_prune_done:
            return 0
        if not _tokens.is_bound():
            return 0
        _startup_prune_done = True
    from src.kernel.config import log
    total = cleanup_expired_retention(force=True)
    if total:
        log.info(f"usage_log retention cleanup: {total} rows")
    return total


def _on_port_bound(name: str) -> None:
    if name != "tokens":
        return
    _run_startup_prune_once()


def _ensure_startup_hook_registered() -> None:
    global _startup_hook_registered
    with _startup_prune_lock:
        if _startup_hook_registered:
            return
        _startup_hook_registered = True
    _register_post_bind_hook(_on_port_bound)


def defer_startup_retention_cleanup() -> None:
    _ensure_startup_hook_registered()
    _run_startup_prune_once()


_ensure_startup_hook_registered()



_queue: "queue.Queue | None" = None
_queue_lock = threading.Lock()
_worker_started = False

_QUEUE_MAX = 10000


def _get_queue() -> "queue.Queue":
    global _queue
    with _queue_lock:
        if _queue is None:
            _queue = queue.Queue(maxsize=_QUEUE_MAX)
        return _queue


def _drain_worker() -> None:
    q = _get_queue()
    while True:
        item = q.get()
        batch = [item]
        while len(batch) < 50:
            try:
                batch.append(q.get_nowait())
            except queue.Empty:
                break
        try:
            _flush_batch(batch)
        except Exception as e:
            from src.kernel.config import log
            log.warning(f"usage_log async flush failed: {e}")
        for _ in batch:
            q.task_done()


def _flush_batch(batch: list[dict]) -> None:
    rows = [(b["id"], b["credential_id"], b["credential_kind"], b["user_id"],
             b.get("repo_key", ""), b["initiating_actor_id"],
             b["executor_context"], b["operation"], b["created_at"])
            for b in batch]
    _tokens.credential_usage_log_insert_many(rows)


def _ensure_worker() -> None:
    global _worker_started
    with _queue_lock:
        if _worker_started:
            return
        threading.Thread(target=_drain_worker, daemon=True,
                         name="usage-log-async").start()
        _worker_started = True


def list_by_credential(credential_id: str, limit: int = 100) -> list[dict]:
    from sqlalchemy import select
    from src.kernel.owner_db import owner_db as _owner_db
    db = _owner_db("runtime")
    from src.kernel.persistence.engine import get_engine
    engine = get_engine()
    with engine.connect() as conn:
        rows = conn.execute(
            select(core_table).where(core_table.c.credential_id == credential_id)
            .limit(limit)).mappings().all()
    return [dict(r) for r in rows]
