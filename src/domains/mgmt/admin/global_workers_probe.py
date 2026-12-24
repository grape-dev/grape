"""Admin 全局 Worker：probe job 生命周期 / 入队 / 查询 / 管理面 probe。

拆分自 global_workers_routes.py（A8）。含：
- job 台账 helper（行/载荷/事件清理/上下文失效）；
- 过期回收（expire/recover）与 cleanup 入队守卫；
- ``admin_create_probe_job`` / list / get。

**唯一执行面 = Worker pull**（文档 §10.23）：本模块不执行 probe，只入队/回收/读结果；
无在线 Worker 即 409。

过期/恢复/绑定守卫会被外部测试 monkeypatch facade，调用点经
``_support.facade()`` 在调用时解析。
"""
from __future__ import annotations

import inspect
import json
from functools import wraps

from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel

from src.api.deps import require_admin
from src.domains.mgmt.admin import global_workers_support as _support
from src.domains.mgmt.admin.global_workers_support import (
    _probe_executor_fields,
    _probe_executor_mode,
    maintenance_purge_interval_sec,
    probe_event_retention_days,
)
from src.kernel.config import log

router = APIRouter()


def _audit_job_action(action: str):
    """C3：管理面作业写操作审计（成功与失败都留痕）。"""
    def _decorator(fn):
        @wraps(fn)
        def _wrapped(*args, **kwargs):
            bound = inspect.signature(fn).bind_partial(*args, **kwargs)
            admin = bound.arguments.get("admin") or {}
            provider_id = str(bound.arguments.get("provider_id") or "")
            try:
                result = fn(*args, **kwargs)
            except Exception as exc:  # noqa: BLE001 - 审计后原样抛出
                _write_job_audit(action, admin, provider_id, {}, exc)
                raise
            _write_job_audit(action, admin, provider_id,
                             result if isinstance(result, dict) else {}, None)
            return result
        return _wrapped
    return _decorator


def _write_job_audit(action: str, admin: dict, provider_id: str,
                     result: dict, error: Exception | None) -> None:
    try:
        from src.domains.mgmt.auth.audit import log_audit
        detail = {
            "action": action,
            "provider_id": provider_id,
            "template_id": str(result.get("template_id") or ""),
            "job_id": str(result.get("job_id") or ""),
            "admin": str(admin.get("username") or ""),
            "outcome": "failed" if error is not None else "ok",
        }
        if error is not None:
            detail["error"] = str(error)[:300]
        log_audit("admin_config_saved", operator_id=admin.get("id"),
                  user_id=str(admin.get("id") or ""), detail=detail)
    except Exception as _audit_e:  # noqa: BLE001 - 审计失败不阻断管理操作
        log.warning(f"{action} audit failed: {_audit_e}")


_PROBE_JOB_COLS = ("id, provider_id, template_db_id, template_ref, status, result_json, "
                    "error, created_by, created_at, started_at, finished_at, updated_at, "
                    "claimed_by, attempt, lease_until, worker_version")


_PROBE_EVENT_PURGE_LAST = 0.0


def _maybe_purge_probe_events() -> None:
    """节流维护循环：worker job 事件台账 + scan job 台账的保留期清理（A7）。

    进程内 1 小时节流（``WORKER_MAINTENANCE_PURGE_INTERVAL_SEC``，默认 3600s）；无单飞锁，多副本各自跑，
    DELETE 幂等故重复执行无副作用。scan job 的清理由
    ``global_workers_templates._maybe_purge_scan_jobs`` 自带同一节流实现，两个入口
    （本循环 / scan 状态轮询）共用同一个 ``_SCAN_JOB_PURGE_LAST``，不会叠加频率。
    """
    global _PROBE_EVENT_PURGE_LAST
    import time
    now = time.time()
    if now - _PROBE_EVENT_PURGE_LAST < maintenance_purge_interval_sec():
        return
    _PROBE_EVENT_PURGE_LAST = now
    try:
        from src.domains.mgmt.public import purge_sandbox_worker_job_events
        n = purge_sandbox_worker_job_events(probe_event_retention_days())
        if n:
            log.info(f"worker job events purged: {n}")
    except Exception as e:  # noqa: BLE001
        log.warning(f"probe job events purge failed: {e}")
    # A7：同一节流循环里补 scan job 台账的保留期清理（函数内延迟 import，避免
    # probe/templates 在模块导入期相互引用）。
    try:
        from src.domains.mgmt.admin.global_workers_templates import (
            _maybe_purge_scan_jobs,
        )
        _maybe_purge_scan_jobs()
    except Exception as e:  # noqa: BLE001
        log.warning(f"scan job purge skipped: {e}")


def _probe_job_row(job_id: str, provider_id: str = ""):
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        if provider_id:
            c.execute(f"SELECT {_PROBE_JOB_COLS} FROM grape_t_sandbox_worker_jobs "
                      "WHERE id=? AND provider_id=?", (job_id, provider_id))
        else:
            c.execute(f"SELECT {_PROBE_JOB_COLS} FROM grape_t_sandbox_worker_jobs WHERE id=?", (job_id,))
        return c.fetchone()


def _probe_job_payload(row) -> dict:
    if not row:
        return {}
    result = {}
    try:
        result = json.loads(row[5] or "{}")
    except (ValueError, TypeError):
        result = {}
    return {
        "job_id": row[0], "provider_id": row[1], "template_id": row[2],
        "template_ref": row[3] or "", "status": row[4],
        "engines": result.get("engines") or [],
        "probe_status": result.get("probe_status") or "",
        "error_code": result.get("error_code") or "",
        "worker_version": row[15] or "",
        "error": row[6] or "", "created_by": row[7] or "",
        "created_at": row[8] or "", "started_at": row[9] or "",
        "finished_at": row[10] or "", "updated_at": row[11] or "",
        "claimed_by": row[12] or "", "attempt": int(row[13] or 0),
        "lease_until": row[14] or "",
    }


def _evict_probe_contexts(job_ids) -> None:
    """P2-5：mgmt 把 job 置 failed 后同进程失效 runtime 侧 60s 身份缓存。"""
    ids = [str(x) for x in (job_ids or []) if x]
    if not ids:
        return
    try:
        from src.domains.contracts.sandbox_jobs_contract import evict_probe_job_context
        for _jid in ids:
            evict_probe_job_context(_jid)
    except Exception as _e:  # noqa: BLE001 - 缓存失效失败不影响状态机
        log.warning(f"probe context eviction skipped: {_e}")


def _expire_stale_probe_jobs(provider_id: str = "") -> int:
    """Fail management jobs that no Worker claimed/ran before timeout."""
    import os
    from datetime import datetime, timedelta, timezone

    from src.kernel.session_manager import db, db_lock
    _q = max(30, int(os.environ.get("PROBE_QUEUE_TIMEOUT_SEC", "600") or "600"))
    _r = max(60, int(os.environ.get("PROBE_RUNNING_TIMEOUT_SEC", "1800") or "1800"))
    now = datetime.now(timezone.utc)
    q_cut = (now - timedelta(seconds=_q)).isoformat()
    r_cut = (now - timedelta(seconds=_r)).isoformat()
    # [P1 2026-12-18] maintenance 类（cleanup/health）同样要过期：它们此前不在集合内，
    # 一旦没有 Worker 认领就永久 queued（现场实测 2 条 cleanup 停了 7h、attempt=0）。
    # 覆盖全部 job 类型：新类型（check_template/kill_sandbox/validate_cred）此前不在集合内，
    # 没有 Worker 认领时永久 queued（validate_cred 会一直 pending）。
    from src.kernel.worker_job_contract import ALL_JOB_TYPES as _AJT
    _types = tuple(sorted(set(_AJT) | {"probe"}))
    _ph = ",".join("?" for _ in _types)
    where = f" WHERE job_type IN ({_ph})"
    _type_args = list(_types)
    args = list(_type_args)
    if provider_id:
        where += " AND provider_id=?"
        args.append(provider_id)
    total = 0
    _expired_ids = []
    with db_lock:
        c = db.cursor()
        c.execute("SELECT id FROM grape_t_sandbox_worker_jobs " + where +
                  " AND status='queued' AND created_at < ?", (*args, q_cut))
        _expired_ids.extend([str(r[0]) for r in (c.fetchall() or [])])
        c.execute("SELECT id FROM grape_t_sandbox_worker_jobs " + where +
                  " AND status='running' AND started_at < ?", (*args, r_cut))
        _expired_ids.extend([str(r[0]) for r in (c.fetchall() or [])])
        c.execute(
            "UPDATE grape_t_sandbox_worker_jobs SET status='failed', error=?, "
            "finished_at=?, updated_at=? " + where +
            " AND status='queued' AND created_at < ?",
            ("no Worker claimed before timeout", now.isoformat(), now.isoformat(),
             *args, q_cut))
        total += int(c.rowcount or 0)
        c.execute(
            "UPDATE grape_t_sandbox_worker_jobs SET status='failed', error=?, "
            "finished_at=?, updated_at=? " + where +
            " AND status='running' AND started_at < ?",
            ("Worker lease/runtime timeout", now.isoformat(), now.isoformat(),
             *args, r_cut))
        total += int(c.rowcount or 0)
        db.commit()
    _evict_probe_contexts(_expired_ids)
    if total:
        log.warning(f"probe jobs expired: {total} (provider={provider_id or '-'})")
    return total


def _recover_stale_probe_jobs(provider_id: str) -> None:
    """mgmt 重启/线程崩溃后，running 超过 10 分钟视为失败，避免永久占并发。"""
    from datetime import datetime, timedelta, timezone

    from src.kernel.session_manager import db, db_lock
    cutoff = (datetime.now(timezone.utc) - timedelta(minutes=10)).isoformat()
    _recovered = []
    with db_lock:
        c = db.cursor()
        c.execute("SELECT id FROM grape_t_sandbox_worker_jobs WHERE provider_id=? "
                  "AND job_type='probe' AND status='running' AND started_at < ?",
                  (provider_id, cutoff))
        _recovered = [str(r[0]) for r in (c.fetchall() or [])]
        c.execute("UPDATE grape_t_sandbox_worker_jobs SET status='failed', "
                  "error=CASE WHEN error='' THEN 'probe runner interrupted' ELSE error END, "
                  "finished_at=?, updated_at=? "
                  "WHERE provider_id=? AND job_type='probe' AND status='running' AND started_at < ?",
                  (datetime.now(timezone.utc).isoformat(), datetime.now(timezone.utc).isoformat(),
                   provider_id, cutoff))
        db.commit()
    _evict_probe_contexts(_recovered)


def _audit_provider_bound_worker_read_failed(provider_id: str, error: BaseException) -> None:
    """绑定读失败的独立审计：``admin_provider_bound_worker_read_failed``。

    只记 provider_id / 异常类型 / 脱敏后的错误文本（不落凭据）；审计自身失败只告警，
    不得阻断清理主流程。
    """
    try:
        from src.domains.mgmt.auth.audit import log_audit
        log_audit("admin_provider_bound_worker_read_failed",
                  detail={"action": "admin_provider_bound_worker_read_failed",
                          "provider_id": str(provider_id),
                          "error_type": type(error).__name__,
                          "error": str(error)[:300]})
    except Exception as _audit_e:  # noqa: BLE001 - 审计失败不阻断清理
        log.warning(f"admin provider bound worker audit failed provider={provider_id}: {_audit_e}")


def _provider_has_bound_worker(provider_id: str) -> bool:
    """Provider 是否绑定了至少一个 Worker。

    没有绑定的 Provider（runtime_credential_id=0 且 provider_workers 无映射）永远没有
    Worker 认领它的 management job——给它入队 cleanup 只会留下一条永不执行的 queued
    行（P1 2026-12-18 现场：e5d6cb7e cleanup attempt=0 停 7h）。读失败时放行（保持旧
    行为），避免一次台账读抖动吞掉本该执行的清理。

    fail-open 的边界与代价（CS3-02 复核）：这里的 ``True`` 只表示「不能证明没有
    Worker」，并不表示「确实有 Worker」。返回 ``False`` 会让调用方跳过入队并继续后
    面的清理动作，等于把一次读抖动升级成「该做的清理被静默吞掉」；而返回 ``True``
    最坏只是多留一条幂等的 cleanup 行，过期回收会收敛它。因此这里刻意保持
    fail-open，但不再静默：debug 提升为 warning，并写一条
    ``admin_provider_bound_worker_read_failed`` 审计，事后可以回答「哪些 Provider
    是因为读失败才被放行的」。
    """
    from src.kernel.session_manager import db, db_lock
    try:
        with db_lock:
            c = db.cursor()
            c.execute("SELECT COUNT(*) FROM grape_t_sandbox_provider_workers "
                      "WHERE provider_id=?", (provider_id,))
            row = c.fetchone()
        return bool(row and int(row[0] or 0) > 0)
    except Exception as _e:  # noqa: BLE001 - 绑定读失败不阻断清理
        log.warning(f"provider worker binding check failed provider={provider_id}: {_e}")
        _audit_provider_bound_worker_read_failed(provider_id, _e)
        return True


def _cleanup_stale_probe_sandboxes(provider_id: str) -> int:
    """Worker-only cleanup: enqueue a cleanup job, never call Provider from mgmt.

    mgmt 到 Cube 内网 endpoint 不可达（<internal-endpoint>:<cube-nodeport> 20s timeout），直连清理必然
    skipped 并留下 probe 箱；清理必须由持有网络的 Worker 执行。
    """
    import os as _os
    # 默认开启（文档 §10.22.8）：显式 WORKER_CLEANUP_JOB_ENABLED=0/false 才关闭。
    # 关闭只是运维止血口，不是「没有执行面」的替代：清理永远由 Worker job 执行。
    if str(_os.environ.get("WORKER_CLEANUP_JOB_ENABLED", "1")).strip().lower() in (
            "0", "false", "no", "off"):
        return 0
    if not _support.facade()._provider_has_bound_worker(provider_id):
        log.warning(f"probe cleanup skipped provider={provider_id}: no bound worker "
                    f"(enqueue would never be claimed)")
        return 0
    from src.domains.mgmt.public import (
        enqueue_sandbox_worker_job,
        list_active_sandbox_worker_jobs,
    )
    try:
        if list_active_sandbox_worker_jobs(provider_id, "cleanup"):
            return 0
        enqueue_sandbox_worker_job(provider_id, "cleanup", "system-probe-cleanup")
        return 0
    except Exception as _e:  # noqa: BLE001
        log.warning(f"probe cleanup enqueue failed provider={provider_id}: {_e}")
        return 0


def _insert_probe_job_if_absent(c, job_id: str, provider_id: str, template_db_id: str,
                                 template_ref: str, created_by: str, now: str,
                                 executor: str) -> int:
    """P1-7：入队原子去重（同 provider/template 已有 queued/running 则 0 行）。

    用 INSERT ... SELECT ... WHERE NOT EXISTS，MySQL/SQLite 同语法；
    调用方在同一写事务内判断 rowcount，避免多副本重复建 job。
    A13：probe 入队同样生成 trace_id 并写入 payload_json._trace_id，与
    ``enqueue_sandbox_worker_job`` 同一传播口径；OTel 已配置时用真实 span 的
    trace id 并把 W3C traceparent 写进 payload（未配置时仅 16 hex 兜底 ID）。
    """
    from src.domains.mgmt.public import new_worker_job_trace_id
    from src.kernel.otel import current_trace_id, feature_span, traceparent_header
    _trace_id = new_worker_job_trace_id()
    with feature_span("worker_job.enqueue", {
            "feature": "worker_job", "operation": "enqueue",
            "provider_id": str(provider_id or ""), "job_type": "probe",
            "job_id": str(job_id or "")}) as _span:
        _span_trace_id = current_trace_id(_span)
        if _span_trace_id:
            _trace_id = _span_trace_id
        _trace_payload = {"_trace_id": _trace_id}
        _traceparent = traceparent_header(_span)
        if _traceparent:
            _trace_payload["_traceparent"] = _traceparent
        c.execute(
            "INSERT INTO grape_t_sandbox_worker_jobs "
            "(id, provider_id, template_db_id, template_ref, status, created_by, "
            "created_at, updated_at, payload_json, executor) "
            "SELECT ?,?,?,?,?,?,?,?,?,? FROM (SELECT 1) AS _one "
            "WHERE NOT EXISTS (SELECT 1 FROM grape_t_sandbox_worker_jobs "
            "  WHERE provider_id=? AND template_db_id=? AND job_type='probe' "
            "  AND status IN ('queued','running'))",
            (job_id, provider_id, template_db_id, template_ref, "queued", created_by,
             now, now, json.dumps(_trace_payload, ensure_ascii=False),
             executor, provider_id, template_db_id))
    _n = int(c.rowcount or 0)
    if _n:
        # A13：admin 直插路径绕过了统一入队函数，这里补 enqueued 计数
        # （埋点自身不抛：kernel record_* 吞异常只留 debug 日志）。
        from src.domains.mgmt.public import _bump_worker_job_metric
        _bump_worker_job_metric("probe", "enqueued")
        log.info(f"[worker-job] enqueued job={job_id} type=probe "
                 f"provider={provider_id} trace_id={_trace_id}")
    return _n


class ProbeJobBody(BaseModel):
    force: bool = False


def _probe_parse_engine_names(raw_engines) -> list[str]:
    """engines 列的展示口径：兼容 dict/字符串元素、去空白、保序去重。

    入队路径有「锁外快检」与「锁内复核」两处缓存命中判定，解析规则必须只有一份
    （CS1-14：两段重复实现曾经各写一遍，改一处就会漂移）。解析失败一律回落空列表，
    调用方据此判定「没有可复用的引擎」。
    """
    names: list[str] = []
    try:
        for _e in (json.loads(raw_engines) if raw_engines else []):
            _n = _e.get("engine") if isinstance(_e, dict) else _e
            _n = (_n or "").strip()
            if _n and _n not in names:
                names.append(_n)
    except (ValueError, TypeError, AttributeError):
        return []
    return names


def _probe_cache_hit_response(provider_id: str, tpl_id: str, template_ref: str,
                              engines: list, admin: dict, exec_fields: dict,
                              response: Response = None) -> dict:
    """缓存命中的统一响应体（CS1-14：合并锁外/锁内两处同构返回）。

    [P0 2026-12-18] 缓存命中曾 INSERT 一条 synthesized succeeded job：
    它从未被 Worker 认领/执行（claimed_by / template_ref / started_at 全空），
    前端轮询只看到“已完成但没有 Worker”的假台账 → 点 Probe 像没响应。
    作业表是**执行台账**：没有执行就不许留痕，这里只回结果、不写 job 行
    （job_id 空 = 前端据此判定“直接出结果、无需轮询”）。
    [G5] 缓存命中不是“已接受的新任务”，HTTP 语义应为 200（force=true 仍 202）。
    """
    from datetime import datetime as _dt
    from datetime import timezone as _tz
    _now = _dt.now(_tz.utc).isoformat()
    if response is not None:
        response.status_code = 200
    return {
        "job_id": "", "provider_id": provider_id, "template_id": tpl_id,
        "template_ref": template_ref, "status": "succeeded", "engines": engines,
        "probe_status": "ok", "error": "",
        "created_by": admin.get("username") or "admin",
        "created_at": _now, "started_at": "", "finished_at": "",
        "updated_at": _now, "claimed_by": "", "attempt": 0,
        "lease_until": "", "worker_version": "",
        **exec_fields, "reused": True, "cached": True,
    }


def _probe_executor_context(provider_id: str) -> tuple[str, dict]:
    """执行器预检结果：(executor 模式, 入队响应字段)。

    入队响应按 P0 规格同时给短名（last_seen / worker_name），列表页用 executor_*
    长名。
    """
    _exec_mode = _probe_executor_mode(provider_id)
    _exec_fields = _probe_executor_fields(provider_id, _exec_mode)
    return _exec_mode, {**_exec_fields,
                        "last_seen": _exec_fields.get("executor_last_seen") or "",
                        "worker_name": _exec_fields.get("executor_worker_name") or ""}


def _probe_template_ref_guard(provider_id: str, tpl_id: str) -> str:
    """入队前置硬约束：返回校验过的平台模板引用（非空）。

    [P1 2026-12-19] 入队前置硬约束：平台模板引用必须非空（按 template_db_id 查 tpl ref）。
    空引用意味着 Worker 侧 create_sandbox 必然失败并留下无主 job 行，故直接 400、不建 job。
    """
    from src.kernel.session_manager import db as _db_tpl
    from src.kernel.session_manager import db_lock as _lock_tpl
    with _lock_tpl:
        _tc = _db_tpl.cursor()
        _tc.execute("SELECT template_id FROM grape_t_sandbox_templates "
                    "WHERE id=? AND provider_id=?", (tpl_id, provider_id))
        _tr = _tc.fetchone()
    if not _tr:
        raise HTTPException(status_code=404, detail={"code": 404, "error_code": "TEMPLATE_NOT_FOUND",
                          "message": "template not found"})
    _tpl_ref = str(_tr[0] or "").strip()
    if not _tpl_ref:
        raise HTTPException(status_code=400, detail={"code": 400,
            "error_code": "TEMPLATE_REQUIRED",
            "message": f"template {tpl_id} has no platform template_id; probe job not created"})
    return _tpl_ref


def _probe_cache_first_hit(provider_id: str, tpl_id: str, admin: dict,
                           exec_fields: dict, response: Response = None) -> "dict | None":
    """锁外 cache-first 快检：命中返回响应体，否则 None（继续走容量/入队）。

    P0 cache-first：缓存命中在清理/容量检查之前返回，不触碰平台 API。本分支只读三列
    做快检，``template_ref`` 留空（与锁内复核分支的历史响应契约一致）。
    """
    from src.kernel.session_manager import db as _db_cache
    from src.kernel.session_manager import db_lock as _lock_cache
    with _lock_cache:
        _c = _db_cache.cursor()
        _c.execute("SELECT probe_status, source_status, engines FROM grape_t_sandbox_templates "
                   "WHERE id=? AND provider_id=?", (tpl_id, provider_id))
        _crow = _c.fetchone()
        if not (_crow and str(_crow[0] or "") == "ok" and str(_crow[1] or "") == "ready"):
            return None
        _eng = _probe_parse_engine_names(_crow[2])
    if not _eng:
        return None
    return _probe_cache_hit_response(provider_id, tpl_id, "", _eng, admin, exec_fields,
                                     response)


def _probe_capacity_admission(provider_id: str) -> None:
    """P0 capacity admission：在 db_lock 外调用跨域容量快照，避免嵌套锁。

    容量快照不可用时只告警、不阻断入队（准入是保护，不是「能否入队」的正确性前提）；
    容量不足时 429 PROBE_NO_CAPACITY，文案与原实现一致。
    """
    try:
        import os as _os

        from src.domains.contracts.sandbox_provider_contract import (
            sandbox_provider_capacity_snapshot as _cap,
        )
        _snap = (_cap([provider_id]) or [{}])[0]
        _max = int(_snap.get("max") or 0)
        _active = int(_snap.get("active") or 0)
        _reserve = max(0, int(_os.environ.get("PROBE_CAPACITY_RESERVE", "1") or "1"))
        if _max > 0 and _active >= max(1, _max - _reserve):
            raise HTTPException(status_code=429, detail={"code": 429,
                "error_code": "PROBE_NO_CAPACITY",
                "message": f"provider capacity {_active}/{_max}; probe needs reserve "
                           f"{_reserve} slot(s), retry later"})
    except HTTPException:
        raise
    except Exception as _ce:  # noqa: BLE001 - 跨域容量快照不可用时跳过准入，不阻断入队
        log.warning(f"probe capacity check skipped: {_ce}")


def _probe_locked_template_row(c, tpl_id: str, provider_id: str):
    """锁内复核模板行：JOIN Provider 取 platform/描述，404 文案与锁外一致。"""
    c.execute("SELECT t.template_id, p.platform, t.probe_status, t.source_status, "
              "t.description, t.engines FROM grape_t_sandbox_templates t "
              "JOIN grape_t_sandbox_provider_config p ON p.id=t.provider_id "
              "WHERE t.id=? AND t.provider_id=?", (tpl_id, provider_id))
    row = c.fetchone()
    if not row:
        raise HTTPException(status_code=404, detail={"code": 404, "error_code": "TEMPLATE_NOT_FOUND",
                          "message": "template not found"})
    return row


def _probe_active_job_id(c, provider_id: str, tpl_id: str) -> str:
    """同 provider/template 在途（queued/running）probe job 的 id（最近一条）。

    返回空串表示没有在途 job；调用方据此决定「复用在途」还是「新建 job」。
    """
    c.execute("SELECT id, status FROM grape_t_sandbox_worker_jobs "
              "WHERE provider_id=? AND template_db_id=? AND job_type='probe' "
              "AND status IN ('queued','running') "
              "ORDER BY created_at DESC LIMIT 1", (provider_id, tpl_id))
    _active = c.fetchone()
    return str(_active[0]) if _active else ""


def _probe_reuse_response(job_id: str, provider_id: str, exec_fields: dict,
                          *, deduped: bool = False) -> dict:
    """复用在途 job 的响应：读执行台账行，附加 reused（去重命中时再加 deduped）。

    字段顺序与原实现一致：payload → executor 字段 → reused → deduped。
    """
    payload = {**_probe_job_payload(_probe_job_row(job_id, provider_id)),
               **exec_fields, "reused": True}
    if deduped:
        payload["deduped"] = True
    return payload


# 值 = 2；来源：e) 四源未命中（不构成来源）→ <undecided: 见 docs/issue-7754/pending-values.md 对应项的测量方法>（Provider 级 probe 并发上限）；
#   实测状态：未测（平台侧探活并发与 429 误伤率实测后定档，见 §10.22.13）。
# env PROBE_PROVIDER_MAX_CONCURRENCY：空白/非法回落 2，<1 夹紧。
_PROBE_PROVIDER_MAX_CONCURRENCY_DEFAULT = 2


def probe_provider_max_concurrency() -> int:
    """Provider 级 probe 并发上限（调用时解析 env，走统一 env_int 口径）。"""
    from src.kernel.env_values import env_int

    return env_int("PROBE_PROVIDER_MAX_CONCURRENCY",
                   _PROBE_PROVIDER_MAX_CONCURRENCY_DEFAULT, minimum=1)


def _probe_concurrency_guard(c, provider_id: str) -> None:
    """Provider 级 probe 并发闸：queued+running 计数达到上限时 429。

    上限读 ``PROBE_PROVIDER_MAX_CONCURRENCY``（默认 2，最小 1）；错误码/文案不变。
    """
    _max_conc = probe_provider_max_concurrency()
    c.execute("SELECT COUNT(*) FROM grape_t_sandbox_worker_jobs "
              "WHERE provider_id=? AND job_type='probe' "
              "AND status IN ('queued','running')", (provider_id,))
    if int((c.fetchone() or [0])[0] or 0) >= _max_conc:
        raise HTTPException(status_code=429, detail={
            "code": 429, "error_code": "PROBE_CONCURRENCY_FULL",
            "message": f"provider probe concurrency limit reached ({_max_conc})"})


@router.post("/global-workers/{provider_id}/templates/{tpl_id}/probe-jobs",
             operation_id="admin_global_template_probe_job",
             summary="Enqueue an async template probe job", status_code=202)
@_audit_job_action("admin_probe_job_enqueued")
def admin_create_probe_job(provider_id: str, tpl_id: str, body: ProbeJobBody = None,
                           admin: dict = Depends(require_admin),
                           response: Response = None):
    _support.facade()._require_global_provider(provider_id)
    from datetime import datetime, timezone

    from src.kernel.sandbox_uid import new_row_uid
    from src.kernel.session_manager import db, db_lock
    _support.facade()._recover_stale_probe_jobs(provider_id)
    # [P0 executor 预检 2026-12-18] 入队前判定「是否真有可执行的 Worker」：
    #   · count=0（无绑定/非 active/心跳超 TTL）→ 409 NO_PROBE_EXECUTOR；
    #   · 有在线 Worker 但无一台覆盖该平台 → 409 NO_MATCHING_CAPABILITY；
    #   · 忙 → 放行（queued，响应带 executor_state=busy）。
    # 必须早于 cache-first：缓存命中也会插入 succeeded job 行，不得凭空造 job。
    # 现有容量闸保留在下面（429 PROBE_NO_CAPACITY）。
    _exec_mode, _exec_fields = _probe_executor_context(provider_id)
    _tpl_ref_guard = _probe_template_ref_guard(provider_id, tpl_id)
    # P0 cache-first：缓存命中在清理/容量检查之前返回，不触碰平台 API。
    if not (body and body.force):
        _hit = _probe_cache_first_hit(provider_id, tpl_id, admin, _exec_fields, response)
        if _hit is not None:
            return _hit
    # 不在请求路径同步列平台沙箱：Cube list_sandboxes 实测 20s；陈旧探针箱由
    # PROBE_SANDBOX_CLEANUP_INTERVAL_S 周期任务回收。
    _probe_capacity_admission(provider_id)
    with db_lock:
        c = db.cursor()
        row = _probe_locked_template_row(c, tpl_id, provider_id)
        # P0 cache：已探测 ok、源 READY、未显式 force 时直接返回历史 engines，不建沙箱。
        if not (body and body.force) and str(row[2] or "") == "ok" and str(row[3] or "") == "ready":
            _cached = _probe_parse_engine_names(row[5])
            if _cached:
                # 同上的 P0 语义：缓存命中 = 复用历史探测结果，不是一次 Worker 执行。
                # 不写 job 行（job_id 空 = 前端据此判定“直接出结果、无需轮询”）。
                return _probe_cache_hit_response(provider_id, tpl_id, _tpl_ref_guard,
                                                 _cached, admin, _exec_fields, response)
        _active = _probe_active_job_id(c, provider_id, tpl_id)
        if _active:
            return _probe_reuse_response(_active, provider_id, _exec_fields)
        _probe_concurrency_guard(c, provider_id)
        job_id = new_row_uid()
        now = datetime.now(timezone.utc).isoformat()
        _inserted = _insert_probe_job_if_absent(
            c, job_id, provider_id, tpl_id, _tpl_ref_guard,
            admin.get("username") or "admin", now, _exec_mode)
        if not _inserted:
            _act = _probe_active_job_id(c, provider_id, tpl_id)
            if _act:
                db.commit()
                return _probe_reuse_response(_act, provider_id, _exec_fields, deduped=True)
        db.commit()
    return {**_probe_job_payload(_probe_job_row(job_id, provider_id)),
            **_exec_fields, "reused": False}


@router.get("/global-workers/{provider_id}/probe-jobs",
            operation_id="admin_global_probe_job_list",
            summary="List async probe jobs for a provider")
def admin_list_probe_jobs(provider_id: str, active: int = 1,
                          admin: dict = Depends(require_admin)):
    from src.kernel.db_registry import cursor_for
    _support.facade()._expire_stale_probe_jobs(provider_id)
    _support.facade()._recover_stale_probe_jobs(provider_id)
    _maybe_purge_probe_events()
    with cursor_for("mgmt") as c:
        if active:
            c.execute(f"SELECT {_PROBE_JOB_COLS} FROM grape_t_sandbox_worker_jobs "
                      "WHERE provider_id=? AND job_type='probe' AND status IN ('queued','running') "
                      "ORDER BY created_at", (provider_id,))
        else:
            c.execute(f"SELECT {_PROBE_JOB_COLS} FROM grape_t_sandbox_worker_jobs "
                      "WHERE provider_id=? ORDER BY created_at DESC LIMIT 100", (provider_id,))
        rows = c.fetchall()
    return {"jobs": [_probe_job_payload(r) for r in rows]}


@router.get("/global-workers/{provider_id}/probe-jobs/{job_id}",
            operation_id="admin_global_probe_job_get",
            summary="Get async template probe job status")
def admin_get_probe_job(provider_id: str, job_id: str, admin: dict = Depends(require_admin)):
    _support.facade()._expire_stale_probe_jobs(provider_id)
    row = _probe_job_row(job_id, provider_id)
    if not row:
        raise HTTPException(status_code=404, detail={"code": 404, "error_code": "PROBE_JOB_NOT_FOUND",
                          "message": "probe job not found"})
    return _probe_job_payload(row)


class ProbeResponse(BaseModel):
    template_id: str
    probe_status: str
    engines: list
