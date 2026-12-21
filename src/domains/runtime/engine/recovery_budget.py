from __future__ import annotations

import os

# no-session 与 no-progress 两条恢复路径共用同一个预算：任一原因的每次重派都消耗同一次
# 额度。分开计数时，一条路径的上限会被另一条路径的重派悄悄吃掉，任务在两条路径各自的
# 上限都没到之前就被判死。默认值覆盖原有 no-session 重试额度并给 no-progress 留一次。
_DEFAULT_MAX_RECOVERY_ATTEMPTS = 4


def max_recovery_attempts() -> int:
    try:
        value = int(os.environ.get("RUNTIME_MAX_RECOVERY_ATTEMPTS", ""))
    except (TypeError, ValueError):
        return _DEFAULT_MAX_RECOVERY_ATTEMPTS
    return value if value > 0 else _DEFAULT_MAX_RECOVERY_ATTEMPTS


def has_recovery_budget(columns: set) -> bool:
    """恢复预算列是否可用。

    只有调用方探测到 ``recovery_attempts`` 列才认为可用：探测失败（空集，方言/权限
    失败）与旧库缺列走同一分支，各路径一律回退到旧计数列，绝不据此拼出会命中不存在
    列的 SQL。sweep、recover-orphans、no-progress 三处统一用本函数，避免「探测失败算
    有列 vs 算缺列」的不对称。
    """
    return bool(columns) and "recovery_attempts" in columns


def recovery_select_expr(columns: set, alias: str = "") -> str:
    """SELECT 侧取恢复预算值：可用则取列，否则回落字面量 0。"""
    if has_recovery_budget(columns):
        return f"COALESCE({alias + '.' if alias else ''}recovery_attempts,0)"
    return "0"


def recovery_increment_sql(columns: set) -> str:
    """UPDATE 侧的恢复预算自增片段：仅列确认存在时追加，否则返回空串。"""
    if has_recovery_budget(columns):
        return ", recovery_attempts=COALESCE(recovery_attempts,0)+1"
    return ""


def recovery_set_sql(columns: set, value: int) -> str:
    """UPDATE 侧把恢复预算写成确定值（已自增后的值）：仅列确认存在时追加。"""
    if has_recovery_budget(columns):
        return ", recovery_attempts=?"
    return ""


def optional_reset_sql(columns: set) -> str:
    """回队/改派时复位残留执行与池路由标记（按实际列裁剪，兼容旧库）。"""
    if not columns:
        return ""
    parts = []
    if "stream_ended" in columns:
        parts.append("stream_ended=0")
    if "self_reported" in columns:
        parts.append("self_reported=0")
    if "pending_since" in columns:
        parts.append("pending_since=NULL")
    if "pool_engine_ids" in columns:
        parts.append("pool_engine_ids=''")
    if "pool_engine_uids" in columns:
        parts.append("pool_engine_uids=''")
    if "pool_engine_source" in columns:
        parts.append("pool_engine_source='degraded'")
    if "pool_explicit" in columns:
        parts.append("pool_explicit=0")
    return (", " + ", ".join(parts)) if parts else ""


def table_columns(cursor, table: str = "agent_tasks") -> set:
    """用调用方游标探测列（SQLite PRAGMA / MySQL SHOW COLUMNS）。

    不使用进程级 db 连接：测试与多库拓扑下调用方游标才指向真正要写的库。
    """
    try:
        cursor.execute(f"PRAGMA table_info({table})")
        return {str(r[1]) for r in (cursor.fetchall() or [])}
    except Exception:  # noqa: BLE001 - 方言不支持 PRAGMA 时回退 SHOW COLUMNS
        try:
            cursor.execute(f"SHOW COLUMNS FROM {table}")
            return {str(r[0]) for r in (cursor.fetchall() or [])}
        except Exception:  # noqa: BLE001 - 列探测失败按未知列处理，调用方走旧路径
            return set()