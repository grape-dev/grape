from __future__ import annotations

import json
import logging

from src.domains.mgmt.migrations.worker_core import LEASE_COLUMNS, WORKER_JOBS

log = logging.getLogger(__name__)

TEMPLATES = "grape_t_sandbox_templates"
BINDINGS = "grape_t_engine_template_binding"

UNIQUE_INDEXES = (
    ("uq_engine_template_binding", BINDINGS,
     "CREATE UNIQUE INDEX IF NOT EXISTS uq_engine_template_binding "
     f"ON {BINDINGS}(provider_id, engine_type, template_id)"),
    ("uq_sandbox_template_provider_template", TEMPLATES,
     "CREATE UNIQUE INDEX IF NOT EXISTS uq_sandbox_template_provider_template "
     f"ON {TEMPLATES}(provider_id, template_id)"),
)

_DEDUPE_TEMPLATES = (
    f"DELETE FROM {TEMPLATES} WHERE id NOT IN ("
    f"SELECT id FROM (SELECT MAX(id) AS id FROM {TEMPLATES} "
    "GROUP BY provider_id, template_id) x)"
)

_DEDUPE_BINDINGS = (
    f"DELETE FROM {BINDINGS} WHERE id NOT IN ("
    f"SELECT id FROM (SELECT MAX(id) AS id FROM {BINDINGS} "
    "GROUP BY provider_id, engine_type, template_id) x)"
)

_DEDUPE_DANGLING_BINDINGS = (
    f"DELETE FROM {BINDINGS} WHERE template_id<>'' AND template_id NOT IN "
    f"(SELECT id FROM {TEMPLATES})"
)


def _error_code(exc) -> int:
    for arg in getattr(exc, "args", ()) or ():
        if isinstance(arg, int) and not isinstance(arg, bool):
            return arg
    return 0


def create_unique_index(c, name: str, ddl: str) -> None:
    try:
        c.execute(ddl)
        return
    except Exception as exc:
        code = _error_code(exc)
        msg = str(exc)
        low = msg.lower()
        if code == 1061 or "duplicate key name" in low:
            return
        if code == 1062 or "duplicate entry" in low or "unique constraint failed" in low:
            raise RuntimeError(
                f"202612230007 唯一索引 {name} 建失败：仍有重复键（1062 Duplicate entry），"
                f"去重未收敛，拒绝盖章。detail={msg}") from exc
        raise


def _engine_names(raw: str) -> list[str]:
    try:
        items = json.loads(raw) if raw else []
    except Exception:
        return []
    out = []
    for item in items:
        name = item.get("engine") if isinstance(item, dict) else item
        name = (name or "").strip()
        if name and name not in out:
            out.append(name)
    return out


def ensure_binding_repair(conn=None) -> None:
    from src.kernel.ddl_safety import ensure_column
    from src.kernel.session_manager import db, db_lock

    if conn is None:
        conn = db
    with db_lock:
        c = conn.cursor()
        for col, ddl in LEASE_COLUMNS:
            ensure_column(c, WORKER_JOBS, col, ddl, allow_copy=True, strict=True,
                          raise_on_guard=True)

        c.execute(f"UPDATE {BINDINGS} SET status='active' "
                  "WHERE status IS NULL OR status=''")

        c.execute(f"SELECT id, engines, probe_status FROM {TEMPLATES}")
        for row in c.fetchall():
            names = _engine_names(row[1])
            status = str(row[2] or "")
            if names:
                if status in ("", "pending"):
                    status = "ok"
            elif status == "ok":
                status = "pending"
            c.execute(f"UPDATE {TEMPLATES} SET engines=?, probe_status=? WHERE id=?",
                      (json.dumps(names, ensure_ascii=False), status, row[0]))

        c.execute(_DEDUPE_TEMPLATES)
        c.execute(_DEDUPE_DANGLING_BINDINGS)
        c.execute(_DEDUPE_BINDINGS)
        for _name, _table, ddl in UNIQUE_INDEXES:
            create_unique_index(c, _name, ddl)
        conn.commit()


def _index_names(cursor, table: str) -> set:
    from src.kernel.mysql_compat import get_db_backend

    if get_db_backend() == "mysql":
        cursor.execute(
            "SELECT DISTINCT index_name FROM information_schema.statistics "
            "WHERE table_schema=DATABASE() AND table_name=?", (table,))
        return {str(r[0]) for r in (cursor.fetchall() or [])}
    rows = cursor.execute(f"PRAGMA index_list({table})").fetchall() or []
    return {str(r[1]) for r in rows}


def verify_binding_repair(conn=None) -> None:
    from src.kernel.ddl_safety import table_columns
    from src.kernel.session_manager import db

    conn = conn if conn is not None else db
    c = conn.cursor()
    if "locked_until" not in set(table_columns(c, WORKER_JOBS)):
        raise RuntimeError(f"202612230007 post_check 未收敛：{WORKER_JOBS} 缺 locked_until")
    c.execute(f"SELECT COUNT(*) FROM {BINDINGS} WHERE status IS NULL OR status=''")
    if int((c.fetchone() or [0])[0] or 0) > 0:
        raise RuntimeError(f"202612230007 post_check 失败：{BINDINGS} 仍有空 status")
    c.execute(f"SELECT COUNT(*) FROM (SELECT provider_id, engine_type, template_id "
              f"FROM {BINDINGS} GROUP BY provider_id, engine_type, template_id "
              "HAVING COUNT(*)>1) x")
    if int((c.fetchone() or [0])[0] or 0) > 0:
        raise RuntimeError(f"202612230007 post_check 失败：{BINDINGS} 仍有重复行")
    c.execute(f"SELECT COUNT(*) FROM (SELECT provider_id, template_id "
              f"FROM {TEMPLATES} GROUP BY provider_id, template_id HAVING COUNT(*)>1) x")
    if int((c.fetchone() or [0])[0] or 0) > 0:
        raise RuntimeError(f"202612230007 post_check 失败：{TEMPLATES} 仍有重复行")
    missing = [name for name, table, _ddl in UNIQUE_INDEXES
               if name not in _index_names(c, table)]
    if missing:
        raise RuntimeError(f"202612230007 post_check 未收敛：缺唯一索引 {missing}")


MIGRATION = {
    "version": "202612230007",
    "name": "binding-repair-status-unique-lease",
    "kind": "backfill",
    "fn": ensure_binding_repair,
    "domains": ("mgmt",),
    "post_check": verify_binding_repair,
}
