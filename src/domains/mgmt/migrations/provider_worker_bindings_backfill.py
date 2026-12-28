from __future__ import annotations

from src.domains.mgmt.migrations.worker_core import (
    PROVIDER_CONFIG,
    PROVIDER_WORKERS,
    align_legacy_text,
    ensure_provider_worker_bindings,
    provider_config_columns,
    provider_shared_credential_ids,
    provider_shared_credential_unbound_groups,
)
from src.kernel.ddl_safety import table_exists


def ensure_provider_worker_bindings_backfill(conn=None) -> int:
    return ensure_provider_worker_bindings(conn)


def verify_provider_worker_bindings_backfill(conn=None) -> None:
    from src.kernel.session_manager import db

    conn = conn if conn is not None else db
    c = conn.cursor()
    cfg_cols = provider_config_columns(c)
    if "runtime_credential_id" not in cfg_cols:
        return
    if not table_exists(c, PROVIDER_WORKERS):
        raise RuntimeError(
            f"202612250001 post_check 未收敛：缺表 {PROVIDER_WORKERS}")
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
        f"WHERE w.provider_id = {align_legacy_text('p.id')} AND w.credential_id = p.runtime_credential_id)"
    ).fetchall() or []
    missing = [str(r[0]) for r in rows if int(r[1] or 0) not in shared_creds]
    if missing:
        raise RuntimeError(
            f"202612250001 post_check 未收敛：{len(missing)} 个 Provider 缺 "
            "provider_workers 绑定行（未盖章，下次启动重试）")