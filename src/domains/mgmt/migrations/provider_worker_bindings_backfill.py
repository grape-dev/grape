"""Provider/Worker primary binding backfill (202612240004).

202612230004 (worker_core) already runs ``_backfill_provider_worker_bindings``
for fresh databases, but deployments that had stamped 202612230004 before this
change never re-run its function body (the migration runner skips applied
versions).  This migration re-runs the same idempotent backfill under a new
version so existing installations converge as well: every Provider with
``runtime_credential_id > 0`` gets a ``provider_workers`` binding row.

The SQL lives in :func:`worker_core._backfill_provider_worker_bindings` (single
source, dialect aware ``INSERT OR IGNORE`` / ``INSERT IGNORE``); this module only
adds the versioned entry point and a post-check.
"""
from __future__ import annotations

from src.domains.mgmt.migrations.worker_core import (
    PROVIDER_WORKERS,
    _backfill_provider_worker_bindings,
    _cols,
    _table_exists,
)

LEGACY_PROVIDER_CONFIG = "grape_t_sandbox_provider_config"


def ensure_provider_worker_bindings_backfill(conn=None) -> int:
    """Idempotently backfill primary bindings; returns rows inserted."""
    from src.kernel.session_manager import db, db_lock

    if conn is None:
        conn = db
    with db_lock:
        c = conn.cursor()
        added = _backfill_provider_worker_bindings(c, conn)
        conn.commit()
    return added


def verify_provider_worker_bindings_backfill(conn=None) -> None:
    """post_check: every provider bound to a credential has a worker binding.

    The backfill inserts a ``role='primary'`` row for each provider whose
    ``runtime_credential_id > 0``; an existing binding row for the same
    credential is preserved (``INSERT ... IGNORE`` contract, any role), so it
    also satisfies the check.
    """
    from src.kernel.session_manager import db

    conn = conn if conn is not None else db
    c = conn.cursor()
    if not _table_exists(c, LEGACY_PROVIDER_CONFIG):
        return
    cfg_cols = _cols(c, LEGACY_PROVIDER_CONFIG)
    if "runtime_credential_id" not in cfg_cols:
        return
    if not _table_exists(c, PROVIDER_WORKERS):
        raise RuntimeError(
            f"202612240004 post_check 未收敛：缺表 {PROVIDER_WORKERS}")
    missing = c.execute(
        f"SELECT COUNT(*) FROM {LEGACY_PROVIDER_CONFIG} p "
        f"WHERE COALESCE(p.runtime_credential_id, 0) > 0 AND NOT EXISTS ("
        f"SELECT 1 FROM {PROVIDER_WORKERS} w "
        f"WHERE w.provider_id = p.id AND w.credential_id = p.runtime_credential_id)"
    ).fetchone()
    count = int((missing or [0])[0] or 0)
    if count:
        raise RuntimeError(
            f"202612240004 post_check 未收敛：{count} 个 Provider 缺 "
            f"provider_workers 绑定行（未盖章，下次启动重试）")
