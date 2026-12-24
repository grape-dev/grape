from __future__ import annotations

import os

_DEFAULT_MAX_RECOVERY_ATTEMPTS = 4


def max_recovery_attempts() -> int:
    try:
        value = int(os.environ.get("RUNTIME_MAX_RECOVERY_ATTEMPTS", ""))
    except (TypeError, ValueError):
        return _DEFAULT_MAX_RECOVERY_ATTEMPTS
    return value if value > 0 else _DEFAULT_MAX_RECOVERY_ATTEMPTS


def has_recovery_budget(columns: set) -> bool:
    return bool(columns) and "recovery_attempts" in columns


def recovery_select_expr(columns: set, alias: str = "") -> str:
    if has_recovery_budget(columns):
        return f"COALESCE({alias + '.' if alias else ''}recovery_attempts,0)"
    return "0"


def recovery_increment_sql(columns: set) -> str:
    if has_recovery_budget(columns):
        return ", recovery_attempts=COALESCE(recovery_attempts,0)+1"
    return ""


def recovery_set_sql(columns: set, value: int) -> str:
    if has_recovery_budget(columns):
        return ", recovery_attempts=?"
    return ""


def optional_reset_sql(columns: set) -> str:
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
    try:
        cursor.execute(f"PRAGMA table_info({table})")
        return {str(r[1]) for r in (cursor.fetchall() or [])}
    except Exception:
        try:
            cursor.execute(f"SHOW COLUMNS FROM {table}")
            return {str(r[0]) for r in (cursor.fetchall() or [])}
        except Exception:
            return set()
