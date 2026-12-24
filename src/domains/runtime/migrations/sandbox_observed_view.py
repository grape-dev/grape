"""Sandbox desired/observed read model columns.

Adds worker-observed fields to grape_t_cloud_sandboxes:
desired_state / observed_state / observed_at / worker_id /
generation / tombstone. The platform remains the source of truth;
this table is the Grape read model with freshness semantics.
"""
from __future__ import annotations
import logging

from src.kernel.db_registry import cursor_for

log = logging.getLogger(__name__)

TABLE = "grape_t_cloud_sandboxes"
COLUMNS = (
    ("desired_state", "VARCHAR(32) DEFAULT ''"),
    ("observed_state", "VARCHAR(32) DEFAULT ''"),
    ("observed_at", "VARCHAR(64) DEFAULT ''"),
    ("worker_id", "VARCHAR(191) DEFAULT ''"),
    ("generation", "INT NOT NULL DEFAULT 0"),
    ("tombstone", "INT NOT NULL DEFAULT 0"),
)


def _columns(c) -> set:
    from src.kernel.ddl_safety import table_columns
    return {str(x) for x in table_columns(c, TABLE)}


def add_sandbox_observed_view(conn=None) -> None:
    with cursor_for("runtime", write=True) as c:
        for col, ddl in COLUMNS:
            try:
                c.execute(f"ALTER TABLE {TABLE} ADD COLUMN {col} {ddl}")
            except Exception as _e:  # 幂等迁移：duplicate column = 目标形态已达成
                log.debug(f"{TABLE}.{col} add skipped (already present): {_e}")


def verify_sandbox_observed_view(conn=None) -> None:
    with cursor_for("runtime") as c:
        cols = _columns(c)
        missing = [name for name, _ in COLUMNS if name not in cols]
        if missing:
            raise RuntimeError(f"202612180014 post_check 未收敛：{TABLE} 缺列 {missing}")


MIGRATION = {
    "version": "202612180014",
    "name": "sandbox-observed-view",
    "kind": "safe",
    "fn": add_sandbox_observed_view,
    "domains": ("mgmt", "runtime"),
    "post_check": verify_sandbox_observed_view,
}
