"""Sandbox template binding lifecycle helpers (bind, manual bind, unbind)."""
from __future__ import annotations

from src.kernel import db_registry

from .governance import (
    _exec_ignore,
    _suppression_clear_with,
    _suppression_query_with,
)


def _binding_suppressed_with(c, provider_id: str, engine_type: str, template_db_id) -> bool:
    return _suppression_query_with(c, provider_id, engine_type, template_db_id)


def _upsert_sandbox_binding_with(c, provider_id: str, engine_type: str, template_db_id,
                                 now_iso: str, engine_version: str = "",
                                 new_row_id: str = "") -> str:
    if _binding_suppressed_with(c, provider_id, engine_type, template_db_id):
        return "suppressed"
    c.execute("SELECT id, status FROM grape_t_engine_template_binding "
              "WHERE provider_id=? AND engine_type=? AND template_id=?",
              (provider_id, engine_type, template_db_id))
    row = c.fetchone()
    if row:
        if str(row[1] or "").lower() == "manual":
            return "manual"
        c.execute("UPDATE grape_t_engine_template_binding SET status='detected', "
                  "engine_version=?, updated_at=? WHERE id=?",
                  (engine_version, now_iso, row[0]))
        return "updated"
    from src.kernel.sandbox_uid import new_row_uid as _nru
    c.execute("INSERT INTO grape_t_engine_template_binding (id, provider_id, engine_type, template_id, "
              "status, engine_version, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?)",
              (new_row_id or _nru(), provider_id, engine_type, template_db_id, "detected",
               engine_version, now_iso, now_iso))
    return "inserted"


def upsert_sandbox_template_binding(provider_id: str, engine_type: str, template_db_id,
                                    engine_version: str, now_iso: str, new_row_id: str = "",
                                    cursor=None) -> str:
    """按 (provider, engine, template) 三元组 upsert binding，返回 updated/inserted/manual/suppressed。"""
    if cursor is not None:
        return _upsert_sandbox_binding_with(
            cursor, provider_id, engine_type, template_db_id, now_iso,
            engine_version, new_row_id)
    with db_registry.cursor_for("mgmt", write=True) as c:
        return _upsert_sandbox_binding_with(
            c, provider_id, engine_type, template_db_id, now_iso,
            engine_version, new_row_id)


def _bind_manual_sandbox_template_binding_with(c, provider_id: str, engine_type: str,
                                               template_db_id, now_iso: str,
                                               clear_suppression: bool) -> str:
    if clear_suppression:
        _suppression_clear_with(c, provider_id, engine_type, template_db_id)
    c.execute("SELECT id FROM grape_t_engine_template_binding "
              "WHERE provider_id=? AND engine_type=? AND template_id=?",
              (provider_id, engine_type, template_db_id))
    row = c.fetchone()
    if row:
        c.execute("UPDATE grape_t_engine_template_binding SET status='manual', "
                  "updated_at=? WHERE id=?", (now_iso, row[0]))
        return "updated"
    from src.kernel.sandbox_uid import new_row_uid as _nru
    c.execute("INSERT INTO grape_t_engine_template_binding (id, provider_id, engine_type, template_id, "
              "status, created_at, updated_at) VALUES (?,?,?,?,?,?,?)",
              (_nru(), provider_id, engine_type, template_db_id, "manual", now_iso, now_iso))
    return "inserted"


def bind_manual_sandbox_template_binding(provider_id: str, engine_type: str, template_db_id,
                                         now_iso: str, *, clear_suppression: bool = True,
                                         cursor=None) -> str:
    if cursor is not None:
        return _bind_manual_sandbox_template_binding_with(
            cursor, provider_id, engine_type, template_db_id, now_iso, clear_suppression)
    with db_registry.cursor_for("mgmt", write=True) as c:
        return _bind_manual_sandbox_template_binding_with(
            c, provider_id, engine_type, template_db_id, now_iso, clear_suppression)


def _unbind_sandbox_template_binding_with(c, provider_id: str, engine_type: str,
                                          template_db_id, now_iso: str,
                                          created_by: str) -> int:
    from src.kernel.sandbox_uid import new_row_uid as _nru
    c.execute("DELETE FROM grape_t_engine_template_binding "
              "WHERE provider_id=? AND engine_type=? AND template_id=?",
              (provider_id, engine_type, template_db_id))
    removed = int(c.rowcount or 0)
    _exec_ignore(
        c, "grape_t_engine_template_binding_suppressions",
        "id, provider_id, engine_type, template_id, created_at, created_by",
        (_nru(), provider_id, engine_type, template_db_id, now_iso,
         str(created_by or "")[:64]))
    return removed


def unbind_sandbox_template_binding(provider_id: str, engine_type: str, template_db_id,
                                    now_iso: str, *, created_by: str = "",
                                    cursor=None) -> int:
    if cursor is not None:
        return _unbind_sandbox_template_binding_with(
            cursor, provider_id, engine_type, template_db_id, now_iso, created_by)
    with db_registry.cursor_for("mgmt", write=True) as c:
        return _unbind_sandbox_template_binding_with(
            c, provider_id, engine_type, template_db_id, now_iso, created_by)
