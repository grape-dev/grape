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
    try:
        with db_registry.cursor_for("runtime") as c:
            c.execute("SELECT repo_key, issue_id, agent_type FROM agent_tasks "
                      "WHERE id=? LIMIT 1", (task_id,))
            row = c.fetchone()
    except Exception as e:
        log.warning(f"commit binding task context read failed task={task_id}: {e}")
        metrics_commit_binding_inc("read_error")
        raise CommitBindingReadError(task_id, str(e)) from e
    if not row:
        return "", "", ""
    return str(row[0] or ""), str(row[1] or ""), str(row[2] or "")


def _read_error_503(e: CommitBindingReadError) -> HTTPException:
    return HTTPException(status_code=503, detail={
        "code": 503,
        "error_code": READ_ERROR_CODE,
        "message": "commit binding 读取失败（DB/连接故障），请重试",
        "detail": str(e)[:300],
    })


def _resolve_task_id(user: dict, requested: str) -> str:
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
        try:
            from src.domains.mgmt.public import log_audit
            log_audit("task_commit_binding_conflict",
                      detail={"task_id": str(task_id),
                              "repo_key": str(repo_key),
                              "expected_old_sha": str(e.expected_old_sha)[:40],
                              "current_task_sha": str(e.current_task_sha)[:40],
                              "reason": str(e.reason)})
        except Exception as _au:
            log.warning(f"task {task_id} commit binding conflict audit failed: {_au}")
        raise HTTPException(status_code=409, detail={
            "code": 409,
            "error_code": CONFLICT_CODE,
            "message": "commit binding CAS 冲突：expected_old_sha 与当前 task_sha 不一致，请重读后重试",
            "reason": e.reason,
            "expected_old_sha": e.expected_old_sha,
            "current_task_sha": e.current_task_sha,
        })
    try:
        from src.domains.mgmt.public import log_audit
        log_audit("task_commit_binding_set",
                  detail={"task_id": str(task_id),
                          "repo_key": str(repo_key),
                          "task_sha": str((body.task_sha or "").strip())[:40]})
    except Exception as _au:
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
