
import asyncio

import os

from fastapi import APIRouter, Depends, HTTPException, Query, Request

from fastapi.responses import StreamingResponse

from src.api.deps import require_no_session_token
from src.api.auth_caps import is_worker_or_api_key

from src.kernel.config import log

from src.domains.runtime.engine.service import (
    list_task_messages, list_wrote_files,
)
from src.domains.mgmt import public as mgmt_public
from src.domains.runtime.engine.log_redaction import (
    log_redact_engine, redact_message, redact_text,
)

router = APIRouter(prefix="/api/task-logs", tags=["task-logs"])

_HEARTBEAT_S = 15

_TAIL_POLL_S = float(os.getenv("TASK_LOG_TAIL_POLL_S", "1.5"))

def _read_engine(task=None, *, placeholder: bool = False):
    token = ""
    if task:
        try:
            token = mgmt_public.task_token(task)
        except Exception as e:
            log.warning(f"task-log read: task token unavailable: {type(e).__name__}")
    return log_redact_engine([token], placeholder=placeholder)


def _mask_messages(messages, engine):
    return [redact_message(m, engine) for m in (messages or [])]


_WROTE_FILES_SCHEMA = {
    "type": "object",
    "properties": {
        "agent_name": {"type": "string"},
        "agent_version": {"type": "string"},
        "device_name": {"type": "string"},
        "last_ip": {"type": "string"},
        "owner_name": {"type": "string"},
        "prompt": {"type": "string"},
        "prompt_full_length": {"type": "integer"},
        "created_at": {"type": "string"},
        "started_at": {"type": "string"},
        "completed_at": {"type": "string"},
        "status": {"type": "string"},
        "issue_id": {"type": "string"},
        "event_seq": {"type": "integer"},
        "repo_key": {"type": "string"},
        "spec": {"type": "string"},
        "cpu_percent": {"type": "number"},
        "memory_percent": {"type": "number"},
        "disk_percent": {"type": "number"},
        "load_avg": {"type": "string"},
        "wrote_files": {
            "type": "array",
            "description": "任务写过的文件清单（派生自 task_messages 的 write/patch tool_use 入参，不扫工作区；无数据为 []）",
            "items": {
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "bytes": {"type": "integer", "description": "写入内容的 utf-8 字节数（patch 取 new_string）"},
                    "tool": {"type": "string"},
                    "seq": {"type": "integer"},
                    "first_seen_at": {"type": "string"},
                },
            },
        },
    },
}

@router.get("/{task_id}/info", operation_id="task_logs_info", summary="Task runtime info", description="Task runtime info: agent/device/machine + received context (prompt).")
def get_task_runtime_info(task_id: str, user: dict = Depends(require_no_session_token)):
    from src.kernel.session_manager import db_lock
    from src.kernel.time_utils import normalize_event_time
    from src.domains.runtime.engine.service import _rt_db as _task_db
    task = _require_task_access(task_id, user)
    with db_lock:
        c = _task_db.cursor()
        c.execute(
            """SELECT ar.name, ar.version, rc.name, rc.last_ip, rc.owner_name, t.prompt,
                      t.created_at, t.started_at, t.completed_at, t.status, t.issue_id, t.event_seq, t.repo_key,
                      rc.cpu_percent, rc.memory_percent, rc.disk_percent, rc.load_avg, rc.spec, t.runtime_id,
                      COALESCE(rc.credential_uid,''), t.env_extra
               FROM agent_tasks t
               LEFT JOIN agent_runtimes ar ON ar.id = t.runtime_id
               LEFT JOIN runtime_credentials rc ON rc.id = ar.credential_id
               WHERE t.id = ?""",
            (task_id,),
        )
        row = c.fetchone()
    if not row:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "任务不存在"})
    agent_name, agent_version, device_name, last_ip, owner_name, prompt = row[:6]
    created_at, started_at, completed_at, status, issue_id, event_seq, repo_key = row[6:13]
    cpu_pct, mem_pct, disk_pct, load_avg, spec = row[13:18] if len(row) > 17 else (0, 0, 0, "", "")
    runtime_id = row[18] if len(row) > 18 else 0
    _cred_uid8 = ((row[19] or "") if len(row) > 19 else "")[:8]
    # Issue #6890：派发期声明注入审计（仅变量名/状态）供任务日志信息条展示缺失变量。
    _dispatch_audit = {"items": [], "missing": []}
    try:
        from src.domains.runtime.engine.env_extra_security import decrypt_env_extra
        from src.domains.runtime.pipeline.dispatch_env_declaration import (
            parse_dispatch_env_audit,
        )
        _raw_env = (row[20] if len(row) > 20 else None)
        if _raw_env:
            _dec = decrypt_env_extra(_raw_env, task_id=task_id, plaintext_policy="report")
            _dispatch_audit = parse_dispatch_env_audit(_dec if isinstance(_dec, dict) else {})
    except Exception as _da_e:
        log.warning("task_logs: dispatch env audit read failed task=%s: %s", task_id, _da_e)
    # 云引擎四段名派生 provider（与 dashboard.py:1789 同口径，[沙箱迁移 i7]）；普通引擎为空
    _sandbox_provider = (agent_name or "").split(":")[2] if (agent_name or "").count(":") >= 3 else ""
    try:
        from src.domains.insight.public import task_model_summary
        model_summary = task_model_summary(task_id, int(runtime_id or 0))
    except Exception:
        model_summary = {"model": "", "source": "unknown", "models": []}
    import re as _re
    _m = _re.search(r"(\d+\.\d+\.\d+)", str(agent_version or ""))
    ver = _m.group(1) if _m else str(agent_version or "")
    from src.domains.runtime.engine.model_state import engine_model_state
    _prompt_len = len(prompt or "")
    _prompt = redact_text(prompt or "", _read_engine(task, placeholder=True))
    _PROMPT_CAP = 8000
    return {
        "agent_name": agent_name or "",
        "agent_version": ver,
        "device_name": device_name or "",
        "last_ip": last_ip or "",
        "owner_name": owner_name or "",
        "prompt": _prompt[:_PROMPT_CAP],
        "prompt_full_length": _prompt_len,
        "created_at": normalize_event_time(created_at),
        "started_at": normalize_event_time(started_at),
        "completed_at": normalize_event_time(completed_at),
        "status": status or "",
        "issue_id": issue_id or "",
        "event_seq": event_seq or 0,
        "repo_key": repo_key or "",
        "spec": spec or "",
        "cpu_percent": cpu_pct or 0,
        "memory_percent": mem_pct or 0,
        "disk_percent": disk_pct or 0,
        "load_avg": load_avg or "",
        "credential_uid8": _cred_uid8,
        "sandbox_provider": _sandbox_provider,
        "wrote_files": list_wrote_files(task_id),
        "dispatch_env_missing": _dispatch_audit.get("missing") or [],
        "model": model_summary.get("model", ""),
        "model_source": model_summary.get("source", "unknown"),
        "models": model_summary.get("models", []),
        "model_state": engine_model_state(
            str(status or ""), str(task_id),
            model_summary.get("models") if isinstance(model_summary.get("models"), list) else [],
            str(agent_name or ""),
            bool(model_summary.get("usage_present"))),
    }

@router.get("/{task_id}/messages", operation_id="task_logs_messages", summary="Task messages", description="Incremental messages: everything after `since` (monotonic seq).")
def get_task_messages(task_id: str, user: dict = Depends(require_no_session_token),
                            since: int = Query(0, ge=0)):
    task = _require_task_access(task_id, user)
    return _mask_messages(list_task_messages(task_id, since=since), _read_engine(task))

@router.get("/{task_id}/stream", operation_id="task_logs_stream", summary="Task message stream (SSE)", description="SSE live stream: buffered messages after `since`, then a live subscription with heartbeat.")
async def stream_task_messages(task_id: str, request: Request,
                               user: dict = Depends(require_no_session_token),
                               since: int = Query(0, ge=0)):
    task = _require_task_access(task_id, user)
    from src.domains.runtime.engine.task_log_stream import subscribe, unsubscribe, sse_frame

    async def gen():
        engine = _read_engine(task)
        last_seq = since
        try:
            initial = _mask_messages(list_task_messages(task_id, since=since), engine)
            for m in initial:
                yield sse_frame(m)
            if initial:
                last_seq = initial[-1].get("seq", last_seq)
        except Exception as e:
            log.warning(f"task-log stream: catch-up failed: {e}")
        q = await subscribe(task_id)
        idle = 0.0
        try:
            while True:
                if await request.is_disconnected():
                    break
                try:
                    payload = await asyncio.wait_for(q.get(), timeout=_TAIL_POLL_S)
                    payload = redact_message(payload, engine)
                    yield sse_frame(payload)
                    _sq = payload.get("seq")
                    if isinstance(_sq, int) and _sq > last_seq:
                        last_seq = _sq
                    idle = 0.0
                except asyncio.TimeoutError:
                    try:
                        tailed = _mask_messages(list_task_messages(task_id, since=last_seq), engine)
                        for m in tailed:
                            yield sse_frame(m)
                            _sq = m.get("seq")
                            if isinstance(_sq, int) and _sq > last_seq:
                                last_seq = _sq
                        if tailed:
                            idle = 0.0
                        else:
                            idle += _TAIL_POLL_S
                    except Exception as e:
                        log.warning(f"task-log stream: tail query failed: {e}")
                        idle += _TAIL_POLL_S
                    if idle >= _HEARTBEAT_S:
                        yield ": keepalive\n\n"
                        idle = 0.0
        finally:
            await unsubscribe(task_id, q)

    return StreamingResponse(
        gen(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )

def _require_task_access(task_id: str, user: dict):
    from src.domains.runtime.engine.service import get_task
    task = get_task(task_id)
    if not task:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "任务不存在"})
    auth_type = user.get("auth_type", "jwt")
    if is_worker_or_api_key(user):
        return task
    if str(task.get("user_id") or "") == str(user.get("id") or ""):
        return task
    repo_key = task.get("repo_key") or ""
    if repo_key:
        from src.domains.mgmt import public as _mgmt

        try:
            _can_read = bool(_mgmt.user_can_manage_repo(user.get("id"), repo_key))
        except Exception as _e:
            log.warning(f"task logs: manage check failed ({repo_key}): {_e}")
            _can_read = False
        if _can_read:
            return task
        raise HTTPException(status_code=403, detail={
            "code": 403, "error_code": "TASK_LOG_FORBIDDEN",
            "message": "仅任务本人或仓库管理员可读任务日志",
        })
    raise HTTPException(status_code=403, detail={"code": 403, "message": "无权访问该任务"})
