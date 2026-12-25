"""Reconcile sandbox provider scan results into template rows."""
from __future__ import annotations

from datetime import datetime, timezone

from src.kernel import db_registry
from src.kernel.config import log
from src.kernel.db_errors import DB_ERRORS

from .governance import (
    _ignore_verb,
    sandbox_provider_scope,
    sandbox_template_tombstone_ids,
    sandbox_template_visibility_for_scope,
)
from .probe_jobs import schedule_sandbox_template_probe_jobs


def reconcile_sandbox_scan_result(provider_id: str, live_templates, *,
                                  actor: str = "", now: str = "",
                                  truncated: bool = False) -> dict:
    """把 Worker scan 快照应用到模板台账（纯 DB 写，不触平台 API）。

    scan 只刷新源状态与新增登记，不改治理态（review_status/enabled/probe_status）。
    新增模板按凭据 scope 走 ``template_policy_for_scope``：user/repo 直接
    published/enabled=1，global 保持 draft/enabled=0；已删除墓碑命中的模板不再登记。
    ``truncated=True`` 时未出现在快照中的模板不做 missing 判定。
    返回 {scanned, valid, added, updated, disabled, truncated}，供 scan job 与 API 回填。
    """
    from datetime import datetime, timezone

    from src.domains.mgmt.public import template_policy_for_scope
    from src.kernel.sandbox_uid import new_row_uid

    _now = now or datetime.now(timezone.utc).isoformat()
    _actor = actor or "worker-scan"
    scanned = [t for t in (live_templates or []) if isinstance(t, dict)]
    valid = [t for t in scanned if t.get("template_id")
             and str(t.get("status", "")).lower() in ("ready", "ok")]
    if not valid:
        return {"scanned": len(scanned), "valid": 0, "added": 0,
                "updated": 0, "disabled": 0, "skipped": "empty scan",
                "truncated": bool(truncated)}
    _live = {}
    for t in valid:
        _tid = str(t.get("template_id") or "")
        if _tid:
            _live[_tid] = t
    _status_map = {str(t.get("template_id") or ""): str(t.get("status") or "").lower()
                   for t in scanned}
    _scope = sandbox_provider_scope(provider_id)
    _policy = template_policy_for_scope(_scope)
    _visibility = sandbox_template_visibility_for_scope(_scope)
    _tombstones = sandbox_template_tombstone_ids(provider_id)
    added = updated = disabled = 0
    added_ids: list[str] = []
    existing_ids: list[str] = []
    _alias_map = {str(t.get("template_id") or ""): str(t.get("alias") or t.get("name") or "")
                  for t in valid}
    _name_map = {str(t.get("template_id") or ""): str(t.get("name") or t.get("alias") or "")
                 for t in valid}
    with db_registry.cursor_for("mgmt", write=True) as c:
        c.execute("SELECT id, template_id, description, missing_since, name "
                  "FROM grape_t_sandbox_templates WHERE provider_id=?", (provider_id,))
        _existing = list(c.fetchall() or [])
        for _row_id, _tid, _desc, _missing, _row_name in _existing:
            _tid = str(_tid)
            _desc = str(_desc or "")
            _name_map[_tid] = str(_row_name or _alias_map.get(_tid) or "")
            if _tid not in _live:
                if truncated:
                    continue
                _source_status = _status_map.get(_tid) or ""
                if _source_status and _source_status not in ("failed", "missing", "deleted"):
                    c.execute(
                        "UPDATE grape_t_sandbox_templates SET source_status=?, "
                        "source_checked_at=?, missing_since='', updated_at=?, updated_by=? "
                        "WHERE id=?",
                        (_source_status, _now, _now, _actor, _row_id))
                    continue
                _src = "failed" if _source_status == "failed" else "missing"
                c.execute(
                    "UPDATE grape_t_sandbox_templates SET source_status=?, "
                    "source_checked_at=?, "
                    "missing_since=CASE WHEN missing_since='' THEN ? ELSE missing_since END, "
                    "updated_at=?, updated_by=? WHERE id=?",
                    (_src, _now, _now, _now, _actor, _row_id))
                continue
            _new_desc = str(_live[_tid].get("description") or "")
            c.execute(
                "UPDATE grape_t_sandbox_templates SET source_status='ready', last_seen_at=?, "
                "source_checked_at=?, missing_since='', "
                "description=CASE WHEN ?!='' THEN ? ELSE description END, "
                "updated_at=? WHERE id=?",
                (_now, _now, _new_desc, _new_desc, _now, _row_id))
            updated += 1
            existing_ids.append(_tid)
        _existing_ids = {str(_r[1]) for _r in _existing}
        for t in valid:
            tid = str(t["template_id"])
            if tid in _existing_ids or tid in _tombstones:
                continue
            c.execute(
                f"{_ignore_verb()} INTO grape_t_sandbox_templates "
                "(id, name, provider_id, template_id, alias, description, preinstalled, "
                "disk_size_mb, enabled, source, review_status, visibility, template_uid, "
                "source_status, last_seen_at, source_checked_at, created_at, updated_at, created_by) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (new_row_uid(), t.get("name") or t.get("alias") or tid, provider_id, tid, "",
                 t.get("description", ""), "{}", 0, int(_policy.initial_enabled or 0),
                 "worker-scan", _policy.initial_review_status, _visibility,
                 new_row_uid(), "ready", _now, _now, _now, _now, _actor))
            if int(c.rowcount or 0):
                added += int(c.rowcount or 0)
                added_ids.append(tid)
                _existing_ids.add(tid)
    if _scope in ("user", "repo"):
        from fastapi import HTTPException as _HTTPException

        try:
            schedule_sandbox_template_probe_jobs(provider_id, scope=_scope)
        except (_HTTPException, *DB_ERRORS) as _se:
            log.warning(f"sandbox scan probe schedule failed provider={provider_id}: {_se}")

    def _brief(ids):
        return [{"template_id": i, "name": _name_map.get(i, ""),
                 "alias": _alias_map.get(i, "")} for i in ids]

    return {"scanned": len(scanned), "valid": len(valid), "added": added,
            "updated": updated, "disabled": disabled, "truncated": bool(truncated),
            "added_templates": _brief(added_ids),
            "existing_templates": _brief(existing_ids)}
