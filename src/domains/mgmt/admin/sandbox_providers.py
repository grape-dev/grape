from __future__ import annotations

import json

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from src.api.deps import require_admin
from src.domains.mgmt import provider_credential_ref as _provider_repo
from src.domains.mgmt.admin import global_workers_support as _support
from src.domains.mgmt.admin.global_workers_support import (
    WORKER_KILL_TIMEOUT_SEC,
    _provider_visible_in_admin,
    _redact_audit_error,
    _validate_governance,
    queue_devbox_validation,
)
from src.kernel.config import log
from src.kernel.endpoint_guard import (EndpointGuardError,
                                       validate_provider_endpoint_url)

router = APIRouter()


def _validated_provider_endpoint(endpoint: str) -> str:
    try:
        return validate_provider_endpoint_url(endpoint)
    except EndpointGuardError as exc:
        raise HTTPException(status_code=400, detail={
            "code": 400, "error_code": exc.code, "message": str(exc)}) from exc


class ProviderUpdateBody(BaseModel):
    name: str | None = None
    endpoint: str | None = None
    api_key: str | None = None
    extra_config: dict | None = None
    max_sandboxes: int | None = None
    template_governance: str | None = None



def _audit_sandbox_kill(admin: dict, provider_id: str, sandbox_id: str, *,
                        result: dict | None = None, error: str = "") -> None:
    try:
        from src.domains.mgmt.auth.audit import log_audit

        _res = result or {}
        _failed = bool(error)
        _event_type = ("admin_sandbox_kill_failed" if _failed
                       else "admin_sandbox_kill_enqueued")
        detail = {
            "action": _event_type,
            "provider_id": str(provider_id),
            "sandbox_id": str(sandbox_id),
            "job_id": str(_res.get("worker_job_id") or ""),
            "status": str(_res.get("status") or ("failed" if _failed else "queued")),
            "actor": str(admin.get("username") or ""),
            "operator": str(admin.get("username") or ""),
            "outcome": "failed" if _failed else "ok",
        }
        if _failed:
            detail["error"] = _redact_audit_error(error)
        else:
            detail["result"] = {k: _res[k] for k in
                                ("sandbox_id", "status", "worker_job_id",
                                 "sandbox_state", "task_state", "already")
                                if k in _res}
        log_audit(_event_type, operator_id=admin.get("id"),
                  user_id=str(admin.get("id") or ""), detail=detail)
    except Exception as exc:
        log.warning("admin sandbox kill audit failed: %s", exc)


@router.post("/global-workers/{provider_id}/sandboxes/{sandbox_id}/kill",
             operation_id="admin_global_sandbox_kill",
             summary="Kill a sandbox on a global provider via a worker job")
def admin_global_sandbox_kill(provider_id: str, sandbox_id: str,
                              admin: dict = Depends(require_admin)):
    from src.domains.mgmt.admin.global_workers_support import _require_global_provider
    _require_global_provider(provider_id, admin=admin)
    from src.domains.mgmt.admin.executor_precheck import (
        EXECUTOR_CAPABILITY_MISMATCH,
        EXECUTOR_NONE,
        provider_executor_snapshots,
    )
    _snap = (provider_executor_snapshots([str(provider_id)]) or {}).get(str(provider_id)) or {}
    _exec_state = str(_snap.get("executor_state") or "")
    if _exec_state in (EXECUTOR_NONE, EXECUTOR_CAPABILITY_MISMATCH):
        _audit_sandbox_kill(admin, provider_id, sandbox_id,
                            error=f"NO_KILL_EXECUTOR:{_exec_state}")
        raise HTTPException(status_code=409, detail={
            "code": 409, "error_code": "NO_KILL_EXECUTOR",
            "message": "no online worker can execute kill for this provider",
            "executor_state": _exec_state,
            "executor_count": int(_snap.get("executor_count") or 0)})
    from src.domains.contracts.sandbox_provider_contract import (
        cloud_sandbox_kill_target,
    )
    _target = cloud_sandbox_kill_target(str(sandbox_id))
    if not _target:
        _audit_sandbox_kill(admin, provider_id, sandbox_id,
                            error="SANDBOX_NOT_FOUND:not_in_ledger")
        raise HTTPException(status_code=404, detail={
            "code": 404, "error_code": "SANDBOX_NOT_FOUND",
            "message": "sandbox not found in runtime ledger"})
    _ledger_pid = str(_target.get("provider_id") or "")
    if _ledger_pid and _ledger_pid != str(provider_id):
        _audit_sandbox_kill(admin, provider_id, sandbox_id,
                            error="SANDBOX_NOT_FOUND:provider_mismatch")
        raise HTTPException(status_code=404, detail={
            "code": 404, "error_code": "SANDBOX_NOT_FOUND",
            "message": "sandbox not found for this provider"})
    from src.domains.mgmt.public import run_sandbox_worker_job
    _r = run_sandbox_worker_job(
        str(provider_id), "kill_sandbox",
        created_by=(admin.get("username") or "admin"),
        timeout_sec=WORKER_KILL_TIMEOUT_SEC,
        payload={"sandbox_id": str(sandbox_id)},
        pending_on_timeout=True, reply_wait_sec=0)
    if _r.get("pending"):
        _resp = {"sandbox_id": str(sandbox_id), "status": "queued",
                 "worker_job_id": _r.get("job_id"),
                 "reason": "WORKER_REPLY_PENDING",
                 "sandbox_state": "", "task_state": "", "already": False}
        _audit_sandbox_kill(admin, provider_id, sandbox_id, result=_resp)
        return _resp
    if not _r.get("ok"):
        _audit_sandbox_kill(admin, provider_id, sandbox_id,
                            result={"worker_job_id": _r.get("job_id"),
                                    "status": "failed"},
                            error=str(_r.get("error") or "worker kill job failed"))
        raise HTTPException(status_code=503, detail={
            "code": 503, "error_code": "WORKER_KILL_FAILED",
            "message": _r.get("error") or "worker kill job failed"})
    _res = _r.get("result") or {}
    _status = str(_res.get("status") or "unknown")
    _resp = {"sandbox_id": str(sandbox_id),
             "status": _status,
             "worker_job_id": _r.get("job_id"),
             "sandbox_state": "", "task_state": "", "already": False}
    if _status == "killed":
        from src.domains.contracts.sandbox_provider_contract import (
            converge_admin_sandbox_kill,
        )
        try:
            _conv = converge_admin_sandbox_kill(
                str(sandbox_id), actor=str(admin.get("username") or ""),
                reason="admin_killed")
        except Exception as _ce:
            log.warning(f"admin kill converge failed sandbox={sandbox_id}: {_ce}")
            _resp["converge_error"] = str(_ce)[:300]
        else:
            _resp["sandbox_state"] = str(_conv.get("sandbox_state") or "")
            _resp["task_state"] = str(_conv.get("task_state") or "")
            _resp["already"] = bool(_conv.get("already"))
    _audit_sandbox_kill(admin, provider_id, sandbox_id, result=_resp)
    return _resp


def _inventory_provider_payloads(c, q: str) -> list:
    rows = _provider_repo.provider_inventory_rows(c, q)
    _pids = [str(r[0]) for r in rows]
    _worker_map = _provider_repo.provider_worker_rows_bulk(c, _pids)
    out = []
    for r in rows:
        pid = str(r[0])
        workers = [{"credential_id": int(x[0]), "role": x[1] or "member"}
                   for x in (_worker_map.get(pid) or [])]
        _extra = {}
        if r[8]:
            try:
                _extra = json.loads(r[8]) if isinstance(r[8], str) else (r[8] or {})
            except (ValueError, TypeError):
                _extra = {}
        from src.domains.mgmt.provider_validation import (
            display_status as _display_status,
        )
        _primary_cred = 0
        for _w in workers:
            if (str(_w.get("role") or "") == "primary"
                    and int(_w.get("credential_id") or 0) > 0):
                _primary_cred = int(_w["credential_id"])
                break
        if not _primary_cred:
            _primary_cred = int(r[6] or 0)
        out.append({"provider_id": pid, "name": r[7] or "", "platform": r[1] or "",
                    "endpoint": r[2] or "", "enabled": bool(r[3]),
                    "max_sandboxes": int(r[4] or 0),
                    "template_governance": r[5] or "legacy",
                    "primary_credential_id": _primary_cred,
                    "extra_config": _extra if isinstance(_extra, dict) else {},
                    "validation_status": str(r[9] or ""),
                    "validation_display": _display_status(r[9]),
                    "validation_error": str(r[10] or ""),
                    "validated_at": str(r[11] or ""),
                    "api_key_present": bool((r[12] or "").strip()) if len(r) > 12 else False,
                    "credential_ref_state": "", "active_sandboxes": 0,
                    "workers": workers})
    return out


def _inventory_credential_scopes(out) -> "tuple[dict, bool]":
    _all_cids = set()
    for p in out:
        _cid0 = int(p.get("primary_credential_id") or 0)
        if _cid0 > 0:
            _all_cids.add(_cid0)
        for _w in (p.get("workers") or []):
            _wc = int(_w.get("credential_id") or 0)
            if _wc > 0:
                _all_cids.add(_wc)
    _scopes: dict = {}
    _scope_ok = True
    try:
        from src.domains.contracts.runtime_credentials_contract import (
            credential_scope_owners,
        )
        _scopes = credential_scope_owners(sorted(_all_cids)) if _all_cids else {}
    except Exception as _ref_e:
        _scope_ok = False
        log.warning(f"admin global worker list credential refs unavailable: {_ref_e}")
    return _scopes, _scope_ok


def _inventory_apply_credential_ref_state(out, scopes: dict, scope_ok: bool) -> None:
    for p in out:
        _cid0 = int(p.get("primary_credential_id") or 0)
        if _cid0 <= 0:
            p["credential_ref_state"] = "none"
        elif _cid0 in scopes:
            p["credential_ref_state"] = "ok"
        elif scope_ok:
            p["credential_ref_state"] = "missing"
        else:
            p["credential_ref_state"] = ""


def _inventory_filter_visible(out, scopes: dict, scope_ok: bool) -> list:
    from src.domains.mgmt.template_policy import policy_for_scope as _policy_for_scope
    _visible = []
    for p in out:
        if p["credential_ref_state"] == "missing":
            _visible.append(p)
            continue
        _ids = []
        _cid0 = int(p.get("primary_credential_id") or 0)
        if _cid0 > 0:
            _ids.append(_cid0)
        _ids.extend(int(_w.get("credential_id") or 0) for _w in (p.get("workers") or []))
        _ids = [_x for _x in _ids if _x > 0]
        if not _ids:
            _visible.append(p)
            continue
        if not scope_ok:
            if _provider_visible_in_admin(
                    _cid0, [_w.get("credential_id") for _w in (p.get("workers") or [])]):
                _visible.append(p)
            continue
        _ok = False
        for _x in _ids:
            _own = scopes.get(_x)
            if _own and _policy_for_scope(_own[0]).admin_visible:
                _ok = True
                break
        if _ok:
            _visible.append(p)
    return _visible


def _inventory_runtime_enrichment(out, pids) -> dict:
    """凭据表与在线引擎数**与 Provider 无关**，没有 Provider 时也必须读。

    原来整段裹在 `if pids:` 里，于是「一个 Provider 都没有」的部署拿不到 `cred_map`，
    未绑定的本机 Worker 清单跟着空掉——私有化单机部署正好是这个形态。只有容量统计
    （`cloud_sandboxes_capacity_counts`）才真的需要 pids。
    """
    _cred_map: dict = {}
    _online: dict = {}
    _runtime_ok = True
    try:
        from src.domains.contracts.runtime_credentials_contract import (
            list_runtime_credentials,
        )
        from src.domains.contracts.sandbox_jobs_contract import (
            count_online_engines_by_credential,
        )
        _cred_map = {int(x.get("id") or 0): x
                     for x in (list_runtime_credentials() or [])}
        _online = count_online_engines_by_credential() or {}
    except Exception as exc:
        _runtime_ok = False
        log.warning(f"admin global worker list runtime enrich skipped: {exc}")
    if pids:
        try:
            from src.domains.contracts.sandbox_provider_contract import (
                cloud_sandboxes_capacity_counts,
            )
            _capacity = cloud_sandboxes_capacity_counts(pids) or {}
            for p in out:
                p["active_sandboxes"] = int(_capacity.get(p["provider_id"], 0) or 0)
        except Exception as exc:
            log.warning(f"admin provider capacity enrich skipped: {exc}")
    return {"cred_map": _cred_map, "online": _online, "runtime_ok": _runtime_ok}


def _inventory_apply_live_credential_state(out, cred_map: dict, runtime_ok: bool) -> None:
    if not runtime_ok:
        return
    for p in out:
        _cid0 = int(p.get("primary_credential_id") or 0)
        if _cid0 > 0:
            p["credential_ref_state"] = "ok" if _cid0 in cred_map else "missing"


def _inventory_template_engine_rows(pids) -> dict:
    _tpl_rows: dict = {}
    if not pids:
        return _tpl_rows
    try:
        from src.kernel.db_registry import cursor_for
        with cursor_for("mgmt") as _tc:
            _ph = ",".join("?" * len(pids))
            _tc.execute("SELECT provider_id, engines, probe_status "
                        "FROM grape_t_sandbox_templates "
                        "WHERE provider_id IN (" + _ph + ")", tuple(pids))
            for _tpid, _eng_raw, _ps in (_tc.fetchall() or []):
                _tpl_rows.setdefault(str(_tpid), []).append(
                    (_eng_raw, str(_ps or "")))
    except Exception as _ee:
        log.debug(f"admin template engine rows skipped: {_ee}")
    return _tpl_rows


def _inventory_apply_devbox_engine_fallback(out, cred_map: dict, online: dict,
                                            tpl_rows: dict) -> None:
    try:
        from datetime import datetime as _dt
        from datetime import timedelta as _td
        from datetime import timezone as _tz
        _fresh_cut = (_dt.now(_tz.utc) - _td(seconds=90)).isoformat()
        for _p in out:
            if str(_p.get("platform") or "") != "devbox":
                continue
            _peng: set = set()
            for _eng_raw, _ps in (tpl_rows.get(str(_p.get("provider_id") or "")) or []):
                if _ps != "ok":
                    continue
                _peng.update(_support._template_engine_names(_eng_raw))
            for _w in (_p.get("workers") or []):
                _cid2 = int(_w.get("credential_id") or 0)
                _cr2 = cred_map.get(_cid2) or {}
                if int(online.get(_cid2, 0) or 0) > 0:
                    continue
                if str(_cr2.get("last_seen_at") or "") < _fresh_cut:
                    continue
                if _peng:
                    online[_cid2] = len(_peng)
    except Exception as _ee:
        log.debug(f"devbox engine fallback skipped: {_ee}")


def _inventory_apply_display_names(out, cred_map: dict) -> None:
    for p in out:
        _primary = next((w for w in p["workers"] if w.get("role") == "primary"),
                        p["workers"][0] if p["workers"] else None)
        _cr = cred_map.get(int(_primary["credential_id"])) if _primary else {}
        p["name"] = p.get("name") or (_cr or {}).get("name") or p["platform"]


def _inventory_flat_workers(out, cred_map: dict, online: dict) -> list:
    _flat = []
    for p in out:
        for w in p["workers"]:
            cid = int(w["credential_id"])
            cr = cred_map.get(cid)
            if cr is None:
                w.update({"name": "", "status": "missing", "device_name": "",
                          "last_seen_at": "", "online_engines": 0,
                          "active_sandboxes": 0,
                          "credential_ref_state": "missing", "orphan": True,
                          "worker_state": "missing", "worker_available": False,
                          "provider_id": p["provider_id"], "platform": p["platform"]})
                _flat.append(w)
                continue
            w.update({"name": cr.get("name") or "",
                      "status": cr.get("status") or "unknown",
                      "device_name": cr.get("device_name") or "",
                      "last_seen_at": cr.get("last_seen_at") or "",
                      "online_engines": int(online.get(cid, 0)),
                      "active_sandboxes": int(p.get("active_sandboxes") or 0),
                      "credential_ref_state": "ok", "orphan": False,
                      "provider_id": p["provider_id"], "platform": p["platform"]})
            _flat.append(w)
    return _flat


UNBOUND_WORKER_ROLE = "unbound"
UNBOUND_WORKER_PLATFORM = "local"


def _inventory_unbound_workers(out, cred_map: dict, online: dict,
                               runtime_ok: bool) -> list:
    """本机 Worker：`runtime_credentials` 里已注册但没绑到任何 Provider 的执行器。

    私有化单机部署就是这个形态——不配云沙箱 Provider，任务在本机 Worker 上用 bwrap 跑
    （见 docs/sandbox/cloud-sandbox-provider-pluggable-design.md「agent.py local worker
    路径」：本地 worker 只注册 local 类型 runtime，provider 为空，claim 直接走 bwrap）。

    而清单原来只从 `grape_t_sandbox_provider_workers` 反查 worker，于是这类 worker 在后台
    永远不可见：库里躺着 active 的执行器，页面却显示「0 个 Worker」——用户会以为 Worker
    没配上。这里把「未绑定的全局执行器」按 `unbound` 补进同一张表，页面就能看到本机执行器。
    """
    if not runtime_ok:
        return []
    bound = {int(w.get("credential_id") or 0)
             for p in out for w in (p.get("workers") or [])}
    flat = []
    for cid, cr in sorted(cred_map.items()):
        if cid <= 0 or cid in bound:
            continue
        if str(cr.get("scope") or "") != "global":
            continue
        if str(cr.get("cred_type") or "worker") != "worker":
            continue
        flat.append({
            "credential_id": cid,
            "role": UNBOUND_WORKER_ROLE,
            "name": cr.get("name") or "",
            "status": cr.get("status") or "unknown",
            "device_name": cr.get("device_name") or "",
            "last_seen_at": cr.get("last_seen_at") or "",
            "online_engines": int(online.get(cid, 0) or 0),
            "active_sandboxes": 0,
            "credential_ref_state": "ok",
            "orphan": False,
            "unbound": True,
            "provider_id": "",
            "platform": UNBOUND_WORKER_PLATFORM,
            "validation_status": "",
        })
    return flat


def _inventory_apply_executor_fields(out, pids, cred_map: dict, runtime_ok: bool):
    _meta = {p["provider_id"]: {"platform": p.get("platform") or "",
                                "primary_credential_id": int(p.get("primary_credential_id") or 0)}
             for p in out}
    _bindings = {p["provider_id"]: [int(w.get("credential_id") or 0)
                                    for w in (p.get("workers") or [])] for p in out}
    _exec_snaps = None
    try:
        from src.domains.mgmt.admin.executor_precheck import (
            executor_public_fields,
            provider_executor_snapshots,
        )
        _exec_snaps = provider_executor_snapshots(
            pids, creds=(cred_map if runtime_ok else None), meta=_meta,
            bindings=_bindings)
        for _p in out:
            _p.update(executor_public_fields(_exec_snaps.get(str(_p.get("provider_id") or ""))))
    except Exception as _exec_err:
        log.warning(f"executor snapshot for provider list skipped: {_exec_err}")
        from src.domains.mgmt.admin.executor_precheck import (
            executor_public_fields as _epf,
        )
        for _p in out:
            _p.update(_epf(None))
    return _exec_snaps


def _inventory_apply_status_fields(out, flat, pids, exec_snaps,
                                   scopes: dict, tpl_rows: dict) -> None:
    if exec_snaps is None:
        log.warning("worker/llm status for provider list skipped: executor snapshot unavailable")
        return
    try:
        from src.domains.mgmt.admin.executor_precheck import provider_status_fields
        _llm_inputs = {}
        for _p in out:
            _primary_cid = int(_p.get("primary_credential_id") or 0)
            _scope = ""
            _cids = ([_primary_cid] if _primary_cid > 0 else [])
            _cids.extend(int(_w.get("credential_id") or 0)
                         for _w in (_p.get("workers") or []))
            for _x in _cids:
                if _x <= 0:
                    continue
                _own = scopes.get(_x)
                if _own and str(_own[0] or "").strip():
                    _scope = str(_own[0] or "").strip()
                    break
            _engs: set = set()
            for _eng_raw, _ps in (tpl_rows.get(_p["provider_id"]) or []):
                _engs.update(_support._template_engine_names(_eng_raw))
            _llm_inputs[_p["provider_id"]] = {
                "primary_credential_id": _primary_cid,
                "engine_types": sorted(_engs),
                "scope": _scope,
            }
        _validations = {p["provider_id"]: {
            "validation_status": str(p.get("validation_status") or ""),
            "validation_error": str(p.get("validation_error") or ""),
            "validated_at": str(p.get("validated_at") or "")} for p in out}
        _sys_llm = None
        try:
            from src.domains.mgmt.public import system_llm_configured_engine_types
            _sys_llm = system_llm_configured_engine_types()
        except Exception as _sys_e:
            log.debug(f"system llm engine types unavailable: {_sys_e}")
        _status = provider_status_fields(pids, exec_snaps, llm_inputs=_llm_inputs,
                                        validations=_validations,
                                        system_llm_engines=_sys_llm)
        for _p in out:
            _p.update(_status.get(str(_p.get("provider_id") or "")) or {})
        for _w in flat:
            _st = _status.get(str(_w.get("provider_id") or "")) or {}
            if _st:
                _w.update(_st)
    except Exception as _st_err:
        log.warning(f"worker/llm status for provider list skipped: {_st_err}")


def _inventory_apply_worker_states(flat, cred_map: dict,
                                   runtime_ok: bool) -> None:
    try:
        from datetime import datetime as _wdt
        from datetime import timezone as _wtz
        from src.domains.mgmt.admin.executor_precheck import worker_row_status_fields
        _now = _wdt.now(_wtz.utc)
        for _w in flat:
            _cr_w = (cred_map.get(int(_w.get("credential_id") or 0))
                     if runtime_ok else None)
            _w.update(worker_row_status_fields(
                _cr_w, platform=str(_w.get("platform") or ""), runtime_ok=runtime_ok,
                validation_status=str(_w.get("validation_status") or ""), now=_now))
    except Exception as _wst_err:
        log.warning(f"worker row status derivation skipped: {_wst_err}")
        for _w in flat:
            _w.update({"worker_state": "unknown", "executor_state": "unknown",
                       "worker_available": False, "effective_state": "unknown",
                       "reason": "EXECUTOR_UNKNOWN", "reason_text": ""})


def _inventory_apply_capability_fields(out, flat) -> None:
    try:
        from src.domains.mgmt.admin.executor_precheck import (
            _empty_worker_capability_fields,
            provider_capability_fields,
            worker_capability_fields,
        )
        _cap_fields = worker_capability_fields(flat)
        for _w in flat:
            _w.update(_cap_fields.get(int(_w.get("credential_id") or 0))
                      or _empty_worker_capability_fields())
        for _p in out:
            _p.update(provider_capability_fields(_p.get("workers") or []))
    except Exception as _cap_err:
        log.warning(f"worker capability fields for provider list skipped: {_cap_err}")
        for _w in flat:
            _w.update(_empty_worker_capability_fields())
        for _p in out:
            _p.update({
                "worker_version": "", "worker_versions": [], "worker_version_stale": False,
                "supported_job_types": None, "missing_job_types": None,
                "upgrade_required": None, "upgrade_state": "unknown",
                "upgrade_required_count": 0, "capability_source": "unknown",
                "upgrade_hint": {},
            })


@router.get("/global-workers", operation_id="admin_global_workers_list",
            summary="List global providers and worker credentials")
def admin_list_sandbox_inventory(q: str = "", admin: dict = Depends(require_admin)):
    from src.kernel.db_registry import cursor_for
    with cursor_for("mgmt") as c:
        _q = (q or "").strip()
        out = _inventory_provider_payloads(c, _q)
    _scopes, _scope_ok = _inventory_credential_scopes(out)
    _inventory_apply_credential_ref_state(out, _scopes, _scope_ok)
    out = _inventory_filter_visible(out, _scopes, _scope_ok)
    _pids = [p["provider_id"] for p in out]
    _enrich = _inventory_runtime_enrichment(out, _pids)
    _cred_map = _enrich["cred_map"]
    _online = _enrich["online"]
    _runtime_ok = _enrich["runtime_ok"]
    _inventory_apply_live_credential_state(out, _cred_map, _runtime_ok)
    _tpl_rows = _inventory_template_engine_rows(_pids)
    _inventory_apply_devbox_engine_fallback(out, _cred_map, _online, _tpl_rows)
    _inventory_apply_display_names(out, _cred_map)
    _flat = _inventory_flat_workers(out, _cred_map, _online)
    _flat.extend(_inventory_unbound_workers(out, _cred_map, _online, _runtime_ok))
    _exec_snaps = _inventory_apply_executor_fields(out, _pids, _cred_map, _runtime_ok)
    _inventory_apply_status_fields(out, _flat, _pids, _exec_snaps, _scopes, _tpl_rows)
    _inventory_apply_worker_states(_flat, _cred_map, _runtime_ok)
    _inventory_apply_capability_fields(out, _flat)
    return {"providers": out, "workers": _flat}


class ProviderCreateBody(BaseModel):
    name: str
    platform: str
    endpoint: str
    api_key: str
    extra_config: dict = Field(default_factory=dict)
    max_sandboxes: int = 10


@router.post("/sandbox-providers", operation_id="admin_sandbox_provider_create",
             summary="Create a sandbox provider without a worker")
def admin_create_provider(body: ProviderCreateBody, admin: dict = Depends(require_admin)):
    from src.domains.contracts.sandbox_provider_contract import (
        get_cloud_registry,
        validate_sandbox_provider_extra_config,
    )
    from src.kernel.crypto import encrypt
    from src.kernel.sandbox_uid import new_provider_uid, new_row_uid
    from src.kernel.session_manager import db, db_lock

    name = (body.name or "").strip()
    platform = (body.platform or "").strip().lower()
    endpoint = (body.endpoint or "").strip().rstrip("/")
    api_key = (body.api_key or "").strip()
    if not name:
        raise HTTPException(status_code=400, detail={"code": 400, "error_code": "NAME_REQUIRED",
                          "message": "name is required"})
    if not endpoint:
        raise HTTPException(status_code=400, detail={"code": 400, "error_code": "ENDPOINT_REQUIRED",
                          "message": "endpoint is required"})
    endpoint = _validated_provider_endpoint(endpoint)
    if not api_key:
        raise HTTPException(status_code=400, detail={"code": 400, "error_code": "API_KEY_REQUIRED",
                          "message": "api_key is required"})
    if platform not in get_cloud_registry():
        raise HTTPException(status_code=400, detail={"code": 400, "error_code": "INVALID_PLATFORM",
                          "message": f"unsupported platform: {platform}"})
    try:
        extra = validate_sandbox_provider_extra_config(platform, body.extra_config or {})
    except ValueError as exc:
        raise HTTPException(status_code=400, detail={"code": 400, "error_code": "INVALID_EXTRA_CONFIG",
                          "message": str(exc)})
    max_sb = max(1, min(20, int(body.max_sandboxes or 10)))
    pid = new_row_uid()
    now = __import__("datetime").datetime.now(__import__("datetime").timezone.utc).isoformat()
    with db_lock:
        c = db.cursor()
        _provider_repo.insert_provider_config(
            c, provider_id=pid, name=name[:191], platform=platform, endpoint=endpoint,
            api_key_enc=encrypt(api_key),
            extra_config=__import__("json").dumps(extra, ensure_ascii=False),
            enabled=1, max_sandboxes=max_sb, runtime_credential_id=0,
            provider_uid=new_provider_uid(), template_governance="review",
            created_at=now, updated_at=now, updated_by=admin.get("username") or "")
        db.commit()
    try:
        from src.domains.mgmt.auth.audit import log_audit
        log_audit("admin_provider_created", operator_id=admin.get("id"),
                  user_id=str(admin.get("id") or ""),
                  detail={"provider_id": pid, "action": "create_provider_only"})
    except Exception as exc:
        log.warning("admin provider create audit failed: %s", exc)
    validation_info: dict = {}
    if platform == "devbox":
        validation_info = queue_devbox_validation(
            pid, 0, created_by=str(admin.get("username") or ""))
    resp = {"provider_id": pid, "name": name, "platform": platform, "endpoint": endpoint,
            "max_sandboxes": max_sb, "enabled": True}
    if validation_info:
        resp.update({"validation_status": str(validation_info.get("status") or ""),
                     "validation_job_id": str(validation_info.get("job_id") or ""),
                     "job_id": str(validation_info.get("job_id") or ""),
                     "validation": validation_info})
        if not validation_info.get("queued"):
            resp["warnings"] = ["DEVBOX_VALIDATION_ENQUEUE_FAILED"]
    return resp


@router.put("/sandbox-providers/{provider_id}", operation_id="admin_sandbox_provider_update",
            summary="Update a global sandbox provider")
def admin_update_provider(provider_id: str, body: ProviderUpdateBody,
                          admin: dict = Depends(require_admin)):
    from src.domains.mgmt.admin.global_workers_support import _require_global_provider
    _require_global_provider(provider_id, admin=admin)
    from src.domains.contracts.sandbox_provider_contract import (
        validate_sandbox_provider_extra_config,
    )
    from src.kernel.crypto import encrypt
    from src.kernel.session_manager import db, db_lock

    with db_lock:
        c = db.cursor()
        row = _provider_repo.provider_row(
            c, provider_id,
            ("platform", "endpoint", "api_key_enc", "extra_config", "max_sandboxes",
             "template_governance", "name", "runtime_credential_id"))
        if not row:
            raise HTTPException(status_code=404, detail={"code": 404, "error_code": "PROVIDER_NOT_FOUND",
                              "message": "provider not found"})
        platform = row[0] or ""
        endpoint = (body.endpoint if body.endpoint is not None else row[1] or "").strip().rstrip("/")
        if not endpoint:
            raise HTTPException(status_code=400, detail={"code": 400, "error_code": "ENDPOINT_REQUIRED",
                              "message": "endpoint is required"})
        endpoint = _validated_provider_endpoint(endpoint)
        extra = body.extra_config if body.extra_config is not None else (
            json.loads(row[3]) if row[3] else {})
        try:
            extra = validate_sandbox_provider_extra_config(platform, extra or {})
        except ValueError as exc:
                raise HTTPException(status_code=400, detail={"code": 400, "message": str(exc)})
        if body.api_key is None:
            key_enc = row[2] or ""
        else:
            key_enc = encrypt(body.api_key) if body.api_key else ""
        if body.name is not None:
            name = (body.name or "").strip()
            if not name:
                raise HTTPException(status_code=400, detail={"code": 400, "error_code": "NAME_REQUIRED",
                                  "message": "name is required"})
        else:
            name = (row[6] or "").strip()
        max_sb = int(body.max_sandboxes if body.max_sandboxes is not None else (row[4] or 10))
        max_sb = max(1, min(20, max_sb))
        governance = _validate_governance(
            body.template_governance if body.template_governance is not None else (row[5] or "legacy"))
        _conn_changed = (endpoint != str(row[1] or "")
                         or key_enc != str(row[2] or ""))
        _revalidate_needed = bool(str(platform or "").strip().lower() == "devbox"
                                  and _conn_changed)
        _cred_id = int(row[7] or 0)
        _provider_repo.update_provider_config(
            c, provider_id, name=name[:191], endpoint=endpoint, api_key_enc=key_enc,
            extra_config=json.dumps(extra, ensure_ascii=False), max_sandboxes=max_sb,
            template_governance=governance, updated_by=admin.get("username") or "")
        db.commit()
    try:
        from src.domains.mgmt.auth.audit import log_audit
        log_audit("admin_provider_updated", operator_id=admin.get("id"),
                  user_id=str(admin.get("id") or ""),
                  detail={"provider_id": provider_id, "platform": platform,
                          "max_sandboxes": max_sb, "template_governance": governance})
    except Exception as exc:
        log.warning("admin provider update audit failed: %s", exc)
    if _revalidate_needed:
        from src.domains.mgmt.public import requeue_provider_validation
        requeue_provider_validation(provider_id, _cred_id,
                                    created_by=str(admin.get("username") or ""))
    return {"provider_id": provider_id, "name": name, "platform": platform, "max_sandboxes": max_sb,
            "template_governance": governance}


@router.get("/sandbox-providers/{provider_id}/sandboxes",
            operation_id="admin_sandbox_provider_sandboxes",
            summary="List sandbox instances for a provider")
def admin_provider_sandboxes(provider_id: str, page: int = 1, page_size: int = 20,
                             state: str = "", q: str = "",
                             admin: dict = Depends(require_admin)):
    from src.domains.contracts.sandbox_provider_contract import (
        cloud_sandboxes_for_provider,
    )
    return cloud_sandboxes_for_provider(provider_id, page=page, page_size=page_size,
                                        state=state, q=q)


@router.post("/global-workers/{provider_id}/sandboxes/observe",
             operation_id="admin_global_provider_observe",
             summary="Queue a Worker observe job for sandbox instances")
def admin_global_provider_observe(provider_id: str, admin: dict = Depends(require_admin)):
    _support.facade()._require_global_provider(provider_id, admin=admin)
    from src.domains.mgmt.admin.executor_precheck import probe_executor_gate
    probe_executor_gate(provider_id)
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        _row = _provider_repo.provider_row(c, provider_id, ("platform",))
    from src.domains.contracts.sandbox_provider_contract import (
        sandbox_platform_supports,
    )
    if not sandbox_platform_supports(str((_row or [""])[0] or ""), "list_sandboxes"):
        raise HTTPException(status_code=400, detail={"code": 400, "error_code": "OBSERVE_UNSUPPORTED",
                          "message": "platform does not support sandbox listing"})
    from src.domains.mgmt.public import enqueue_sandbox_worker_job
    jid = enqueue_sandbox_worker_job(provider_id, "observe",
                                     created_by=(admin.get("username") or "admin"))
    try:
        from src.domains.mgmt.auth.audit import log_audit
        log_audit("admin_provider_observe_enqueued", operator_id=admin.get("id"),
                  user_id=str(admin.get("id") or ""),
                  detail={"provider_id": provider_id, "action": "observe_enqueue",
                          "job_id": jid, "job_type": "observe"})
    except Exception as exc:
        log.warning("admin provider observe audit failed: %s", exc)
    return {"job_id": jid, "provider_id": provider_id, "job_type": "observe"}


class ProviderDeleteBody(BaseModel):
    confirm: bool = False



@router.delete("/sandbox-providers/{provider_id}", operation_id="admin_sandbox_provider_delete",
               summary="Delete an empty sandbox provider")
def admin_delete_provider(provider_id: str, body: ProviderDeleteBody = None,
                          admin: dict = Depends(require_admin)):
    from src.domains.mgmt.admin.global_workers_support import _require_global_provider
    _require_global_provider(provider_id, admin=admin)
    from src.domains.contracts.sandbox_provider_contract import (
        cloud_sandboxes_capacity_count,
    )
    from src.kernel.session_manager import db, db_lock

    with db_lock:
        c = db.cursor()
        if not _provider_repo.provider_row(c, provider_id, ("id",)):
            raise HTTPException(status_code=404, detail={"code": 404, "error_code": "PROVIDER_NOT_FOUND",
                              "message": "provider not found"})
        workers = _provider_repo.provider_worker_count(c, provider_id)
        if workers:
            raise HTTPException(status_code=409, detail={"code": 409, "error_code": "PROVIDER_HAS_WORKERS",
                              "message": f"{workers} worker(s) still bound; revoke/detach them first",
                              "workers": workers})
    try:
        active = int(cloud_sandboxes_capacity_count([provider_id]))
    except Exception as exc:
        log.warning(f"provider delete active-sandbox check unavailable: {exc}")
        active = 0
    if active and not bool(body and body.confirm):
        raise HTTPException(status_code=409, detail={"code": 409, "error_code": "ACTIVE_SANDBOXES",
                          "message": f"{active} active sandbox(es); confirm=true required",
                          "active_sandboxes": active})
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM grape_t_engine_template_binding WHERE provider_id=?", (provider_id,))
        c.execute("DELETE FROM grape_t_sandbox_templates WHERE provider_id=?", (provider_id,))
        _provider_repo.delete_provider_workers(c, provider_id)
        _provider_repo.delete_provider_config(c, provider_id)
        db.commit()
    try:
        from src.domains.mgmt.auth.audit import log_audit
        log_audit("admin_provider_deleted", operator_id=admin.get("id"),
                  user_id=str(admin.get("id") or ""),
                  detail={"id": str(provider_id), "source": "provider", "action": "delete"})
    except Exception as exc:
        log.warning("admin provider delete audit failed: %s", exc)
    return {"provider_id": provider_id, "deleted": True, "active_sandboxes": active}
