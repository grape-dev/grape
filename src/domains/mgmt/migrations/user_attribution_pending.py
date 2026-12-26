from __future__ import annotations

TABLE = "grape_t_user_attribution_pending"

PENDING_DDL = f"""
CREATE TABLE IF NOT EXISTS {TABLE} (
    provider         VARCHAR(32)  NOT NULL DEFAULT '',
    platform_login   VARCHAR(191) NOT NULL,
    repo_key         VARCHAR(191) NOT NULL DEFAULT '',
    miss_count       INTEGER      NOT NULL DEFAULT 1,
    first_seen_at    VARCHAR(64)  NOT NULL DEFAULT '',
    last_seen_at     VARCHAR(64)  NOT NULL DEFAULT '',
    claimed_user_id  VARCHAR(64)  NOT NULL DEFAULT '',
    claimed_at       VARCHAR(64)  NOT NULL DEFAULT '',
    backfilled_count INTEGER      NOT NULL DEFAULT 0,
    updated_at       VARCHAR(64)  NOT NULL DEFAULT '',
    PRIMARY KEY (provider, platform_login, repo_key)
)
"""


def ensure_user_attribution_pending(conn=None) -> None:
    from src.api import db_setup as ds
    from src.domains.runtime.schema_probe import relation_kind
    from src.kernel.session_manager import db, db_lock

    if conn is None:
        conn = db
    with db_lock:
        c = conn.cursor()
        if relation_kind(c, TABLE) == "view":
            raise ds._NonOwnerObject(
                f"{TABLE} 在本库是跨域视图（非 owner 域），台账口径由 mgmt 库收敛")
        c.execute(PENDING_DDL)
        conn.commit()


def verify_user_attribution_pending(conn=None) -> None:
    from src.domains.runtime.schema_probe import relation_kind
    from src.kernel.config import log
    from src.kernel.session_manager import db

    if conn is None:
        conn = db
    c = conn.cursor()
    if relation_kind(c, TABLE) is None:
        raise RuntimeError(
            f"202612160001 post_check 未收敛：{TABLE} 不存在（不盖章，下次启动重试）")
    log.info(f"202612160001 post_check 通过：{TABLE} 在位")


def ensure_user_attribution_pending_thin() -> None:
    ensure_user_attribution_pending()


def verify_user_attribution_pending_thin() -> None:
    verify_user_attribution_pending()


MIGRATION = {
    "version": "202612160001",
    "name": "user-attribution-pending-ledger",
    "kind": "safe",
    "fn": ensure_user_attribution_pending_thin,
    "domains": ("mgmt",),
    "post_check": verify_user_attribution_pending_thin,
}
