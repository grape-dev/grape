"""Admin 全局 Worker：模板列表/发布/禁用/删除/清理 + scan / scan-jobs。

拆分自 global_workers_routes.py（A8）。模板生命周期与扫描任务（同步 scan 与
异步 scan job）同域；probe job 生命周期在 ``global_workers_probe``。
"""
from __future__ import annotations

import inspect
import json
from functools import wraps

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from src.api.deps import require_admin
from src.domains.mgmt.admin import global_workers_support as _support
from src.domains.mgmt.admin.global_workers_support import (
    _require_worker_executor,
    maintenance_purge_interval_sec,
    scan_job_retention_days,
    SCAN_JOB_TIMEOUT_SEC_DEFAULT,
    SCAN_JOB_TIMEOUT_SEC_FLOOR,
    WORKER_SCAN_TIMEOUT_SEC,
    _insert_ignore_verb,
    _redact_audit_error,
    _template_engine_names,
)
from src.kernel.background import spawn_background
from src.kernel.config import log
from src.kernel.env_values import env_float, env_int

router = APIRouter()

# 模板页签 15s 轮询只为取「每个模板最近一次 job」。worker_jobs 按 Provider 累积
# 全部 probe/scan 历史，不设上限时这条列表读会随历史线性放大（评审 F5：加 LIMIT）。
# 500 条覆盖「模板数 × 最近若干轮」的常见规模；更老的 job 只影响历史回看，不影响
# 每个模板的最近一次状态（ORDER BY created_at DESC 保证最近行优先进入窗口）。
# 值 = 500；来源：e) 四源未命中（不构成来源）→ 待定（见 docs/issue-7754/pending-values.md 对应项的测量方法）；实测状态：未测（模板数分布
#   与页签轮询窗口实测后定档，见 §10.22.13）。
# env TEMPLATE_JOB_LOOKUP_LIMIT：空白/非法回落 500，<1 夹紧。
_TEMPLATE_JOB_LOOKUP_LIMIT = 500


def template_job_lookup_limit() -> int:
    """模板页签「最近一次 job」查询窗口（调用时解析 env）。"""
    return env_int("TEMPLATE_JOB_LOOKUP_LIMIT", _TEMPLATE_JOB_LOOKUP_LIMIT, minimum=1)


# C3：失败留痕的错误文本统一脱敏（实现见 global_workers_support._redact_audit_error）。
def _audit_job_action(action: str, failed_action: str = ""):
    """C3：管理面作业写操作审计（成功与失败都留痕，失败用独立 action）。"""
    def _decorator(fn):
        @wraps(fn)
        def _wrapped(*args, **kwargs):
            # 审计上下文提取本身失败也不得阻断业务：退化为空 actor/对象。
            try:
                bound = inspect.signature(fn).bind_partial(*args, **kwargs)
                admin = bound.arguments.get("admin") or {}
                provider_id = str(bound.arguments.get("provider_id") or "")
                object_id = str(bound.arguments.get("tpl_id")
                                or bound.arguments.get("job_id")
                                or bound.arguments.get("template_id") or "")
            except Exception as _bind_e:  # noqa: BLE001 - 只影响审计粒度
                log.warning(f"{action} audit context unavailable: {_bind_e}")
                admin, provider_id, object_id = {}, "", ""
            try:
                result = fn(*args, **kwargs)
            except Exception as exc:  # noqa: BLE001 - 审计后原样抛出
                _write_job_audit(action, admin, provider_id, {}, exc, object_id,
                                 failed_action)
                raise
            _write_job_audit(action, admin, provider_id,
                             result if isinstance(result, dict) else {}, None,
                             object_id, failed_action)
            return result
        return _wrapped
    return _decorator


def _write_job_audit(action: str, admin: dict, provider_id: str,
                     result: dict, error: Exception | None,
                     object_id: str = "", failed_action: str = "") -> None:
    try:
        from src.domains.mgmt.auth.audit import log_audit
        _failed = error is not None
        _result = result or {}
        _event_type = (failed_action or action) if _failed else action
        detail = {
            # 失败行用独立 action（admin_template_publish_failed），成功/失败可分别检索。
            "action": _event_type,
            "provider_id": provider_id,
            "object_id": object_id,
            "template_id": str(_result.get("template_id") or object_id or ""),
            "job_id": str(_result.get("job_id") or ""),
            "actor": str(admin.get("username") or ""),
            "admin": str(admin.get("username") or ""),
            "operator": str(admin.get("username") or ""),
            "outcome": "failed" if _failed else "ok",
        }
        if _failed:
            detail["result"] = {"outcome": "failed"}
            detail["error"] = _redact_audit_error(error)
        else:
            detail["result"] = {
                k: _result[k] for k in ("review_status", "engines", "status",
                                        "worker_job_id", "job_id")
                if k in _result}
        log_audit(_event_type, operator_id=admin.get("id"),
                  user_id=str(admin.get("id") or ""), detail=detail)
    except Exception as _audit_e:  # noqa: BLE001 - 审计失败不阻断管理操作
        log.warning(f"{action} audit failed: {_audit_e}")


class TemplatePublishBody(BaseModel):
    engine_types: list[str] = Field(default_factory=list)
    force: bool = False


@router.get("/global-workers/{provider_id}/templates",
            operation_id="admin_global_templates_list",
            summary="List templates for a global provider")
def admin_list_templates(provider_id: str, admin: dict = Depends(require_admin)):
    _support.facade()._require_global_provider(provider_id)
    from src.kernel.db_registry import cursor_for
    with cursor_for("mgmt") as c:
        c.execute("SELECT id, template_id, name, alias, engines, enabled, source, review_status, "
                  "visibility, last_check_status, probe_status, probe_error, last_probe_at, template_uid, "
                  "source_status, last_seen_at, source_checked_at "
                  "FROM grape_t_sandbox_templates WHERE provider_id=? ORDER BY created_at DESC",
                  (provider_id,))
        rows = c.fetchall()
    templates = [
        {"id": r[0], "template_id": r[1], "name": r[2], "alias": r[3],
         "engines": _template_engine_names(r[4]),
         "enabled": bool(r[5]), "source": r[6], "review_status": r[7],
         "visibility": r[8], "last_check_status": r[9],
         "probe_status": r[10] or "pending", "probe_error": r[11] or "",
         "last_probe_at": r[12] or "", "template_uid": r[13] or "",
         "source_status": (r[14] if len(r) > 14 else "") or "unknown",
         "last_seen_at": (r[15] if len(r) > 15 else ""),
         "source_checked_at": (r[16] if len(r) > 16 else "")}
        for r in rows]
    # 页面刷新后恢复异步 Probe：每个模板带最近一次 job 的 id/status
    try:
        from src.kernel.session_manager import db as _db
        from src.kernel.session_manager import db_lock as _db_lock
        with _db_lock:
            _c = _db.cursor()
            # [G3] 除 id/status 外，把「谁认领/第几次/何时开始」一起带出：历史缓存分支
            # 曾 INSERT 过一条无 claimed_by、attempt=0 的 synthesized succeeded job，
            # 页面必须能把它标注成“无 Worker 台账”，不能显示成正常探测成功。
            try:
                _c.execute("SELECT template_db_id, id, status, claimed_by, attempt, started_at "
                           "FROM grape_t_sandbox_worker_jobs "
                           "WHERE provider_id=? ORDER BY created_at DESC LIMIT ?",
                           (provider_id, template_job_lookup_limit()))
                _rows_probe = _c.fetchall() or []
            except Exception as _col_e:  # noqa: BLE001 - 旧库缺列（运维差异）时退回基础列
                log.debug(f"probe job extended columns unavailable provider={provider_id}: {_col_e}")
                # 旧库缺列时退回基础列：归属字段留空，标记自然不成立（不伪造）。
                _c.execute("SELECT template_db_id, id, status FROM grape_t_sandbox_worker_jobs "
                           "WHERE provider_id=? ORDER BY created_at DESC LIMIT ?",
                           (provider_id, template_job_lookup_limit()))
                _rows_probe = [(r[0], r[1], r[2], "", 0, "") for r in (_c.fetchall() or [])]
            _probe_map = {}
            for _row_probe in _rows_probe:
                _tid = _row_probe[0]
                if _tid not in _probe_map:
                    _probe_map[_tid] = (_row_probe[1], _row_probe[2],
                                        str(_row_probe[3] or ""), int(_row_probe[4] or 0),
                                        str(_row_probe[5] or ""))
        for _t in templates:
            _pj = _probe_map.get(str(_t["id"]))
            if _pj:
                _t["probe_job_id"], _t["probe_job_status"] = _pj[0], _pj[1]
                _t["probe_claimed_by"] = _pj[2]
                _t["probe_attempt"] = _pj[3]
                _t["probe_started_at"] = _pj[4]
                # 历史合成记录判据：succeeded + 无 claimed_by + attempt=0。
                _t["probe_legacy_synthetic"] = bool(
                    str(_pj[1] or "") == "succeeded" and not _pj[2] and _pj[3] == 0)
    except Exception as _pj_e:  # noqa: BLE001 - 列表页附加信息降级，不阻断模板列表
        log.debug(f"probe job info skipped provider={provider_id}: {_pj_e}")
    for _t in templates:
        _t.setdefault("probe_claimed_by", "")
        _t.setdefault("probe_attempt", 0)
        _t.setdefault("probe_started_at", "")
        _t.setdefault("probe_legacy_synthetic", False)
    # 与用户 API 共用同一套模板可用性判定（两个 API，一套模型）。
    from src.domains.mgmt.sandbox_template_model import apply_template_model
    templates = [apply_template_model(t) for t in templates]
    return {"templates": templates}


def _scan_soft_reason(provider_id: str) -> str:
    """管理台扫描入口：无在线 Worker/能力暂不匹配时返回软入队 reason，否则空串。

    管理台内部入口无执行器/能力不匹配均软入队；已发布 settings 端点无执行器软入队、能力不匹配仍 409。
    """
    # 调用时解析（facade 兼容面可 patch；不在导入期固化函数对象）
    from src.domains.mgmt.admin import global_workers_support as _gws
    try:
        _gws._require_worker_executor(
            provider_id, error_code="NO_SCAN_EXECUTOR",
            message="no online Worker bound to this provider; scan is Worker-pull only")
    except HTTPException as _exc:
        if int(getattr(_exc, "status_code", 0) or 0) != 409:
            raise
        _detail = getattr(_exc, "detail", None) or {}
        return str(_detail.get("error_code") or "NO_SCAN_EXECUTOR")
    return ""


def _enqueue_scan_job_reusing_active(provider_id: str, created_by: str) -> dict:
    """软入队 scan job：同 Provider 已有 queued/running 则复用，否则 dedupe 入队。"""
    from src.domains.mgmt.public import enqueue_sandbox_worker_job
    from src.kernel.session_manager import db, db_lock

    with db_lock:
        c = db.cursor()
        c.execute("SELECT id, status FROM grape_t_sandbox_worker_jobs "
                  "WHERE provider_id=? AND job_type=? AND status IN ('queued','running') "
                  "ORDER BY created_at DESC LIMIT 1", (provider_id, SCAN_JOB_TYPE))
        _active = c.fetchone()
        if _active:
            return {"job_id": _active[0], "status": _active[1], "reused": True}
    job_id = enqueue_sandbox_worker_job(
        provider_id, SCAN_JOB_TYPE, created_by=created_by, dedupe_active=True)
    return {"job_id": job_id, "status": "queued", "reused": False}


@router.post("/global-workers/{provider_id}/scan-templates",
             operation_id="admin_global_templates_scan",
             summary="Scan a provider and import new templates as draft")
@_audit_job_action("admin_templates_scanned")
def admin_scan_templates(provider_id: str, admin: dict = Depends(require_admin)):
    """同步模板扫描（Worker pull）：入队 scan job 并等待 Worker 回执。

    唯一执行面 = Worker（文档 §10.23）：控制面不再 import adapter / 调
    ``list_templates``。无在线 Worker 或平台能力暂不匹配时按 兼容改造 软入队：
    正常返回 200 + status=queued + additive reason（job 等 Worker 上线/能力
    补齐后 claim），不再直接 409。Worker 回执后用 mgmt 侧
    ``reconcile_sandbox_scan_result`` 落库（纯 DB 写），并把真实
    added/disabled/updated 回填到响应（旧实现 worker 分支恒 added=0）。
    """
    _support.facade()._require_global_provider(provider_id)
    from src.domains.mgmt.public import (
        reconcile_sandbox_scan_result,
        run_sandbox_worker_job,
    )
    # 兼容改造：管理台扫描入口改为入队即返回（additive 200/queued），
    # 无在线 Worker 或平台能力暂不匹配都不再直接 409；job 留队列等 Worker
    # 上线/能力补齐后 claim。已发布 settings 端点无执行器软入队、能力不匹配仍 409。
    _soft_reason = _scan_soft_reason(provider_id)
    if _soft_reason:
        _soft = _enqueue_scan_job_reusing_active(
            provider_id, created_by=(admin.get("username") or "admin"))
        return {"scanned": 0, "valid": 0, "added": 0, "disabled": 0, "updated": 0,
                "worker_job_id": _soft["job_id"], "job_id": _soft["job_id"],
                "status": _soft["status"], "reused": _soft["reused"],
                "reason": _soft_reason, "executor": "worker"}
    _r = run_sandbox_worker_job(provider_id, "scan",
                                created_by=(admin.get("username") or "admin"),
                                timeout_sec=WORKER_SCAN_TIMEOUT_SEC,
                                pending_on_timeout=True,
                                reply_wait_sec=0)
    if _r.get("pending"):
        # A4：请求内等待上界到点（Worker 慢/卡住）→ 契约零破坏的 additive queued。
        return {"scanned": 0, "valid": 0, "added": 0, "disabled": 0, "updated": 0,
                "worker_job_id": _r.get("job_id"), "job_id": _r.get("job_id"),
                "status": "queued",
                "reason": "WORKER_REPLY_PENDING", "executor": "worker"}
    if not _r.get("ok"):
        raise HTTPException(status_code=502, detail={"code": 502, "error_code": "SCAN_FAILED",
                          "message": _r.get("error") or "worker scan failed"})
    _res = _r.get("result") or {}
    _counts = reconcile_sandbox_scan_result(
        provider_id, _res.get("templates") or [],
        actor=f"worker-scan:{admin.get('username') or 'admin'}")
    if _r.get("job_id"):
        _record_scan_counts(str(_r["job_id"]), _counts)
    return {"scanned": int(_counts.get("scanned") or 0),
            "valid": int(_counts.get("valid") or 0),
            "added": int(_counts.get("added") or 0),
            "disabled": int(_counts.get("disabled") or 0),
            "updated": int(_counts.get("updated") or 0),
            "worker_job_id": _r.get("job_id"),
            "executor": "worker"}


@router.post("/global-workers/{provider_id}/templates/{tpl_id}/publish",
             operation_id="admin_global_template_publish",
             summary="Publish a global template and bind engines")
@_audit_job_action("admin_template_published", "admin_template_publish_failed")
def admin_publish_template(provider_id: str, tpl_id: str, body: TemplatePublishBody,
                           admin: dict = Depends(require_admin)):
    _support.facade()._require_global_provider(provider_id)
    from datetime import datetime, timezone

    from src.domains.contracts.sandbox_jobs_contract import engine_types
    from src.kernel.sandbox_uid import new_row_uid
    from src.kernel.session_manager import db, db_lock

    # A：不直连 runtime.engine_strategies 的内部注册表；engine_types() 返回
    # 注册表键的只读快照，set(...) 成员判定与原 ENGINE_REGISTRY 键判定等价。
    _engine_types = set(engine_types())
    engines = []
    for e in (body.engine_types or []):
        e = (e or "").strip()
        if e and e in _engine_types and e not in engines:
            engines.append(e)
    now = datetime.now(timezone.utc).isoformat()
    _verb = _insert_ignore_verb()
    with db_lock:
        c = db.cursor()
        c.execute("SELECT id, probe_status, engines, review_status, source_status "
                  "FROM grape_t_sandbox_templates WHERE id=? AND provider_id=?",
                  (tpl_id, provider_id))
        _tpl = c.fetchone()
        if not _tpl:
            raise HTTPException(status_code=404, detail={"code": 404, "error_code": "TEMPLATE_NOT_FOUND",
                              "message": "template not found"})
        _rv, _src = str(_tpl[3] or 'draft'), str(_tpl[4] or 'unknown')
        if _rv in ("offline", "offline_pending", "needs_reprobe", "deprecated"):
            raise HTTPException(status_code=409, detail={"code": 409, "error_code": "TEMPLATE_OFFLINE",
                              "message": f"template lifecycle={_rv}; re-probe and publish after source recovers"})
        if not body.force and str(_tpl[1] or '') != 'ok':
            raise HTTPException(status_code=409, detail={"code": 409, "error_code": "PROBE_REQUIRED",
                              "message": "template probe is not ok; run probe first or force=true"})
        # 未显式指定引擎时沿用 Probe 结果；两者都为空说明模板没有可用 Agent，拒绝发布。
        _stored = []
        try:
            for e in (json.loads(_tpl[2]) if _tpl[2] else []):
                name = e.get("engine") if isinstance(e, dict) else e
                name = (name or "").strip()
                if name and name in _engine_types and name not in _stored:
                    _stored.append(name)
        except (ValueError, TypeError, AttributeError):
            _stored = []
        if not engines:
            engines = _stored
        if not engines:
            raise HTTPException(status_code=400, detail={"code": 400, "error_code": "NO_ENGINES",
                              "message": "template has no detected engines; probe first"})
        if _src in ("failed", "missing", "deleted"):
            raise HTTPException(status_code=409, detail={"code": 409, "error_code": "TEMPLATE_SOURCE_NOT_READY",
                              "message": f"template source_status={_src}; cannot publish"})
        c.execute("UPDATE grape_t_sandbox_templates SET review_status='published', enabled=1, "
                  "engines=?, updated_at=?, updated_by=? WHERE id=?",
                  (json.dumps(engines, ensure_ascii=False), now, admin.get("username") or "", tpl_id))
        # 引擎绑定一次 executemany 落库（CS4-13：持锁循环里不再逐引擎两次往返）。
        # ``engines`` 上面已去重，逐行 INSERT + UPDATE 与本处批量等价，行顺序不影响结果。
        if engines:
            c.executemany(
                f"{_verb} INTO grape_t_engine_template_binding "
                "(id, provider_id, engine_type, template_id, status, created_at, updated_at) "
                "VALUES (?,?,?,?,?,?,?)",
                [(new_row_uid(), provider_id, e, tpl_id, "active", now, now)
                 for e in engines])
            # disable→publish 必须恢复运行面：幂等插入不会更新已存在行。
            c.executemany(
                "UPDATE grape_t_engine_template_binding SET status='active', updated_at=? "
                "WHERE provider_id=? AND engine_type=? AND template_id=? AND status!='manual'",
                [(now, provider_id, e, tpl_id) for e in engines])
            c.executemany(
                "DELETE FROM grape_t_engine_template_binding_suppressions "
                "WHERE provider_id=? AND engine_type=? AND template_id=?",
                [(provider_id, e, tpl_id) for e in engines])
        db.commit()
    return {"template_id": tpl_id, "review_status": "published", "engines": engines}


@router.post("/global-workers/{provider_id}/templates/{tpl_id}/disable",
             operation_id="admin_global_template_disable",
             summary="Disable a global template")
def admin_disable_template(provider_id: str, tpl_id: str, admin: dict = Depends(require_admin)):
    _support.facade()._require_global_provider(provider_id)
    from datetime import datetime, timezone

    from src.kernel.session_manager import db, db_lock
    now = datetime.now(timezone.utc).isoformat()
    with db_lock:
        c = db.cursor()
        c.execute("SELECT id, template_id FROM grape_t_sandbox_templates WHERE id=? AND provider_id=?",
                  (tpl_id, provider_id))
        _tplrow = c.fetchone()
        if not _tplrow:
            raise HTTPException(status_code=404, detail={"code": 404, "error_code": "TEMPLATE_NOT_FOUND",
                              "message": "template not found"})
        c.execute("UPDATE grape_t_sandbox_templates SET review_status='disabled', enabled=0, "
                  "updated_at=?, updated_by=? WHERE id=?",
                  (now, admin.get("username") or "", tpl_id))
        c.execute("UPDATE grape_t_engine_template_binding SET status='disabled', updated_at=? "
                  "WHERE provider_id=? AND template_id=? AND status!='manual'",
                  (now, provider_id, tpl_id))
        db.commit()
    # runtime 域归属，不得由 mgmt 直写 agent_runtimes
    try:
        from src.domains.contracts.sandbox_jobs_contract import admin_offline_provider_runtimes
        admin_offline_provider_runtimes(str(provider_id), str(_tplrow[1] or ""), now)
    except Exception as _off_e:  # noqa: BLE001
        log.warning(f"disable template runtime offline failed provider={provider_id}: {_off_e}")
    try:
        from src.domains.mgmt.auth.audit import log_audit
        log_audit("admin_template_disabled", operator_id=admin.get("id"),
                  user_id=str(admin.get("id") or ""),
                  detail={"provider_id": str(provider_id), "template_id": str(tpl_id),
                          "template_uid": str(_tplrow[1] or ""), "action": "disable_template"})
    except Exception as _audit_e:  # noqa: BLE001
        log.warning(f"disable template audit failed: {_audit_e}")
    return {"template_id": tpl_id, "review_status": "disabled", "enabled": False}


@router.delete("/global-workers/{provider_id}/templates/{tpl_id}",
               operation_id="admin_global_template_delete",
               summary="Delete a template that no longer exists on the platform")
def admin_delete_template(provider_id: str, tpl_id: str,
                          admin: dict = Depends(require_admin)):
    """Remove a stale template row (platform source missing/failed).

    Guard: a published template whose source is still ready is in use and must be
    disabled first; otherwise deletes row + engine bindings. Never touches the
    platform.
    """
    _support.facade()._require_global_provider(provider_id)
    from datetime import datetime, timezone

    from src.kernel.session_manager import db, db_lock
    now = datetime.now(timezone.utc).isoformat()
    with db_lock:
        c = db.cursor()
        c.execute("SELECT id, template_id, name, review_status, source_status "
                  "FROM grape_t_sandbox_templates WHERE id=? AND provider_id=?",
                  (tpl_id, provider_id))
        row = c.fetchone()
        if not row:
            raise HTTPException(status_code=404, detail={
                "code": 404, "error_code": "TEMPLATE_NOT_FOUND",
                "message": "template not found"})
        _in_use = (str(row[3] or "") == "published"
                   and str(row[4] or "") == "ready")
        if _in_use:
            raise HTTPException(status_code=409, detail={
                "code": 409, "error_code": "TEMPLATE_IN_USE",
                "message": "published template still exists on the platform; disable it first"})
        c.execute("DELETE FROM grape_t_engine_template_binding "
                  "WHERE provider_id=? AND template_id=?", (provider_id, tpl_id))
        from src.domains.mgmt.public import record_sandbox_template_tombstone
        from src.kernel.db_errors import DB_ERRORS
        try:
            record_sandbox_template_tombstone(
                provider_id, str(row[1] or ""),
                created_by=str(admin.get("username") or "admin"),
                now=now, cursor=c)
        except DB_ERRORS as _tomb_e:  # 旧库无墓碑表时保持删除
            log.warning(f"admin delete template tombstone failed: {_tomb_e}")
        c.execute("DELETE FROM grape_t_sandbox_templates WHERE id=? AND provider_id=?",
                  (tpl_id, provider_id))
        db.commit()
    try:
        from src.domains.mgmt.auth.audit import log_audit
        log_audit("admin_template_deleted", operator_id=admin.get("id"),
                  user_id=str(admin.get("id") or ""),
                  detail={"provider_id": str(provider_id), "template_id": str(tpl_id),
                          "template_uid": str(row[1] or ""), "action": "delete_template"})
    except Exception as _audit_e:  # noqa: BLE001
        log.warning(f"delete template audit failed: {_audit_e}")
    return {"deleted": True, "template_id": tpl_id,
            "template_ref": str(row[1] or ""), "name": str(row[2] or ""),
            "deleted_at": now}


# 单条 IN 的参数上限（SQLite 默认 999）：超过则分块，仍是常数级往返。
# 值 = 500；来源：b) 引擎约束派生——SQLite 默认参数上限 999 留余量；
#   实测状态：未测（分块大小对删除耗时的影响待实测，见 §10.22.13）。
# env TEMPLATE_DELETE_CHUNK：空白/非法回落 500，<1 夹紧。
_TEMPLATE_DELETE_CHUNK = 500


def template_delete_chunk() -> int:
    """批量删除的 IN 分块大小（调用时解析 env；不得为 0）。"""
    return env_int("TEMPLATE_DELETE_CHUNK", _TEMPLATE_DELETE_CHUNK, minimum=1)


def _delete_templates_bulk(c, provider_id: str, tpl_ids: list) -> None:
    """按 id 批量删除模板行与其引擎绑定（IN 分块，替换持锁逐行 DELETE）。

    与逐行 ``DELETE ... WHERE provider_id=? AND template_id=?`` 等价：删除条件相同
    （provider_id + 模板 id）、幂等、无返回值被使用；分块只避免单条 IN 超过参数上限，
    块内/块间顺序不影响最终库状态。
    """
    _ids = [x for x in (tpl_ids or []) if x]
    _chunk_size = template_delete_chunk()
    from src.domains.mgmt.public import record_sandbox_template_tombstone
    from datetime import datetime, timezone
    _now_tomb = datetime.now(timezone.utc).isoformat()
    for _start in range(0, len(_ids), _chunk_size):
        _chunk = _ids[_start:_start + _chunk_size]
        _ph = ",".join("?" * len(_chunk))
        c.execute("SELECT id, template_id FROM grape_t_sandbox_templates "
                  "WHERE provider_id=? AND id IN (" + _ph + ")",
                  (provider_id, *_chunk))
        for _probe_row in (c.fetchall() or []):
            from src.kernel.db_errors import DB_ERRORS as _DB_ERRORS
            try:
                record_sandbox_template_tombstone(
                    provider_id, str(_probe_row[1] or ""),
                    created_by="admin", now=_now_tomb, cursor=c)
            except _DB_ERRORS as _tomb_e:  # 旧库无墓碑表时保持删除
                log.warning(f"bulk delete tombstone failed: {_tomb_e}")
        c.execute("DELETE FROM grape_t_engine_template_binding "
                  "WHERE provider_id=? AND template_id IN (" + _ph + ")",
                  (provider_id, *_chunk))
        c.execute("DELETE FROM grape_t_sandbox_templates "
                  "WHERE provider_id=? AND id IN (" + _ph + ")",
                  (provider_id, *_chunk))


@router.post("/global-workers/{provider_id}/templates/cleanup-missing",
             operation_id="admin_global_templates_cleanup_missing",
             summary="Delete all templates whose platform source is missing")
def admin_cleanup_missing_templates(provider_id: str,
                                    admin: dict = Depends(require_admin)):
    """Bulk cleanup for source_status='missing' rows that are not in use."""
    _support.facade()._require_global_provider(provider_id)
    from src.kernel.session_manager import db, db_lock
    removed = []
    with db_lock:
        c = db.cursor()
        c.execute("SELECT id, template_id, name FROM grape_t_sandbox_templates "
                  "WHERE provider_id=? AND source_status='missing' "
                  "AND NOT (review_status='published' AND source_status='ready')",
                  (provider_id,))
        rows = c.fetchall()
        # 批量删除（CS4-13）：逐行 DELETE×2 收敛成每块两条 IN 语句；
        # removed 仍按 SELECT 的原始顺序拼装，响应顺序不变。
        _delete_templates_bulk(c, provider_id, [r[0] for r in rows])
        for _rid, _ref, _name in rows:
            removed.append({"template_id": str(_rid), "template_ref": str(_ref or ""),
                            "name": str(_name or "")})
        db.commit()
    if removed:
        try:
            from src.domains.mgmt.auth.audit import log_audit
            log_audit("admin_template_cleanup_missing", operator_id=admin.get("id"),
                      user_id=str(admin.get("id") or ""),
                      detail={"provider_id": str(provider_id),
                              "action": "cleanup_missing_templates",
                              "count": len(removed)})
        except Exception as _audit_e:  # noqa: BLE001
            log.warning(f"cleanup missing templates audit failed: {_audit_e}")
    return {"deleted": len(removed), "templates": removed}


class ScanJobResponse(BaseModel):
    job_id: str
    status: str


_SCAN_JOB_COLS = ("id, provider_id, status, scan_total, scan_done, scan_failed, error, "
                  "created_by, created_at, updated_at, scan_added, scan_disabled, scan_updated")

SCAN_JOB_TYPE = "scan"


def _scan_job_row(job_id: str):
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        c.execute(f"SELECT {_SCAN_JOB_COLS} FROM grape_t_sandbox_worker_jobs "
                  "WHERE id=? AND job_type=?", (job_id, SCAN_JOB_TYPE))
        return c.fetchone()


def _scan_job_payload(row) -> dict:
    if not row:
        return {}
    return {"job_id": row[0], "provider_id": row[1], "status": row[2] or "",
            "total": int(row[3] or 0), "done": int(row[4] or 0), "failed": int(row[5] or 0),
            "error": row[6] or "", "created_by": row[7] or "", "created_at": row[8] or "",
            "updated_at": row[9] or "", "added": int(row[10] or 0),
            "disabled": int(row[11] or 0), "updated": int(row[12] or 0),
            "executor": "worker"}


def _record_scan_counts(job_id: str, counts: dict) -> None:
    from datetime import datetime, timezone

    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        c.execute("UPDATE grape_t_sandbox_worker_jobs SET scan_total=?, scan_done=?, "
                  "scan_failed=?, scan_added=?, scan_disabled=?, scan_updated=?, updated_at=? "
                  "WHERE id=? AND job_type=?",
                  (int(counts.get("scanned") or 0), int(counts.get("valid") or 0),
                   0, int(counts.get("added") or 0), int(counts.get("disabled") or 0),
                   int(counts.get("updated") or 0),
                   datetime.now(timezone.utc).isoformat(), job_id, SCAN_JOB_TYPE))
        db.commit()


def _reconcile_scan_job(job_id: str, provider_id: str, admin: dict, result: dict) -> dict:
    from src.domains.mgmt.public import reconcile_sandbox_scan_result
    counts = reconcile_sandbox_scan_result(
        provider_id, (result or {}).get("templates") or [],
        actor=f"worker-scan:{admin.get('username') or 'admin'}")
    _record_scan_counts(job_id, counts)
    return counts


# 轮询退避：0.2 -> 0.4 -> 0.8 -> 1.6s 封顶。退避只决定「多久看一次状态」，
# 不改变总超时口径（仍由 WORKER_SCAN_TIMEOUT_SEC 决定）。
# 值 = 0.2 / 1.6；来源：c) 沿用既有同口径（合并前用例断言 0.2→1.6 指数退避）；
#   实测状态：未测（按 Worker 回执 p95 与 DB 轮询成本实测后定档，见 §10.22.13）。
# env SCAN_WAIT_BACKOFF_FIRST_SEC / SCAN_WAIT_BACKOFF_MAX_SEC：env_float，下限 0.01；
#   封顶值不得小于首档（否则退避一开始就取封顶）。
_SCAN_WAIT_BACKOFF_FIRST_SEC = 0.2
_SCAN_WAIT_BACKOFF_MAX_SEC = 1.6


def scan_wait_backoff_first_sec() -> float:
    """轮询退避首档（秒）：env ``SCAN_WAIT_BACKOFF_FIRST_SEC``（下限 0.01）。"""
    return env_float("SCAN_WAIT_BACKOFF_FIRST_SEC", _SCAN_WAIT_BACKOFF_FIRST_SEC,
                     minimum=0.01)


def scan_wait_backoff_max_sec() -> float:
    """轮询退避封顶（秒）：env ``SCAN_WAIT_BACKOFF_MAX_SEC``，且不小于首档。"""
    _first = scan_wait_backoff_first_sec()
    return max(_first, env_float("SCAN_WAIT_BACKOFF_MAX_SEC",
                                 _SCAN_WAIT_BACKOFF_MAX_SEC, minimum=0.01))


def _wait_scan_job(job_id: str, provider_id: str, admin: dict,
                   stop_event=None) -> None:
    """Wait for the Worker report, then reconcile templates and record scan counts.

    轮询改为指数退避（0.2s 起、1.6s 封顶）+ 可取消：``stop_event`` 被置位
    （进程关停 / 调用方主动取消）时立即退出，不再空转到总超时；总超时不变
    （``WORKER_SCAN_TIMEOUT_SEC``，下限 5s），日志保留「第 N 次等待」。
    """
    import time
    from datetime import datetime, timezone

    from src.domains.mgmt.public import get_sandbox_worker_job
    from src.kernel.session_manager import db, db_lock
    deadline = time.time() + max(5, int(WORKER_SCAN_TIMEOUT_SEC or 120))
    _delay = scan_wait_backoff_first_sec()
    _delay_cap = scan_wait_backoff_max_sec()
    _attempt = 0
    while time.time() < deadline:
        if stop_event is not None and stop_event.is_set():
            log.info(f"[scan] 第 {_attempt} 次等待后取消 job={job_id} type={SCAN_JOB_TYPE}")
            return
        _attempt += 1
        log.debug(f"[scan] 第 {_attempt} 次等待 job={job_id} type={SCAN_JOB_TYPE} "
                  f"interval={_delay:.1f}s")
        job = get_sandbox_worker_job(job_id) or {}
        _st = str(job.get("status") or "")
        if _st == "succeeded":
            # report 侧（P1-5 业务推进）已在终态前完成 reconcile + 计数回写，结果里
            # 带 ``scan`` 计数快照；这里再跑一次会拿「模板已落库」的快照把 added
            # 重算成 0 并覆盖第一次的正确计数。只对没有 writeback 标记的 succeeded
            # 行（旁路写终态/历史行）兜底 reconcile。
            _res = job.get("result") or {}
            if not (isinstance(_res, dict) and isinstance(_res.get("scan"), dict)):
                _reconcile_scan_job(job_id, provider_id, admin, _res)
            return
        if _st in ("failed", "dead_letter", "cancelled"):
            return
        time.sleep(_delay)
        _delay = min(_delay * 2, _delay_cap)
    log.warning(f"[scan] wait timed out job={job_id} type={SCAN_JOB_TYPE}; "
                f"leave status to lease recovery")


def _scan_wait_error_sink(job_id: str, provider_id: str, admin: dict):
    """扫描等待后台任务的失败留痕函数（沿用 admin 作业审计通道，不新建表）。"""
    def _sink(exc: BaseException, name: str) -> None:
        _write_job_audit("admin_scan_job_wait_failed", admin, provider_id,
                         {"job_id": job_id}, exc, job_id)
    return _sink


@router.post("/global-workers/{provider_id}/scan-jobs", operation_id="admin_global_scan_job_create",
             summary="Enqueue an async template scan job", status_code=202)
@_audit_job_action("admin_scan_job_enqueued")
def admin_create_scan_job(provider_id: str, admin: dict = Depends(require_admin)):
    """异步扫描：返回 job_id；同 Provider 已有 queued/running 任务时复用。

    兼容改造：管理台内部入口改为软入队；无在线 Worker 或平台能力暂不匹配时不
    直接 409，正常落 queued job（additive reason 字段），等 Worker 上线/能力
    补齐后 claim。在线可用 Worker 时仍保留原有后台等待审计路径。
    """
    from src.kernel.session_manager import db, db_lock

    # 调用时解析（facade 兼容面可 patch；不在导入期固化函数对象）
    _soft_reason = _scan_soft_reason(provider_id)
    with db_lock:
        c = db.cursor()
        c.execute("SELECT id FROM grape_t_sandbox_provider_config WHERE id=?", (provider_id,))
        if not c.fetchone():
            raise HTTPException(status_code=404, detail={"code": 404, "error_code": "PROVIDER_NOT_FOUND",
                              "message": "provider not found"})
    _scan = _enqueue_scan_job_reusing_active(
        provider_id, created_by=(admin.get("username") or "admin"))
    if _soft_reason:
        # 无可用执行器：只落队列，不启动等待线程（否则线程必超时并写失败审计）。
        return {"job_id": _scan["job_id"], "status": _scan["status"],
                "reused": _scan["reused"], "reason": _soft_reason}
    if _scan["reused"]:
        return {"job_id": _scan["job_id"], "status": _scan["status"], "reused": True}
    job_id = _scan["job_id"]
    # 统一后台任务包装（保存句柄 / 捕获异常 / 失败写审计），不再裸起 daemon 线程：
    # 裸线程的异常会随线程结束静默消失，等待失败只能事后翻日志。
    spawn_background(_wait_scan_job, job_id, provider_id, admin,
                     name=f"scan-wait:{job_id}"[:60],
                     on_error=_scan_wait_error_sink(job_id, provider_id, admin))
    return {"job_id": job_id, "status": "queued", "reused": False}


# A7：scan job 台账的保留期清理节流。与 probe 事件清理挂在同一个维护循环上
# （global_workers_probe._maybe_purge_probe_events），并共用本模块的
# _SCAN_JOB_PURGE_LAST——入口再多（维护循环 / scan 状态轮询）清理频率仍是 1h 一次。
_SCAN_JOB_PURGE_LAST = 0.0


def _scan_job_retention_days() -> int:
    """scan job 保留天数：SCAN_JOB_RETENTION_DAYS 优先，否则复用 PROBE_EVENT_RETENTION_DAYS。

    解析收口到 ``global_workers_support.scan_job_retention_days``（空白/非法回落 30 天，
    <1 按 1 天收敛；与 purge_sandbox_worker_job_events 的 max(1, ...) 一致）。清理只删
    终态行，不存在「关掉清理」的运维诉求，静默关闭会让表重新无界增长。
    """
    return scan_job_retention_days()


def _maybe_purge_scan_jobs() -> None:
    """节流执行 scan job 台账保留期清理（A7）：只删终态行，活跃行永不按时间删。"""
    global _SCAN_JOB_PURGE_LAST
    import time
    now = time.time()
    if now - _SCAN_JOB_PURGE_LAST < maintenance_purge_interval_sec():
        return
    _SCAN_JOB_PURGE_LAST = now
    try:
        from src.domains.mgmt.public import purge_sandbox_scan_jobs
        _days = _scan_job_retention_days()
        n = purge_sandbox_scan_jobs(_days)
        if n:
            log.info(f"scan jobs purged: {n} (retention={_days}d)")
    except Exception as e:  # noqa: BLE001 - 保留期清理失败不得影响请求/维护主流程
        log.warning(f"scan job purge failed: {e}")


def _expire_stale_scan_jobs(provider_id: str = "") -> int:
    """Lease-based recovery: requeue expired scan leases, dead-letter exhausted jobs."""
    import os
    from datetime import datetime, timedelta, timezone

    from src.kernel.session_manager import db, db_lock
    now = datetime.now(timezone.utc)
    now_iso = now.isoformat()
    try:
        _timeout = max(SCAN_JOB_TIMEOUT_SEC_FLOOR,
                       int(os.environ.get("SCAN_JOB_TIMEOUT_SEC",
                                          str(SCAN_JOB_TIMEOUT_SEC_DEFAULT))
                           or str(SCAN_JOB_TIMEOUT_SEC_DEFAULT)))
    except (TypeError, ValueError):
        _timeout = SCAN_JOB_TIMEOUT_SEC_DEFAULT
    _cut = (now - timedelta(seconds=_timeout)).isoformat()
    n = 0
    with db_lock:
        c = db.cursor()
        where = ("job_type=? AND status='running' AND "
                 "((lease_until<>'' AND lease_until < ?) OR "
                 "(lease_until='' AND created_at < ?))")
        args: list = [SCAN_JOB_TYPE, _cut, _cut]
        if provider_id:
            where += " AND provider_id=?"
            args.append(provider_id)
        c.execute("UPDATE grape_t_sandbox_worker_jobs SET status='queued', claimed_by='', "
                  "claim_credential_id=0, lease_until='', started_at='', updated_at=? "
                  "WHERE " + where, (now_iso,) + tuple(args))
        n += int(c.rowcount or 0)
        dl_where = ("job_type=? AND status='queued' AND "
                    "attempt >= COALESCE(NULLIF(max_attempts,0), 5)")
        dl_args: list = [SCAN_JOB_TYPE]
        if provider_id:
            dl_where += " AND provider_id=?"
            dl_args.append(provider_id)
        c.execute("UPDATE grape_t_sandbox_worker_jobs SET status='dead_letter', "
                  "dead_letter_at=?, error=CASE WHEN error='' THEN 'scan exceeded max attempts' "
                  "ELSE error END, finished_at=?, updated_at=? WHERE " + dl_where,
                  (now_iso, now_iso, now_iso) + tuple(dl_args))
        db.commit()
    _maybe_purge_scan_jobs()
    return n


@router.get("/global-workers/{provider_id}/scan-jobs/{job_id}",
            operation_id="admin_global_scan_job_get",
            summary="Get async template scan job status")
def admin_get_scan_job(provider_id: str, job_id: str, admin: dict = Depends(require_admin)):
    _expire_stale_scan_jobs(provider_id)
    r = _scan_job_row(job_id)
    if not r or str(r[1] or "") != str(provider_id):
        raise HTTPException(status_code=404, detail={"code": 404, "error_code": "SCAN_JOB_NOT_FOUND",
                          "message": "scan job not found"})
    return _scan_job_payload(r)
