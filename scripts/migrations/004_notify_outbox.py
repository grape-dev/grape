from __future__ import annotations

import logging
import os
import sys

_log = logging.getLogger(__name__)

_MIGRATION_DIR = os.path.dirname(os.path.abspath(__file__))
_REPO_ROOT = os.path.dirname(os.path.dirname(_MIGRATION_DIR))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

_MIG_001_PATH = os.path.join(_MIGRATION_DIR, "001_channel_tables.py")

OUTBOX_COLUMNS: tuple = (
    ("payload", "TEXT NOT NULL DEFAULT '{}'"),
    ("status", "VARCHAR(32) NOT NULL DEFAULT 'pending' "
     "CHECK (status IN ('pending','sending','sent','failed','expired'))"),
    ("attempt_count", "INTEGER NOT NULL DEFAULT 0"),
    ("next_retry_at", "VARCHAR(32) NOT NULL DEFAULT ''"),
    ("expires_at", "VARCHAR(32) NOT NULL DEFAULT ''"),
    ("last_error", "TEXT NOT NULL DEFAULT ''"),
    ("updated_at", "TEXT NOT NULL DEFAULT (datetime('now'))"),
)

_TABLE = "grape_t_channel_outbound_card"
_OUTBOX_STATUS_IDX = "idx_outbound_card_status_retry"


def _ensure_status_index(conn) -> None:
    from src.kernel.ddl_idempotent import ensure_index
    try:
        ensure_index(conn, _TABLE, _OUTBOX_STATUS_IDX, "status, next_retry_at")
        conn.commit()
    except Exception as e:
        _log.warning("[004] ensure status index failed: %s", e)


def _load_001():
    import importlib.util
    spec = importlib.util.spec_from_file_location("migrations_001", _MIG_001_PATH)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load migration module: {_MIG_001_PATH}")
    module = importlib.util.module_from_spec(spec)
    sys.modules.setdefault("migrations_001", module)
    spec.loader.exec_module(module)
    return module


def ensure_notify_outbox_columns(conn) -> list:
    from src.kernel.ddl_safety import is_duplicate_column_error, table_columns
    _load_001().ensure_channel_tables(conn)
    existing = table_columns(conn, _TABLE)
    added: list = []
    for name, ddl in OUTBOX_COLUMNS:
        if name in existing:
            continue
        try:
            conn.execute(f"ALTER TABLE {_TABLE} ADD COLUMN {name} {ddl}")
        except Exception as e:
            if is_duplicate_column_error(e):
                continue
            _log.warning("[004] add column %s with full DDL failed (%s); "
                         "retrying as bare TEXT", name, e)
            try:
                conn.execute(f"ALTER TABLE {_TABLE} ADD COLUMN {name} TEXT")
            except Exception as e2:
                if is_duplicate_column_error(e2):
                    continue
                raise
        added.append(name)
    _ensure_status_index(conn)
    conn.commit()
    return added


def main() -> int:
    import argparse
    ap = argparse.ArgumentParser(description="add notify outbox columns (idempotent)")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    from src.domains.runtime.im.engine_wiring import _connect, default_db_path, _is_mysql_backend
    backend = "mysql" if _is_mysql_backend() else "sqlite"
    from src.kernel.ddl_safety import table_columns
    conn = _connect(default_db_path())
    cols_before = table_columns(conn, _TABLE)
    missing = [c for c, _ in OUTBOX_COLUMNS if c not in cols_before]
    if args.dry_run:
        print(f"backend={backend} dry_run=True table={_TABLE}")
        for c in missing:
            print(f"  would_add {c}")
        print("done (no changes applied)")
        conn.close()
        return 0
    added = ensure_notify_outbox_columns(conn)
    conn.close()
    print(f"backend={backend} table={_TABLE} added={added or 'nothing (idempotent)'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
