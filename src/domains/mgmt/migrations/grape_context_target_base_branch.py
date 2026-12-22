"""grape-context target base_branch column (migration 202612220002, Issue #7716).

The grape-context publishing branch used to be hard-bound to the target
repository's platform default branch. Targets now carry an optional
``base_branch``; an empty value keeps falling back to the API default branch.

New installs receive the column from ``src/domains/mgmt/schema_ddl.py``;
existing databases get it here through the registered safe migration path.
Owner domain is mgmt (``configs/table_ownership.json``) and the connection
comes from ``db_pair("mgmt")``.
"""
from __future__ import annotations

TABLE = "grape_t_grape_context_target"
COLUMN = "base_branch"
# Plain TEXT matches the MySQL-safe shape: TEXT defaults are silently dropped
# there, and readers normalize NULL to "".
COLUMN_DDL = "TEXT"


def ensure_grape_context_target_base_branch() -> None:
    """Idempotently add the column; failures raise so the migration is not stamped."""
    from src.kernel.ddl_safety import ensure_column
    from src.kernel.owner_db import db_pair

    db, lock = db_pair("mgmt")
    with lock:
        c = db.cursor()
        ensure_column(c, TABLE, COLUMN, COLUMN_DDL,
                      allow_copy=True, strict=True, raise_on_guard=True)
        db.commit()


def verify_grape_context_target_base_branch() -> None:
    """post_check: table and column must exist before the version is stamped."""
    from src.kernel.ddl_safety import table_columns
    from src.kernel.owner_db import db_pair

    db, _lock = db_pair("mgmt")
    cols = {str(col).lower() for col in (table_columns(db.cursor(), TABLE) or [])}
    if not cols:
        raise RuntimeError(
            f"202612220002 post_check: {TABLE} missing (not stamped, retried next startup)")
    if COLUMN not in cols:
        raise RuntimeError(
            f"202612220002 post_check: {TABLE}.{COLUMN} missing "
            f"(not stamped, retried next startup)")