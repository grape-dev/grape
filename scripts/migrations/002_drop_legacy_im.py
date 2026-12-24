from __future__ import annotations

import importlib.util
import os
import sqlite3
import sys

_MIGRATION_DIR = os.path.dirname(os.path.abspath(__file__))
_REPO_ROOT = os.path.dirname(os.path.dirname(_MIGRATION_DIR))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)
_MIG_001_PATH = os.path.join(_MIGRATION_DIR, "001_channel_tables.py")

LEGACY_COLUMNS = ("im_app_id", "im_app_secret", "im_provider")
LEGACY_TABLES = ("chat_agent_session", "devops_agent_session")
DROP_TABLE = "global_im_bot_config"


def _load_001():
    spec = importlib.util.spec_from_file_location("migrations_001", _MIG_001_PATH)
    module = importlib.util.module_from_spec(spec)
    sys.modules.setdefault("migrations_001", module)
    spec.loader.exec_module(module)
    return module


def _columns(conn, table: str) -> list:
    try:
        return [r[1] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()]
    except Exception:
        return []


def _table_exists(conn, table: str) -> bool:
    try:
        row = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name=?", (table,)
        ).fetchone()
        return bool(row)
    except Exception:
        return False


def plan(conn) -> dict:
    pending_cols = {}
    for table in LEGACY_TABLES:
        cols = _columns(conn, table)
        pending_cols[table] = [c for c in LEGACY_COLUMNS if c in cols]
    return {
        "legacy_columns": pending_cols,
        "legacy_table": _table_exists(conn, DROP_TABLE),
        "needs_backfill": any(pending_cols.values()),
        "nothing_to_do": not any(pending_cols.values()) and not _table_exists(conn, DROP_TABLE),
    }


def _legacy_rows(conn) -> dict:
    out = {}
    for table in LEGACY_TABLES:
        cols = [c for c in LEGACY_COLUMNS if c in _columns(conn, table)]
        if not cols:
            out[table] = 0
            continue
        where = " OR ".join(f"COALESCE({c},'')<>''" for c in cols)
        try:
            out[table] = conn.execute(f"SELECT COUNT(*) FROM {table} WHERE {where}").fetchone()[0]
        except Exception:
            out[table] = 0
    return out


def _installations_count(conn) -> dict:
    try:
        active = conn.execute(
            "SELECT COUNT(*) FROM grape_t_channel_installation WHERE status='active'"
        ).fetchone()[0]
        total = conn.execute("SELECT COUNT(*) FROM grape_t_channel_installation").fetchone()[0]
        return {"active": int(active), "total": int(total)}
    except Exception:
        return {"active": 0, "total": 0}


def run(conn, dry_run: bool = False) -> dict:
    state = plan(conn)
    report = {"before": state, "backfill": None, "dropped_columns": [], "dropped_table": False,
              "after": None, "dry_run": dry_run}

    if state["nothing_to_do"]:
        report["after"] = plan(conn)
        report["note"] = "legacy 列/表已不存在，无需操作（幂等重跑）"
        return report

    if dry_run:
        report["legacy_rows"] = _legacy_rows(conn) if state["needs_backfill"] else {}
        report["installations"] = _installations_count(conn)
        report["after"] = state
        return report

    if state["needs_backfill"]:
        migrations = _load_001()
        migrations.ensure_channel_tables(conn)
        stats = migrations.backfill_installations(conn)
        conn.commit()
        report["backfill"] = {"user": stats.get("user", 0), "repo": stats.get("repo", 0)}
        report["legacy_rows"] = _legacy_rows(conn)
        report["installations"] = _installations_count(conn)
        if report["installations"]["active"] == 0:
            raise RuntimeError(
                "回填后 grape_t_channel_installation 仍无 active 安装，拒绝 DROP（先查 legacy 凭证是否为空）"
            )

    for table, cols in state["legacy_columns"].items():
        for col in cols:
            try:
                conn.execute(f"ALTER TABLE {table} DROP COLUMN {col}")
                conn.commit()
                report["dropped_columns"].append(f"{table}.{col}")
            except Exception as e:
                report.setdefault("drop_errors", []).append(f"{table}.{col}: {e}")

    if state["legacy_table"]:
        try:
            conn.execute(f"DROP TABLE IF EXISTS {DROP_TABLE}")
            conn.commit()
            report["dropped_table"] = True
        except Exception as e:
            report.setdefault("drop_errors", []).append(f"{DROP_TABLE}: {e}")

    report["after"] = plan(conn)
    return report


if __name__ == "__main__":
    from src.kernel.session_manager import db, db_lock

    _dry = "--dry-run" in sys.argv
    with db_lock:
        result = run(db, dry_run=_dry)
    print("=" * 60)
    print(f"A2 Phase B legacy IM drop {'(DRY-RUN)' if _dry else ''}")
    print("  before :", result["before"])
    if result.get("backfill") is not None:
        print("  backfill:", result["backfill"], "| legacy rows:", result.get("legacy_rows"),
              "| installations:", result.get("installations"))
    print("  dropped cols:", result["dropped_columns"])
    print("  dropped table:", result["dropped_table"])
    print("  after  :", result["after"])
    if result.get("drop_errors"):
        print("  errors :", result["drop_errors"])
    print("=" * 60)
    sys.exit(0 if not result.get("drop_errors") else 1)
