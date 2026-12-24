from __future__ import annotations

import logging
from typing import Any

log = logging.getLogger(__name__)

TABLE = "managed_repos"

COLUMNS = (
    ("vcs_status", "VARCHAR(255) NOT NULL DEFAULT ''"),
    ("vcs_missing_since", "VARCHAR(255) NOT NULL DEFAULT ''"),
    ("vcs_last_error_code", "VARCHAR(255) NOT NULL DEFAULT ''"),
    ("vcs_last_error_at", "VARCHAR(255) NOT NULL DEFAULT ''"),
    ("vcs_probe_result", "VARCHAR(255) NOT NULL DEFAULT ''"),
    ("vcs_probe_at", "VARCHAR(255) NOT NULL DEFAULT ''"),
    ("vcs_next_probe_at", "VARCHAR(255) NOT NULL DEFAULT ''"),
    ("vcs_fail_count", "INTEGER NOT NULL DEFAULT 0"),
)


def add_repo_vcs_health_columns(conn: Any = None) -> None:
    from src.api import db_setup as ds

    target = conn if conn is not None else ds.db
    with ds.db_lock:
        c = target.cursor()
        try:
            for col, ddl in COLUMNS:
                ds._ensure_column(c, TABLE, col, ddl, allow_copy=True,
                                  strict=True, raise_on_guard=True)
            target.commit()
        finally:
            try:
                c.close()
            except Exception:
                pass


def verify_repo_vcs_health_columns(conn: Any = None) -> None:
    from src.api import db_setup as ds

    target = conn if conn is not None else ds.db
    cols = {r[1] for r in target.cursor().execute(f"PRAGMA table_info({TABLE})").fetchall()}
    missing = [col for col, _ddl in COLUMNS if col not in cols]
    if missing:
        raise RuntimeError(
            f"202611250005 post_check 未收敛：{TABLE} 缺列 {missing}（不盖章，下次启动重试）")
    log.info(f"202611250005 post_check 通过：{TABLE} VCS 熔断台账列在位")


MIGRATION = {
    "version": "202611250005",
    "name": "repo-vcs-health-breaker-columns",
    "kind": "safe",
    "fn": add_repo_vcs_health_columns,
    "domains": ("mgmt",),
    "post_check": verify_repo_vcs_health_columns,
}
