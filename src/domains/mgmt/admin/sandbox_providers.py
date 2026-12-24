"""Admin 沙箱 Provider 管理：Provider 列表 / 创建 / 更新 / observe / 删除。

Provider 是通用能力（global / personal / repo scope 共用同一张表与 CRUD），
不是「global worker」专属；模块名与函数名只描述 Provider 管理本身。
拆分自 global_workers_routes.py（A8）。只允许 ``src/domains/mgmt/admin/routes.py``
通过 facade（``global_workers_routes.router``）挂载，不自带 prefix。
HTTP 路径 / operationId / 响应字段保持不变（/admin/global-workers 是外部契约）。
"""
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
    """Fail-closed endpoint gate: https scheme + non-private host.

    The endpoint is persisted and later contacted by workers with the provider
    API key, so it must be rejected at the write boundary rather than only when
    the platform probe fails. Cluster-internal providers (documented
    ``Worker -> Cube: internal ELB/NodePort``) are accepted only under the
    explicit ``GRAPE_ALLOW_PRIVATE_PROVIDER_ENDPOINT=1`` opt-in.
    """
    try:
        return validate_provider_endpoint_url(endpoint)
    except EndpointGuardError as exc:
        raise HTTPException(status_code=400, detail={
            "code": 400, "error_code": exc.code, "message": str(exc)}) from exc


class ProviderUpdateBody(BaseModel):
    name: str | None = None
    endpoint: str | None = None
    api_key: str | None = None           # None=保留；""=清除；非空=覆盖
    extra_config: dict | None = None
    max_sandboxes: int | None = None
    template_governance: str | None = None



def _audit_sandbox_kill(admin: dict, provider_id: str, sandbox_id: str, *,
                        result: dict | None = None, error: str = "") -> None:
    """杀箱审计：actor / 对象（provider+sandbox）/ 结果（status+job_id/错误）。

    成功 action=``admin_sandbox_kill_enqueued``（kill 是 Worker 作业，入队即业务成功），
    失败 action=``admin_sandbox_kill_failed``；失败错误脱敏后入 detail。
    审计失败只告警，不回滚已执行/已入队的杀箱动作（与其它 admin 写操作同口径）。
    """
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
    except Exception as exc:  # noqa: BLE001 - 审计失败不阻断杀箱
        log.warning("admin sandbox kill audit failed: %s", exc)


@router.post("/global-workers/{provider_id}/sandboxes/{sandbox_id}/kill",
             operation_id="admin_global_sandbox_kill",
             summary="Kill a sandbox on a global provider via a worker job")
def admin_global_sandbox_kill(provider_id: str, sandbox_id: str,
                              admin: dict = Depends(require_admin)):
    """Admin kill: enqueue a worker-pull kill job.

    The control plane never calls the sandbox API; the Worker bound to the
    provider executes and reports back. This avoids relying on admin JWT auth
    inside the runtime/worker process.
    """
    from src.domains.mgmt.admin.global_workers_support import _require_global_provider
    _require_global_provider(provider_id, admin=admin)
    # R2: kill 也是 Worker pull 作业——没有在线 Worker 时必须在入队前 fail-fast，
    # 否则会留下一行 queued job 并让请求空等 WORKER_KILL_TIMEOUT_SEC（120s）才 503。
    # 只读现有执行器快照（与 Probe 预检同源）；读路径失败按 unknown 放行，由 claim 兜底。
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
    # [收敛 2026-12-22] 箱不存在 → 404 且不建 job（与 runtime 侧 DELETE kill 的
    # "sandbox not found" 语义一致）。预检放在执行器之后：无执行器仍优先 409，
    # 既有错误码顺序不变。只读 runtime 台账（经 contracts.sandbox_provider_contract），不跨域直查。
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
    # 收敛是写终态：URL 里的 provider 必须与台账归属一致，否则杀 A 平台的箱会
    # 把 B 平台同名 sandbox_id 的行写成 killed。空 provider_id 是历史行，放行。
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
        # A4：管理台内部入口——请求内零等待，入队即 additive status=queued；
        # kill 的完整等待窗口只留在 job 自身（WORKER_KILL_TIMEOUT_SEC）。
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
             # 收敛字段始终存在，调用方不必为 non-killed 另写分支。
             "sandbox_state": "", "task_state": "", "already": False}
    # [收敛 2026-12-22] 平台已杀 → 立即收敛台账/任务，不再等 orphan sweeper 兜底。
    # 收敛异常只降级为 converge_error：kill 是主结果，不得把成功杀箱改成 5xx。
    if _status == "killed":
        from src.domains.contracts.sandbox_provider_contract import (
            converge_admin_sandbox_kill,
        )
        try:
            _conv = converge_admin_sandbox_kill(
                str(sandbox_id), actor=str(admin.get("username") or ""),
                reason="admin_killed")
        except Exception as _ce:  # noqa: BLE001 - 平台箱已删，收敛失败只降级为字段
            log.warning(f"admin kill converge failed sandbox={sandbox_id}: {_ce}")
            _resp["converge_error"] = str(_ce)[:300]
        else:
            _resp["sandbox_state"] = str(_conv.get("sandbox_state") or "")
            _resp["task_state"] = str(_conv.get("task_state") or "")
            _resp["already"] = bool(_conv.get("already"))
    _audit_sandbox_kill(admin, provider_id, sandbox_id, result=_resp)
    return _resp


def _inventory_provider_payloads(c, q: str) -> list:
    """Provider 行 + Worker 绑定的读模型（一次 IN 取全，禁止逐 Provider 发 SQL）。

    只拼装「事实」：不判断可见性、不读运行时表。返回顺序与
    ``provider_inventory_rows`` 的排序一致，后续过滤保持相对顺序。
    """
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
        # 有效凭据：primary 映射优先，回退旧列（与 resolve_provider_credential_ids 同序；
        # 两个事实本函数已一次取全，不再为此发第二条 SQL）。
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
    """凭据 scope/owner 一条 IN（可见性前置与 LLM scope 共用同一份结果）。

    返回 ``(scopes, ok)``；读失败 ``ok=False``，调用方据此把「读不出来」当 unknown，
    不得误判成悬空或非全局。
    """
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
    except Exception as _ref_e:  # noqa: BLE001 - 读失败按 unknown，不误判为悬空
        _scope_ok = False
        log.warning(f"admin global worker list credential refs unavailable: {_ref_e}")
    return _scopes, _scope_ok


def _inventory_apply_credential_ref_state(out, scopes: dict, scope_ok: bool) -> None:
    """凭据引用状态（ok / missing / none / unknown）：悬空判定只来自读到的 scope。"""
    for p in out:
        _cid0 = int(p.get("primary_credential_id") or 0)
        if _cid0 <= 0:
            p["credential_ref_state"] = "none"
        elif _cid0 in scopes:
            p["credential_ref_state"] = "ok"
        elif scope_ok:
            p["credential_ref_state"] = "missing"
        else:
            p["credential_ref_state"] = ""   # 读失败 → unknown（不把未知当悬空）


def _inventory_filter_visible(out, scopes: dict, scope_ok: bool) -> list:
    """按凭据 scope 的 admin_visible 策略收窄 Provider（可见性过滤前置）。

    悬空 Provider 必须留在「待修复」桶：否则悬空 runtime_credential_id 永远没有
    清理入口（评审既有不变量，过滤前置不得改变它）；读失败沿用旧口径逐条判定
    （同一 helper，不复制策略）。
    """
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
            _visible.append(p)   # admin 直建、尚未接入 Worker 的全局 Provider
            continue
        if not scope_ok:
            # 读失败：沿用旧口径逐条判定（同一 helper，不复制策略）。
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
    """凭据清单 / 在线引擎 / 容量快照各一次批量读，并把容量写回 Provider。

    返回 ``{"cred_map", "online", "runtime_ok"}``；运行面读失败时 ``runtime_ok=False``
    （调用方把不可判定的事实留在 unknown，不伪造在线/悬空）。
    """
    _cred_map: dict = {}
    _online: dict = {}
    _runtime_ok = True
    if pids:
        # 只有可见 Provider 存在时才做运行时 enrich：过滤前置的另一个含义是
        # 「没有可见 Provider 时一条运行时表都不碰」。
        try:
            from src.domains.contracts.runtime_credentials_contract import (
                list_runtime_credentials,
            )
            from src.domains.contracts.sandbox_jobs_contract import (
                count_online_engines_by_credential,
            )
            from src.domains.contracts.sandbox_provider_contract import (
                cloud_sandboxes_capacity_counts,
            )
            # list_runtime_credentials 全列表一次（executor 预检复用同一份，不再二次读）。
            _cred_map = {int(x.get("id") or 0): x
                         for x in (list_runtime_credentials() or [])}
            _online = count_online_engines_by_credential() or {}
            _capacity = cloud_sandboxes_capacity_counts(pids) or {}
            for p in out:
                p["active_sandboxes"] = int(_capacity.get(p["provider_id"], 0) or 0)
        except Exception as exc:  # noqa: BLE001
            _runtime_ok = False
            log.warning(f"admin global worker list runtime enrich skipped: {exc}")
    return {"cred_map": _cred_map, "online": _online, "runtime_ok": _runtime_ok}


def _inventory_apply_live_credential_state(out, cred_map: dict, runtime_ok: bool) -> None:
    """运行时凭据清单可用时，用真实存在性覆盖 scope 读到的引用状态。"""
    if not runtime_ok:
        return
    for p in out:
        _cid0 = int(p.get("primary_credential_id") or 0)
        if _cid0 > 0:
            p["credential_ref_state"] = "ok" if _cid0 in cred_map else "missing"


def _inventory_template_engine_rows(pids) -> dict:
    """模板引擎一次 IN：DevBox 引擎藏在模板里 + LLM 判定都需要同一份事实。"""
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
    except Exception as _ee:  # noqa: BLE001
        log.debug(f"admin template engine rows skipped: {_ee}")
    return _tpl_rows


def _inventory_apply_devbox_engine_fallback(out, cred_map: dict, online: dict,
                                            tpl_rows: dict) -> None:
    """DevBox 引擎回退：Worker 主机没有 agent_runtimes 行，用已 probe ok 的模板引擎补在线数。

    CubeSandbox 等平台必须走真实心跳（不许拿模板引擎伪造可用执行器）。
    """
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
    except Exception as _ee:  # noqa: BLE001
        log.debug(f"devbox engine fallback skipped: {_ee}")


def _inventory_apply_display_names(out, cred_map: dict) -> None:
    """Provider 展示名：取 primary Worker 的 credential name；没有则回落平台名。"""
    for p in out:
        _primary = next((w for w in p["workers"] if w.get("role") == "primary"),
                        p["workers"][0] if p["workers"] else None)
        _cr = cred_map.get(int(_primary["credential_id"])) if _primary else {}
        p["name"] = p.get("name") or (_cr or {}).get("name") or p["platform"]


def _inventory_flat_workers(out, cred_map: dict, online: dict) -> list:
    """把 Provider 下的 Worker 摊平成响应里的 ``workers`` 行（含悬空标记）。"""
    _flat = []
    for p in out:
        for w in p["workers"]:
            cid = int(w["credential_id"])
            cr = cred_map.get(cid)
            # P2-6：悬空映射（provider_workers 指向已删凭据）不得伪装成正常 Worker。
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


def _inventory_apply_executor_fields(out, pids, cred_map: dict, runtime_ok: bool):
    """执行器快照（一次批量预检）并写回 Provider 展示字段。

    返回快照映射供后续 LLM 判定复用；预检不可用时退回空字段（展示降级），返回
    ``None`` 表示「没有可用快照」，调用方跳过依赖它的状态派生。
    """
    # ── 派生状态（执行器 / LLM / 能力）：prefetch 已取全，不再逐 Provider 读 ──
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
    except Exception as _exec_err:  # noqa: BLE001 - 展示降级，不阻断列表
        log.warning(f"executor snapshot for provider list skipped: {_exec_err}")
        from src.domains.mgmt.admin.executor_precheck import (
            executor_public_fields as _epf,
        )
        for _p in out:
            _p.update(_epf(None))
    return _exec_snaps


def _inventory_apply_status_fields(out, flat, pids, exec_snaps,
                                   scopes: dict, tpl_rows: dict) -> None:
    """LLM / 校验状态派发（一次批量），同时写回 Provider 与其 Worker 行。"""
    if exec_snaps is None:
        # 等价于旧实现的「执行器快照未就绪 → 状态派生整段跳过」：不写入任何字段。
        log.warning("worker/llm status for provider list skipped: executor snapshot unavailable")
        return
    try:
        from src.domains.mgmt.admin.executor_precheck import provider_status_fields
        # LLM 判定输入与可见性判定共用同一份 scope（一次 IN），模板引擎复用 tpl_rows。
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
        except Exception as _sys_e:  # noqa: BLE001 - 读失败回退逐条判定（结果仍是 unknown）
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
    except Exception as _st_err:  # noqa: BLE001 - 展示降级：缺字段不阻断列表
        log.warning(f"worker/llm status for provider list skipped: {_st_err}")


def _inventory_apply_worker_states(flat, cred_map: dict,
                                   runtime_ok: bool) -> None:
    """Worker 行四层状态按 Worker 维度派生（不继承 Provider 聚合结论）。

    字段来源统一收敛在 ``executor_precheck.worker_row_status_fields``：
      · worker_state / executor_state / worker_available = 本 Worker 的 credential
        status + last_seen 心跳窗口 + 平台能力；
      · effective_state / reason：离线或心跳过期 -> blocked_no_worker / NO_EXECUTOR，
        在线 -> 凭据校验闸（pending / invalid），**不继承 blocked_no_llm**
        （LLM 属 Provider/执行面维度，Provider 行由 provider_status_fields 负责）。
    WebUI 主徽标只读 worker_state，语义仍是「该 Worker 在线/离线」。
    """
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
    except Exception as _wst_err:  # noqa: BLE001 - 展示降级：unknown，不阻断列表
        log.warning(f"worker row status derivation skipped: {_wst_err}")
        for _w in flat:
            _w.update({"worker_state": "unknown", "executor_state": "unknown",
                       "worker_available": False, "effective_state": "unknown",
                       "reason": "EXECUTOR_UNKNOWN", "reason_text": ""})


def _inventory_apply_capability_fields(out, flat) -> None:
    """Worker 能力/版本与 Provider 聚合能力字段（一次 IN 查询，不逐条）。

    读失败按 unknown 降级，不阻断列表；Provider 聚合复用 Worker 行结果。
    """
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
    except Exception as _cap_err:  # noqa: BLE001 - 展示降级：unknown，不阻断列表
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
    """列出 Provider 与其绑定 Worker 的库存（HTTP /admin/global-workers 不变）。

    Provider 是通用能力：global / personal / repo scope 共用本接口的读模型；
    admin 管理面只展示「可管理」的 Provider（见 ``_provider_visible_in_admin``）。
    模板页签 15s 轮询会反复打这个读模型，因此读路径按「一次查询一批事实」组织，
    禁止逐 Provider 发 SQL（评审：SQL 条数必须收敛到常数级）：
      1) Provider 行 + Worker 绑定各一条 IN；
      2) 凭据 scope/owner 一条 IN（可见性前置与 LLM scope 共用同一份结果）；
      3) 容量快照按 Provider 批量聚合（cloud_sandboxes/agent_runtimes）；
      4) 模板引擎一次 IN；执行器/状态/能力证据各一次批量读。
    可见性过滤**前置**在容量/凭据/状态派生之前：不可见 Provider 不再产生任何
    运行时读，避免管理面把用户级 Provider 的开销也背在身上。

    拆分后的实现按职责分段落（读模型 / 可见性 / 运行时 enrich / 派生状态），
    各段顺序与原单体函数一致（同一事务、同一批查询）。
    """
    from src.kernel.db_registry import cursor_for
    with cursor_for("mgmt") as c:
        _q = (q or "").strip()
        # Provider 行与 Worker 绑定各一条 IN（唯一数据访问口，列/排序只写一次）。
        out = _inventory_provider_payloads(c, _q)
    # ── 可见性过滤前置 ────────────────────────────────────────────────────
    # 先按凭据 scope 的 admin_visible 策略收窄 Provider（凭据 scope/owner 一条 IN），
    # 再算容量/凭据/状态：不可见 Provider 不再产生运行时读。
    _scopes, _scope_ok = _inventory_credential_scopes(out)
    _inventory_apply_credential_ref_state(out, _scopes, _scope_ok)
    out = _inventory_filter_visible(out, _scopes, _scope_ok)
    _pids = [p["provider_id"] for p in out]
    # ── 批量 enrich：凭据清单 / 在线引擎 / 容量 / 模板引擎（各一次）──────────
    _enrich = _inventory_runtime_enrichment(out, _pids)
    _cred_map = _enrich["cred_map"]
    _online = _enrich["online"]
    _runtime_ok = _enrich["runtime_ok"]
    _inventory_apply_live_credential_state(out, _cred_map, _runtime_ok)
    _tpl_rows = _inventory_template_engine_rows(_pids)
    _inventory_apply_devbox_engine_fallback(out, _cred_map, _online, _tpl_rows)
    _inventory_apply_display_names(out, _cred_map)
    _flat = _inventory_flat_workers(out, _cred_map, _online)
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
    """Provider 与 Worker 解耦：只创建平台连接，不生成 credential/安装命令。"""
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
    except Exception as exc:  # noqa: BLE001
        log.warning("admin provider create audit failed: %s", exc)
    validation_info: dict = {}
    if platform == "devbox":
        # 新建 DevBox Provider 也从 pending 起步（Worker 校验前不得当 valid 派发）；
        # 非 DevBox（Cube 等）不做强制校验，行为不变。pending + 立即幂等入队
        # validate_cred，入队失败 log.error 并在响应体体现（不静默）。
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
    """修改 Provider 连接/容量/治理；对该 Provider 下所有 Worker 生效。"""
    # 管理面只管「平台可见的 global Provider」：用户级/隐藏 Provider 一律 404，
    # 否则 admin 端点可改别人的 endpoint/api_key_enc（横向越权）。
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
        # [旧 valid 失效] DevBox 接入配置实际变更 → 旧校验结论作废。Cube 等非
        # DevBox 平台不做强制校验，状态机行为不变（只改名称/治理/上限不触发）。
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
    except Exception as exc:  # noqa: BLE001
        log.warning("admin provider update audit failed: %s", exc)
    if _revalidate_needed:
        # pending + 幂等入队 validate_cred（无 Worker 时保持 queued，不伪造 valid）。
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
    # [能力门禁 2026-12-18] observe 也要 Worker 去平台列沙箱：同一套 executor 预检。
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
    except Exception as exc:  # noqa: BLE001
        log.warning("admin provider observe audit failed: %s", exc)
    return {"job_id": jid, "provider_id": provider_id, "job_type": "observe"}


class ProviderDeleteBody(BaseModel):
    confirm: bool = False



@router.delete("/sandbox-providers/{provider_id}", operation_id="admin_sandbox_provider_delete",
               summary="Delete an empty sandbox provider")
def admin_delete_provider(provider_id: str, body: ProviderDeleteBody = None,
                          admin: dict = Depends(require_admin)):
    """删除 Provider：必须先吊销/移除所有 Worker；有活跃沙箱 409/confirm。

    Provider 删除只允许在无 Worker 绑定时执行，模板与 engine binding 一并清理。
    """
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
    except Exception as exc:  # noqa: BLE001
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
    except Exception as exc:  # noqa: BLE001
        log.warning("admin provider delete audit failed: %s", exc)
    return {"provider_id": provider_id, "deleted": True, "active_sandboxes": active}
