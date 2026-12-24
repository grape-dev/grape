"""Issue #6158：任务提交绑定（commit binding）写入 / 权威读回端点。

路径与 CLI 契约
---------------
- ``POST /api/tasks/commit-binding``：写入绑定，``expected_old_sha`` 做 CAS；
  冲突返回 409 + 结构化 ``error_code=COMMIT_BINDING_CONFLICT``。
- ``GET  /api/tasks/commit-binding``：独立读回
  task_id/workspace_id/task_sha/head_ref/base_ref，并在缺失时回
  ``runtime_binding=unverified`` + 根因 + 恢复路径（不静默返回 null）。

鉴权
----
- 写入：Worker 会话 token（``tk_``，task_id 自动取 ``session_key``）或用户级
  API Key/JWT（须显式 task_id，且仓库在托管范围内）。
- 读取：同上；会话 token 亦可零参自动定位当前任务。
"""
from __future__ import annotations
from src.kernel.audit.decorators import audited

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from src.api.auth_caps import is_worker_session
from src.api.deps import get_current_user_or_api_key
from src.domains.runtime.engine.commit_binding import (
    CONFLICT_CODE,
    INVALID_CODE,
    READ_ERROR_CODE,
    CommitBindingConflict,
    CommitBindingReadError,
    binding_status,
    commit_binding_view,
    metrics_commit_binding_inc,
    write_commit_binding,
)
from src.domains.runtime.routes.repo_access import require_repo_access
from src.kernel import db_registry
from src.kernel.config import log

router = APIRouter(prefix="/api/tasks", tags=["tasks"])


class CommitBindingBody(BaseModel):
    task_id: str = ""
    workspace_id: str = ""
    task_sha: str = ""
    head_ref: str = ""
    base_ref: str = ""
    repo_key: str = ""
    expected_old_sha: str = Field(
        default="",
        description="CAS 比较基准：当前已记录的 task_sha；首写传空串。")


def _task_context(task_id: str) -> tuple[str, str, str]:
    """取任务的 (repo_key, issue_id, agent_type)；不存在返回空三元组。

    读回与 tasks current 共用同一套任务上下文（repo/issue/agent），确保派生工作区
    回退与 current 口径一致。该查询走 runtime 路由游标，DB/连接故障与绑定读取失败
    同语义转 ``CommitBindingReadError``，由路由映射 503——否则上下文阶段裸成 500，
    503 语义被后续 try 漏掉。
    """
    try:
        with db_registry.cursor_for("runtime") as c:
            c.execute("SELECT repo_key, issue_id, agent_type FROM agent_tasks "
                      "WHERE id=? LIMIT 1", (task_id,))
            row = c.fetchone()
    except Exception as e:  # noqa: BLE001 - 转成可区分异常，路由统一映射 503
        log.warning(f"commit binding task context read failed task={task_id}: {e}")
        metrics_commit_binding_inc("read_error")
        raise CommitBindingReadError(task_id, str(e)) from e
    if not row:
        return "", "", ""
    return str(row[0] or ""), str(row[1] or ""), str(row[2] or "")


def _read_error_503(e: CommitBindingReadError) -> HTTPException:
    """绑定读取/上下文读取失败的统一 503（DB/连接故障，非「绑定缺失」）。"""
    return HTTPException(status_code=503, detail={
        "code": 503,
        "error_code": READ_ERROR_CODE,
        "message": "commit binding 读取失败（DB/连接故障），请重试",
        "detail": str(e)[:300],
    })


def _resolve_task_id(user: dict, requested: str) -> str:
    """会话 token 自动定位 ``session_key``；其它身份必须显式 task_id。"""
    if is_worker_session(user):
        session_task = str(user.get("session_key") or "")
        if requested and requested != session_task:
            raise HTTPException(status_code=403, detail={
                "code": 403,
                "message": "无权写入/读取该任务（会话与 task_id 不匹配）"})
        task_id = session_task
    else:
        task_id = requested or ""
    if not task_id:
        raise HTTPException(status_code=404, detail={
            "code": 404, "message": "任务不存在（会话未绑定 task，且未提供 task_id）"})
    return task_id


@router.post(
    "/commit-binding",
    operation_id="tasks_commit_binding_write",
    summary="Write task commit binding (Worker/control plane)",
    description=(
        "记录任务隔离工作区与提交三元组（workspace_id + task_sha + head_ref/base_ref）。"
        "expected_old_sha 做 CAS：与当前 task_sha 不一致时返回 409 + "
        "结构化 error_code=COMMIT_BINDING_CONFLICT（含 current_task_sha），调用方据此重读后重试。"
        "会话 token（tk_）自动取 session_key 作为 task_id。"))
@audited
def write_task_commit_binding(
        body: CommitBindingBody,
        user: dict = Depends(get_current_user_or_api_key)):
    task_id = _resolve_task_id(user, body.task_id)
    try:
        repo_key, issue_id, agent_type = _task_context(task_id)
    except CommitBindingReadError as e:
        raise _read_error_503(e)
    if not repo_key:
        raise HTTPException(status_code=404, detail={
            "code": 404, "message": "任务不存在"})
    require_repo_access(user, repo_key)
    # 落库 repo_key 以任务归属为权威（鉴权也按任务 repo）；body 显式传了不一致的
    # repo_key 时拒绝，避免写入与归属不匹配的跨仓记录。
    body_repo_key = (body.repo_key or "").strip()
    if body_repo_key and body_repo_key != repo_key:
        raise HTTPException(status_code=400, detail={
            "code": 400,
            "error_code": INVALID_CODE,
            "message": f"repo_key 与任务归属不一致：task={repo_key} body={body_repo_key}",
        })
    if not (body.workspace_id or "").strip():
        raise HTTPException(status_code=400, detail={
            "code": 400, "error_code": INVALID_CODE,
            "message": "workspace_id 必填（任务隔离工作区标识/路径）"})
    try:
        binding = write_commit_binding(
            task_id=task_id,
            repo_key=repo_key,
            workspace_id=body.workspace_id.strip(),
            task_sha=(body.task_sha or "").strip(),
            head_ref=(body.head_ref or "").strip(),
            base_ref=(body.base_ref or "").strip(),
            expected_old_sha=(body.expected_old_sha or "").strip(),
        )
    except CommitBindingConflict as e:
        # 冲突被拒的写同样要留痕（谁在什么基准上试图覆盖哪个 sha），否则并发
        # 丢失更新拦截无法追责。审计失败仅告警，不改变 409 语义。
        try:
            from src.domains.mgmt.public import log_audit
            log_audit("task_commit_binding_conflict",
                      detail={"task_id": str(task_id),
                              "repo_key": str(repo_key),
                              "expected_old_sha": str(e.expected_old_sha)[:40],
                              "current_task_sha": str(e.current_task_sha)[:40],
                              "reason": str(e.reason)})
        except Exception as _au:  # noqa: BLE001 - 审计失败不阻断冲突响应
            log.warning(f"task {task_id} commit binding conflict audit failed: {_au}")
        raise HTTPException(status_code=409, detail={
            "code": 409,
            "error_code": CONFLICT_CODE,
            "message": "commit binding CAS 冲突：expected_old_sha 与当前 task_sha 不一致，请重读后重试",
            "reason": e.reason,
            "expected_old_sha": e.expected_old_sha,
            "current_task_sha": e.current_task_sha,
        })
    # 写入成功即落审计（系统态写操作可追溯：何时、哪个任务、绑定了哪个仓的哪个 sha）。
    # 审计失败仅告警，不阻断写入本体。
    try:
        from src.domains.mgmt.public import log_audit
        log_audit("task_commit_binding_set",
                  detail={"task_id": str(task_id),
                          "repo_key": str(repo_key),
                          "task_sha": str((body.task_sha or "").strip())[:40]})
    except Exception as _au:  # noqa: BLE001 - 审计失败不阻断绑定写
        log.warning(f"task {task_id} commit binding audit log failed: {_au}")
    try:
        view = commit_binding_view(
            task_id, repo_key=repo_key, issue_id=issue_id, agent_type=agent_type)
    except CommitBindingReadError as e:
        view = binding_status(binding)
        log.warning(f"commit binding readback failed after write task={task_id}: {e}")
    return {"ok": True, "binding": binding,
            "runtime_binding": view["runtime_binding"],
            "runtime_binding_reason": view["runtime_binding_reason"],
            "runtime_binding_recovery": view["runtime_binding_recovery"]}


@router.get(
    "/commit-binding",
    operation_id="tasks_commit_binding_read",
    summary="Read task commit binding (Worker/control plane)",
    description=(
        "独立读回任务的 task_id/workspace_id/task_sha/head_ref/base_ref。"
        "绑定缺失/工作区缺失/缺 task_sha 时返回 runtime_binding=unverified 及可区分"
        "根因（runtime_binding_reason）与恢复路径（runtime_binding_recovery），不静默返回 null。"
        "会话 token（tk_）可零参自动定位当前任务。"))
def read_task_commit_binding(
        task_id: str = Query("", description="任务 id；会话 token 可省略（取 session_key）"),
        user: dict = Depends(get_current_user_or_api_key)):
    _tid = _resolve_task_id(user, task_id)
    try:
        repo_key, issue_id, agent_type = _task_context(_tid)
    except CommitBindingReadError as e:
        raise _read_error_503(e)
    if not repo_key:
        raise HTTPException(status_code=404, detail={
            "code": 404, "message": "任务不存在"})
    require_repo_access(user, repo_key)
    try:
        view = commit_binding_view(
            _tid, repo_key=repo_key, issue_id=issue_id, agent_type=agent_type)
    except CommitBindingReadError as e:
        raise _read_error_503(e)
    view["repo_key"] = repo_key
    return view
