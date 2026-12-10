import logging
import os
from src.kernel.config import log
from src.kernel.owner_db import db_pair as _db_pair

logger = logging.getLogger(__name__)

_AGENT_TASKS_RETENTION_DAYS = 7
_AGENT_TASKS_DELETE_RETENTION_DAYS = 90
_TASK_MESSAGES_RETENTION_DAYS = 90
_BATCH_SIZE = 500


def task_messages_cleanup_enabled() -> bool:
    return str(os.environ.get("GRAPE_TASK_MESSAGES_CLEANUP_ENABLED", "0")).strip().lower() in (
        "1", "true", "yes", "on")

# Issue #463 P0：completed 任务需置空的大字段全集（prompt NOT NULL → 置空串，其余置 NULL）
_AGENT_TASKS_CLEANUP_FIELDS = (
    "prompt", "result_text", "skill_files",
    "project_info_files", "project_info_meta", "knowledge_files",
    "env_extra", "errors", "stderr", "usage_json",
)
_AGENT_TASKS_TERMINAL_STATUSES = ("completed", "failed", "cancelled")


def _time_expr(days: int) -> str:
    from src.kernel.mysql_compat import get_db_backend
    is_mysql = get_db_backend() == "mysql"
    if is_mysql:
        return f"NOW() - INTERVAL {days} DAY"
    return f"datetime('now', '-{days} days')"


def cleanup_old_agent_tasks_fields() -> int:
    try:
        # agent_tasks / task_messages 都是 runtime 域的表：mgmt 进程的定时器也会
        # 调本模块（§6.2 A 部分清 task_messages），三库拓扑下必须走 owner 域连接，
        # 否则进程主库没有这些表 → 1146。（db_pair 单库拓扑回落进程库，行为不变）
        db, db_lock = _db_pair("runtime")
        time_expr = _time_expr(_AGENT_TASKS_RETENTION_DAYS)
        dirty_cond = " OR ".join(
            f"({f} IS NOT NULL AND {f} NOT IN ('', '{{}}'))"
            for f in _AGENT_TASKS_CLEANUP_FIELDS
        )
        set_clause = ", ".join(
            f"{f}=''" if f in ("prompt", "result_text") else f"{f}=NULL"
            for f in _AGENT_TASKS_CLEANUP_FIELDS
        )
        total_updated = 0
        while True:
            with db_lock:
                c = db.cursor()
                c.execute(
                    f"SELECT id FROM agent_tasks "
                    f"WHERE status IN ('completed','failed','cancelled') AND created_at < {time_expr} "
                    f"AND ({dirty_cond}) "
                    f"LIMIT {_BATCH_SIZE}"
                )
                ids = [r[0] for r in c.fetchall()]
                if not ids:
                    break
                placeholders = ",".join("?" * len(ids))
                c.execute(
                    f"UPDATE agent_tasks SET {set_clause} "
                    f"WHERE id IN ({placeholders})",
                    ids,
                )
                db.commit()
                total_updated += len(ids)
                if len(ids) < _BATCH_SIZE:
                    break
        if total_updated:
            log.info(f"agent_tasks cleanup: nullified large fields for {total_updated} old completed tasks")
        return total_updated
    except Exception as e:
        log.warning(f"agent_tasks cleanup failed: {e}")
        return 0


def delete_old_agent_tasks() -> int:
    try:
        db, db_lock = _db_pair("runtime")
        time_expr = _time_expr(_AGENT_TASKS_DELETE_RETENTION_DAYS)
        statuses = ",".join(f"'{s}'" for s in _AGENT_TASKS_TERMINAL_STATUSES)
        total_deleted = 0
        while True:
            with db_lock:
                c = db.cursor()
                c.execute(
                    f"SELECT id FROM agent_tasks "
                    f"WHERE status IN ({statuses}) AND created_at < {time_expr} "
                    f"LIMIT {_BATCH_SIZE}"
                )
                ids = [r[0] for r in c.fetchall()]
                if not ids:
                    break
                placeholders = ",".join("?" * len(ids))
                c.execute(f"DELETE FROM task_messages WHERE task_id IN ({placeholders})", ids)
                c.execute(f"DELETE FROM agent_tasks WHERE id IN ({placeholders})", ids)
                db.commit()
                total_deleted += len(ids)
                if len(ids) < _BATCH_SIZE:
                    break
        if total_deleted:
            log.info(f"agent_tasks cleanup: deleted {total_deleted} terminal tasks older than "
                     f"{_AGENT_TASKS_DELETE_RETENTION_DAYS} days")
        return total_deleted
    except Exception as e:
        log.warning(f"agent_tasks delete failed: {e}")
        return 0


def cleanup_old_task_messages() -> int:
    if not task_messages_cleanup_enabled():
        log.debug("task_messages cleanup disabled (Issue #5434); set "
                  "GRAPE_TASK_MESSAGES_CLEANUP_ENABLED=1 after indexing to enable")
        return 0
    try:
        db, db_lock = _db_pair("runtime")
        from src.kernel.mysql_compat import get_db_backend
        is_mysql = get_db_backend() == "mysql"
        time_expr = (
            f"NOW() - INTERVAL {_TASK_MESSAGES_RETENTION_DAYS} DAY"
            if is_mysql
            else f"datetime('now', '-{_TASK_MESSAGES_RETENTION_DAYS} days')"
        )
        total_deleted = 0
        while True:
            with db_lock:
                c = db.cursor()
                if is_mysql:
                    c.execute(
                        f"DELETE FROM task_messages WHERE created_at < {time_expr} LIMIT {_BATCH_SIZE}"
                    )
                else:
                    # SQLite: use subquery with LIMIT
                    # ⚠️ 子查询用派生表包裹（Issue #376 同类排查）：虽然此分支仅 SQLite
                    #    后端执行，但保持写法统一可避免后续维护误复制到双后端路径；
                    #    派生表包裹 SQLite 3.x 同样支持，语义不变。
                    c.execute(
                        f"DELETE FROM task_messages WHERE id IN ("
                        f"SELECT id FROM (SELECT id FROM task_messages WHERE created_at < {time_expr} "
                        f"LIMIT {_BATCH_SIZE}) t)"
                    )
                deleted = c.rowcount
                db.commit()
                total_deleted += deleted
                if deleted < _BATCH_SIZE:
                    break
        if total_deleted:
            log.info(f"task_messages cleanup: deleted {total_deleted} old messages")
        return total_deleted
    except Exception as e:
        log.warning(f"task_messages cleanup failed: {e}")
        return 0



_TABLE_MAINTENANCE_STARTUP_DELAY_SECONDS = 600
_TABLE_MAINTENANCE_INTERVAL_SECONDS = 6 * 3600


async def table_maintenance_tasks_loop() -> None:
    import asyncio
    from src.kernel.config import log as _log
    from src.domains.runtime.engine.task_lock import run_with_distributed_lock

    await asyncio.sleep(_TABLE_MAINTENANCE_STARTUP_DELAY_SECONDS)
    while True:
        try:
            async with run_with_distributed_lock("table_maintenance_tasks", ttl=3600) as acquired:
                if acquired:
                    cleanup_old_agent_tasks_fields()
                    delete_old_agent_tasks()
                else:
                    _log.debug("table maintenance: skipped agent_tasks cleanup, "
                               "another instance holds the lock")
        except asyncio.CancelledError:
            raise
        except Exception:
            _log.exception("table maintenance (agent_tasks) run failed")
        await asyncio.sleep(_TABLE_MAINTENANCE_INTERVAL_SECONDS)


async def table_maintenance_messages_loop() -> None:
    import asyncio
    from src.kernel.config import log as _log
    from src.domains.runtime.engine.task_lock import run_with_distributed_lock

    await asyncio.sleep(_TABLE_MAINTENANCE_STARTUP_DELAY_SECONDS)
    while True:
        try:
            async with run_with_distributed_lock("table_maintenance_messages", ttl=3600) as acquired:
                if acquired:
                    cleanup_old_task_messages()
                else:
                    _log.debug("table maintenance: skipped task_messages cleanup, "
                               "another instance holds the lock")
        except asyncio.CancelledError:
            raise
        except Exception:
            _log.exception("table maintenance (task_messages) run failed")
        await asyncio.sleep(_TABLE_MAINTENANCE_INTERVAL_SECONDS)
