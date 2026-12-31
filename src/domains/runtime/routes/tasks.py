from src.kernel.audit.decorators import audited
from src.kernel.user_ids import has_user_id
import asyncio
import json
import os
from datetime import datetime
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field
from src.api.deps import get_current_user_or_api_key, require_no_session_token, get_user_token
from src.api.auth_caps import is_worker_session
from src.kernel.pipeline_constants import (
    TASK_NEXT_STEP_ALLOWED_VALUES, TASK_VERDICT_VALUES,
)
from src.kernel.config import log, WORKSPACE_DIR
from src.kernel.time_utils import normalize_event_time
from src.kernel.session_manager import (
    db, db_lock, get_chat_config, create_conversation, add_message,
)


from src.domains.runtime.issues_center import (
    TaskCloseBody,
    TaskConfirmBody,
    TaskCreateBody,
    TaskNotifyBody,
    TaskStatusBody,
    _ATTACH_ALL_EXTS,
    _ATTACH_ARCHIVE_EXTS,
    _ATTACH_CODE_EXTS,
    _ATTACH_DOC_EXTS,
    _ATTACH_IMAGE_EXTS,
    _ATTACH_MAX_SIZE,
    _TASK_STATUS_FLOWS,
    _attach_base_dir,
    _attach_cleanup_dir,
    _attach_delete,
    _attach_list,
    _attach_obs_key,
    _attach_save,
    _batch_fetch_agent_statuses,
    _batch_fetch_issue_state,
    _batch_running_agent_tasks,
    _build_assignee_filter,
    _build_task_context_message,
    _cleanup_issue_attachments,
    _close_issue_tasks_bot_takeover,
    _close_other_assignee_tasks,
    _ensure_assignee_task_card,
    _ensure_task_conversation,
    _find_agent_task_ids,
    _find_open_issue_by_title,
    _get_feishu_open_id,
    _get_issue_parent,
    _get_issue_parent_id,
    _get_issue_subtask_mode,
    _get_issue_title,
    _get_task_issue_info,
    _get_user_id_by_gitcode,
    _get_gitcode_user_by_user_id,
    _patch_issue_body,
    _post_gitcode_issue,
    _post_github_issue,
    _query_tasks,
    _require_session_repo_token,
    _resolve_user_chat_bot,
    _run_notify,
    _stage_for_new_card,
    cancel_issue_task,
    close_issue_tasks,
    confirm_issue_done,
    create_standard_task,
    create_task_via_issue,
    ensure_issue_task,
    resume_issue_task,
)

router = APIRouter(prefix="/api/tasks", tags=["tasks"])


def ensure_issue_task(repo_key: str, issue_number: str | int, title: str = "",
                      description: str = "", assignee: str = "",
                      event_type: str = "",
                      subtask_mode: int = -1,
                      sender: str = "",
                      org_id: str = "",
                      owner_user_id: int = 0) -> int | None:
    from src.kernel.repo_key import to_repo_key, split_owner_repo
    repo_key = to_repo_key(repo_key)
    try:
        owner = split_owner_repo(repo_key)[0] or ""
    except Exception:
        owner = ""
    _stage_info = None
    try:
        from src.api.session_store import get_issue_stage
        _stage_info = get_issue_stage(repo_key, f"#{issue_number}")
    except Exception:
        _stage_info = None
    if not assignee and _stage_info and _stage_info.get("assignee"):
        assignee = _stage_info["assignee"]
    if not assignee:
        if sender:
            assignee = sender
        else:
            assignee = owner or ""
            if owner:
                log.warning(f"ensure_issue_task: no assignee/sender for #{issue_number} repo={repo_key}, fallback to owner '{owner}'")
    target = assignee or owner or ""
    user_id = owner_user_id if has_user_id(owner_user_id) else (_get_user_id_by_gitcode(target, repo_key) if target else 0)
    if user_id is None:
        user_id = 0
    if not org_id:
        try:
            from src.domains.mgmt import public as _mgmt_public_org
            _repo_org = _mgmt_public_org.repo_org_id_any(repo_key)
            if _repo_org:
                org_id = _repo_org
        except Exception as _e:
            log.debug(f"ensure_issue_task: repo org lookup failed for {repo_key}: {_e}")
    with db_lock:
        c = db.cursor()
        c.execute(
            "SELECT id, conversation_id FROM issue WHERE repo_key=? AND issue_number=? AND status IN ('active','processing') LIMIT 1",
            (repo_key, issue_number)
        )
        row = c.fetchone()
        if row:
            task_id = row[0]
            linked = row[1]
            if org_id:
                c.execute("UPDATE issue SET org_id=? WHERE id=? AND (org_id=0 OR org_id IS NULL)", (org_id, task_id))
            if title:
                c.execute("UPDATE issue SET title=? WHERE id=?", (title, task_id))
            if subtask_mode >= 0:
                c.execute("UPDATE issue SET is_subtask_mode=? WHERE id=?", (subtask_mode, task_id))
            _existing_assignee = ""
            _existing_user_id = 0
            try:
                c.execute("SELECT assignee, user_id FROM issue WHERE id=?", (task_id,))
                _r2 = c.fetchone()
                if _r2:
                    _existing_assignee = _r2[0] or ""
                    _existing_user_id = _r2[1] or 0
            except Exception:
                pass
            _DEFAULT_OWNER_UID = 1
            if (has_user_id(user_id) and str(_existing_user_id) in ("0", str(_DEFAULT_OWNER_UID))
                    and str(_existing_user_id) != str(user_id)):
                c.execute("UPDATE issue SET user_id=? WHERE id=?", (user_id, task_id))
            if target and target != _existing_assignee:
                c.execute("UPDATE issue SET assignee=?, user_id=? WHERE id=?", (target, user_id, task_id))
                try:
                    _close_other_assignee_tasks(repo_key, issue_number, keep_assignee=target)
                except Exception:
                    pass
            db.commit()
        else:
            if not title:
                title = _get_issue_title(repo_key, issue_number)
            if not description:
                description = f"{event_type or 'Issue'}：请在任务中心查看并处理。"
            _subtask_val = subtask_mode if subtask_mode >= 0 else _get_issue_subtask_mode(repo_key, issue_number)
            _parent_val = _get_issue_parent(repo_key, issue_number)
            c.execute(
                "INSERT INTO issue (user_id, assignee, repo_key, issue_number, title, task_description, status, stage, is_subtask_mode, parent_issue_number, parent_issue_id, org_id, created_by) "
                "VALUES (?,?,?,?,?,?,'active',?,?,?,?,?,?)",
                (user_id, target, repo_key, issue_number, title, description,
                 _stage_for_new_card(repo_key, issue_number,
                                     str((_stage_info or {}).get("stage") or "").strip()),
                 _subtask_val, _parent_val, _get_issue_parent_id(repo_key, issue_number), org_id,
                 sender.strip() or _get_gitcode_user_by_user_id(user_id or 0))
            )
            db.commit()
            task_id = c.lastrowid
            linked = None
    if has_user_id(user_id) and not linked:
        try:
            conv_id = _ensure_task_conversation(user_id, repo_key, issue_number, title, description)
            if conv_id:
                with db_lock:
                    c = db.cursor()
                    c.execute("UPDATE issue SET conversation_id=? WHERE id=?", (conv_id, task_id))
                    db.commit()
        except Exception as e:
            log.warning(f"ensure_issue_task conversation link failed: {e}")
    return task_id


def _feishu_api_for_ctx(ctx):
    if not ctx:
        return None
    from src.domains.runtime.im.engine_wiring import feishu_api
    return feishu_api(getattr(ctx, "app_id", "") or "")


@router.post("/notify", operation_id="tasks_notify", summary="Task assign/notify (Agent runtime)", description="Called by issue agents after assign/reassign/takeover: creates a task, refreshes the assignee, writes the conversation and sends static template + Feishu notifications. Session-only (tk_), repo scope must match.")
@audited
async def notify_task(body: TaskNotifyBody, request: Request,
                      user: dict = Depends(get_current_user_or_api_key)):
    res = await asyncio.to_thread(_notify_sync, body, request, user)
    defer = res.pop("_defer", None)
    if defer:
        asyncio.create_task(_run_notify(*defer))
    return res


def _notify_sync(body: TaskNotifyBody, request: Request, user: dict) -> dict:
    from src.kernel.repo_key import to_repo_key
    if not body.assignee or not body.repo_key or not body.issue_number:
        raise HTTPException(status_code=400, detail={"code": 400, "message": "assignee / repo_key / issue_number 必填"})
    body.repo_key = to_repo_key(body.repo_key)
    _session = _require_session_repo_token(request, body.repo_key)
    _agent_type = _session.get("agent_type", "") or "issue"

    from src.domains.mgmt.public import get_all_managed_repos
    managed = {r["repo_key"] for r in get_all_managed_repos()}
    if body.repo_key not in managed:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "仓库未托管"})

    from src.domains.mgmt.public import get_all_bot_usernames
    if body.assignee in get_all_bot_usernames():
        closed = _close_issue_tasks_bot_takeover(body.repo_key, body.issue_number)
        log.info(f"Task notify: bot_takeover assignee={body.assignee} repo={body.repo_key} issue=#{body.issue_number} closed={closed} (task_id=0)")
        return {"ok": True, "issue_id": 0, "task_id": 0, "conversation_id": "",
                "message": f"任务已由 {body.assignee} 接管" + (f"（关闭 {closed} 条待处理任务）" if closed else "（无待处理任务）")}

    user_id = _get_user_id_by_gitcode(body.assignee, body.repo_key)
    if not user_id:
        return {"ok": False, "code": 400, "message": f"责任人 {body.assignee} 未注册平台，无法创建任务"}

    _close_other_assignee_tasks(body.repo_key, body.issue_number, body.assignee)
    title = _get_issue_title(body.repo_key, body.issue_number)
    task_id = _ensure_assignee_task_card(user_id, body.assignee, body.repo_key, body.issue_number,
                                         title, body.task_description)
    if not task_id:
        return {"ok": False, "code": 500, "message": "任务创建失败"}
    log.info(f"Task notify: assignee={body.assignee} repo={body.repo_key} issue=#{body.issue_number} task_id={task_id}")

    conv_id = _ensure_task_conversation(user_id, body.repo_key, body.issue_number,
                                        title, body.task_description, write_context_on_reuse=True)
    if conv_id:
        with db_lock:
            c = db.cursor()
            c.execute("UPDATE issue SET conversation_id=? WHERE id=?", (conv_id, task_id))
            db.commit()

    open_id = _get_feishu_open_id(body.assignee, body.repo_key)
    if not open_id:
        log.warning(f"Task notify: assignee={body.assignee} 无飞书 open_id（unified_user_mapping.feishu_open_id 为空），跳过飞书通知 task_id={task_id} issue=#{body.issue_number}")
    cfg = get_chat_config(user_id) if user_id else {"backend": "opencode"}
    ctx = _resolve_user_chat_bot(None, user_id)
    if not ctx:
        log.warning(f"Task notify: assignee={body.assignee} 未配置本人 chat bot，跳过飞书通知 task_id={task_id} issue=#{body.issue_number}")
    api = _feishu_api_for_ctx(ctx)
    defer = (ctx, api, user_id, conv_id, open_id,
             body.task_description, body.repo_key, body.issue_number, cfg)
    payload = {"ok": True, "issue_id": task_id, "task_id": task_id, "conversation_id": conv_id,
               "message": "任务已创建并通知责任人"}
    payload["_defer"] = defer
    return payload


@router.post("/awaiting-input", operation_id="tasks_awaiting-input", summary="Declare task awaiting-input (Agent runtime)", description="[moved] awaiting-input 已迁移至 POST /api/issues/{issue_id}/awaiting-input（issue-explicit-awaiting-input-api-design.md）；本端点保留为 410 路由，避免旧调用方误用。")
@audited
def awaiting_input_task_moved(issue_number: int = 0, issue_id: int = 0):
    raise HTTPException(status_code=410, detail={"code": 410,
                                                 "message": "awaiting-input 已迁移至 POST /api/issues/{issue_id}/awaiting-input"})


class TaskCreateBody(BaseModel):
    repo_key: str = ""
    title: str = ""
    description: str = ""
    assignee: str = ""
    scene_id: str = ""
    is_subtask_mode: int = 0
    attachments: list[str] = []






class TaskSelfCompleteBody(BaseModel):
    task_id: str = ""
    result_text: str = ""
    next_step: str = Field(
        default="",
        description="Next routing/action label; empty means undeclared",
        json_schema_extra={"enum": [""] + list(TASK_NEXT_STEP_ALLOWED_VALUES)},
    )
    next_hop: str = ""
    actions: list = []
    conclusion: str = ""
    artifacts: list = []
    issue_summary: str = ""
    verdict: str = Field(
        default="",
        description="Machine-readable completion verdict",
        json_schema_extra={"enum": [""] + list(TASK_VERDICT_VALUES)},
    )
    blocked_reason: str = ""
    resume_entry: str = ""
    issue_number: int = 0
    node: str = ""
    repository: str = ""
    session_id: str = ""
    client_version: str = ""
    overwrite: bool = False
    expected_result_text: str = ""



def _issue_scene_cfg_for_task(repo_key: str, issue_id: str) -> dict | None:
    try:
        from src.api.session_store import get_issue_scene
        from src.domains.mgmt.pipeline_config import get_pipeline_config
        scene_id = ""
        sc = get_issue_scene(repo_key, issue_id)
        if sc and sc[0]:
            scene_id = sc[0]
        return get_pipeline_config(scene_id or "default", repo_key=repo_key) or None
    except Exception as e:
        log.warning(f"finish gate: scene resolve failed repo={repo_key} "
                    f"issue={issue_id} (fail-open): {e}")
        return None


def _vcs_readback_texts(repo_key: str, artifacts) -> dict:
    out = {"commit_message": "", "pr_body": ""}
    try:
        from src.domains.runtime.engine.node_artifacts import (
            extract_commit_refs, extract_pr_numbers)
        refs = extract_commit_refs(artifacts)
        prs = extract_pr_numbers(artifacts)
        if not refs and not prs:
            return out
        from src.kernel.repo_key import parse_repo_key
        provider, owner, repo = parse_repo_key(repo_key)
        from src.domains.runtime.vcs.git_repo_support import _vcs_req
        from src.domains.runtime.vcs.git_repo_support import _provider_module, _vcs_url
        mod = _provider_module(provider)
        if mod is None:
            return out
        token = ""
        try:
            from src.kernel.token_service import get_bot_identity_token
            token = get_bot_identity_token(repo_key) or ""
        except Exception:
            token = ""
        if not token:
            try:
                token = mod.bot_token(repo_key) or ""
            except Exception:
                token = ""
        if not token:
            return out
        if refs:
            try:
                data = _vcs_req(provider, "GET",
                                _vcs_url(owner, repo, "/commits",
                                         {"sha": refs[0], "per_page": 1}, provider), token)
                rows = data if isinstance(data, list) else []
                if rows and isinstance(rows[0], dict):
                    commit = rows[0].get("commit") or {}
                    out["commit_message"] = str(commit.get("message") or "")
                log.debug(f"finish gate: commit readback ok repo={repo_key} "
                          f"sha={refs[0][:9] if refs[0] else ''} rows={len(rows)}")
            except Exception as e:
                log.warning(f"finish gate: commit readback failed repo={repo_key}: {e}")
        if prs:
            try:
                data = _vcs_req(provider, "GET",
                                _vcs_url(owner, repo, f"/pulls/{int(prs[0])}",
                                         None, provider), token)
                if isinstance(data, dict):
                    out["pr_body"] = str(data.get("body") or "")
                log.debug(f"finish gate: PR readback ok repo={repo_key} pr={prs[0]}")
            except Exception as e:
                log.warning(f"finish gate: PR readback failed repo={repo_key}: {e}")
    except Exception as e:
        log.warning(f"finish gate: readback setup failed repo={repo_key} (ignored): {e}")
    return out


def _run_gate_readback(task_id: str, repo_key: str, artifacts) -> dict:
    run_id, generation = "", 0
    try:
        from src.domains.runtime.engine.run_identity import get_task_run
        run_id, generation = get_task_run(task_id)
    except Exception as e:
        log.warning(f"finish gate: get_task_run failed task={task_id} (ignored): {e}")
    texts = _vcs_readback_texts(repo_key, artifacts) if run_id else {
        "commit_message": "", "pr_body": ""}
    return {"run_id": run_id, "generation": generation, **texts}


def _evaluate_finish_artifacts(task: dict, body: TaskSelfCompleteBody) -> dict:
    from src.domains.runtime.engine.node_artifacts import evaluate_finish_gate
    scene_cfg = _issue_scene_cfg_for_task(task.get("repo_key") or "",
                                           task.get("issue_id") or "")
    def _lazy_readback():
        return _run_gate_readback(str(task.get("id") or ""),
                                  task.get("repo_key") or "", body.artifacts)
    return evaluate_finish_gate(task=task, scene_cfg=scene_cfg,
                                artifacts=body.artifacts,
                                client_version=body.client_version,
                                readback=_lazy_readback)


def _validate_task_completion_contract(body: TaskSelfCompleteBody, *,
                                        agent_type: str = "",
                                        node: str = "") -> None:
    from src.domains.runtime.task_verdict import (
        allowed_next_step_values,
        allowed_verdict_values,
        legacy_next_step_map,
        next_step_is_status_like,
        next_step_is_valid,
        normalize_next_step,
        normalize_verdict,
        verdict_is_valid,
    )
    next_step = normalize_next_step(body.next_step)
    if not next_step_is_valid(next_step):
        _mapped = legacy_next_step_map(next_step)
        if _mapped is not None:
            next_step = _mapped
            body.next_step = next_step
    if not next_step_is_valid(next_step):
        if next_step_is_status_like(next_step):
            raise HTTPException(status_code=422, detail={
                "code": 422,
                "error_code": "next_step_is_status",
                "field": "next_step",
                "value": next_step,
                "allowed_values": allowed_next_step_values(),
                "message": "next_step 只表达路由/后续动作，不得承载执行状态；"
                           "阻塞或未通过请改用 verdict 字段",
            })
        raise HTTPException(status_code=422, detail={
            "code": 422,
            "error_code": "invalid_next_step",
            "field": "next_step",
            "value": next_step,
            "allowed_values": allowed_next_step_values(),
            "message": "next_step 取值非法，请使用 allowed_values 中的合法值",
        })
    body.next_step = next_step
    verdict = normalize_verdict(body.verdict)
    body.verdict = verdict
    if not verdict_is_valid(verdict):
        raise HTTPException(status_code=422, detail={
            "code": 422,
            "error_code": "invalid_verdict",
            "field": "verdict",
            "value": verdict,
            "allowed_values": allowed_verdict_values(),
            "message": "verdict 取值非法，请使用 allowed_values 中的合法值",
        })


def _compose_structured_result(body: TaskSelfCompleteBody, fallback: str) -> str:
    import json as _json
    from src.domains.runtime.task_verdict import blocking_verdict_of
    result_text = (body.result_text or "").strip() or fallback
    _structured = {
        "actions": body.actions or [],
        "conclusion": body.conclusion or result_text,
        "artifacts": body.artifacts or [],
        "next_step": body.next_step,
        "issue_summary": body.issue_summary or result_text,
    }
    _verdict = str(getattr(body, "verdict", "") or "").strip()
    if _verdict:
        _structured["verdict"] = _verdict
    _blocking = blocking_verdict_of({
        "verdict": _verdict,
        "blocked_reason": getattr(body, "blocked_reason", ""),
        "conclusion": body.conclusion,
        "result_text": result_text,
        "issue_summary": body.issue_summary,
        "resume_entry": getattr(body, "resume_entry", ""),
    })
    if _blocking:
        _structured["blocked_reason"] = _blocking["blocked_reason"]
        _structured["resume_entry"] = _blocking["resume_entry"]
    else:
        _blocked_reason = str(getattr(body, "blocked_reason", "") or "").strip()
        _resume_entry = str(getattr(body, "resume_entry", "") or "").strip()
        if _blocked_reason:
            _structured["blocked_reason"] = _blocked_reason
        if _resume_entry:
            _structured["resume_entry"] = _resume_entry
    return _json.dumps(_structured, ensure_ascii=False)


def _resolve_issue_task_id(repo_key: str, issue_number: str | int,
                           title: str = "") -> int:
    try:
        from src.domains.runtime.issues_center import resolve_issue_card_ids
        _info = resolve_issue_card_ids(repo_key, issue_number)
        if _info.get("issue_id") is not None and _info["issue_id"]:
            return int(_info["issue_id"])
    except Exception as e:
        log.warning(f"external complete #2792: issue task lookup failed "
                    f"repo={repo_key} issue=#{issue_number}: {e}")
    return int(ensure_issue_task(repo_key, issue_number, title=title) or 0)


def _complete_external_node_report(body: TaskSelfCompleteBody, user: dict) -> dict:
    from src.kernel.repo_key import to_repo_key
    from src.api.external_node_report import build_external_node_event
    from src.domains.runtime.event_store import append_event

    _raw_repo = str(body.repository or "").strip()
    if not _raw_repo:
        raise HTTPException(status_code=400, detail={
            "code": 400,
            "message": "缺少 repository（外部结论上报必须显式指定仓库：owner/repo 或 repo_key）"})
    repo_key = to_repo_key(_raw_repo)
    _require_repo_access(user, repo_key)

    node = str(body.node or "").strip()
    if not node:
        raise HTTPException(status_code=400, detail={"code": 400, "message": "缺少 node（节点标识）"})
    _validate_task_completion_contract(body, node=node)

    session = str(body.session_id or "").strip() or f"u{user.get('id') or 0}"
    result_text = _compose_structured_result(
        body, f"外部执行结论上报：{node}")
    task_id = _resolve_issue_task_id(repo_key, int(body.issue_number))

    from src.domains.runtime.task_verdict import (
        blocking_failure_info, blocking_verdict_of,
        declare_issue_blocked, structured_of_result_text,
    )
    _structured_result = structured_of_result_text(result_text) or {}
    _blocking_info = blocking_verdict_of(_structured_result)
    fields = build_external_node_event(
        body.issue_number, node, result_text,
        task_id=task_id, session=session,
        actor=str(user.get("username") or ""))
    _on_insert = None
    if _blocking_info:
        fields["status"] = "failed"
        fields["payload"]["verdict"] = _blocking_info["verdict"]
        fields["payload"]["blocked_reason"] = _blocking_info["blocked_reason"]
        fields["payload"]["resume_entry"] = _blocking_info["resume_entry"]
        _structured_out = json.dumps(_structured_result, ensure_ascii=False)
        _failure_info = json.dumps(
            blocking_failure_info(_blocking_info), ensure_ascii=False)

        def _write_blocking_event_fields(c, _seq):
            from src.domains.runtime.event_store import _events_columns
            _cols = _events_columns(c)
            _sets, _vals = [], []
            if "structured_output" in _cols:
                _sets.append("structured_output=?")
                _vals.append(_structured_out)
            if "failure_info" in _cols:
                _sets.append("failure_info=?")
                _vals.append(_failure_info)
            if "exit_code" in _cols:
                _sets.append("exit_code=?")
                _vals.append(1)
            if _sets:
                c.execute(
                    f"UPDATE events SET {', '.join(_sets)} WHERE seq=?",
                    tuple(_vals) + (_seq,))

        _on_insert = _write_blocking_event_fields
    try:
        _scene_cfg = _issue_scene_cfg_for_task(repo_key, f"#{int(body.issue_number)}")
        from src.domains.runtime.engine.node_artifacts import evaluate_finish_gate
        _outcome = evaluate_finish_gate(
            task={"agent_type": node}, scene_cfg=_scene_cfg, artifacts=body.artifacts,
            client_version=body.client_version, readback={"run_id": "", "generation": 0})
        if _outcome.get("missing"):
            fields["payload"]["artifacts_missing"] = _outcome["missing"]
            if _outcome.get("node"):
                fields["payload"]["artifacts_node"] = _outcome["node"]
            log.info(f"external complete #4362: artifacts_missing recorded "
                     f"repo={repo_key} issue=#{body.issue_number} node={node} "
                     f"missing={_outcome['missing']}")
    except Exception as _ge:
        log.warning(f"external complete #4362: artifacts hint failed (ignored): {_ge}")
    seq = append_event(repo_key=repo_key, on_insert=_on_insert, **fields)
    created = seq > 0
    if seq < 0:
        seq = -seq
        log.info(f"external complete #2792: idempotent hit repo={repo_key} "
                 f"issue=#{body.issue_number} node={node} session={session} seq={seq}")
    if not seq:
        raise HTTPException(status_code=500, detail={
            "code": 500, "message": "外部执行结论落库失败（事件存储不可用，可重试）"})
    _blocked = None
    _applied_blocking = None
    if _blocking_info:
        if created:
            _applied_blocking = _blocking_info
        else:
            from src.domains.runtime.event_store import read_event_failure
            _existing_failure = (read_event_failure(repo_key, seq) or {}).get(
                "failure_info") or {}
            _applied_blocking = blocking_verdict_of(_existing_failure)
    if _applied_blocking:
        _decl = declare_issue_blocked({
            "repo_key": repo_key,
            "issue_id": f"#{int(body.issue_number)}",
            "agent_type": "",
        }, _applied_blocking) or {}
        _blocked = {
            "declared": bool(_decl.get("declared")),
            "reason": str(_decl.get("reason") or ""),
            "issue_status": str(_decl.get("status") or ""),
        }
        log.info(f"external complete #2792: blocked verdict repo={repo_key} "
                 f"issue=#{body.issue_number} node={node} "
                 f"verdict={_applied_blocking['verdict']} seq={seq} "
                 f"declared={_blocked['declared']} "
                 f"reason={_blocked['reason'] or 'ok'}")
    log.info(f"external complete #2792: node event written repo={repo_key} "
             f"issue=#{body.issue_number} node={node} session={session} "
             f"seq={seq} created={created}")
    _resp = {
        "ok": True, "external": True, "already": not created,
        "seq": seq, "issue_number": int(body.issue_number), "node": node,
        "session": session, "task_id": task_id,
        "status": "blocked" if _applied_blocking else "completed",
        "source": "external",
    }
    if _applied_blocking:
        _resp.update(
            verdict=_applied_blocking["verdict"],
            blocked_reason=_applied_blocking["blocked_reason"],
            resume_entry=_applied_blocking["resume_entry"],
            blocked=_blocked,
        )
    return _resp


_VALID_NEXT_HOPS = ("vod", "issue", "coding", "qa", "sre")


def _dispatch_next_hop(task: dict, next_hop: str, *, source: str = "tasks_complete") -> dict:
    hop = str(next_hop or "").strip()
    if hop not in _VALID_NEXT_HOPS:
        return {"ok": False, "seq": 0, "next_hop": hop, "reason": "invalid_next_hop"}
    repo_key = task.get("repo_key") or ""
    issue_id = task.get("issue_id") or ""
    if not repo_key or not issue_id:
        return {"ok": False, "seq": 0, "next_hop": hop, "reason": "missing_task_context"}
    try:
        from src.api.session_store import get_issue_scene
        _scene = get_issue_scene(repo_key, issue_id)
        scene_id = ((_scene[0] if _scene else "") or "default")
    except Exception:
        scene_id = "default"
    transition = None
    try:
        from src.domains.mgmt.pipeline_config import get_pipeline_transition
        transition = get_pipeline_transition(
            scene_id, task.get("agent_type") or "", repo_key=repo_key)
    except Exception as e:
        log.warning(f"next_hop: resolve transition failed issue={issue_id}: {e}")
    if not isinstance(transition, dict):
        transition = {}
    if str(transition.get("next_role") or "") != hop:
        transition = {
            "node": transition.get("node") or {"id": task.get("agent_type") or ""},
            "next_node": {"id": hop},
            "next_role": hop,
            "handoff": "a2a",
            "terminal": False,
        }
    dispatch_task = dict(task)
    try:
        from src.kernel.repo_key import account_from_repo_key, from_repo_key
        _repo = from_repo_key(repo_key) or ""
        if _repo and not dispatch_task.get("account"):
            dispatch_task["account"] = account_from_repo_key(repo_key)
    except Exception:
        pass
    try:
        from src.domains.runtime.engine.service import _create_auto_advance_a2a
        _round_report = {}
        seq = _create_auto_advance_a2a(
            dispatch_task, hop, scene_id, transition,
            payload_extra={"lightweight_handoff": True, "handoff_source": source},
            dedup_round=True, round_report=_round_report)
        _supersede_seqs = [int(s) for s in (_round_report.get("superseded_seqs") or [])]
    except Exception as e:
        log.warning(f"next_hop: dispatch failed issue={issue_id} hop={hop}: {e}")
        return {"ok": False, "seq": 0, "next_hop": hop, "reason": f"dispatch_error:{type(e).__name__}"}
    if seq is None:
        seq = 0
    if seq < 0:
        _reused_seq = abs(int(seq))
        log.info(f"next_hop: reused issue={issue_id} hop={hop} "
                 f"existing_seq={_reused_seq}")
        return {"ok": True, "seq": _reused_seq, "next_hop": hop, "reason": "",
                "deduplicated": True, "reused": True,
                "superseded_old": _supersede_seqs}
    if not seq:
        return {"ok": False, "seq": 0, "next_hop": hop, "reason": "dispatch_failed",
                "superseded_old": _supersede_seqs}
    log.info(f"next_hop: lightweight handoff issue={issue_id} {task.get('agent_type')}"
             f"→{hop} seq={seq} source={source}")
    if _supersede_seqs:
        log.info(f"next_hop: superseded old events issue={issue_id} hop={hop} "
                 f"seqs={_supersede_seqs} new_seq={seq}")
    return {"ok": True, "seq": int(seq), "next_hop": hop, "reason": "",
            "reused": False, "superseded_old": _supersede_seqs}


def _handoff_alert(task: dict) -> dict | None:
    try:
        from src.domains.runtime.handoff_guard import (
            STATUS_MISSING, STATUS_OK, check_task_handoff)
        from src.kernel.handoff_metrics import observe_check

        rep = check_task_handoff(task)
        observe_check(rep.get("status"))
        if rep.get("status") == STATUS_MISSING:
            log.warning(
                f"handoff missing: task={task.get('id')} repo={task.get('repo_key')} "
                f"issue={task.get('issue_id')} node={rep.get('node')} "
                f"target={rep.get('target_agent')}")
            return rep
        if rep.get("status") == STATUS_OK and rep.get("reused_seq"):
            return rep
        return None
    except Exception as e:
        try:
            from src.kernel.handoff_metrics import observe_check

            observe_check("error")
        except Exception as e2:
            log.debug(f"handoff metric skipped task={task.get('id')}: {e2}")
        log.warning(f"handoff check skipped task={task.get('id')}: {e}")
        return None


@router.get("/preflight", operation_id="tasks_preflight",
            summary="Preflight Git credential before starting a task",
            description="Checks whether the current user has a usable VCS token for the task repository. Returns 200 when ready and 424 with a structured error_code when the user must configure a token first. Session tokens (tk_) are always ready because the runtime injects the task-scoped token.")
def task_preflight(repo_key: str = Query(..., min_length=1),
                   user: dict = Depends(get_current_user_or_api_key)):
    from src.kernel.repo_key import parse_repo_key, to_repo_key
    from src.api.auth_caps import is_worker_session
    rk = to_repo_key(repo_key)
    provider = parse_repo_key(rk)[0] or "gitcode"
    if is_worker_session(user):
        return {"ready": True, "provider": provider, "source": "session"}
    from src.api.deps import get_user_token_for_repo
    uid = str(user.get("id") or "")
    token = get_user_token_for_repo(rk, str(user.get("username") or ""), uid)
    if token:
        return {"ready": True, "provider": provider, "source": "user"}
    raise HTTPException(status_code=424, detail={
        "code": 424,
        "error_code": f"{provider.upper()}_TOKEN_NOT_CONFIGURED",
        "message": f"当前用户未配置可用的 {provider} token；请先在设置中配置后再启动任务",
        "repo_key": rk,
        "settings_endpoint": "/api/settings/credentials",
    })

@router.post("/complete", operation_id="tasks_complete", summary="Self-report task complete", description="Agent self-reports completion of an execution instance. body.task_id takes priority; a session token falls back to session_key when task_id is absent, and the task must belong to that session (403 otherwise). A user-level caller needs task_id, or issue_number + node for an external node report. overwrite=true rewrites the stored terminal result via CAS on expected_result_text (409 on mismatch). Structured fields build a structured result_text.")
@audited
def self_complete_task(body: TaskSelfCompleteBody, user: dict = Depends(get_current_user_or_api_key)):
    from src.kernel import db_lock_metrics as _dlm

    with _dlm.complete_lock_retry():
        return _self_complete_task_impl(body, user)


def _self_complete_task_impl(body: TaskSelfCompleteBody, user: dict):
    from src.domains.mgmt import public as _user_db

    _body_tid = str(body.task_id or "").strip()
    if _body_tid:
        task_id = _body_tid
    elif is_worker_session(user):
        task_id = user.get("session_key") or ""
    elif body.issue_number and str(body.node or "").strip():
        return _complete_external_node_report(body, user)
    else:
        task_id = ""
    if not task_id:
        raise HTTPException(status_code=400, detail={"code": 400, "message": "缺少 task_id（body.task_id 优先，缺失时会话 token 自动定位）"})

    with db_lock:
        c = db.cursor()
        c.execute("SELECT id, repo_key, status, self_reported, agent_type, issue_id, "
                  "skill, prompt, result_text, env_extra, runtime_id, "
                  "event_seq, started_at, created_at, server_url "
                  "FROM agent_tasks WHERE id=?", (task_id,))
        row = c.fetchone()
    if not row:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "任务不存在"})
    _repo, _status, _self_reported = row[1], row[2], row[3] or 0
    _gate_task = {"id": task_id, "repo_key": _repo, "status": _status,
                  "agent_type": row[4] or "", "issue_id": row[5] or "",
                  "skill": row[6] or "", "prompt": row[7] or "",
                  "result_text": row[8] or "", "env_extra": row[9] or "",
                  "runtime_id": row[10] or 0,
                  "event_seq": row[11] or 0,
                  "started_at": row[12] or "", "created_at": row[13] or "",
                  "server_url": row[14] or ""}

    if is_worker_session(user):
        if user.get("session_key") != task_id or user.get("repo_key") != _repo:
            raise HTTPException(status_code=403, detail={"code": 403, "message": "无权完成该任务（作用域不匹配）"})
    else:
        managed = {r.get("repo_key") for r in _user_db.get_managed_repos(user.get("id") or 0)}
        if _repo not in managed:
            raise HTTPException(status_code=403, detail={"code": 403, "message": "无权完成该任务（非本人托管仓库）"})
    _validate_task_completion_contract(body, agent_type=row[4] or "")

    if _status == "cancelled" and not body.overwrite:
        _resumed = {}
        try:
            from src.domains.runtime.engine import cascade_resume as _cr
            with db_lock:
                _err_row = db.cursor().execute(
                    "SELECT errors FROM agent_tasks WHERE id=?", (task_id,)).fetchone()
            if _err_row and _cr.task_has_resume_marker(_err_row[0] or ""):
                _resumed = _cr.revive_and_reissue(
                    task_id, reason="tasks complete self-report after cascade cancel",
                    trigger="tasks_complete")
        except Exception as _cre:
            from src.kernel.db_lock_metrics import LockAcquireTimeout as _LockAcquireTimeout
            if isinstance(_cre, _LockAcquireTimeout):
                raise
            log.warning(f"tasks complete: cascade resume failed task={task_id}: {_cre}")
        if not _resumed.get("ok"):
            _work_done = bool(
                _self_reported or body.result_text or body.actions
                or body.artifacts or body.conclusion or body.issue_summary
                or str(_gate_task.get("result_text") or "").strip())
            if str(body.next_hop or "").strip() and _work_done:
                _hop = _dispatch_next_hop(
                    _gate_task, body.next_hop, source="tasks_complete_cancelled")
                return {"ok": True, "task_id": task_id, "status": _status,
                        "already": True, "recoverable_from_cascade": False,
                        "lightweight_handoff": _hop}
            return {"ok": True, "task_id": task_id, "status": _status, "already": True,
                    "recoverable_from_cascade": False}
        _status = _resumed.get("status") or "queued"

    _gate = _evaluate_finish_artifacts(_gate_task, body)
    if _gate.get("active") and _gate.get("missing"):
        log.warning(f"finish gate: artifact_required task={task_id} "
                    f"node={_gate.get('node') or '-'} missing={_gate.get('missing')}")
        raise HTTPException(status_code=409, detail={
            "code": "artifact_required",
            "message": "产物声明校验未通过（artifact_required）：缺 required 项 "
                       f"{_gate.get('missing')}，请补产物后重新自报完成",
            "missing": _gate.get("missing") or [],
            "required": _gate.get("required") or [],
            "node": _gate.get("node") or "",
        })
    _gate_warnings = list(_gate.get("warnings") or [])
    if not _gate.get("active") and _gate.get("missing"):
        _gate_warnings.append(
            f"artifacts_missing(未拦截): {', '.join(_gate.get('missing'))}")

    _handoff = _handoff_alert(_gate_task)
    _handoff_kv = {"handoff": _handoff} if _handoff else {}

    result_text = _compose_structured_result(
        body, f"任务自报完成{(' / ' + body.next_step) if body.next_step else ''}")
    try:
        from src.kernel.auth_sdk.leak_guard import scan_task_output
        _extra = ""
        try:
            _extra = json.dumps(
                {"actions": getattr(body, "actions", None),
                 "artifacts": getattr(body, "artifacts", None),
                 "conclusion": getattr(body, "conclusion", ""),
                 "issue_summary": getattr(body, "issue_summary", "")},
                ensure_ascii=False, default=str)
        except Exception:
            pass
        _leak_out = scan_task_output(result_text, session_key=str(task_id),
                                     source="self-complete", extra_text=_extra)
        if _leak_out.get("hits"):
            try:
                from src.domains.runtime.engine.auth_metrics import record_token_leak
                record_token_leak("revoked" if _leak_out.get("revoked") else "unverified")
            except Exception:
                pass
    except Exception as _lk:
        log.warning(f"tasks complete: leak scan failed task={task_id}: {_lk}")
    from src.domains.runtime.engine import service as _svc
    if body.overwrite:
        _ow = _svc.overwrite_task_result(task_id, result_text, (body.expected_result_text or ""))
        if _ow != "overwritten":
            raise HTTPException(status_code=409, detail={"code": 409,
                "message": "覆盖冲突：任务非 completed/failed 终态，或 result_text 与 expected_result_text 不匹配"})
        try:
            from src.domains.mgmt.public import log_audit
            log_audit("task_result_overwritten",
                      detail={"task_id": str(task_id),
                              "old_result_text_summary": str(_gate_task.get("result_text") or "")[:200]})
        except Exception as _au:
            log.warning(f"task {task_id} overwrite audit log failed: {_au}")
        return {"ok": True, "task_id": task_id, "status": _status, "overwritten": True,
                "artifacts_warnings": _gate_warnings}

    from src.domains.runtime.task_verdict import (
        blocking_verdict_of, structured_of_result_text,
    )
    _blocking_info = blocking_verdict_of(structured_of_result_text(result_text))
    if (_blocking_info and not str(body.next_hop or "").strip()
            and _status not in _svc.TASK_TERMINAL_STATUSES):
        _svc.set_task_signal(task_id, "self_reported", result_text)
        _blocked = _svc.mark_task_blocked_by_verdict(
            task_id, _gate_task, result_text, _blocking_info)
        return {"ok": True, "task_id": task_id, "status": "blocked",
                "self_reported": True, "verdict": _blocking_info["verdict"],
                "blocked_reason": _blocking_info["blocked_reason"],
                "resume_entry": _blocking_info["resume_entry"],
                "blocked": _blocked,
                "artifacts_warnings": _gate_warnings}

    if _handoff and _handoff.get("status") == "missing" \
            and _status not in _svc.TASK_TERMINAL_STATUSES:
        _miss = {"attempt": 0, "should_alert": False, "alerted": False, "notified": False}
        _gate_on = False
        try:
            from src.domains.runtime import handoff_guard as _hg
            _gate_on = _hg.gate_active(getattr(body, "client_version", ""))
            _miss.update(_hg.register_missing_handoff(_gate_task) or {})
            if _miss.get("should_alert"):
                if _hg.notify_missing_handoff(
                        _gate_task, dict(_handoff, attempt=_miss.get("attempt") or 0)):
                    _hg.mark_alerted(_gate_task, _miss.get("attempt") or 0)
                    _miss["notified"] = True
                try:
                    from src.kernel.handoff_metrics import observe_alert

                    observe_alert("sent" if _miss["notified"] else "deferred")
                except Exception as e:
                    log.debug(f"handoff alert metric skipped task={task_id}: {e}")
        except Exception as _he:
            log.warning(f"handoff gate failed task={task_id}: {_he}")
        if _gate_on and not _miss.get("should_alert") and not _miss.get("alerted"):
            _handoff = dict(_handoff, handoff_required=True,
                            attempt=_miss.get("attempt") or 0)
            return {"ok": True, "task_id": task_id, "status": _status,
                    "self_reported": False, "pending_finalize": True,
                    "handoff_required": True,
                    "attempt": _miss.get("attempt") or 0,
                    "artifacts_warnings": _gate_warnings, "handoff": _handoff}
        if _miss.get("alerted") or _miss.get("notified"):
            _handoff = dict(_handoff or {},
                            escalated=True, notified=bool(_miss.get("notified")))
        _handoff_kv = {"handoff": _handoff}

    _first = _svc.set_task_signal(task_id, "self_reported", result_text)
    _enriched = _svc.enrich_task_on_late_report(task_id, result_text)
    _has_next_hop = bool(str(body.next_hop or "").strip())
    _converged = {}
    if (_svc.tasks_complete_terminal_converge_enabled()
            and _enriched not in ("attached", "promoted")):
        _converged = _svc.confirm_task_self_complete_terminal(
            task_id, result_text=result_text,
            suppress_auto_advance=_has_next_hop)
    _hop_kv = {}
    if _has_next_hop and (_first or _enriched in ("attached", "promoted")):
        _hop_kv = {"next_hop": _dispatch_next_hop(
            _gate_task, body.next_hop, source="tasks_complete")}
    if _enriched in ("attached", "promoted"):
        return {"ok": True, "task_id": task_id, "status": "completed", "enriched": _enriched,
                "artifacts_warnings": _gate_warnings, **_handoff_kv, **_hop_kv}
    _cur = _svc.get_task(task_id) or {}
    _cur_status = _cur.get("status") or "queued"
    if _cur_status in _svc.TASK_TERMINAL_STATUSES:
        if _converged.get("converged"):
            return {"ok": True, "task_id": task_id, "status": _cur_status,
                    "self_reported": True, "pending_finalize": False,
                    "artifacts_warnings": _gate_warnings, **_handoff_kv, **_hop_kv}
        return {"ok": True, "task_id": task_id, "status": _cur_status, "already": True,
                "self_reported": True, "artifacts_warnings": _gate_warnings, **_handoff_kv}
    if not _first:
        return {"ok": True, "task_id": task_id, "status": _cur_status, "already": True,
                "self_reported": True, "pending_finalize": _cur.get("stream_ended") != 1,
                "artifacts_warnings": _gate_warnings, **_handoff_kv}
    return {"ok": True, "task_id": task_id, "status": _cur_status, "self_reported": True,
            "pending_finalize": _cur.get("stream_ended") != 1,
            "artifacts_warnings": _gate_warnings, **_handoff_kv, **_hop_kv}


def _token_renew_rejected() -> HTTPException:
    from src.kernel.auth_sdk.auth_token import (
        SESSION_TOKEN_FAILURE_ACTIONS, SESSION_TOKEN_FAILURE_HINTS,
        TOKEN_REVOKED_OR_TASK_FINISHED,
    )
    return HTTPException(status_code=403, detail={
        "code": 403,
        "error_code": TOKEN_REVOKED_OR_TASK_FINISHED,
        "auth_code": TOKEN_REVOKED_OR_TASK_FINISHED,
        "action": SESSION_TOKEN_FAILURE_ACTIONS[TOKEN_REVOKED_OR_TASK_FINISHED],
        "message": SESSION_TOKEN_FAILURE_HINTS[TOKEN_REVOKED_OR_TASK_FINISHED],
    })


@router.post("/{task_id}/token/renew", operation_id="tasks_token_renew", summary="Renew task session token (Agent runtime)", description="Rotates the task-level tk_ session token and writes the new value back to agent_tasks.env_extra snapshot. Accepts a valid session token, or an expired-but-unrotated session token (possession proves the session) so an execution that outlived its TTL can self-heal; user/API-key callers need repo ownership. Does not change task state or rerun the node.")
@audited
def renew_task_token(task_id: str, request: Request):
    task_id = (task_id or "").strip()
    if not task_id:
        raise HTTPException(status_code=400, detail={"code": 400, "message": "缺少 task_id"})
    from src.kernel.db_registry import cursor_for
    with cursor_for("runtime") as c:
        row = c.execute(
            "SELECT repo_key, agent_type, status FROM agent_tasks WHERE id=?",
            (task_id,)).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "任务不存在"})
    task_repo = row[0] or ""

    from src.api.deps import _extract_api_token
    raw_token = (_extract_api_token(request) or "").strip()
    if not raw_token:
        raise HTTPException(status_code=401, detail={"code": 401,
                                                     "error_code": "NOT_LOGGED_IN",
                                                     "message": "缺少凭据"})
    from src.kernel.auth_sdk.auth_token import SESSION_TOKEN_PREFIX, inspect_session_token
    if raw_token.startswith(SESSION_TOKEN_PREFIX):
        state = inspect_session_token(raw_token) or {}
        if state.get("revoked"):
            raise _token_renew_rejected()
        if state.get("status") not in ("valid", "expired"):
            raise HTTPException(status_code=401, detail={
                "code": 401, "error_code": "SESSION_TOKEN_INVALID",
                "message": "Invalid or expired session token"})
        info = state.get("info") or {}
        if str(info.get("session_key") or "") != task_id:
            raise HTTPException(status_code=403, detail={
                "code": 403, "message": "无权续签该任务（会话不匹配）"})
        from src.kernel.repo_key import same_repo_key as _same_rk
        if info.get("repo_key") and task_repo and not _same_rk(info["repo_key"], task_repo):
            raise HTTPException(status_code=403, detail={
                "code": 403, "message": "无权续签该任务（仓库作用域不匹配）"})
    else:
        user = get_current_user_or_api_key(request)
        if not is_worker_session(user):
            from src.domains.runtime.routes.repo_access import require_repo_access
            require_repo_access(user, task_repo)

    from src.kernel.task_states import TERMINAL_TASK_STATUSES
    if str(row[2] or "") in TERMINAL_TASK_STATUSES:
        raise _token_renew_rejected()

    from src.domains.runtime.engine.service import renew_task_session_token
    result = renew_task_session_token(task_id, force=True)
    if not result.get("ok"):
        raise HTTPException(status_code=503, detail={
            "code": 503, "message": "会话 token 续签失败，请稍后重试",
            "reason": result.get("reason") or ""})
    log.info(f"tasks token renew: task={task_id} exp={result.get('expires_at')}")
    try:
        from src.domains.mgmt.public import log_audit
        log_audit("task_token_renewed",
                  detail={"task_id": str(task_id),
                          "agent_type": str(row[1] or ""),
                          "expires_at": result.get("expires_at") or 0})
    except Exception as _au:
        log.warning(f"task {task_id} token renew audit log failed: {_au}")
    return {"ok": True, "task_id": task_id, "token": result.get("token") or "",
            "expires_at": result.get("expires_at") or 0}


@router.get("/current", operation_id="tasks_current", summary="Get current task detail (Agent runtime)", description="Agent runtime introspection: returns the current execution instance (task + issue + events) for this session token. Session-only (tk_); API key/JWT -> 403.")
def get_current_task(user: dict = Depends(get_current_user_or_api_key)):
    if not is_worker_session(user):
        raise HTTPException(status_code=403, detail={"code": 403, "message": "仅会话 token（tk_）可调用（Agent 执行期自省）"})
    task_id = user.get("session_key") or ""
    if not task_id:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "任务不存在（会话未绑定 task）"})
    with db_lock:
        c = db.cursor()
        c.execute(
            "SELECT id, repo_key, agent_type, skill, event_seq, issue_id, status, "
            "result_text, errors, exit_code, started_at, completed_at, created_at "
            "FROM agent_tasks WHERE id=?", (task_id,))
        row = c.fetchone()
    if not row:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "任务不存在"})
    _repo = row[1]
    if user.get("repo_key") != _repo:
        raise HTTPException(status_code=403, detail={"code": 403, "message": "无权访问该任务（仓库作用域不匹配）"})

    import json as _json
    _raw_errors = row[8] or ""
    _parsed_errors = []
    try:
        if _raw_errors:
            _parsed_errors = _json.loads(_raw_errors)
            if not isinstance(_parsed_errors, list):
                _parsed_errors = [str(_parsed_errors)]
    except (ValueError, TypeError):
        _parsed_errors = [_raw_errors]

    from src.kernel.issue_ident import event_seq_domain_fields
    task = {
        "id": row[0], "status": row[6], "agent_type": row[2] or "",
        "skill": row[3] or "", "event_seq": row[4],
        **event_seq_domain_fields(row[4]),
        "result_text": row[7] or "", "errors": _parsed_errors[:5],
        "exit_code": row[9],
        "started_at": row[10], "completed_at": row[11], "created_at": row[12],
        "repo_key": _repo,
    }
    from src.domains.insight.public import resolve_error_messages
    task["errors"] = resolve_error_messages(task["errors"])

    try:
        from src.domains.runtime.engine.commit_binding import (
            _RECOVERY, REASON_READ_ERROR, commit_binding_view,
        )
        _cb = commit_binding_view(
            task_id, repo_key=_repo, issue_id=row[5] or "",
            agent_type=row[2] or "")
        _binding = _cb.get("binding") or {}
        task["workspace_id"] = _binding.get("workspace_id") or ""
        task["task_sha"] = _binding.get("task_sha") or ""
        task["head_ref"] = _binding.get("head_ref") or ""
        task["base_ref"] = _binding.get("base_ref") or ""
        task["workspace_id_source"] = _cb.get("workspace_id_source") or ""
        task["runtime_binding"] = _cb.get("runtime_binding") or "unverified"
        task["runtime_binding_reason"] = _cb.get("runtime_binding_reason") or ""
        task["runtime_binding_recovery"] = _cb.get("runtime_binding_recovery") or ""
    except Exception as _cb_e:
        log.warning(f"tasks/current: commit binding enrich failed for {task_id}: {_cb_e}")
        task.setdefault("workspace_id", "")
        task.setdefault("task_sha", "")
        task.setdefault("head_ref", "")
        task.setdefault("base_ref", "")
        task.setdefault("workspace_id_source", "")
        task["runtime_binding"] = "unverified"
        task["runtime_binding_reason"] = REASON_READ_ERROR
        task["runtime_binding_recovery"] = _RECOVERY.get(REASON_READ_ERROR, "")

    from src.kernel.issue_ident import normalize_issue_ident
    _num = normalize_issue_ident(row[5])
    task["issue"] = None
    task["events_count"] = 0
    task["latest_event"] = None
    if _num:
        try:
            from src.domains.runtime.routes.issues import (_group_events_by_issue,
                                                          _group_read_failed,
                                                          _issue_group_events)
            group = _group_events_by_issue([_repo], [_num])
            if _group_read_failed(group):
                task["events_read_error"] = True
            evs = _issue_group_events(group, [_repo], _num) or []
            task["events_count"] = len(evs)
            task["latest_event"] = evs[-1] if evs else None
            from src.api.session_store import get_issue_stage
            st = get_issue_stage(_repo, f"#{_num}")
            from src.kernel.repo_key import issue_web_url
            with db_lock:
                c2 = db.cursor()
                c2.execute("SELECT id, issue_number, title, assignee, status "
                           "FROM issue WHERE repo_key=? AND issue_number=?", (_repo, _num))
                ir = c2.fetchone()
            task["issue"] = {
                "id": ir[0] if ir else None,
                "issue_number": ir[1] if ir else _num,
                "title": ir[2] if ir else "",
                "assignee": ir[3] if ir else (st or {}).get("assignee", ""),
                "stage": (st or {}).get("stage", "vod"),
                "status": ir[4] if ir else "",
                "scene_id": (st or {}).get("scene_id", ""),
                "url": issue_web_url(_repo, _num),
            }
        except Exception as _e:
            log.warning(f"tasks/current: enrich issue failed for {task_id}: {_e}")
    return {"task": task}


class TaskClarifyBody(BaseModel):
    message: str = ""


from src.domains.runtime.routes.repo_access import (
    require_repo_access as _require_repo_access,
)

