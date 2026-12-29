"""Sandbox template governance primitives: scope, tombstones and binding suppression."""
from __future__ import annotations

from src.kernel import db_registry
from src.kernel.config import log
from src.kernel.db_errors import DB_ERRORS


def sandbox_provider_scope(provider_id: str, cursor=None) -> str:
    from src.domains.mgmt.provider_credential_ref import resolve_provider_credential_id
    from src.domains.contracts.runtime_credentials_contract import credential_scope_owner

    cid = resolve_provider_credential_id(str(provider_id or ""), cursor=cursor)
    if not cid:
        return "global"
    try:
        info = credential_scope_owner(int(cid))
    except DB_ERRORS as _e:
        log.warning(f"sandbox provider scope lookup failed provider={provider_id}: {_e}")
        return "global"
    return str((info or ("",))[0] or "").strip().lower() or "global"


def sandbox_template_visibility_for_scope(scope: str) -> str:
    s = str(scope or "").strip().lower()
    return s if s in ("user", "repo") else "global"


def sandbox_template_tombstoned(provider_id: str, template_id: str) -> bool:
    with db_registry.cursor_for("mgmt") as c:
        c.execute("SELECT 1 FROM grape_t_sandbox_template_tombstones "
                  "WHERE provider_id=? AND template_id=? LIMIT 1",
                  (str(provider_id or ""), str(template_id or "")))
        return bool(c.fetchone())


def sandbox_template_tombstone_ids(provider_id: str) -> set[str]:
    with db_registry.cursor_for("mgmt") as c:
        c.execute("SELECT template_id FROM grape_t_sandbox_template_tombstones "
                  "WHERE provider_id=?", (str(provider_id or ""),))
        return {str(r[0]) for r in (c.fetchall() or []) if str(r[0] or "")}


def _exec_ignore(c, table: str, cols: str, args) -> int:
    ph = ",".join("?" * len(args))
    c.execute(f"{_ignore_verb()} INTO {table} ({cols}) VALUES ({ph})", args)
    return int(c.rowcount or 0)


def record_sandbox_template_tombstone(provider_id: str, template_id: str, *,
                                      created_by: str = "", now: str = "",
                                      cursor=None) -> int:
    from datetime import datetime, timezone
    from src.kernel.sandbox_uid import new_row_uid

    _now = now or datetime.now(timezone.utc).isoformat()
    _pid, _tid = str(provider_id or ""), str(template_id or "")
    if not _pid or not _tid:
        return 0
    _args = (new_row_uid(), _pid, _tid, _now, str(created_by or "")[:64])
    if cursor is not None:
        return _exec_ignore(
            cursor, "grape_t_sandbox_template_tombstones",
            "id, provider_id, template_id, created_at, created_by", _args)
    with db_registry.cursor_for("mgmt", write=True) as c:
        return _exec_ignore(
            c, "grape_t_sandbox_template_tombstones",
            "id, provider_id, template_id, created_at, created_by", _args)


def _ignore_verb() -> str:
    from src.kernel.mysql_compat import get_db_backend
    return "INSERT IGNORE" if get_db_backend() == "mysql" else "INSERT OR IGNORE"


def clear_sandbox_template_tombstone(provider_id: str, template_id: str, *,
                                     cursor=None) -> int:
    _sql = ("DELETE FROM grape_t_sandbox_template_tombstones "
            "WHERE provider_id=? AND template_id=?")
    _args = (str(provider_id or ""), str(template_id or ""))
    if cursor is not None:
        cursor.execute(_sql, _args)
        return int(cursor.rowcount or 0)
    with db_registry.cursor_for("mgmt", write=True) as c:
        c.execute(_sql, _args)
        return int(c.rowcount or 0)


def _suppression_query_with(c, provider_id: str, engine_type: str, template_db_id) -> bool:
    c.execute("SELECT 1 FROM grape_t_engine_template_binding_suppressions "
              "WHERE provider_id=? AND engine_type=? AND template_id=? LIMIT 1",
              (str(provider_id or ""), str(engine_type or ""), str(template_db_id or "")))
    return bool(c.fetchone())


def _suppression_clear_with(c, provider_id: str, engine_type: str, template_db_id) -> int:
    c.execute("DELETE FROM grape_t_engine_template_binding_suppressions "
              "WHERE provider_id=? AND engine_type=? AND template_id=?",
              (str(provider_id or ""), str(engine_type or ""), str(template_db_id or "")))
    return int(c.rowcount or 0)


def sandbox_binding_suppressed(provider_id: str, engine_type: str,
                               template_db_id) -> bool:
    with db_registry.cursor_for("mgmt") as c:
        return _suppression_query_with(c, provider_id, engine_type, template_db_id)


def record_sandbox_binding_suppression(provider_id: str, engine_type: str,
                                       template_db_id, *, created_by: str = "",
                                       now: str = "", cursor=None) -> int:
    from datetime import datetime, timezone
    from src.kernel.sandbox_uid import new_row_uid

    _now = now or datetime.now(timezone.utc).isoformat()
    _args = (new_row_uid(), str(provider_id or ""), str(engine_type or ""),
             str(template_db_id or ""), _now, str(created_by or "")[:64])
    if cursor is not None:
        return _exec_ignore(
            cursor, "grape_t_engine_template_binding_suppressions",
            "id, provider_id, engine_type, template_id, created_at, created_by", _args)
    with db_registry.cursor_for("mgmt", write=True) as c:
        return _exec_ignore(
            c, "grape_t_engine_template_binding_suppressions",
            "id, provider_id, engine_type, template_id, created_at, created_by", _args)


def clear_sandbox_binding_suppression(provider_id: str, engine_type: str,
                                      template_db_id, *, cursor=None) -> int:
    if cursor is not None:
        return _suppression_clear_with(cursor, provider_id, engine_type, template_db_id)
    with db_registry.cursor_for("mgmt", write=True) as c:
        return _suppression_clear_with(c, provider_id, engine_type, template_db_id)
