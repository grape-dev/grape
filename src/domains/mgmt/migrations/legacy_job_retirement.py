from __future__ import annotations

import contextlib
import json
import os
import pathlib
import time

from src.domains.mgmt.migrations.worker_core import (
    LEGACY_CLAIM_RATE,
    LEGACY_JOB_TABLES,
    LEGACY_PROBE_EVENTS,
    WORKER_EVENTS,
    WORKER_JOBS,
    verify_legacy_job_data,
)

LEGACY_TABLES = tuple(LEGACY_JOB_TABLES) + (LEGACY_PROBE_EVENTS, LEGACY_CLAIM_RATE)


def _default_backup_dir() -> str:
    return str(pathlib.Path(__file__).resolve().parents[4] / "data" / "job-table-backup")


def _sql_literal(value) -> str:
    if value is None:
        return "NULL"
    if isinstance(value, bool):
        return "1" if value else "0"
    if isinstance(value, (int, float)):
        return repr(value)
    if isinstance(value, (bytes, bytearray)):
        return "X'" + bytes(value).hex() + "'"
    return "'" + str(value).replace("'", "''") + "'"


def _rollback_sql(c, table: str, cols: list, rows: list) -> str:
    info = c.execute(f"PRAGMA table_info({table})").fetchall() or []
    defs = []
    for row in info:
        name, decl = str(row[1]), str(row[2] or "").strip() or "TEXT"
        if int(row[5] or 0):
            decl += " PRIMARY KEY"
        elif int(row[3] or 0):
            decl += " NOT NULL"
        defs.append(f"  {name} {decl}")
    lines = [f"CREATE TABLE IF NOT EXISTS {table} (", ",\n".join(defs), ");"]
    quoted = ", ".join(str(col) for col in cols)
    for row in rows:
        values = ", ".join(_sql_literal(v) for v in row)
        lines.append(f"INSERT INTO {table} ({quoted}) VALUES ({values});")
    return "\n".join(lines) + "\n"


def _backup_table(c, table: str, backup_dir: str) -> dict:
    rows = c.execute(f"SELECT * FROM {table}").fetchall() or []
    cols = [str(d[0]) for d in (c.description or [])]
    stamp = time.strftime("%Y%m%d-%H%M%S")
    created = not os.path.isdir(backup_dir)
    os.makedirs(backup_dir, exist_ok=True)
    if created:
        with contextlib.suppress(OSError):
            os.chmod(backup_dir, 0o700)
    base = os.path.join(backup_dir, f"{table}-{stamp}")
    json_path, sql_path = base + ".json", base + ".rollback.sql"
    with open(json_path, "w", encoding="utf-8") as f:
        json.dump({"table": table, "exported_at": stamp, "columns": cols,
                   "rows": [list(r) for r in rows]}, f, ensure_ascii=False, default=str)
    with open(sql_path, "w", encoding="utf-8") as f:
        f.write(_rollback_sql(c, table, cols, [list(r) for r in rows]))
    for path in (json_path, sql_path):
        with contextlib.suppress(OSError):
            os.chmod(path, 0o600)
    return {"rows": len(rows), "json": json_path, "rollback_sql": sql_path}


def _table_exists(c, table: str) -> bool:
    from src.kernel.ddl_safety import table_exists

    return table_exists(c, table)


def _count(c, sql: str) -> int:
    c.execute(sql)
    return int((c.fetchone() or [0])[0] or 0)


def drop_legacy_job_tables(conn=None, *, backup_dir: str = "", dry_run: bool = False) -> dict:
    from src.api.db_setup import _destructive_ddl
    from src.kernel.config import log
    from src.kernel.session_manager import db, db_lock

    problems = verify_legacy_job_data(conn)
    if problems:
        raise RuntimeError("202612230008 拒绝 DROP：数据未收敛 " + "; ".join(problems))

    conn = conn if conn is not None else db
    report = {"dry_run": bool(dry_run), "tables": {}, "backups": {}, "dropped": []}
    with db_lock:
        c = conn.cursor()
        present = [t for t in LEGACY_TABLES if _table_exists(c, t)]
        report["tables"] = {t: _count(c, f"SELECT COUNT(*) FROM {t}") for t in present}
        if dry_run or not present:
            return report
        bdir = backup_dir or _default_backup_dir()
        for table in present:
            try:
                report["backups"][table] = _backup_table(c, table, bdir)
            except Exception as e:
                log.error(f"job table retirement: backup failed for {table}, refuse DROP: {e}")
                raise RuntimeError(f"backup failed for {table}: {e}") from e
            if not _destructive_ddl(c, f"DROP TABLE {table}", kind_hint="cleanup",
                                    version="202612230008"):
                raise RuntimeError(
                    f"DROP TABLE {table} 被清理门槛拦截（min_code_version 未到），下次启动重试")
            report["dropped"].append(table)
        conn.commit()
    try:
        from src.domains.mgmt.auth.audit import log_audit
        log_audit("job_table_retirement", operator_id=0, detail={
            "dropped": list(report["dropped"]),
            "tables": dict(report["tables"]),
            "backups": {k: v["rollback_sql"] for k, v in report["backups"].items()},
        })
    except Exception as e:
        log.warning(f"job table retirement audit failed: {e}")
    return report


def verify_legacy_job_tables_dropped(conn=None) -> None:
    from src.domains.mgmt.migrations.worker_core import (
        ensure_worker_core_schema,
        verify_worker_core_schema,
    )
    from src.kernel.session_manager import db

    conn = conn if conn is not None else db
    remaining = [t for t in LEGACY_TABLES if _table_exists(conn.cursor(), t)]
    if remaining:
        raise RuntimeError(f"202612230008 post_check 未收敛：旧表仍存在 {remaining}")
    ensure_worker_core_schema(conn)
    verify_worker_core_schema(conn)
    _count(conn.cursor(), f"SELECT COUNT(*) FROM {WORKER_JOBS}")
    _count(conn.cursor(), f"SELECT COUNT(*) FROM {WORKER_EVENTS}")


MIGRATION = {
    "version": "202612230008",
    "name": "legacy-job-tables-retirement",
    "kind": "cleanup",
    "fn": drop_legacy_job_tables,
    "domains": ("mgmt",),
    "post_check": verify_legacy_job_tables_dropped,
}
