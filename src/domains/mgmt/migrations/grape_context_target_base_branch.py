from __future__ import annotations

TABLE = "grape_t_grape_context_target"
COLUMN = "base_branch"
COLUMN_DDL = "TEXT"


def ensure_grape_context_target_base_branch() -> None:
    from src.kernel.ddl_safety import ensure_column
    from src.kernel.owner_db import db_pair

    db, lock = db_pair("mgmt")
    with lock:
        c = db.cursor()
        ensure_column(c, TABLE, COLUMN, COLUMN_DDL,
                      allow_copy=True, strict=True, raise_on_guard=True)
        db.commit()


def verify_grape_context_target_base_branch() -> None:
    from src.kernel.ddl_safety import table_columns
    from src.kernel.owner_db import db_pair

    db, _lock = db_pair("mgmt")
    cols = {str(col).lower() for col in (table_columns(db.cursor(), TABLE) or [])}
    if not cols:
        raise RuntimeError(
            f"202612240001 post_check: {TABLE} missing (not stamped, retried next startup)")
    if COLUMN not in cols:
        raise RuntimeError(
            f"202612240001 post_check: {TABLE}.{COLUMN} missing "
            f"(not stamped, retried next startup)")
