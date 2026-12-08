"""Large table maintenance tasks (P2-C, Issue #357; Issue #463 表体积治理).

Cleans up bloated tables to prevent storage growth and query degradation:
- agent_tasks: nullify 10 large fields for completed tasks older than 7 days (#463 P0);
  delete terminal (completed/failed/cancelled) tasks older than 90 days, batched (#463 P1)
- task_messages: delete messages older than 90 days (batched)

Designed to run as a periodic background task with distributed lock
(only one worker executes at a time).
"""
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
    """Issue #5434：task_messages 90 天清理开关（默认停用）。

    ``task_messages.created_at`` 无索引，生产 2334 万行表上 ``DELETE ... WHERE
    created_at < ...`` 在进程级 db_lock 内全表扫描，单次冻结 20–23s；当前可删行
    为 0，停用零风险。需要临时恢复时显式设 ``GRAPE_TASK_MESSAGES_CLEANUP_ENABLED=1``
    （并应先完成索引/出锁改造，见 Issue #5434 C 档）。
    """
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
    """跨后端的时间下界表达式（MySQL / SQLite）。"""
    from src.kernel.mysql_compat import get_db_backend
    is_mysql = get_db_backend() == "mysql"
    if is_mysql:
        return f"NOW() - INTERVAL {days} DAY"
    return f"datetime('now', '-{days} days')"


def cleanup_old_agent_tasks_fields() -> int:
    """Nullify large text fields (10 fields, see _AGENT_TASKS_CLEANUP_FIELDS) for
    terminal agent_tasks (completed/failed/cancelled) older than 7 days
    (#463 P0: 30d → 7d, fields 3 → 10; 2026-10-27 补漏：completed → 全部终态——
    failed/cancelled 的大字段原先不置空，须等 90 天整行删除，期间约 140MB 无法回收).

    This reduces the agent_tasks table volume. The task metadata
    (status, timing, etc.) is preserved until the 90-day row delete (P1).

    Returns the number of rows updated.
    """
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
                # Select IDs of rows to update (batched)
                c.execute(
                    f"SELECT id FROM agent_tasks "
                    f"WHERE status IN ('completed','failed','cancelled') AND created_at < {time_expr} "
                    f"AND ({dirty_cond}) "
                    f"LIMIT {_BATCH_SIZE}"
                )
                ids = [r[0] for r in c.fetchall()]
                if not ids:
                    break
                # Nullify large fields for these IDs (prompt is NOT NULL, use empty string)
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
    """Delete terminal (completed/failed/cancelled) agent_tasks older than 90 days,
    batched (#463 P1). Dependent task_messages rows are deleted with their task.

    Audit trail is preserved by event.json archives + the events table
    (see cleanup.py); deleting old terminal rows does not lose audit.

    Returns the number of rows deleted.
    """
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
                # 先删依赖行（task_messages.task_id → agent_tasks.id）再删主行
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
    """Delete task_messages older than 90 days (batched).

    task_messages grows continuously (234万行/497MB at analysis time).
    Old messages are not useful for active debugging.

    Returns the number of rows deleted.
    """
    if not task_messages_cleanup_enabled():
        # Issue #5434：默认停用（无 created_at 索引 → 锁内全表扫 20s+，当前可删 0 行）。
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
                    # MySQL: DELETE ... LIMIT (MySQL-specific)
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


# ===========================================================================
# Issue #699 Phase 4：table_maintenance 按进程拆分（设计 §9.5）
# - table_maintenance_tasks_loop：Worker 进程（agent_tasks 字段置空 + 90 天删除，
#   分布式锁 key=table_maintenance_tasks）
# - table_maintenance_messages_loop：Insight 进程（task_messages 清理，
#   分布式锁 key=table_maintenance_messages）
# 单进程模式仍用原有组合锁（key=table_maintenance，见 main.py lifespan）。
# ===========================================================================

_TABLE_MAINTENANCE_STARTUP_DELAY_SECONDS = 600  # 启动 10 分钟后首跑（避免迁移竞态）
_TABLE_MAINTENANCE_INTERVAL_SECONDS = 6 * 3600  # 每 6 小时


async def table_maintenance_tasks_loop() -> None:
    """Worker 进程：agent_tasks 大字段置空（7 天）+ 终态整行删除（90 天）。

    与 Insight 进程的 task_messages 清理使用不同分布式锁 key，互不阻塞。
    Issue #3742：锁未拿到时必须消费 `acquired` 跳过本轮（CM 不跳过 body），
    否则多进程部署下每个进程各清理一遍。
    """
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
    """Insight 进程：task_messages 清理（90 天）。

    与 Worker 进程的 agent_tasks 维护使用不同分布式锁 key，互不阻塞。
    Issue #3742：锁未拿到时必须消费 `acquired` 跳过本轮（CM 不跳过 body）。
    """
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
