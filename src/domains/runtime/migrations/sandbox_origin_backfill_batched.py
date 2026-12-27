from __future__ import annotations
import logging

from src.kernel.db_registry import cursor_for
from src.kernel.env_values import env_int

log = logging.getLogger(__name__)

TABLE = "grape_t_cloud_sandboxes"
BATCH = 500
_FILTER = ("origin_kind='unknown' AND task_id<>'' "
           "AND task_id NOT LIKE 'probe:%' AND task_id NOT LIKE 'probe-%'")


def backfill_batch_size() -> int:
    return env_int("SANDBOX_ORIGIN_BACKFILL_BATCH", BATCH, minimum=1)


def _ensure_columns() -> None:
    with cursor_for("runtime", write=True) as c:
        for col, ddl in (
            ("origin_kind", "VARCHAR(16) NOT NULL DEFAULT 'unknown'"),
            ("origin_job_id", "VARCHAR(64) NOT NULL DEFAULT ''"),
        ):
            try:
                c.execute(f"ALTER TABLE {TABLE} ADD COLUMN {col} {ddl}")
            except Exception as _e:
                log.debug(f"{TABLE}.{col} add skipped (already present): {_e}")


def backfill_sandbox_origin_batched(conn=None) -> int:
    _ensure_columns()
    total = 0
    last = ""
    batch = backfill_batch_size()
    while True:
        with cursor_for("runtime", write=True) as c:
            c.execute(f"SELECT id FROM {TABLE} WHERE {_FILTER} AND id>? "
                      f"ORDER BY id LIMIT ?", (last, batch))
            rows = [str(r[0]) for r in (c.fetchall() or [])]
            if not rows:
                break
            ph = ",".join("?" * len(rows))
            c.execute(f"UPDATE {TABLE} SET origin_kind='task', origin_job_id=task_id "
                      f"WHERE id IN ({ph}) AND origin_kind='unknown'", tuple(rows))
            total += int(c.rowcount or 0)
            last = rows[-1]
    return total


def verify_sandbox_origin_backfill(conn=None) -> None:
    from src.kernel.ddl_safety import table_columns
    with cursor_for("runtime") as c:
        cols = {str(x) for x in table_columns(c, TABLE)}
        if "origin_kind" not in cols or "origin_job_id" not in cols:
            raise RuntimeError("202612230003 post_check 缺 origin 列")


MIGRATION = {
    "version": "202612230003",
    "name": "sandbox-origin-backfill-batched",
    "kind": "safe",
    "fn": backfill_sandbox_origin_batched,
    "domains": ("mgmt", "runtime"),
    "post_check": verify_sandbox_origin_backfill,
}
