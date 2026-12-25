"""Sandbox template governance, probe scheduling, and scan reconciliation primitives.

Extracted from mgmt public facade so template probe/tombstone/suppression lifecycle
stays in one focused module while callers keep importing the existing public names.
"""
from __future__ import annotations

from datetime import datetime, timezone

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


def enqueue_sandbox_template_probe_job(cursor, provider_id: str, template_db_id,
                                       template_ref: str, created_by: str, now: str,
                                       *, skip_terminal_failed: bool = False) -> dict:
    """在既有写事务内入队一条 probe job，统一 active/失败终态/并发门/去重口径。

    返回 ``{"job_id", "inserted", "status"}``；``status`` 为
    queued/reused/skipped_failed/conflict。并发门满时原样抛出 429。
    """
    from src.domains.mgmt.admin import global_workers_probe as _gp
    from src.kernel.sandbox_uid import new_row_uid

    if skip_terminal_failed:
        cursor.execute(
            "SELECT status FROM grape_t_sandbox_worker_jobs "
            "WHERE provider_id=? AND template_db_id=? AND job_type='probe' "
            "ORDER BY created_at DESC, id DESC LIMIT 1", (provider_id, template_db_id))
        _latest = cursor.fetchone()
        if _latest and str(_latest[0] or "").lower() in ("dead_letter", "failed"):
            return {"job_id": "", "inserted": 0, "status": "skipped_failed"}
    active = _gp._probe_active_job_id(cursor, provider_id, template_db_id)
    if active:
        return {"job_id": active, "inserted": 0, "status": "reused"}
    _gp._probe_concurrency_guard(cursor, provider_id)
    job_id = new_row_uid()
    inserted = _gp._insert_probe_job_if_absent(
        cursor, job_id, provider_id, template_db_id, template_ref,
        str(created_by or "")[:64], now, "worker")
    if int(inserted or 0) > 0:
        return {"job_id": job_id, "inserted": 1, "status": "queued"}
    active = _gp._probe_active_job_id(cursor, provider_id, template_db_id)
    if active:
        return {"job_id": active, "inserted": 0, "status": "reused"}
    return {"job_id": "", "inserted": 0, "status": "conflict"}


def schedule_sandbox_template_probe_jobs(provider_id: str, *, scope: str | None = None,
                                         created_by: str = "template-probe-scheduler") -> dict:
    """服务端自动排程 Probe job：pending/stale/failed 的已发布启用模板。

    只对 user/repo scope 生效（global 管理台既有流程不变）。复用 worker job
    体系的容量门、并发门、去重与失败次数上限：最近一次 probe job 已终态失败/
    死信的模板不再自动重排，由用户面 Probe 入口显式触发。
    """
    from fastapi import HTTPException
    from src.domains.mgmt.admin import global_workers_probe as _gp

    pid = str(provider_id or "").strip()
    if not pid:
        return {"scheduled": 0, "job_ids": [], "skipped": "no_provider"}
    _scope = str(scope or sandbox_provider_scope(pid)).strip().lower()
    if _scope not in ("user", "repo"):
        return {"scheduled": 0, "job_ids": [], "skipped": "scope"}
    with db_registry.cursor_for("mgmt") as c:
        c.execute("SELECT enabled FROM grape_t_sandbox_provider_config WHERE id=?", (pid,))
        prow = c.fetchone()
        if not prow:
            return {"scheduled": 0, "job_ids": [], "skipped": "provider_missing"}
        if not int(prow[0] or 0):
            return {"scheduled": 0, "job_ids": [], "skipped": "provider_disabled"}
        c.execute(
            "SELECT t.id, t.template_id FROM grape_t_sandbox_templates t "
            "WHERE t.provider_id=? AND COALESCE(t.review_status,'')='published' "
            "AND COALESCE(t.enabled,0)=1 AND COALESCE(t.source_status,'')='ready' "
            "AND COALESCE(t.probe_status,'pending') IN ('pending','stale','failed') "
            "AND COALESCE(t.template_id,'')<>'' ORDER BY t.id", (pid,))
        candidates = [(str(r[0] or ""), str(r[1] or "")) for r in (c.fetchall() or [])
                      if str(r[0] or "") and str(r[1] or "")]
    if not candidates:
        return {"scheduled": 0, "job_ids": [], "skipped": "no_candidates"}
    try:
        _gp._probe_capacity_admission(pid)
    except HTTPException as _cap_err:
        log.info(f"template probe auto schedule skipped provider={pid}: {_cap_err}")
        return {"scheduled": 0, "job_ids": [], "skipped": "capacity"}
    except DB_ERRORS as _cap_err:
        log.warning(f"template probe auto schedule capacity read failed provider={pid}: {_cap_err}")
        return {"scheduled": 0, "job_ids": [], "skipped": "capacity"}
    scheduled: list[str] = []
    with db_registry.cursor_for("mgmt", write=True) as c:
        for tpl_db_id, tpl_ref in candidates:
            try:
                res = enqueue_sandbox_template_probe_job(
                    c, pid, tpl_db_id, tpl_ref,
                    str(created_by or "template-probe-scheduler")[:64],
                    datetime.now(timezone.utc).isoformat(), skip_terminal_failed=True)
            except HTTPException as _e:
                log.info(f"template probe auto schedule stopped provider={pid}: {_e}")
                break
            except DB_ERRORS as _e:
                log.warning(f"template probe auto schedule stopped provider={pid}: {_e}")
                break
            if res["status"] == "queued":
                scheduled.append(res["job_id"])
            elif res["status"] in ("reused", "skipped_failed"):
                continue
            else:
                break
    if scheduled:
        log.info(f"template probe auto scheduled provider={pid} jobs={len(scheduled)}")
    return {"scheduled": len(scheduled), "job_ids": scheduled, "skipped": ""}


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
