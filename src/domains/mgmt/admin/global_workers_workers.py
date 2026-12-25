"""Admin 全局 Worker：Worker 创建 / 改名 / 重发命令 / 启停 / 解绑 / 吊销。

拆分自 global_workers_routes.py（A8）。Provider 侧的创建/更新在
``sandbox_providers``；本模块只管 credential（Worker）生命周期。
"""
from __future__ import annotations

import json

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field

from src.api.deps import require_admin
from src.domains.mgmt.admin.global_workers_support import (
    _admin_user,
    _command,
    _validate_governance,
    queue_devbox_validation,
)
from src.kernel.config import log

router = APIRouter()


def _audit_worker_write_failed(cid: int, action: str, admin: dict, *,
                               affected_rows: int = 0, error: str = "") -> None:
    """凭据写未生效（并发删除/改状态）的独立失败审计。

    P0：读模型（``admin_runtime_credential_row``）不是锁，校验通过到 UPDATE 之间
    凭据仍可能被吊销/停用。写原语返回 ``rowcount != 1`` 时状态已经变了，必须留一条
    与成功路径分开的留痕，否则管理台只会看到「请求成功」而库里没有对应变更。
    """
    try:
        from src.domains.mgmt.auth.audit import log_audit
        _event_type = f"admin_worker_{action}"
        log_audit(_event_type, operator_id=admin.get("id"),
                  user_id=str(admin.get("id") or ""),
                  detail={"id": str(cid), "source": "worker", "action": action,
                          "outcome": "failed",
                          "affected_rows": int(affected_rows or 0),
                          "error": str(error or "")[:300]})
    except Exception as exc:  # noqa: BLE001 - 审计失败不得掩盖原始 409/500
        log.warning("admin worker failure audit failed: %s", exc)


class GlobalWorkerBody(BaseModel):
    name: str = ""
    platform: str = ""
    provider_mode: str = "new"          # new | attach
    provider_id: str = ""               # attach 时必填
    endpoint: str = ""
    api_key: str = ""
    extra_config: dict = Field(default_factory=dict)
    max_sandboxes: int = 10
    template_governance: str = "review"


@router.post("/global-workers", operation_id="admin_global_worker_create",
             summary="Create a global sandbox worker (new or attach provider)")
def admin_create_global_worker(body: GlobalWorkerBody, request: Request,
                               admin: dict = Depends(require_admin)):
    """创建全局 Worker。

    new：Provider + credential + primary mapping；
    attach：复用 provider_id，只创建 credential + member mapping。
    token 只在本次响应返回一次。
    """
    from src.domains.mgmt.routes.settings import (
        RuntimeCredBody,
        create_runtime_credential,
    )
    from src.kernel.session_manager import db, db_lock

    name = (body.name or "").strip()
    platform = (body.platform or "").strip().lower()
    mode = (body.provider_mode or "new").strip().lower()
    if not name:
        raise HTTPException(status_code=400, detail={"code": 400, "error_code": "NAME_REQUIRED",
                          "message": "name is required"})
    if mode not in ("new", "attach"):
        raise HTTPException(status_code=400, detail={"code": 400, "error_code": "INVALID_PROVIDER_MODE",
                          "message": "provider_mode 必须为 new/attach"})
    if not platform:
        raise HTTPException(status_code=400, detail={"code": 400, "error_code": "PLATFORM_REQUIRED",
                          "message": "platform is required"})
    governance = _validate_governance(body.template_governance)
    endpoint = (body.endpoint or "").strip().rstrip("/")
    if mode == "new" and not endpoint:
        raise HTTPException(status_code=400, detail={"code": 400, "error_code": "ENDPOINT_REQUIRED",
                          "message": "new provider requires endpoint"})
    if mode == "attach" and not (body.provider_id or "").strip():
        raise HTTPException(status_code=400, detail={"code": 400, "error_code": "PROVIDER_ID_REQUIRED",
                          "message": "attach requires provider_id"})

    # 先校验 attach 目标（失败不落 credential），避免孤儿 token。
    if mode == "attach":
        with db_lock:
            c = db.cursor()
            c.execute("SELECT platform, enabled FROM grape_t_sandbox_provider_config WHERE id=?",
                      (body.provider_id.strip(),))
            row = c.fetchone()
        if not row:
            raise HTTPException(status_code=404, detail={"code": 404, "error_code": "PROVIDER_NOT_FOUND",
                              "message": "provider not found"})
        if str(row[0] or "") != platform:
            raise HTTPException(status_code=400, detail={"code": 400, "error_code": "PROVIDER_PLATFORM_MISMATCH",
                              "message": "provider platform mismatch"})

    max_sb = max(1, min(20, int(body.max_sandboxes or 10)))
    inner = RuntimeCredBody(
        name=name, scope="global", cred_type="sandbox", platform=platform,
        platform_endpoint=endpoint if mode == "new" else "",
        platform_api_key=(body.api_key or "").strip() if mode == "new" else "",
        platform_extra_config=body.extra_config or {},
        max_sandboxes=max_sb, provider_id=body.provider_id.strip() if mode == "attach" else "",
    )
    out = create_runtime_credential(inner, user=_admin_user(admin))
    pid = str(out.get("provider_id") or body.provider_id or "")
    if not pid:
        raise HTTPException(status_code=500, detail={"code": 500, "error_code": "PROVIDER_MISSING",
                          "message": "credential created but provider binding is missing"})
    if mode == "new":
        with db_lock:
            c = db.cursor()
            c.execute("UPDATE grape_t_sandbox_provider_config SET template_governance=? WHERE id=?",
                      (governance, pid))
            db.commit()
    elif mode == "attach":
        # 接入 Worker 是恢复 disabled Provider 的显式路径。
        with db_lock:
            c = db.cursor()
            c.execute("UPDATE grape_t_sandbox_provider_config SET enabled=1, updated_by=? WHERE id=?",
                      (admin.get("username") or "", pid))
            db.commit()
        # 凭据发放审计由 settings.create_runtime_credential 统一记录
        # （runtime_credential_issued）；这里不重复造第二种事件类型。
    # 新建 DevBox 全局 Provider：签发只加密落库 + pending + 立即入队 validate_cred
    # （文档 §10.22.0）。attach 走已有 Provider，可能是 valid，不能重置成 pending
    # （旧 valid 失效只在连接配置实际变更时由 update 路径触发）。
    validation_info: dict = {}
    if mode == "new" and platform == "devbox":
        validation_info = queue_devbox_validation(
            pid, int(out.get("id") or 0),
            created_by=str(admin.get("username") or ""))
    resp = {**out, "provider_id": pid, "provider_mode": mode,
            "template_governance": governance, "command": _command(str(out.get("token") or ""))}
    if validation_info:
        # 与 /api/devbox/credentials 同字段口径：pending + job_id 可轮询；
        # queued=False 时 reason/error 原样透出（前端/CLI 不得把失败当成功）。
        resp.update({"validation_status": str(validation_info.get("status") or ""),
                     "validation_job_id": str(validation_info.get("job_id") or ""),
                     "job_id": str(validation_info.get("job_id") or ""),
                     "validation": validation_info})
        if not validation_info.get("queued"):
            resp["warnings"] = [*(out.get("warnings") or []),
                                "DEVBOX_VALIDATION_ENQUEUE_FAILED"]
    return resp


class WorkerUpdateBody(BaseModel):
    name: str



@router.put("/global-workers/{cid}", operation_id="admin_global_worker_update",
            summary="Rename a global worker credential")
def admin_update_global_worker(cid: int, body: WorkerUpdateBody,
                               admin: dict = Depends(require_admin)):
    from src.domains.contracts.runtime_credentials_contract import (
        admin_runtime_credential_row,
        admin_update_runtime_credential_name,
    )
    row = admin_runtime_credential_row(cid)
    if not row:
        raise HTTPException(status_code=404, detail={"code": 404, "error_code": "CREDENTIAL_NOT_FOUND",
                          "message": "credential not found"})
    if str(row.get("scope") or "") != "global":
        raise HTTPException(status_code=400, detail={"code": 400, "error_code": "GLOBAL_ONLY",
                          "message": "global worker only"})
    name = (body.name or "").strip()
    if not name:
        raise HTTPException(status_code=400, detail={"code": 400, "error_code": "NAME_REQUIRED",
                          "message": "name is required"})
    try:
        admin_update_runtime_credential_name(cid, name[:191])
    except Exception as exc:
        raise HTTPException(status_code=409, detail={"code": 409, "error_code": "NAME_CONFLICT",
                          "message": "worker name already exists"}) from exc
    try:
        from src.domains.mgmt.auth.audit import log_audit
        log_audit("admin_worker_renamed", operator_id=admin.get("id"),
                  user_id=str(admin.get("id") or ""),
                  detail={"cred_id": str(cid), "action": "rename_global_worker", "name": name[:191]})
    except Exception as exc:  # noqa: BLE001
        log.warning("admin worker rename audit failed: %s", exc)
    return {"id": cid, "name": name[:191]}


class ReissueBody(BaseModel):
    reset_device_binding: bool = False


@router.post("/global-workers/{cid}/reissue-command", operation_id="admin_global_worker_reissue",
             summary="Rotate a global worker token and return a new install command")
def admin_reissue_global_worker(cid: int, body: ReissueBody = None,
                                admin: dict = Depends(require_admin)):
    """轮换 token：旧 token 立即失效；可选择重置 device binding。"""
    import hashlib
    import secrets

    from src.domains.contracts.runtime_credentials_contract import (
        admin_reissue_runtime_credential,
        admin_runtime_credential_row,
    )

    row = admin_runtime_credential_row(cid)
    if not row:
        raise HTTPException(status_code=404, detail={"code": 404, "error_code": "CREDENTIAL_NOT_FOUND",
                          "message": "credential not found"})
    if str(row.get("scope") or "") != "global":
        raise HTTPException(status_code=400, detail={"code": 400, "error_code": "GLOBAL_ONLY",
                          "message": "global worker only"})
    if str(row.get("status") or "") != "active":
        raise HTTPException(status_code=409, detail={"code": 409, "error_code": "CREDENTIAL_DISABLED",
                          "message": "credential is disabled; enable it before reissue"})
    # P0-1：token 只在权限/状态校验通过后才生成。校验到落库之间凭据仍可能被并发
    # 吊销/停用（上面的读不是锁），因此一律以 ``admin_reissue_runtime_credential``
    # 的受影响行数为准：!=1 表示 token 没写进库，绝不能把新 token 回给调用方
    # （否则调用方拿着一个永不生效的安装命令，旧 token 仍然有效）。
    reset_device = bool(body and body.reset_device_binding)
    new_token = "rta_" + secrets.token_urlsafe(32)
    new_hash = hashlib.sha256(new_token.encode()).hexdigest()
    affected = int(admin_reissue_runtime_credential(cid, new_hash, reset_device) or 0)
    if affected != 1:
        _audit_worker_write_failed(cid, "reissue_failed", admin, affected_rows=affected)
        raise HTTPException(status_code=409, detail={
            "code": 409, "error_code": "CREDENTIAL_STATE_CHANGED",
            "message": "credential was deleted or disabled before token rotation; "
                       "refresh the worker list and retry"})
    try:
        from src.domains.mgmt.auth.audit import log_audit
        log_audit("runtime_credential_issued", operator_id=admin.get("id"),
                  user_id=str(admin.get("id") or ""),
                  detail={"id": str(cid), "source": "worker", "action": "reissue"})
    except Exception as exc:  # noqa: BLE001
        log.warning("admin reissue audit failed: %s", exc)
    return {"id": cid, "token": new_token, "command": _command(new_token),
            "reset_device_binding": reset_device}


@router.post("/global-workers/{cid}/disable", operation_id="admin_global_worker_disable",
             summary="Disable a global worker credential without deleting it")
def admin_disable_global_worker(cid: int, admin: dict = Depends(require_admin)):
    """禁用凭据：停止 provider-configs/心跳鉴权；Provider/模板/审计保留。"""
    from src.domains.contracts.runtime_credentials_contract import (
        admin_runtime_credential_row,
        admin_set_runtime_credential_status,
    )
    row = admin_runtime_credential_row(cid)
    if not row:
        raise HTTPException(status_code=404, detail={"code": 404, "error_code": "CREDENTIAL_NOT_FOUND",
                          "message": "credential not found"})
    if str(row.get("scope") or "") != "global":
        raise HTTPException(status_code=400, detail={"code": 400, "error_code": "GLOBAL_ONLY",
                          "message": "global worker only"})
    # P0-2：写原语必须回受影响行数。凭据在校验后被并发删除/改状态时 UPDATE 命中
    # 0 行，旧实现照样回 ``status="disabled"``，管理台会以为已停用而 Worker 仍能
    # 心跳鉴权。!=1 → 409 CREDENTIAL_STATE_CHANGED + 失败审计。
    affected = int(admin_set_runtime_credential_status(cid, "disabled") or 0)
    if affected != 1:
        _audit_worker_write_failed(cid, "disable_failed", admin, affected_rows=affected)
        raise HTTPException(status_code=409, detail={
            "code": 409, "error_code": "CREDENTIAL_STATE_CHANGED",
            "message": "credential was deleted before it could be disabled; refresh and retry"})
    # 响应回读真实状态，不返回常量：写成功但行已被删（或在兼容拓扑下 rowcount
    # 不可靠）时以读模型为准。
    fresh = admin_runtime_credential_row(cid) or {}
    real_status = str(fresh.get("status") or "")
    if not fresh or real_status != "disabled":
        _audit_worker_write_failed(cid, "disable_failed", admin, affected_rows=affected,
                                   error=f"readback status={real_status or 'missing'}")
        raise HTTPException(status_code=409, detail={
            "code": 409, "error_code": "CREDENTIAL_STATE_CHANGED",
            "message": "credential state changed before it could be disabled; refresh and retry"})
    try:
        from src.domains.mgmt.auth.audit import log_audit
        log_audit("admin_worker_disabled", operator_id=admin.get("id"),
                  user_id=str(admin.get("id") or ""),
                  detail={"id": str(cid), "source": "worker", "action": "disable"})
    except Exception as exc:  # noqa: BLE001
        log.warning("admin disable audit failed: %s", exc)
    return {"id": cid, "status": real_status}


@router.post("/global-workers/{cid}/enable", operation_id="admin_global_worker_enable",
             summary="Enable a disabled global worker credential")
def admin_enable_global_worker(cid: int, admin: dict = Depends(require_admin)):
    from src.domains.contracts.runtime_credentials_contract import (
        admin_runtime_credential_row,
        admin_set_runtime_credential_status,
    )
    from src.kernel.session_manager import db, db_lock
    row = admin_runtime_credential_row(cid)
    if not row:
        raise HTTPException(status_code=404, detail={"code": 404, "error_code": "CREDENTIAL_NOT_FOUND",
                          "message": "credential not found"})
    if str(row.get("scope") or "") != "global":
        raise HTTPException(status_code=400, detail={"code": 400, "error_code": "GLOBAL_ONLY",
                          "message": "global worker only"})
    # P0-2：同 disable——启用未命中行（凭据在重发/停用竞态里被删）必须 409，
    # 不能继续去「启用」Provider 并回常量 active。
    affected = int(admin_set_runtime_credential_status(cid, "active") or 0)
    if affected != 1:
        _audit_worker_write_failed(cid, "enable_failed", admin, affected_rows=affected)
        raise HTTPException(status_code=409, detail={
            "code": 409, "error_code": "CREDENTIAL_STATE_CHANGED",
            "message": "credential was deleted before it could be enabled; refresh and retry"})
    fresh = admin_runtime_credential_row(cid) or {}
    real_status = str(fresh.get("status") or "")
    if not fresh or real_status != "active":
        _audit_worker_write_failed(cid, "enable_failed", admin, affected_rows=affected,
                                   error=f"readback status={real_status or 'missing'}")
        raise HTTPException(status_code=409, detail={
            "code": 409, "error_code": "CREDENTIAL_STATE_CHANGED",
            "message": "credential state changed before it could be enabled; refresh and retry"})
    from src.kernel.db_registry import cursor_for
    with cursor_for("mgmt") as _rc:
        _rc.execute("SELECT provider_id FROM grape_t_sandbox_provider_workers WHERE credential_id=?", (cid,))
        _pids = [r[0] for r in (_rc.fetchall() or [])]
    with db_lock:
        c = db.cursor()
        for _pid in _pids:
            c.execute("UPDATE grape_t_sandbox_provider_config SET enabled=1, updated_by=? WHERE id=?",
                      (admin.get("username") or "", _pid))
        db.commit()
    try:
        from src.domains.mgmt.auth.audit import log_audit
        log_audit("admin_worker_enabled", operator_id=admin.get("id"),
                  user_id=str(admin.get("id") or ""),
                  detail={"id": str(cid), "source": "worker", "action": "enable"})
    except Exception as exc:  # noqa: BLE001
        log.warning("admin enable audit failed: %s", exc)
    return {"id": cid, "status": real_status}


@router.post("/global-workers/{cid}/reset-device-binding",
             operation_id="admin_global_worker_reset_device",
             summary="Reset device binding for a global worker (ECS migration)")
def admin_reset_device_binding(cid: int, admin: dict = Depends(require_admin)):
    from src.domains.contracts.runtime_credentials_contract import (
        admin_reset_runtime_credential_device,
        admin_runtime_credential_row,
    )
    row = admin_runtime_credential_row(cid)
    if not row:
        raise HTTPException(status_code=404, detail={"code": 404, "error_code": "CREDENTIAL_NOT_FOUND",
                          "message": "credential not found"})
    if str(row.get("scope") or "") != "global":
        raise HTTPException(status_code=400, detail={"code": 400, "error_code": "GLOBAL_ONLY",
                          "message": "global worker only"})
    admin_reset_runtime_credential_device(cid)
    try:
        from src.domains.mgmt.auth.audit import log_audit
        log_audit("admin_worker_device_reset", operator_id=admin.get("id"),
                  user_id=str(admin.get("id") or ""),
                  detail={"cred_id": str(cid), "action": "reset_device_binding"})
    except Exception as exc:  # noqa: BLE001
        log.warning("admin reset device audit failed: %s", exc)
    return {"id": cid, "device_name": ""}


class RevokeWorkerBody(BaseModel):
    confirm: bool = False


def _revoke_provider_ids(cid: int) -> list[str]:
    """凭据绑定的 Provider id 列表（mapping 优先，legacy 单列回退）。"""
    try:
        from src.domains.mgmt import public as _mg_pub
        return [str(x) for x in (_mg_pub.sandbox_provider_ids_by_credential(cid) or [])]
    except Exception as _pid_e:  # noqa: BLE001 - 单库/测试拓扑：mgmt public 需要独立 DSN
        log.warning(f"admin revoke provider lookup fallback: {_pid_e}")
        from src.kernel.db_registry import cursor_for
        with cursor_for("mgmt") as c:
            c.execute("SELECT provider_id FROM grape_t_sandbox_provider_workers WHERE credential_id=?", (cid,))
            pids = [str(r[0]) for r in (c.fetchall() or [])]
            if not pids:
                c.execute("SELECT id FROM grape_t_sandbox_provider_config WHERE runtime_credential_id=?", (cid,))
                pids = [str(r[0]) for r in (c.fetchall() or [])]
        return pids


def _str_ids(ids) -> list[str]:
    """把 id 序列转成字符串列表（去空、保持输入顺序，供 IN 查询用）。"""
    return [str(x) for x in (ids or []) if str(x)]


def _provider_worker_counts(c, pids, *, exclude_credential_id: "int | None" = None) -> dict:
    """一次 IN 取每个 Provider 的 Worker 关联数：``{provider_id: count}``（缺行=0）。

    CS4-13：原来是「一个 Provider 一条 SELECT COUNT(*)」；批量后组内计数与逐条查询
    等价（同一 WHERE、同一事务），调用方按输入顺序遍历仍得到原结果顺序。
    ``exclude_credential_id`` 用于「排除将要被吊销的凭据」的计数口径。
    """
    counts: dict = {}
    ids = _str_ids(pids)
    if not ids:
        return counts
    ph = ",".join("?" * len(ids))
    if exclude_credential_id is None:
        c.execute("SELECT provider_id, COUNT(*) FROM grape_t_sandbox_provider_workers "
                  "WHERE provider_id IN (" + ph + ") GROUP BY provider_id", tuple(ids))
    else:
        c.execute("SELECT provider_id, COUNT(*) FROM grape_t_sandbox_provider_workers "
                  "WHERE provider_id IN (" + ph + ") AND credential_id<>? "
                  "GROUP BY provider_id", (*ids, exclude_credential_id))
    for _pid, _n in (c.fetchall() or []):
        counts[str(_pid)] = int(_n or 0)
    return counts


def _provider_config_rows(c, pids, columns: tuple) -> dict:
    """一次 IN 取 Provider 配置列：``{provider_id: (col1, col2, ...)}``（缺行不出现）。"""
    rows: dict = {}
    ids = _str_ids(pids)
    if not ids:
        return rows
    ph = ",".join("?" * len(ids))
    _cols = "id" + ("," + ",".join(columns) if columns else "")
    c.execute("SELECT " + _cols + " FROM grape_t_sandbox_provider_config "
              "WHERE id IN (" + ph + ")", tuple(ids))
    for _r in (c.fetchall() or []):
        rows[str(_r[0])] = tuple(_r[1:])
    return rows


def _provider_worker_rows(c, pids) -> dict:
    """一次 IN 取 Provider 的 ``(credential_id, role)`` 映射，组内顺序与原逐条查询一致。

    原实现逐 Provider 按 ``ORDER BY CASE WHEN role='primary' THEN 0 ELSE 1 END,
    credential_id`` 排序；批量查询把 provider_id 放在排序最前面并分组，组内比较键
    不变，故每个 Provider 内部的顺序完全相同。
    """
    rows: dict = {}
    ids = _str_ids(pids)
    if not ids:
        return rows
    ph = ",".join("?" * len(ids))
    c.execute("SELECT provider_id, credential_id, role FROM grape_t_sandbox_provider_workers "
              "WHERE provider_id IN (" + ph + ") "
              "ORDER BY provider_id, "
              "CASE WHEN role='primary' THEN 0 ELSE 1 END, credential_id", tuple(ids))
    for _pid, _cid, _role in (c.fetchall() or []):
        rows.setdefault(str(_pid), []).append((_cid, _role))
    return rows


def _revoke_compensate_mapping(admin: dict, cid: int, pids: list[str],
                               now_iso: str) -> tuple[list[str], list[str]]:
    """吊销后的 mapping/Provider 补偿清理（可重入）。

    P0-3：只在凭据行删除成功之后执行；每条语句都以「当前事实」为准，重放收敛：
    DELETE mapping 以 credential_id 为键（重放 rowcount=0）；Provider 行不存在则
    跳过；detach / primary 重建按「删除后的剩余 mapping」重算，重放得到同一结果。
    所以「凭据已删但本段中途失败」可以整段重跑（再次 revoke 走幂等补偿分支）。

    CS4-13：持锁循环里原来每个 Provider 发 2~3 条 SELECT（计数/配置/存活映射），
    这里收敛成三条 IN 批量读；写语句仍按 Provider 逐条执行（写条数取决于需要补偿的
    Provider 数，无法在不改变语义的前提下并成一条），遍历顺序与 ``pids`` 一致。

    返回 ``(providers_disabled, providers_detached)``。
    """
    from src.kernel.session_manager import db, db_lock

    _disabled: list[str] = []
    _detached: list[str] = []
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM grape_t_sandbox_provider_workers WHERE credential_id=?", (cid,))
        _remaining = _provider_worker_counts(c, pids)
        _configs = _provider_config_rows(c, pids, ("runtime_credential_id", "extra_config"))
        _alive_map = _provider_worker_rows(c, pids)
        for pid in pids:
            remaining = int(_remaining.get(str(pid), 0) or 0)
            _prow = _configs.get(str(pid))
            if not _prow:
                continue
            _pid_cid = int(_prow[0] or 0)
            if remaining == 0:
                # 最后一个 Worker 离开：Provider 保留（模板/审计），解除悬空引用并
                # 回到 pending；relay 档案随 Key 一起清，避免指向已删 Key。
                try:
                    _extra = json.loads(_prow[1]) if _prow[1] else {}
                except (ValueError, TypeError):
                    _extra = {}
                if not isinstance(_extra, dict):
                    _extra = {}
                _extra.pop("relay_key_id", None)
                _extra.pop("relay_key_name", None)
                c.execute("UPDATE grape_t_sandbox_provider_config SET enabled=0, "
                          "runtime_credential_id=0, extra_config=?, validation_status='pending', "
                          "validation_error='', validated_at='', updated_by=?, updated_at=? "
                          "WHERE id=?",
                          (json.dumps(_extra, ensure_ascii=False), admin.get("username") or "",
                           now_iso, pid))
                _disabled.append(pid)
                _detached.append(pid)
                continue
            # 还有 Worker：Primary 指向被吊销凭据时必须把 primary 关系重建到存活
            # Worker，否则 runtime_credential_id 会留下悬空 id。
            _alive = _alive_map.get(str(pid)) or []
            if not _alive:
                continue
            _new_primary = (_pid_cid if any(int(r[0] or 0) == _pid_cid for r in _alive) else 0)
            if not _new_primary or _pid_cid == cid:
                _new_primary = int(_alive[0][0])
                c.execute("UPDATE grape_t_sandbox_provider_config SET runtime_credential_id=?, "
                          "updated_by=? WHERE id=?",
                          (_new_primary, admin.get("username") or "", pid))
                c.execute("UPDATE grape_t_sandbox_provider_workers SET role='primary' "
                          "WHERE provider_id=? AND credential_id=?", (pid, _new_primary))
        db.commit()
    return _disabled, _detached


def _audit_revoke(cid: int, admin: dict, pids, disabled, detached,
                  relay_cleanup, relay_failures, *, credential_deleted: bool) -> None:
    """吊销成功/补偿完成后的审计（吊销、Provider 停用、回收失败三条独立留痕）。"""
    try:
        from src.domains.mgmt.auth.audit import log_audit
        log_audit("runtime_credential_revoked", operator_id=admin.get("id"),
                  user_id=str(admin.get("id") or ""),
                  detail={"id": str(cid), "source": "worker", "action": "revoke",
                          "provider_ids": [str(x) for x in pids],
                          "detached_provider_ids": [str(x) for x in detached],
                          "credential_deleted": bool(credential_deleted),
                          "relay_key_reclaimed": len(relay_cleanup),
                          "relay_key_failed": len(relay_failures)})
        # 最后一个 Worker 吊销会置 Provider enabled=0；Provider 停用是独立的状态变更，
        # 需按 Provider 留痕，否则只能从吊销行反推。
        for _pid in disabled:
            log_audit("admin_provider_disabled_on_revoke", operator_id=admin.get("id"),
                      user_id=str(admin.get("id") or ""),
                      detail={"id": str(_pid), "source": "provider", "action": "disable"})
        # 回收失败必须可追溯（append-only 审计链 + 结构化日志），不能只靠响应字段。
        if relay_failures:
            log_audit("admin_worker_revoke_relay_reclaim_failed", operator_id=admin.get("id"),
                      user_id=str(admin.get("id") or ""),
                      detail={"id": str(cid), "source": "worker",
                              "action": "revoke_relay_key_reclaim_failed",
                              "failures": relay_failures[:10]})
    except Exception as exc:  # noqa: BLE001
        log.warning("admin revoke audit failed: %s", exc)


def _revoke_payload(cid: int, pids, active: int, disabled, detached,
                    relay_cleanup, relay_failures, *, credential_deleted: bool) -> dict:
    """吊销响应（``credential_deleted`` 表达本次调用是否真的删掉了凭据行）。"""
    return {"id": cid, "revoked": True, "credential_deleted": bool(credential_deleted),
            "provider_ids": pids, "active_sandboxes": active,
            "providers_disabled": disabled, "providers_detached": detached,
            "relay_key_cleanup": relay_cleanup,
            "relay_key_reclaim_failed": relay_failures}


def _revoke_active_sandbox_count(pids) -> int:
    """吊销前活跃沙箱计数（跨域容量快照）；快照不可用时按 0，不阻断 detach。"""
    if not pids:
        return 0
    from src.domains.contracts.sandbox_provider_contract import (
        cloud_sandboxes_capacity_count,
    )
    try:
        return int(cloud_sandboxes_capacity_count(pids))
    except Exception as _ac_e:  # noqa: BLE001 - 单库/测试拓扑不阻断 detach；生产三库正常
        log.warning(f"admin revoke active-sandbox check unavailable: {_ac_e}")
        return 0


def _revoke_credential_owner(cid: int) -> str:
    """relay Key 回收需要的 owner 名（必须在凭据行删除前捕获）。"""
    try:
        from src.domains.runtime.public import runtime_credential_owner_name
        return runtime_credential_owner_name(cid) or ""
    except Exception as _own_e:  # noqa: BLE001 - owner 拿不到仍继续，回收结果按失败留痕
        log.warning(f"admin revoke owner lookup failed cred={cid}: {_own_e}")
        return ""


def _revoke_last_worker_relay_refs(cid: int, pids) -> tuple[list[str], dict]:
    """吊销后将不再有 Worker 的 Provider 集合 + 它们的 relay 档案。

    CS4-13：原实现每个 pid 两条 SELECT（排除本凭据的计数 + 配置行）；这里两次 IN
    批量读，``last_pids`` 顺序与 ``pids`` 一致。最后一个 mapping 会被删掉的 Provider
    必须先读出 relay 档案再决定回收；读失败按「有引用但无法回收」处理——宁可审计
    失败，也不把 Key 配额留在平台上。
    """
    from src.kernel.session_manager import db, db_lock

    _last: list[str] = []
    _refs: dict = {}
    with db_lock:
        c = db.cursor()
        _counts = _provider_worker_counts(c, pids, exclude_credential_id=cid)
        for pid in pids:
            if int(_counts.get(str(pid), 0) or 0) == 0:
                _last.append(pid)
        _configs = _provider_config_rows(c, _last, ("runtime_credential_id", "extra_config"))
    for pid in _last:
        _prow = _configs.get(str(pid))
        if not _prow:
            continue
        try:
            _extra = json.loads(_prow[1]) if _prow[1] else {}
        except (ValueError, TypeError):
            _extra = {}
        if not isinstance(_extra, dict):
            _extra = {}
        _refs[pid] = {"runtime_credential_id": int(_prow[0] or 0),
                      "relay_key_id": str(_extra.get("relay_key_id") or "")}
    return _last, _refs


def _revoke_delete_credential_row(cid: int, admin: dict) -> bool:
    """先删凭据行（幂等），返回本次是否真的删掉；删除失败 → 独立审计 + 500。

    P0-3 顺序反转：删除失败时本函数抛 500，调用方其后的一切（relay 回收、
    mapping/Provider 清理）都不执行——凭据仍在，Worker 行为不变，不会留下
    「token 还能用、绑定却没了」的半吊销态。
    """
    from src.domains.contracts.runtime_credentials_contract import (
        delete_runtime_credential,
    )
    try:
        _deleted_rows = int(delete_runtime_credential(str(cid)) or 0)
    except Exception as _del_e:  # 删除失败必须显式 500 + 独立审计（此处 raise，不需 BLE001 豁免）
        _audit_worker_write_failed(cid, "revoke_credential_delete_failed", admin,
                                   error=str(_del_e))
        log.error(f"admin revoke credential delete failed cred={cid}: {_del_e}")
        raise HTTPException(status_code=500, detail={
            "code": 500, "error_code": "CREDENTIAL_DELETE_FAILED",
            "message": "credential deletion failed; mappings and providers left unchanged"
        }) from _del_e
    return _deleted_rows > 0


def _revoke_reclaim_relay_keys(cid: int, last_worker_pids, relay_refs: dict,
                               owner_name: str) -> tuple[list, list]:
    """回收被吊销凭据在平台侧创建的 relay Key（外呼，不持 db_lock）。

    钩子按 mapping/legacy 引用反查 Provider 的 relay 档案，因此必须在补偿清理
    DELETE mapping/重置引用之前调用；放在凭据删除之后：删除失败时不做任何不可回滚
    的平台侧动作。返回 ``(relay_cleanup, relay_failures)``，失败项逐条进审计。
    """
    _relay_cleanup: list = []
    _relay_failures: list = []
    _reclaimed: set = set()
    for pid in last_worker_pids:
        _ref = relay_refs.get(pid) or {}
        _key_id = str(_ref.get("relay_key_id") or "")
        if not _key_id:
            continue  # 手填外部 Key / 无 relay 档案：不碰平台
        _rcid = int(_ref.get("runtime_credential_id") or 0)
        if _rcid <= 0:
            _relay_failures.append({"provider_id": pid, "credential_id": _rcid,
                                    "relay_key_id": _key_id,
                                    "error": "provider credential ref missing"})
            continue
        if _rcid in _reclaimed:
            continue
        _reclaimed.add(_rcid)
        try:
            from src.domains.mgmt.routes.devbox import revoke_relay_key_for_credential
            _res = revoke_relay_key_for_credential(_rcid, owner_name)
        except Exception as _relay_e:  # noqa: BLE001 - 回收失败不阻断本地吊销，必须留痕
            _relay_failures.append({"provider_id": pid, "credential_id": _rcid,
                                    "relay_key_id": _key_id,
                                    "error": str(_relay_e)[:300]})
            continue
        if not isinstance(_res, dict):
            # extra_config 明确写着 relay_key_id，钩子却找不到档案：反查链断了。
            # 不能当“无需回收”静默吞掉，否则配额泄漏无任何痕迹。
            _relay_failures.append({"provider_id": pid, "credential_id": _rcid,
                                    "relay_key_id": _key_id,
                                    "error": "relay reclaim hook found no archive"})
            continue
        _relay_cleanup.append({"provider_id": pid, **_res})
        if str(_res.get("status") or "") != "ok":
            _relay_failures.append({"provider_id": pid, "credential_id": _rcid,
                                    "relay_key_id": _key_id,
                                    "error": f"relay cleanup status={_res.get('status')}"})
    return _relay_cleanup, _relay_failures


def _revoke_compensation_only(admin: dict, cid: int, pids) -> dict:
    """凭据行已不存在但仍有 mapping：走幂等补偿分支，不 404。

    上一次调用可能删掉了凭据行、但 mapping/Provider 补偿没跑完；残留 mapping 指向
    不存在的凭据，只有再跑一遍补偿才能清掉脏引用。是否真的删掉凭据行由响应字段
    ``credential_deleted=false`` 表达。
    """
    if not pids:
        raise HTTPException(status_code=404, detail={"code": 404, "error_code": "CREDENTIAL_NOT_FOUND",
                          "message": "credential not found"})
    from datetime import datetime, timezone

    _now = datetime.now(timezone.utc).isoformat()
    _disabled, _detached = _revoke_compensate_mapping(admin, cid, pids, _now)
    _relay_cleanup: list = []
    _relay_failures: list = []
    _audit_revoke(cid, admin, pids, _disabled, _detached,
                  _relay_cleanup, _relay_failures, credential_deleted=False)
    return _revoke_payload(cid, pids, 0, _disabled, _detached,
                           _relay_cleanup, _relay_failures, credential_deleted=False)


@router.post("/global-workers/{cid}/revoke", operation_id="admin_global_worker_revoke",
             summary="Detach and delete a global worker; active sandboxes require confirm")
def admin_revoke_global_worker(cid: int, body: RevokeWorkerBody = None,
                               admin: dict = Depends(require_admin)):
    """吊销单个 Worker：先删 credential，再 detach mapping；Provider/模板保留。

    有活跃沙箱时 409；confirm=true 后允许强删。最后一个 Worker 离开时 Provider
    不删（模板/审计保留），但必须解除对已删凭据的引用：``runtime_credential_id``
    清零、``extra_config`` 的 relay 档案清空、``validation_status`` 回到 pending，
    凭证引用不再悬空；Provider 留在管理台「待修复」桶等待重新接入。

    P0-3（2026-12-23 复审）顺序与原子性：
    1. 先 ``delete_runtime_credential``（幂等：rowcount=0 = 已删，继续）。删除抛错
       → 500 且 **mapping/Provider/relay Key 一律不动**，本地凭据仍可用，不会出现
       「Worker 还能心跳、管理台却已解绑」的半吊销态；
    2. 删除成功后才回收 relay Key（mapping 仍在，回收钩子按 mapping 反查 Provider），
       最后做 mapping/Provider 补偿清理；该段只依赖当前事实、可整段重放
       （见 ``_revoke_compensate_mapping``）。
    凭据已删但补偿未跑完时再次调用走幂等补偿分支（不 404）；本次调用是否真的删掉
    凭据行由响应字段 ``credential_deleted`` 表达。
    """
    from datetime import datetime, timezone

    from src.domains.contracts.runtime_credentials_contract import (
        admin_runtime_credential_row,
    )

    row = admin_runtime_credential_row(cid)
    # mapping 先读：凭据行已删（上一次删成功但补偿没跑完）时仍有 mapping 指向它，
    # 这种残留要补偿而不是 404，否则脏引用永远清不掉。
    pids = _revoke_provider_ids(cid)
    if not row:
        return _revoke_compensation_only(admin, cid, pids)
    if str(row.get("scope") or "") != "global":
        raise HTTPException(status_code=400, detail={"code": 400, "error_code": "GLOBAL_ONLY",
                          "message": "global worker only"})
    active = _revoke_active_sandbox_count(pids)
    if active and not bool(body and body.confirm):
        raise HTTPException(status_code=409, detail={"code": 409, "error_code": "ACTIVE_SANDBOXES",
                          "message": f"{active} active sandbox(es); confirm=true required",
                          "active_sandboxes": active})
    # relay Key 回收要按 owner 的 AK/SK 删平台 Key，owner 必须在本行凭据删除前捕获
    # （settings 吊销级联同一约束：行删掉后反查为空）。
    _owner_name = _revoke_credential_owner(cid)
    # 最后一个 mapping 会被删掉的 Provider：先读出 relay 档案再决定回收。读失败按
    # 「有引用但无法回收」处理——宁可审计失败，也不把 Key 配额留在平台上。
    _last_worker_pids, _relay_refs = _revoke_last_worker_relay_refs(cid, pids)
    # P0-3 顺序反转：先删凭据行（幂等），删除失败 → 500，且本函数其后的一切
    # （relay 回收、mapping/Provider 清理）都不执行——凭据仍在，Worker 行为不变，
    # 不会留下「token 还能用、绑定却没了」的半吊销态。
    credential_deleted = _revoke_delete_credential_row(cid, admin)
    # 外呼不持 db_lock（回收钩子内有平台 HTTP）。
    _relay_cleanup, _relay_failures = _revoke_reclaim_relay_keys(
        cid, _last_worker_pids, _relay_refs, _owner_name)
    _now = datetime.now(timezone.utc).isoformat()
    # P0-3 补偿清理（mapping/Provider）：凭据行已删，本段只依赖当前事实、可整段重放。
    _disabled, _detached = _revoke_compensate_mapping(admin, cid, pids, _now)
    _audit_revoke(cid, admin, pids, _disabled, _detached,
                  _relay_cleanup, _relay_failures, credential_deleted=credential_deleted)
    if _relay_failures:
        for _fail in _relay_failures:
            log.warning(f"admin revoke relay key reclaim failed cred={cid} "
                        f"provider={_fail.get('provider_id')} key={_fail.get('relay_key_id')} "
                        f"error={_fail.get('error')}")
    return _revoke_payload(cid, pids, active, _disabled, _detached,
                           _relay_cleanup, _relay_failures,
                           credential_deleted=credential_deleted)
