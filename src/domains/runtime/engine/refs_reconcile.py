from __future__ import annotations

import json
import logging

log = logging.getLogger(__name__)

WARN_EVENT = "engine_refs_reconcile_step_failed"

_COLS_CACHE: dict = {}
_COLS_CACHE_CONN = None


def columns_exist(cursor, table: str, cols: tuple) -> bool:
    global _COLS_CACHE, _COLS_CACHE_CONN
    conn = getattr(cursor, "connection", None)
    conn_id = id(conn) if conn is not None else id(cursor)
    if _COLS_CACHE_CONN != conn_id:
        _COLS_CACHE = {}
        _COLS_CACHE_CONN = conn_id
    key = f"{table}:{','.join(cols)}"
    if key in _COLS_CACHE:
        return _COLS_CACHE[key]
    try:
        from src.kernel.ddl_safety import table_columns

        present = set(table_columns(cursor, table))
        ok = all(col in present for col in cols)
    except Exception:
        ok = False
    _COLS_CACHE[key] = ok
    return ok


def session_uid_mirror_sql(tbl: str) -> str:
    _sub = f"(SELECT ar.engine_uid FROM agent_runtimes ar WHERE ar.id={tbl}.runtime_id)"
    _keep_norm = f"COALESCE({_sub}, '')"
    return (
        f"UPDATE {tbl} SET engine_uid={_sub} "
        f"WHERE runtime_id>0 AND "
        f"COALESCE(NULLIF(engine_uid, ''), '')<>{_keep_norm}"
    )


class RuntimeRefReconciler:

    _REPORT_DEFAULTS = {
        "tasks_rebound": 0,
        "tasks_snapshot_kept": 0,
        "pool_rows_deleted": 0,
        "capability_rows_deleted": 0,
        "sessions_rebound": 0,
        "sessions_reset": 0,
        "sessions_uid_rebound": 0,
        "sessions_uid_nulled": 0,
        "chat_sessions_rebound": 0,
        "chat_sessions_reset": 0,
        "chat_sessions_uid_rebound": 0,
        "chat_sessions_uid_nulled": 0,
        "runtime_bindings_deleted": 0,
        "scene_bindings_cleaned": 0,
        "scene_bindings_remapped": 0,
        "autopilot_bindings_remapped": 0,
    }

    def __init__(self, cursor, reason: str = "", emit_warn=None, commit: bool = True):
        self.cursor = cursor
        self.reason = reason
        self._commit = commit
        self._emit_warn = emit_warn or self._default_warn
        self.report: dict = {}

    @staticmethod
    def _default_warn(payload: dict) -> None:
        log.warning(json.dumps(payload, ensure_ascii=False, sort_keys=True))

    def _warn(self, table: str, error, action: str = "skipped") -> None:
        item = {
            "event": WARN_EVENT,
            "mode": self.report.get("mode", ""),
            "reason": self.report.get("reason", ""),
            "table": table,
            "action": action,
            "error": str(error)[:300],
        }
        self.report.setdefault("errors", []).append(item)
        try:
            self._emit_warn(item)
        except Exception as exc:
            log.warning(f"{WARN_EVENT}: warn sink failed: {exc} (payload={item})")

    def reconcile(self, runtime_ids: list, keep_id: int) -> dict:
        c = self.cursor
        ids = [i for i in (runtime_ids or []) if i]
        mode = "rebind" if keep_id else "explicit_cleanup"
        self.report = {
            "mode": mode,
            "reason": self.reason or ("dedup-rebind" if keep_id else "engine-delete"),
            "runtime_ids": ids,
            "errors": [],
            **self._REPORT_DEFAULTS,
        }
        if not ids:
            return self.report
        ph = ",".join("?" for _ in ids)
        _uid_ready = columns_exist(c, "agent_runtimes", ("engine_uid",))
        drop_uids: list = []
        keep_uid = ""
        keep_name = ""
        if _uid_ready:
            try:
                drop_uids = [r[0] for r in c.execute(
                    f"SELECT engine_uid FROM agent_runtimes WHERE id IN ({ph})", ids).fetchall() if r and r[0]]
                if keep_id:
                    _kr = c.execute(
                        "SELECT engine_uid, COALESCE(display_name, name), name FROM agent_runtimes WHERE id=?",
                        (keep_id,)).fetchone()
                    if _kr and _kr[0]:
                        keep_uid = _kr[0]
                        keep_name = _kr[1] or _kr[2] or ""
            except Exception as _e:
                drop_uids = []
                self._warn("agent_runtimes", _e, action="uid-track-skipped")
        else:
            self._warn("agent_runtimes", "engine_uid column unavailable", action="uid-track-skipped")

        self._reconcile_tasks(ids, keep_id, ph, keep_uid, keep_name)
        self._reconcile_pool_and_capabilities(ids, keep_id, ph, drop_uids, keep_uid)
        self._reconcile_sessions(ids, keep_id, ph, drop_uids)
        self._reconcile_binding_table(ids, keep_id, ph)
        if keep_id:
            self._remap_scene_bindings(ids, keep_id)
            self._remap_autopilot_bindings(ids, keep_id)
        else:
            self._cleanup_scene_bindings(ids)

        log.info("Issue #646 引用%s对账报告: %s", mode,
                 json.dumps(self.report, ensure_ascii=False))
        return self.report

    def _reconcile_tasks(self, ids, keep_id, ph, keep_uid, keep_name) -> None:
        c = self.cursor
        try:
            _n = c.execute(f"SELECT COUNT(*) FROM agent_tasks WHERE runtime_id IN ({ph})", ids).fetchone()[0]
            if keep_id:
                c.execute(f"UPDATE agent_tasks SET runtime_id=? WHERE runtime_id IN ({ph})", (keep_id, *ids))
                self.report["tasks_rebound"] = _n
                if keep_uid and columns_exist(c, "agent_tasks", ("engine_uid",)):
                    c.execute(
                        "UPDATE agent_tasks SET engine_uid=?, "
                        "engine_name_snapshot=CASE WHEN engine_name_snapshot IS NULL OR engine_name_snapshot='' "
                        "THEN ? ELSE engine_name_snapshot END "
                        "WHERE runtime_id=? AND (engine_uid IS NULL OR engine_uid='')",
                        (keep_uid, keep_name, keep_id))
            else:
                self.report["tasks_snapshot_kept"] = _n
        except Exception as _e:
            self._warn("agent_tasks", _e, action="step-failed")

    def _reconcile_pool_and_capabilities(self, ids, keep_id, ph, drop_uids, keep_uid) -> None:
        c = self.cursor
        for tbl, key_col, cnt_key in (("agent_type_runtime_pool", "agent_type", "pool_rows_deleted"),
                                      ("engine_capabilities", "tag", "capability_rows_deleted")):
            try:
                _uid_col = columns_exist(c, tbl, ("engine_uid",))
                if keep_id:
                    rows = c.execute(
                        f"SELECT id, {key_col} FROM {tbl} WHERE runtime_id IN ({ph})", ids).fetchall()
                    for pid, key_val in rows:
                        keep_row = c.execute(
                            f"SELECT id FROM {tbl} WHERE runtime_id=? AND {key_col}=? LIMIT 1",
                            (keep_id, key_val)).fetchone()
                        if keep_row:
                            c.execute(f"DELETE FROM {tbl} WHERE id=?", (pid,))
                            self.report[cnt_key] += 1
                        else:
                            c.execute(f"UPDATE {tbl} SET runtime_id=? WHERE id=?", (keep_id, pid))
                    if _uid_col and drop_uids:
                        _phu = ",".join("?" for _ in drop_uids)
                        if keep_uid:
                            c.execute(f"UPDATE {tbl} SET engine_uid=? WHERE engine_uid IN ({_phu})",
                                      (keep_uid, *drop_uids))
                        else:
                            c.execute(f"UPDATE {tbl} SET engine_uid=NULL WHERE engine_uid IN ({_phu})",
                                      drop_uids)
                    if _uid_col and keep_uid:
                        c.execute(
                            f"UPDATE {tbl} SET engine_uid=? WHERE runtime_id=? "
                            f"AND (engine_uid IS NULL OR engine_uid='')",
                            (keep_uid, keep_id))
                else:
                    if _uid_col and drop_uids:
                        _phu = ",".join("?" for _ in drop_uids)
                        cond = f"runtime_id IN ({ph}) OR engine_uid IN ({_phu})"
                        params = (*ids, *drop_uids)
                    else:
                        cond = f"runtime_id IN ({ph})"
                        params = tuple(ids)
                    self.report[cnt_key] = c.execute(
                        f"SELECT COUNT(*) FROM {tbl} WHERE {cond}", params).fetchone()[0]
                    c.execute(f"DELETE FROM {tbl} WHERE {cond}", params)
            except Exception as _e:
                self._warn(tbl, _e, action="step-failed")

    def _reconcile_sessions(self, ids, keep_id, ph, drop_uids) -> None:
        c = self.cursor
        # chat_agent_session keeps engine_uid as audit trail for uid re-resolve (#4045).
        for _tbl, _prefix, _null_uid in (("devops_agent_session", "", True),
                                         ("chat_agent_session", "chat_", False)):
            try:
                _n = c.execute(
                    f"SELECT COUNT(*) FROM {_tbl} WHERE runtime_id IN ({ph})", ids).fetchone()[0]
                if keep_id:
                    c.execute(f"UPDATE {_tbl} SET runtime_id=? WHERE runtime_id IN ({ph})",
                              (keep_id, *ids))
                    self.report[_prefix + "sessions_rebound"] = _n
                else:
                    c.execute(f"UPDATE {_tbl} SET runtime_id=0 WHERE runtime_id IN ({ph})", ids)
                    self.report[_prefix + "sessions_reset"] = _n
                if columns_exist(c, _tbl, ("engine_uid",)):
                    _mirror = c.execute(session_uid_mirror_sql(_tbl)).rowcount
                    self.report[_prefix + "sessions_uid_rebound"] = _mirror
                    if not _null_uid:
                        self.report[_prefix + "sessions_uid_nulled"] = 0
                        continue
                    _cond = ("engine_uid IS NOT NULL AND (engine_uid NOT IN "
                             "(SELECT engine_uid FROM agent_runtimes WHERE engine_uid IS NOT NULL)")
                    _params: tuple = ()
                    if drop_uids:
                        _phu = ",".join("?" for _ in drop_uids)
                        _cond += f" OR engine_uid IN ({_phu})"
                        _params = tuple(drop_uids)
                    _cond += ")"
                    _nulled = c.execute(
                        f"SELECT COUNT(*) FROM {_tbl} WHERE {_cond}", _params).fetchone()[0]
                    if _nulled:
                        c.execute(f"UPDATE {_tbl} SET engine_uid=NULL WHERE {_cond}", _params)
                    self.report[_prefix + "sessions_uid_nulled"] = _nulled
                else:
                    self._warn(_tbl, "engine_uid column unavailable", action="uid-track-skipped")
            except Exception as _e:
                self._warn(_tbl, _e, action="step-failed")

    def _reconcile_binding_table(self, ids, keep_id, ph) -> None:
        try:
            from src.domains.mgmt.public import purge_runtime_binding, reassign_runtime_binding
            if keep_id:
                reassign_runtime_binding(ids, keep_id)
            else:
                self.report["runtime_bindings_deleted"] = purge_runtime_binding(ids)
        except Exception as _e:
            self._warn("devops_agent_runtime_binding", _e, action="table-unavailable")

    def _remap_scene_bindings(self, ids, keep_id) -> None:
        try:
            from src.domains.runtime.engine.engine_select import remap_scene_engine_bindings
            self.report["scene_bindings_remapped"] = remap_scene_engine_bindings(
                {rid: keep_id for rid in ids}, commit=self._commit)
        except Exception as _e:
            self._warn("devops_pipeline_scene", _e, action="step-failed")

    def _remap_autopilot_bindings(self, ids, keep_id) -> None:
        try:
            from src.domains.runtime.engine.engine_select import remap_autopilot_engine_ids
            self.report["autopilot_bindings_remapped"] = remap_autopilot_engine_ids(
                {rid: keep_id for rid in ids},
                on_parse_skip=lambda n: self._warn(
                    "autopilot_tasks", f"dirty engine_runtime_ids JSON rows skipped: {n}",
                    action="parse-skipped"),
                commit=self._commit)
        except Exception as _e:
            self._warn("autopilot_tasks", _e, action="step-failed")

    def _cleanup_scene_bindings(self, ids) -> None:
        try:
            from src.domains.runtime.engine.engine_select import cleanup_scene_engine_bindings
            self.report["scene_bindings_cleaned"] = cleanup_scene_engine_bindings(
                ids, commit=self._commit)
        except Exception as _e:
            self._warn("devops_pipeline_scene", _e, action="step-failed")


def reconcile_runtime_references(cursor, runtime_ids: list, keep_id: int,
                                reason: str = "", emit_warn=None,
                                commit: bool = True) -> dict:
    return RuntimeRefReconciler(cursor, reason=reason, emit_warn=emit_warn,
                                commit=commit).reconcile(
        list(runtime_ids or []), keep_id)


def reconcile_from_owner_domain(runtime_ids: list, keep_id: int, reason: str = "") -> dict | None:
    from src.kernel import db_registry

    if db_registry.current_domain() == "runtime" or not db_registry.uses_own_dsn("runtime"):
        return None

    ids = list(runtime_ids or [])
    try:
        from src.kernel.provider import get_runtime_service
        return get_runtime_service().reconcile_engine_references(ids, keep_id, reason=reason)
    except Exception as exc:
        log.warning(json.dumps({
            "event": WARN_EVENT, "table": "agent_references", "action": "cross-domain-call-failed",
            "runtime_ids": ids, "keep_id": keep_id, "error": str(exc)[:300],
        }, ensure_ascii=False, sort_keys=True))
        _queue_for_drain(ids, keep_id, reason)
        return {"mode": "rebind" if keep_id else "explicit_cleanup",
                "runtime_ids": ids, "errors": [f"cross-domain call failed: {exc}"[:300]]}


def _queue_for_drain(runtime_ids: list, keep_id: int, reason: str) -> None:
    try:
        from src.kernel import cross_write as xw
        res = xw.submit_deferred(
            "runtime", "engine_refs_reconcile",
            xw.unique_key(f"engine-refs:{keep_id}:{len(runtime_ids)}"),
            {"runtime_ids": list(runtime_ids), "keep_id": int(keep_id), "reason": reason})
        log.info(json.dumps({"event": "engine_refs_reconcile_queued",
                             "runtime_ids": runtime_ids, "keep_id": keep_id,
                             "result": res.get("status") if isinstance(res, dict) else res},
                            ensure_ascii=False))
    except Exception as exc:
        log.warning(json.dumps({"event": "engine_refs_reconcile_queue_failed",
                                "error": str(exc)[:300]}, ensure_ascii=False))


def reconcile_for_caller(caller_cursor, runtime_ids: list, keep_id: int, reason: str = "",
                        commit: bool = True) -> dict:
    ids = list(runtime_ids or [])
    via_owner = reconcile_from_owner_domain(ids, keep_id, reason=reason)
    if via_owner is not None:
        return via_owner
    return reconcile_runtime_references(caller_cursor, ids, keep_id, reason=reason,
                                        commit=commit)