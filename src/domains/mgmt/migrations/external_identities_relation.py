from __future__ import annotations

TABLE = "external_identities"

COLUMNS = (
    ("status", "INTEGER DEFAULT 1"),
    ("unbound_at", "TEXT DEFAULT NULL"),
    ("token_expires_at", "TEXT DEFAULT ''"),
)


def ensure_identity_relation(conn=None) -> None:
    from src.api import db_setup as ds
    from src.domains.mgmt.schema_ddl import _EXTERNAL_IDENTITIES_DDL
    from src.domains.runtime.schema_probe import relation_kind
    from src.kernel.session_manager import db, db_lock

    if conn is None:
        conn = db
    with db_lock:
        c = conn.cursor()
        kind = relation_kind(c, TABLE)
        if kind is None:
            c.execute(_EXTERNAL_IDENTITIES_DDL)
        if kind != "view":
            for col, ddl in COLUMNS:
                ds._ensure_column(c, TABLE, col, ddl, strict=True)
        conn.commit()


def verify_identity_relation(conn=None) -> None:
    from src.domains.runtime.schema_probe import column_exists, relation_kind
    from src.kernel.config import log
    from src.kernel.session_manager import db

    if conn is None:
        conn = db
    c = conn.cursor()
    kind = relation_kind(c, TABLE)
    if kind is None:
        raise RuntimeError(
            f"202611230013 post_check 未收敛：{TABLE} 在当前库不存在"
            f"（owner 库补表失败；非 owner 库需 scripts/domain_view_freshness.py --repair）")
    if kind != "view":
        missing = [col for col, _ in COLUMNS if not column_exists(c, TABLE, col)]
        if missing:
            raise RuntimeError(
                f"202611230013 post_check 未收敛：{TABLE} 缺列 {missing}"
                f"（补列失败未盖章，下次启动重试；MySQL 侧查 _DDL_MANUAL_REVIEW 清单）")
    log.info(f"202611230013 post_check 通过：{TABLE} 形态={kind}")


MIGRATION = {
    "version": "202611230013",
    "name": "external-identities-relation",
    "kind": "safe",
    "fn": ensure_identity_relation,
    "domains": ("mgmt",),
    "post_check": verify_identity_relation,
}
