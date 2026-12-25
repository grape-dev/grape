"""Provider/Worker primary binding backfill (202612250001).

202612230004 (worker_core) already runs ``_backfill_provider_worker_bindings``
for fresh databases, but deployments that had stamped 202612230004 before this
change never re-run its function body (the migration runner skips applied
versions).  This migration re-runs the same idempotent backfill under a new
version so existing installations converge as well: every Provider with
``runtime_credential_id > 0`` gets a ``provider_workers`` binding row.

Version note: renumbered from 202612240004 to 202612250001 because origin/dev
already uses 202612240004 for issue #7799 PR subscription card materialization;
sharing a version would skip this backfill on deployments that applied dev's
migration first.

The SQL lives in ``worker_core.ensure_provider_worker_bindings`` (single
source, dialect aware ``INSERT OR IGNORE`` / ``INSERT IGNORE``); this module only
adds the versioned entry point and a post-check.
"""
from __future__ import annotations

from src.domains.mgmt.migrations.worker_core import (
    PROVIDER_CONFIG,
    PROVIDER_WORKERS,
    ensure_provider_worker_bindings,
    provider_config_columns,
    provider_shared_credential_ids,
    provider_shared_credential_unbound_groups,
)
from src.kernel.ddl_safety import table_exists


def ensure_provider_worker_bindings_backfill(conn=None) -> int:
    """Idempotently backfill primary bindings; returns rows inserted."""
    return ensure_provider_worker_bindings(conn)


def verify_provider_worker_bindings_backfill(conn=None) -> None:
    """post_check: every provider bound to a credential has a worker binding.

    The backfill inserts a ``role='primary'`` row for each provider whose
    ``runtime_credential_id > 0``; an existing binding row for the same
    credential is preserved (``INSERT ... IGNORE`` contract, any role), so it
    also satisfies the check.

    Legacy shared-credential conflicts are skipped by the backfill with an
    ERROR log (one credential cannot be bound to two providers under the
    unique constraint); they are excluded here too so dirty legacy data never
    blocks startup. Even for such a shared group, at least one binding owned
    by a provider in the group must exist — a group with zero owned bindings
    still fails this check. Unexpectedly missing bindings still fail too.
    """
    from src.kernel.session_manager import db

    conn = conn if conn is not None else db
    c = conn.cursor()
    cfg_cols = provider_config_columns(c)
    if "runtime_credential_id" not in cfg_cols:
        return
    if not table_exists(c, PROVIDER_WORKERS):
        raise RuntimeError(
            f"202612250001 post_check 未收敛：缺表 {PROVIDER_WORKERS}")
    # 共享凭据组内“没有任何归属绑定”单独校验（不能因整组排除而放过）。
    unbound_shared = provider_shared_credential_unbound_groups(c)
    if unbound_shared:
        raise RuntimeError(
            "202612250001 post_check 未收敛：共享凭据组内无任何归属绑定 "
            + ", ".join(
                f"{cid}=[{','.join(pids[:5])}]"
                for cid, pids in sorted(unbound_shared.items())[:10]))
    shared_creds = provider_shared_credential_ids(c)
    rows = c.execute(
        f"SELECT p.id, COALESCE(p.runtime_credential_id, 0) FROM {PROVIDER_CONFIG} p "
        f"WHERE COALESCE(p.runtime_credential_id, 0) > 0 AND NOT EXISTS ("
        f"SELECT 1 FROM {PROVIDER_WORKERS} w "
        f"WHERE w.provider_id = p.id AND w.credential_id = p.runtime_credential_id)"
    ).fetchall() or []
    missing = [str(r[0]) for r in rows if int(r[1] or 0) not in shared_creds]
    if missing:
        raise RuntimeError(
            f"202612250001 post_check 未收敛：{len(missing)} 个 Provider 缺 "
            "provider_workers 绑定行（未盖章，下次启动重试）")