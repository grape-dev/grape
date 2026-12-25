"""Tombstone as terminal timestamp, not a boolean is_deleted.

tombstone_at / terminal_reason retain the row for idempotency and
out-of-order suppression; the legacy boolean tombstone column is no
longer written.
"""
from __future__ import annotations
import logging

from src.kernel.db_registry import cursor_for

log = logging.getLogger(__name__)
from src.kernel.ddl_safety import table_columns

TABLE = "grape_t_cloud_sandboxes"
COLUMNS = (
    ("tombstone_at", "VARCHAR(64) DEFAULT ''"),
    ("terminal_reason", "VARCHAR(32) DEFAULT ''"),
)


def add_sandbox_tombstone_at(conn=None) -> None:
    with cursor_for("runtime", write=True) as c:
        for col, ddl in COLUMNS:
            try:
                c.execute(f"ALTER TABLE {TABLE} ADD COLUMN {col} {ddl}")
            except Exception as _e:  # 幂等迁移：duplicate column = 目标形态已达成
                log.debug(f"{TABLE}.{col} add skipped (already present): {_e}")


def backfill_sandbox_tombstone_at(conn=None) -> None:
    with cursor_for("runtime", write=True) as c:
        try:
            c.execute(
                f"UPDATE {TABLE} SET tombstone_at = CASE WHEN tombstone_at='' THEN "
                "COALESCE(NULLIF(observed_at,''), NULLIF(last_refresh_at,''), created_at) "
                "ELSE tombstone_at END, "
                "terminal_reason = CASE WHEN terminal_reason='' THEN state ELSE terminal_reason END "
                "WHERE tombstone_at='' AND (tombstone=1 OR state IN ('killed','lost'))"
            )
        except Exception as _ue:  # 幂等回填：目标行已收敛/表形态未就绪即跳过
            log.debug(f"tombstone_at backfill skipped: {_ue}")


def verify_sandbox_tombstone_at(conn=None) -> None:
    with cursor_for("runtime") as c:
        cols = {str(x) for x in table_columns(c, TABLE)}
        missing = [name for name, _ in COLUMNS if name not in cols]
        if missing:
            raise RuntimeError(f"202612180015 post_check 未收敛：{TABLE} 缺列 {missing}")


def run_sandbox_tombstone_at(conn=None) -> None:
    add_sandbox_tombstone_at(conn)
    backfill_sandbox_tombstone_at(conn)


MIGRATION = {
    "version": "202612180015",
    "name": "sandbox-tombstone-at",
    "kind": "safe",
    "fn": run_sandbox_tombstone_at,
    "domains": ("mgmt", "runtime"),
    "post_check": verify_sandbox_tombstone_at,
}
