from __future__ import annotations

import logging
import os
import sys

_log = logging.getLogger(__name__)

_MIGRATION_DIR = os.path.dirname(os.path.abspath(__file__))
_REPO_ROOT = os.path.dirname(os.path.dirname(_MIGRATION_DIR))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

_DDL = """
CREATE TABLE IF NOT EXISTS gsb_provider_route (
    route_key  TEXT PRIMARY KEY,
    mode       TEXT NOT NULL,
    timeout_ms INTEGER DEFAULT 1000,
    version    INTEGER DEFAULT 1,
    updated_at REAL DEFAULT 0,
    updated_by TEXT DEFAULT ''
)
"""


def main() -> int:
    import argparse

    parser = argparse.ArgumentParser(description="gsb_provider_route table migration")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--db", default=os.environ.get("DEVOPS_DB_PATH", ""))
    args = parser.parse_args()

    if args.db:
        os.environ["DEVOPS_DB_PATH"] = args.db
    from src.kernel import session_manager
    from src.kernel.gsb import route_config

    if args.dry_run:
        print("[006] dry-run: would CREATE TABLE IF NOT EXISTS gsb_provider_route "
              f"-> {os.environ.get('DEVOPS_DB_PATH', '<session default>')}")
        return 0

    route_config.ensure_table()
    rows = route_config.list_routes()
    print(f"[006] gsb_provider_route ready (existing rows: {len(rows)})")
    return 0


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    raise SystemExit(main())
