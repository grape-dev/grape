from __future__ import annotations

import logging
from contextlib import closing
from datetime import datetime, timezone
from typing import Any

log = logging.getLogger(__name__)


TABLE = "autopilot_tasks"

STATE_COLUMNS = (
    ("dispatch_state", "VARCHAR(255) NOT NULL DEFAULT ''"),
    ("dispatch_state_reason", "VARCHAR(255) NOT NULL DEFAULT ''"),
    ("dispatch_state_at", "VARCHAR(255) NOT NULL DEFAULT ''"),
)

MAX_STATE_COLUMN_LEN = 255

DEFAULT_OK = "ok"
DEFAULT_MISSING = "missing"
DEFAULT_NULL = "null"
DEFAULT_OTHER = "other"


def classify_column_default(current: dict, col: str) -> str:
    if col not in current:
        return DEFAULT_MISSING
    value = current[col]
    if value is None:
        return DEFAULT_NULL
    return DEFAULT_OK if str(value) == "" else DEFAULT_OTHER


def backfill_dispatch_state(cursor: Any, now: str = "") -> int:
    from src.api import db_setup as _ds

    from src.domains.mgmt.autopilot_state import (
        AUTOPILOT_EMPTY_INSTRUCTION_REASON,
        AUTOPILOT_STATE_BLOCKED_EMPTY_INSTRUCTION,
    )

    for col, ddl in STATE_COLUMNS:
        _ds._ensure_column(cursor, TABLE, col, ddl, allow_copy=True,
                           strict=True, raise_on_guard=True)
    _now = now or datetime.now(timezone.utc).isoformat()
    cur = cursor.execute(
        "UPDATE autopilot_tasks SET dispatch_state=?, dispatch_state_reason=?, "
        "dispatch_state_at=? WHERE enabled=1 AND TRIM(instruction)='' AND dispatch_state<>?",
        (AUTOPILOT_STATE_BLOCKED_EMPTY_INSTRUCTION, AUTOPILOT_EMPTY_INSTRUCTION_REASON,
         _now, AUTOPILOT_STATE_BLOCKED_EMPTY_INSTRUCTION),
    )
    return int(getattr(cur, "rowcount", 0) or 0)


def run(conn: Any = None) -> int:
    from src.api import db_setup as _ds

    target = _ds.db if conn is None else conn
    with _ds.db_lock:
        cursor = target.cursor()
        try:
            marked = backfill_dispatch_state(cursor)
            target.commit()
        finally:
            cursor.close()
    if marked:
        log.info(f"Autopilot: {marked} enabled task(s) marked as not dispatchable "
                 f"(empty instruction, Issue #3733)")
    return marked


def _state_column_defaults(conn: Any) -> dict:
    out = {}
    cursor = conn.cursor()
    try:
        cursor.execute(
            "SELECT COLUMN_NAME, COLUMN_DEFAULT FROM information_schema.COLUMNS "
            "WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME=? "
            "AND COLUMN_NAME IN ('dispatch_state','dispatch_state_reason','dispatch_state_at')",
            (TABLE,))
        for row in cursor.fetchall():
            out[str(row[0])] = row[1]
    finally:
        cursor.close()
    return out


def _overlong_state_values(conn: Any, col: str) -> tuple:
    row = None
    with closing(conn.cursor()) as cursor:
        for expr in ("CHAR_LENGTH", "LENGTH"):
            try:
                row = cursor.execute(
                    f"SELECT COUNT(*), COALESCE(MAX({expr}({col})), 0) FROM {TABLE} "
                    f"WHERE {expr}({col}) > ?", (MAX_STATE_COLUMN_LEN,)).fetchone()
            except Exception as e:
                log.debug(f"autopilot state length probe {expr} unsupported: {e}")
                row = None
            if row is not None:
                break
    if row is None:
        raise RuntimeError(f"autopilot state column length probe failed: {TABLE}.{col}")
    return int(row[0] or 0), int(row[1] or 0)


def _precheck_state_column_lengths(conn: Any, cols) -> None:
    overlong = []
    for col in cols:
        try:
            rows, longest = _overlong_state_values(conn, col)
        except Exception as e:
            log.warning(f"autopilot state column length probe failed for {col}: {e}")
            rows, longest = 0, 0
        if rows:
            overlong.append(f"{TABLE}.{col}: {rows} 行，最长 {longest}")
    if overlong:
        raise RuntimeError(
            "autopilot state column defaults: 存量值超过 VARCHAR("
            f"{MAX_STATE_COLUMN_LEN})，strict 下 MODIFY 必报 1406："
            + "; ".join(overlong)
            + "。先清理/截断这些行再重试（本迁移不盖章，不静默截断业务值）")


def ensure_state_column_defaults(conn: Any = None) -> int:
    from src.api import db_setup as _ds

    try:
        from src.kernel.session_manager import _is_mysql_backend
        is_mysql = _is_mysql_backend()
    except Exception as e:
        raise RuntimeError(
            f"autopilot state column defaults: backend detection failed: {e}") from e
    if not is_mysql:
        return 0
    target = _ds.db if conn is None else conn
    fixed = 0
    with _ds.db_lock:
        cursor = target.cursor()
        try:
            current = _state_column_defaults(target)
            missing = [col for col, _ddl in STATE_COLUMNS
                       if classify_column_default(current, col) == DEFAULT_MISSING]
            if missing:
                raise RuntimeError(
                    "autopilot state column defaults: columns missing "
                    f"{missing} - 补列迁移 202611240007 未落地，本迁移不盖章")
            to_fix = [(col, ddl) for col, ddl in STATE_COLUMNS
                      if classify_column_default(current, col) != DEFAULT_OK]
            if to_fix:
                _precheck_state_column_lengths(target, [col for col, _ddl in to_fix])
            for col, ddl in to_fix:
                if not _ds._destructive_ddl(
                        cursor, f"ALTER TABLE {TABLE} MODIFY COLUMN {col} {ddl}",
                        kind_hint="cleanup"):
                    raise RuntimeError(
                        "autopilot state column defaults: blocked by cleanup gate "
                        "(min_code_version), not stamped")
                fixed += 1
            target.commit()
        finally:
            cursor.close()
    log.info(f"Autopilot: normalized {fixed} dispatch_state column default(s) (Issue #3733)")
    return fixed


def state_column_defaults_converged(conn: Any = None) -> None:
    from src.api import db_setup as _ds

    try:
        from src.kernel.session_manager import _is_mysql_backend
        is_mysql = _is_mysql_backend()
    except Exception as e:
        raise RuntimeError(
            f"autopilot state column defaults post_check: backend detection failed: {e}") from e
    if not is_mysql:
        return
    target = _ds.db if conn is None else conn
    with _ds.db_lock:
        current = _state_column_defaults(target)
    states = {col: classify_column_default(current, col) for col, _ddl in STATE_COLUMNS}
    missing = [col for col, state in states.items() if state == DEFAULT_MISSING]
    if missing:
        raise RuntimeError(
            f"autopilot state column defaults post_check: columns missing {missing}")
    bad = [(col, current.get(col)) for col, state in states.items()
           if state != DEFAULT_OK]
    if bad:
        raise RuntimeError(
            "autopilot state column defaults post_check: DEFAULT not normalized for "
            f"{bad} (NULL/非空串默认值均未收敛) - not stamped, retry on next start")
