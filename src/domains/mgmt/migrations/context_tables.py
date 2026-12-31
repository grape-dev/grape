from __future__ import annotations


MIGRATION = {
    "version": "202612270008",
    "name": "issue-aci-context-tables",
    "kind": "safe",
    "domains": ("mgmt",),
}
TABLES = (
    "t_context_scope", "t_context_version", "t_context_manifest_artifact", "t_context_content",
    "t_context_search_term", "t_context_search_doc",
    "t_context_manifest_claim", "t_context_manifest_citation", "t_context_manifest_edge",
    "t_context_idem",
    "t_context_approval", "t_context_redaction", "t_context_audit", "t_context_access",
    "t_context_staged", "t_context_source_hash", "t_context_job", "t_context_delivery",
)


def ensure_context_tables() -> None:
    from src.domains.mgmt.schema_ddl import _CONTEXT_DDL, _CONTEXT_INDEXES
    from src.kernel.config import log
    from src.kernel.owner_db import db_pair

    db, lock = db_pair("mgmt")
    with lock:
        c = db.cursor()
        for ddl in _CONTEXT_DDL:
            c.execute(ddl)
        for ddl in _CONTEXT_INDEXES:
            c.execute(ddl)
        db.commit()
    log.info("202612270008: ensured context tables (CREATE TABLE IF NOT EXISTS)")


def verify_context_tables() -> None:
    from src.kernel.config import log
    from src.kernel.ddl_safety import table_columns
    from src.kernel.owner_db import db_pair

    db, lock = db_pair("mgmt")
    with lock:
        c = db.cursor()
        missing = [name for name in TABLES if not table_columns(c, name)]
    if missing:
        raise RuntimeError(
            f"202612270008 post_check 未收敛：缺表 {missing}（不盖章，下次启动重试）")
    log.info("202612270008 post_check 通过：18 张 context 表在位")