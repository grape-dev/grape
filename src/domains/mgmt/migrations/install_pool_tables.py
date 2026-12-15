"""Install-pool tables (migration 202612070004, devbox pull-worker machine pool).

Two mgmt-owned tables:
  - ``grape_t_install_hosts``: admin-managed install host pool (one row per
    bootstrap-ed machine, referenced by a machine-level ``rta_`` credential
    with ``cred_type='pull'``).
  - ``grape_t_install_records``: install audit trail (which user / which host /
    when / result / failure reason), also the pending-task queue consumed by
    ``GET /api/install/pending``.

Ownership: mgmt (read/write paths live in ``src/domains/mgmt/routes/install.py``),
so ``domains=("mgmt",)`` -- only mgmt-role processes run this migration.

Version 202612070004: rebase to the dev tip (83c5807ef6) renumbered the original
202612040001 (already occupied on dev) and then 202612070002 (taken on dev by
create-org-repo-sync-table) per the #3759 rule.

Idempotent: ``CREATE TABLE IF NOT EXISTS`` both tables; re-runs write nothing.
Fresh installs get the same DDL from ``schema_ddl._INSTALL_HOSTS_DDL`` /
``_INSTALL_RECORDS_DDL`` via ``_NEW_TABLES`` (byte-identical on both sides).
"""
from __future__ import annotations

from src.domains.mgmt.schema_ddl import (
    _INSTALL_HOSTS_DDL,
    _INSTALL_RECORDS_DDL,
    _INSTALL_RECORDS_IDX_DDL,
    _INSTALL_RECORDS_STATUS_IDX_DDL,
)

HOSTS_TABLE = "grape_t_install_hosts"
RECORDS_TABLE = "grape_t_install_records"

HOSTS_COLUMNS = (
    "id", "name", "credential_id",  # uid-guard: allow local FK to runtime_credentials.id (same convention as agent_runtimes.credential_id)
    "max_instances", "platform", "enabled",
    "current_instances",
    "last_install_at", "last_error", "created_at",
)  # 2026-12-05 ruling 18: last_seen_at/cpus/mem_total_mb/disk_free_mb dropped -- online/resources live in runtime_credentials (heartbeat chain)
RECORDS_COLUMNS = (
    "id", "owner_name", "host_id",
    "credential_id",  # uid-guard: allow local FK (runtime_credentials.id of the installed user credential; DB-internal)
    "token_cipher",
    "device_name", "status", "exit_code", "failure_reason", "log_excerpt",
    "created_at", "dispatched_at", "finished_at",
)


def ensure_install_pool_tables() -> None:
    """Create both tables in the owner (mgmt) database; idempotent, raises on failure."""
    from src.kernel.config import log
    from src.kernel.session_manager import db, db_lock

    try:
        from src.kernel import table_ownership as _own
        if _own.should_skip(HOSTS_TABLE) or _own.should_skip(RECORDS_TABLE):
            log.info(f"[DDL_SKIP] install-pool tables: owned by mgmt, skipped in this domain")
            return
    except Exception as _e:  # noqa: BLE001 - ownership list unavailable: treat as own-domain
        log.warning(f"table_ownership unavailable, treating install-pool tables as own-domain: {_e}")

    with db_lock:
        c = db.cursor()
        c.execute(_INSTALL_HOSTS_DDL)
        # F4（第 10 轮）：host_id+status 复合索引，机器认领轮询与 reclaim sweep
        # 都是窄扫描；DDL 串仍为单语句（db_setup._create_tables 单语句 execute
        # 通道同样直接吃），此处 executescript 与 execute 等价单语句。
        c.execute(_INSTALL_RECORDS_DDL)
        c.execute(_INSTALL_RECORDS_IDX_DDL)
        # CS4-15: reclaim sweep 只按 status 过滤，host_id 前导复合索引用不上
        c.execute(_INSTALL_RECORDS_STATUS_IDX_DDL)
        db.commit()


def verify_install_pool_tables() -> None:
    """Post-check: both tables and their columns present; raise (no stamp) otherwise."""
    from src.kernel.session_manager import db as conn
    # 探列走 ddl_safety 的双方言入口（SQLite PRAGMA / MySQL SHOW COLUMNS 回退），
    # 裸 PRAGMA 在 MySQL 后端会 1064 → 迁移永不盖章、每次启动重试（REQ-D17）。
    from src.kernel.ddl_safety import table_info_rows

    cur = conn.cursor()
    for table, columns in ((HOSTS_TABLE, HOSTS_COLUMNS), (RECORDS_TABLE, RECORDS_COLUMNS)):
        rows = table_info_rows(cur, table) or []
        present = {r[1] for r in rows}
        if not present:
            raise RuntimeError(
                f"{table} not created (post-check failed; not stamped, retried next startup)")
        missing = [col for col in columns if col not in present]
        if missing:
            raise RuntimeError(
                f"{table} missing columns {missing} (post-check failed; not stamped, "
                f"retried next startup)")
