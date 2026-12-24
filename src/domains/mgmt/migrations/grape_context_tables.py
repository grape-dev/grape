"""grape-context target and scheduling queue tables (mgmt owner)."""
from __future__ import annotations

TABLES = {
    "grape_t_grape_context_target": (
        "id", "target_key", "enabled", "sources_json", "base_branch", "publish_state",
        "publish_attempts", "publish_next_retry_at", "last_error",
        "aggregate_state_json", "evolution_fingerprint", "created_at", "updated_at",
    ),
    "grape_t_grape_context_unit": (
        "id", "target_key", "kind", "unit_key", "state", "force_flag",
        "source_ref_json", "source_hash", "attempts", "next_retry_at",
        "generated_json", "files_json", "aggregate_delta_json", "last_error",
        "created_at", "updated_at",
    ),
    "grape_t_grape_context_webhook": (
        "id", "repo_key", "provider", "event_header", "delivery_id",
        "payload_json", "state", "attempts", "next_retry_at", "last_error",
        "created_at", "updated_at",
    ),
}


def ensure_grape_context_tables() -> None:
    from src.domains.mgmt.schema_ddl import (
        _GRAPE_CONTEXT_TARGET_DDL,
        _GRAPE_CONTEXT_UNIT_DDL,
        _GRAPE_CONTEXT_WEBHOOK_DDL,
    )
    from src.kernel.config import log
    from src.kernel.owner_db import db_pair

    indexes = (
        "CREATE INDEX IF NOT EXISTS idx_gc_unit_due "
        "ON grape_t_grape_context_unit (target_key, state, next_retry_at, updated_at)",
        "CREATE INDEX IF NOT EXISTS idx_gc_unit_due_global "
        "ON grape_t_grape_context_unit (state, next_retry_at, updated_at)",
        "CREATE INDEX IF NOT EXISTS idx_gc_unit_ready "
        "ON grape_t_grape_context_unit (target_key, state, updated_at)",
        "CREATE INDEX IF NOT EXISTS idx_gc_webhook_due "
        "ON grape_t_grape_context_webhook (state, next_retry_at, created_at)",
    )
    db, lock = db_pair("mgmt")
    with lock:
        c = db.cursor()
        c.execute(_GRAPE_CONTEXT_TARGET_DDL)
        c.execute(_GRAPE_CONTEXT_UNIT_DDL)
        c.execute(_GRAPE_CONTEXT_WEBHOOK_DDL)
        for sql in indexes:
            c.execute(sql)
        db.commit()
    log.info("202612200002: ensured grape-context tables and indexes")


def verify_grape_context_tables() -> None:
    from src.kernel.config import log
    from src.kernel.ddl_safety import table_columns
    from src.kernel.owner_db import db_pair

    db, _lock = db_pair("mgmt")
    c = db.cursor()
    for table, required in TABLES.items():
        cols = {str(col).lower() for col in (table_columns(c, table) or [])}
        missing = set(required) - cols
        if missing:
            raise RuntimeError(
                f"202612200002 post_check: {table} missing columns {sorted(missing)}")
    log.info("202612200002 post_check passed: grape-context tables ready")
