"""Tasks 路由：个人执行实例动作（notify / complete / pre-upload）

- notify: agent 分配/换人后调用（会话 token 认证）→ 建任务 + 换人刷新 + Web conversation + 静态模板消息 + 飞书通知
          （§十：不得触发后台 ChatAgent / 不得注入用户个人 token 执行 opencode）
- complete: 某次执行实例完成（agent_tasks 收尾）
- pre-upload: 创建需求前临时附件（Web 会话）
- close / mine / 用户操作类均已移除或迁 /api/issues（见 tasks-issues-api-rebound-design.md）
"""
from src.kernel.audit.decorators import audited
from src.kernel.user_ids import has_user_id
import asyncio
import json
import os
from datetime import datetime
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel
from src.api.deps import get_current_user_or_api_key, require_no_session_token, get_user_token
from src.api.auth_caps import is_worker_session
from src.kernel.config import log, WORKSPACE_DIR
from src.kernel.time_utils import normalize_event_time
from src.kernel.session_manager import (
    db, db_lock, get_chat_config, create_conversation, add_message,
)


from src.domains.runtime.issues_center import (  # noqa: F401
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
    """Issue 事件幂等建档（任务中心全覆盖，task-center-issue-coverage-design.md §3-A）。

    - assignee 优先 → 对应平台 user_id
    - assignee 为空 → issue_state 已存 assignee
    - 仍为空 → webhook 操作用户（sender，Issue #178：创建人应为操作用户而非 owner）
    - 最后降级 → 仓库 owner（+ warning 日志）
    - assignee/owner 未注册平台（无 unified_user_mapping）→ user_id=0 落库；
      任务中心 mine 查询 `user_id=? OR user_id=0` 展示（P2 拍板修订：展示，不隐藏）
    - 幂等：同一 issue 已存在 active/processing 任务则复用（2026-09-03 修复#15：不再按 assignee 区分，
      防止 webhook 回声导致同一 issue 产生两个不同 assignee 的任务）
    """
    from src.kernel.repo_key import to_repo_key, split_owner_repo
    repo_key = to_repo_key(repo_key)
    try:
        owner = split_owner_repo(repo_key)[0] or ""
    except Exception:
        owner = ""
    # Issue #49: assignee 为空时，优先从 issue_state 读取 assignee。
    # Issue #4354：同一次查询结果供建档 stage 复用（锁外取好），避免 db_lock 内再查一次。
    _stage_info = None
    try:
        from src.api.session_store import get_issue_stage
        _stage_info = get_issue_stage(repo_key, f"#{issue_number}")
    except Exception:
        _stage_info = None
    if not assignee and _stage_info and _stage_info.get("assignee"):
        assignee = _stage_info["assignee"]
    # Issue #178: assignee 仍为空 → 使用 webhook 操作用户（sender），最后降级 owner
    if not assignee:
        if sender:
            assignee = sender
        else:
            assignee = owner or ""
            if owner:
                log.warning(f"ensure_issue_task: no assignee/sender for #{issue_number} repo={repo_key}, fallback to owner '{owner}'")
    target = assignee or owner or ""
    # 显式创建身份优先 > assignee/sender/owner 反查（issue-card-owner-attribution-fix-design.md）
    user_id = owner_user_id if has_user_id(owner_user_id) else (_get_user_id_by_gitcode(target, repo_key) if target else 0)
    if user_id is None:
        # 未注册平台用户 → user_id=0（保留原始 assignee 名字，不 fallback 到 owner）
        user_id = 0
    # org_id 未显式传入时，从 managed_repos 表推断仓库关联的组织
    # （managed_repos 归 mgmt：经 owner 域 `repo_org_id_any` 取同一句——自有 DSN 走 mgmt
    #   连接、单库拓扑回落进程主库。原实现在 runtime 进程里先试 mgmt lib、失败再落本地
    #   兜底 SQL；三库拓扑下兜底句必 1146（视图 0），org_id 被静默丢成 0）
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
        # 幂等：同一 issue 任何 assignee 的 active/processing 任务都复用
        # （#15 修复：防止 webhook 回声导致不同 assignee 创建多个任务）
        c.execute(
            "SELECT id, conversation_id FROM issue WHERE repo_key=? AND issue_number=? AND status IN ('active','processing') LIMIT 1",
            (repo_key, issue_number)
        )
        row = c.fetchone()
        if row:
            task_id = row[0]
            linked = row[1]
            # 复用路径：如果已有行 org_id=0 但推断出 org_id>0，则回补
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
    """按 ctx 的 app_id 取 FeishuAsync（旧 IM 下线 A2 M2：不再依赖 BotManager.api）。"""
    if not ctx:
        return None
    from src.domains.runtime.im.engine_wiring import feishu_api
    return feishu_api(getattr(ctx, "app_id", "") or "")


@router.post("/notify", operation_id="tasks_notify", summary="Task assign/notify (Agent runtime)", description="Called by issue agents after assign/reassign/takeover: creates a task, refreshes the assignee, writes the conversation and sends static template + Feishu notifications. Session-only (tk_), repo scope must match.")
@audited
async def notify_task(body: TaskNotifyBody, request: Request,
                      user: dict = Depends(get_current_user_or_api_key)):
    """issue agent 分配/换人后调用：建任务 + 换人刷新 + Web conversation + 静态模板通知 + 飞书通知（不触发 ChatAgent）

    - **仅会话通道**：`get_current_user_or_api_key` 让本端点进契约（CLI 可见），但体内
      `_require_session_repo_token` 强制 `tk_` + 仓库作用域；`grape_` API Key / JWT → 403。
    - x-token-scope：session_only（见 openapi._SESSION_ONLY_OPERATIONS）。

    A14 执行模型裁决：本路由**必须保持 async def** —— 末尾要 `asyncio.create_task`
    起后台通知协程；同步 `def` 路由由 FastAPI 丢进线程池执行，线程内无运行中的
    事件循环，`asyncio.create_task` 会抛 `RuntimeError: no running event loop`
    → 端点 500 且通知静默丢失（架构守护 F1）。同步 DB 段统一下放
    `asyncio.to_thread(_notify_sync, ...)`，事件循环不被阻塞。
    """
    res = await asyncio.to_thread(_notify_sync, body, request, user)
    defer = res.pop("_defer", None)
    if defer:
        asyncio.create_task(_run_notify(*defer))
    return res


def _notify_sync(body: TaskNotifyBody, request: Request, user: dict) -> dict:
    """`POST /api/tasks/notify` 的同步实现（建任务/换人/会话/映射查询）。

    成功路径把后台通知参数放进返回值的 `"_defer"`；HTTPException 在
    `await asyncio.to_thread(...)` 处原样抛回。
    """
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

    # 创建/复用 Web conversation（不带 im_channel_id，Chat Agent 页可见）——
    # 复用 _ensure_task_conversation（与 ensure_issue_task 同源，notify 语义：每次分配重刷上下文）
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
    # open_id 为 app 级（feishu-app-scoped-openid-fix.md）：必须用**用户本人 chat bot** 发送，
    # 否则命名空间不匹配 → send_card_to_user 静默失败。用户未配置本人 bot → 不通知（不回落其它 bot）。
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
    next_step: str = ""
    next_hop: str = ""
    actions: list = []
    conclusion: str = ""
    artifacts: list = []
    issue_summary: str = ""
    # Issue #6926：qa 完成回执的结构化裁断（pass/fail/skipped），供 qa_gate
    # 以 _normalize_verdict_token 取权威值；其它角色留空即不落该键。
    verdict: str = ""
    issue_number: int = 0
    node: str = ""
    repository: str = ""
    session_id: str = ""
    # Issue #4362：客户端版本（灰度判据）——低于闸门门槛的旧客户端缺项只降级为
    # artifacts_warnings，不 409（老客户端零回归）。缺省视为旧客户端。
    client_version: str = ""
    # Issue #3604：self-report 冲正——overwrite=true 时以 expected_result_text 为 CAS
    # 旧值覆盖终态任务 result_text（不匹配 409）；只改存储，不重放副作用。
    overwrite: bool = False
    expected_result_text: str = ""


# ===== Issue #4362：finish artifacts 闸门（POST /tasks/complete 权威校验） =====

def _issue_scene_cfg_for_task(repo_key: str, issue_id: str) -> dict | None:
    """解析任务关联场景配置（异常 → None = fail-open，不拿幽灵场景拦单）。"""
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
    """服务端回读 commit message / PR body 原文（best-effort，永不抛错）。

    只在产物里带得出 commit sha/分支 或 PR 编号时才发起 VCS 读；读失败/无凭据
    → 文本留空（闸门侧跳过 trailer/marker 一致性校验并记 warning）。
    """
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
                # 接口日志（架构闸 C-3）：外部 VCS 成功调用此前零记录，限流时只剩
                # 失败 WARNING；成功路径记 debug（repo、资源、结果规模），不影响热路径。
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
    """组装闸门回读上下文：run_id/generation + VCS 原文（全部 best-effort）。"""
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
    """finish 闸门评估（Issue #4362）：active 且缺项 → 409 artifact_required。

    - active=False（未声明/enforce=false/版本低于门槛/场景解析失败）→ 不拦截，
      缺项以 ``artifacts_warnings[]`` 附加到响应（老客户端零回归）；
    - 409 body ``{"code":"artifact_required","missing":[],"required":[],"node":...}``
      与 #4361 的 ``stale_run`` 同一字符串 code 命名空间（客户端按 code 分派）。
    """
    from src.domains.runtime.engine.node_artifacts import evaluate_finish_gate
    scene_cfg = _issue_scene_cfg_for_task(task.get("repo_key") or "",
                                           task.get("issue_id") or "")
    # 回读惰性化（架构闸 Critical-1）：仅当节点声明 required 含 commit/pr 时，
    # validate 才会通过本可调用发起外部 VCS 回读——未声明 artifacts 的存量
    # 节点在 /tasks/complete 上不再付 1-2 次同步上游 HTTP（最坏 ~50s）的代价。
    def _lazy_readback():
        return _run_gate_readback(str(task.get("id") or ""),
                                  task.get("repo_key") or "", body.artifacts)
    return evaluate_finish_gate(task=task, scene_cfg=scene_cfg,
                                artifacts=body.artifacts,
                                client_version=body.client_version,
                                readback=_lazy_readback)


def _compose_structured_result(body: TaskSelfCompleteBody, fallback: str) -> str:
    """组装结构化 result_text（issue-219 口径）：结构化字段缺失时用叙述文本回填。

    自报收尾与外部结论上报共用同一套组装口径，避免两条入口产出的归档结构漂移。
    """
    import json as _json
    result_text = (body.result_text or "").strip() or fallback
    _structured = {
        "actions": body.actions or [],
        "conclusion": body.conclusion or result_text,
        "artifacts": body.artifacts or [],
        "next_step": body.next_step,
        "issue_summary": body.issue_summary or result_text,
    }
    # Issue #6926：只在显式给出 verdict 时落键，旧回执的结构不变。
    _verdict = str(getattr(body, "verdict", "") or "").strip()
    if _verdict:
        _structured["verdict"] = _verdict
    return _json.dumps(_structured, ensure_ascii=False)


def _resolve_issue_task_id(repo_key: str, issue_number: str | int,
                           title: str = "") -> int:
    """解析 Issue 关联任务 id：已有行（含终态）复用，无行才补建。

    Issue #2792：Spec 要求「解析/补建 Issue 任务」，但**已终结任务不覆盖**——
    `ensure_issue_task` 对终态 Issue 会另起一条 active 任务、等于把已收尾的单
    重新打开。这里先做只读解析：有行就复用（不写状态），无行才交给
    `ensure_issue_task` 幂等建档。

    Issue #3944：统一复用 `resolve_issue_card_ids`（ORDER BY id 最小 id 权威口径），
    消除旧 `ORDER BY id DESC`（最大 id）与 detail / status get 权威行口径相反的问题。
    """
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
    """Issue #2792：外部执行者（用户态、无 task_id）结论上报 → 写对应节点事件。

    鉴权/作用域：用户级身份（JWT / API Key）必须托管该仓库（`_require_repo_access`，
    防 IDOR）；仓库由 `repository`（owner/repo 或 repo_key）显式指定——Issue 号
    逐仓唯一，不能只凭单号猜仓库。

    幂等：`(issue, node, session)` 三元派生 `idempotency_key`，撞键时 `append_event`
    返回既有 seq 的负值 → 本次返回 `already=true` 且**不覆盖**原结论。
    """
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

    # 会话维度：显式 session_id 优先；缺省按调用者身份归并（同一用户对同一节点的
    # 重复上报视为同一份结论，不刷出多条事件）。
    session = str(body.session_id or "").strip() or f"u{user.get('id') or 0}"
    result_text = _compose_structured_result(
        body, f"外部执行结论上报：{node}")
    task_id = _resolve_issue_task_id(repo_key, int(body.issue_number))

    fields = build_external_node_event(
        body.issue_number, node, result_text,
        task_id=task_id, session=session,
        actor=str(user.get("username") or ""))
    # Issue #4362：外部结论上报不 409（用户态上报不得误伤）——缺项只记
    # events.payload.artifacts_missing 告警，供 Issue 页/巡检侧提示。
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
    seq = append_event(repo_key=repo_key, **fields)
    created = seq > 0
    if seq < 0:
        # 幂等命中：既有事件（不覆盖终态）
        seq = -seq
        log.info(f"external complete #2792: idempotent hit repo={repo_key} "
                 f"issue=#{body.issue_number} node={node} session={session} seq={seq}")
    if not seq:
        raise HTTPException(status_code=500, detail={
            "code": 500, "message": "外部执行结论落库失败（事件存储不可用，可重试）"})
    log.info(f"external complete #2792: node event written repo={repo_key} "
             f"issue=#{body.issue_number} node={node} session={session} "
             f"seq={seq} created={created}")
    return {
        "ok": True, "external": True, "already": not created,
        "seq": seq, "issue_number": int(body.issue_number), "node": node,
        "session": session, "task_id": task_id, "status": "completed",
        "source": "external",
    }


_VALID_NEXT_HOPS = ("vod", "issue", "coding", "qa", "sre")


def _dispatch_next_hop(task: dict, next_hop: str, *, source: str = "tasks_complete") -> dict:
    """Issue #5248：自报完成 / 级联取消后「轻量交棒」到指定下游 agent。

    - 只创建并派发一条 a2a_event，**不重置任务状态、不重跑本节点**；
    - 幂等键复用 ``_create_auto_advance_a2a`` 的 ``auto:{task_key}:{hop}``：与场景
      自动推进同一维度去重，重复自报/重试不会重复落产物；
    - 显式 next_hop 允许偏离场景默认 next（补救路径），下游 skill 仍由场景选择。
    返回 ``{ok, seq, next_hop, reason}``，失败不抛异常（交棒失败不能把自报变成 500）。
    """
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
    except Exception as e:  # noqa: BLE001 - 场景解析失败按显式 next_hop 兜底
        log.warning(f"next_hop: resolve transition failed issue={issue_id}: {e}")
    if not isinstance(transition, dict):
        transition = {}
    # 显式 next_hop 优先：场景 next 不是它时，用最小 transition 保证下游可达。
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
        from src.kernel.repo_key import from_repo_key
        _repo = from_repo_key(repo_key) or ""
        if _repo and not dispatch_task.get("account"):
            dispatch_task["account"] = _repo.split("/", 1)[0]
    except Exception:
        pass
    try:
        from src.domains.runtime.engine.service import _create_auto_advance_a2a
        # Issue #7178：同轮判定 + 落库 + 取代旧事件由 _create_auto_advance_a2a 在
        # 同一把 db_lock 内原子完成（与并发 handoff 不会双落）。回执里的
        # superseded_old 取锁内实际取代成功列表（round_report），不在锁外预读。
        _round_report = {}
        seq = _create_auto_advance_a2a(
            dispatch_task, hop, scene_id, transition,
            payload_extra={"lightweight_handoff": True, "handoff_source": source},
            dedup_round=True, round_report=_round_report)
        _supersede_seqs = [int(s) for s in (_round_report.get("superseded_seqs") or [])]
    except Exception as e:  # noqa: BLE001 - 交棒失败只回传，不改自报结果
        log.warning(f"next_hop: dispatch failed issue={issue_id} hop={hop}: {e}")
        return {"ok": False, "seq": 0, "next_hop": hop, "reason": f"dispatch_error:{type(e).__name__}"}
    if seq is None:
        seq = 0
    if seq < 0:
        # append_event 撞幂等键 / 同轮命中 → 复用既有 a2a_event，轻量交棒幂等命中，
        # 不重复落事件/产物。其余在途旧事件已由 _create_auto_advance_a2a 在锁内取代
        # （Issue #7178），回执披露锁内实际取代成功的旧 seq。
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
    return {"ok": True, "seq": int(seq), "next_hop": hop, "reason": "",
            "reused": False, "superseded_old": _supersede_seqs}


def _handoff_alert(task: dict) -> dict | None:
    """自报完成时的交接校验（handoff guard）。

    缺交接时返回引导块（三条出口命令 + 引导语）；达标或判定不了返回 None。
    任何异常都吞掉：交接提示绝不能把一次正常的自报完成变成 500。
    """
    try:
        from src.domains.runtime.handoff_guard import STATUS_MISSING, check_task_handoff
        from src.kernel.handoff_metrics import observe_check

        rep = check_task_handoff(task)
        observe_check(rep.get("status"))
        if rep.get("status") == STATUS_MISSING:
            log.warning(
                f"handoff missing: task={task.get('id')} repo={task.get('repo_key')} "
                f"issue={task.get('issue_id')} node={rep.get('node')} "
                f"target={rep.get('target_agent')}")
            return rep
        return None
    except Exception as e:  # noqa: BLE001 - 交接提示绝不把自报完成变成 500
        try:
            from src.kernel.handoff_metrics import observe_check

            observe_check("error")
        except Exception as e2:  # noqa: BLE001 - 指标失败不影响自报完成
            log.debug(f"handoff metric skipped task={task.get('id')}: {e2}")
        log.warning(f"handoff check skipped task={task.get('id')}: {e}")
        return None


@router.get("/preflight", operation_id="tasks_preflight",
            summary="Preflight Git credential before starting a task",
            description="Checks whether the current user has a usable VCS token for the task repository. Returns 200 when ready and 424 with a structured error_code when the user must configure a token first. Session tokens (tk_) are always ready because the runtime injects the task-scoped token.")
def task_preflight(repo_key: str = Query(..., min_length=1),
                   user: dict = Depends(get_current_user_or_api_key)):
    """任务启动前凭据预检：把“跑到 Git 步骤才 424”提前到入口。"""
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
    """Agent 动作收尾后显式自报完成（Issue #5439：锁等待有界退避重试包装）。"""
    from src.kernel import db_lock_metrics as _dlm

    with _dlm.complete_lock_retry():
        return _self_complete_task_impl(body, user)


def _self_complete_task_impl(body: TaskSelfCompleteBody, user: dict):
    """Agent 动作收尾后显式自报完成（issue-45-task-complete-endpoint-design.md）。

    - 寻址（Issue #3604）：body.task_id 优先；缺失时才会话 token 回退 session_key
      （M2 以 task_id 签发）；用户级（JWT/API Key）必须显式 task_id。
    - 会话 token（tk_）：校验 session_key 与目标任务一致且 repo 作用域匹配，
      否则 403（防并发多会话下按 token 派生误关他人任务）。
    - JWT / API Key（用户级）：校验任务 repo 在该用户托管仓库内。
      Issue #2792：无 task_id 但携带 issue_number + node + repository 时，走**外部执行
      结论上报**——写为对应节点事件（source=external），不碰任何执行实例状态。
    - 终态幂等：completed/failed/cancelled 不再覆盖（返回现状 already:true）。
    - 冲正（Issue #3604）：overwrite=true + expected_result_text 以 CAS 覆盖终态
      result_text 与关联 event 结果（冲突 409），不重放副作用。
    - 完成后任务 + 事件置为成功，不经过 evaluate_agent_output 启发。
    """
    from src.domains.mgmt import public as _user_db

    # Issue #3604：body.task_id 显式寻址优先——会话 token 快照错配时不再按
    # session_key 派生目标任务；缺失时才回退 session_key（兼容既有调用方）。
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
                  # 交接告警深链要用的公网基址（agent 回连地址）
                  "server_url": row[14] or ""}

    if is_worker_session(user):
        if user.get("session_key") != task_id or user.get("repo_key") != _repo:
            raise HTTPException(status_code=403, detail={"code": 403, "message": "无权完成该任务（作用域不匹配）"})
    else:
        managed = {r.get("repo_key") for r in _user_db.get_managed_repos(user.get("id") or 0)}
        if _repo not in managed:
            raise HTTPException(status_code=403, detail={"code": 403, "message": "无权完成该任务（非本人托管仓库）"})

    if _status == "cancelled" and not body.overwrite:
        # Issue #4933：系统补偿级联取消的任务带 resume-from-cascade 标记时，允许
        # retry 进程自报——先纠正为可执行态并换发新 session token 再走正常收尾，
        # 避免「cancelled 一律不提升」把已交付的链条钉死等用户手工 resume。
        # Issue #3604：overwrite=true 时不在此处静默 already——交下方 CAS 判定（409 冲突）。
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
        except Exception as _cre:  # noqa: BLE001 - 恢复探测失败保持原幂等语义
            # Issue #5439 S3：锁重试预算耗尽必须按 503 抛给 API 层，不能吞成
            # already:true 假成功（与 set_task_signal 同口径）。
            from src.kernel.db_lock_metrics import LockAcquireTimeout as _LockAcquireTimeout
            if isinstance(_cre, _LockAcquireTimeout):
                raise
            log.warning(f"tasks complete: cascade resume failed task={task_id}: {_cre}")
        if not _resumed.get("ok"):
            # Issue #5248：任务被级联取消，但本节点工作其实已完成且显式携带
            # next_hop → 走「轻量交棒」：只派发下游 a2a_event，不复活/不重跑本节点、
            # 不重复落产物；否则维持既有幂等（用户主动取消不得被自动复活）。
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

    # Issue #4362：finish artifacts 闸门（服务端权威校验）——在 _compose_structured_result
    # 之前评估；active（enforce != false 且客户端版本 ≥ 门槛）且缺 required 项 →
    # 409 artifact_required；否则缺项只降级为 artifacts_warnings（老客户端零回归）。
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

    # 交接校验（handoff guard）：自报完成时判定「交接三出口」（a2a / pending_review /
    # awaiting_input）。判定本身只读；缺交接时的引导/告警处理在下方闸门块（写
    # agent_tasks.errors 计数 + 第二条命中发通知，不改终态、不改 issue、不派发）。
    _handoff = _handoff_alert(_gate_task)
    _handoff_kv = {"handoff": _handoff} if _handoff else {}

    # 结构化产出：始终组装为结构化 JSON——结构化字段缺失时用叙述 result_text 回填 conclusion/issue_summary，
    # 保证 event.json archive.seg.output 有结论/动作/产出（issue-219：仅传叙述文本会丢结构化归档，
    # 详情页「处理记录与答复结论」为空）。组装口径与外部结论上报共用 `_compose_structured_result`。
    result_text = _compose_structured_result(
        body, f"任务自报完成{(' / ' + body.next_step) if body.next_step else ''}")
    # Issue #6562：泄漏检测——产出里出现本会话的 tk_ 明文即吊销（泄漏即作废）。
    # 只删被泄漏的那一枚，不连带同会话其它在跑实例；扫描失败留痕但不阻断完成。
    try:
        from src.kernel.auth_sdk.leak_guard import scan_task_output
        # 扫描面：结构化结果 + 叙述字段（actions/artifacts 里也可能贴日志片段）。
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
                # QA O-4：指标调用下沉到域适配层，路由不再跨域直连 insight.observability
                from src.domains.runtime.engine.auth_metrics import record_token_leak
                record_token_leak("revoked" if _leak_out.get("revoked") else "unverified")
            except Exception:  # noqa: BLE001 - 指标失败不影响自报
                pass
    except Exception as _lk:  # noqa: BLE001 - 泄漏检查失败不阻断自报
        log.warning(f"tasks complete: leak scan failed task={task_id}: {_lk}")
    from src.domains.runtime.engine import service as _svc
    # Issue #3604：显式冲正——CAS 覆盖终态 result_text（expected_result_text 必须
    # 与当前存储值一致，冲突 409）；只改 agent_tasks/events 结果存储，不重放副作用。
    if body.overwrite:
        _ow = _svc.overwrite_task_result(task_id, result_text, (body.expected_result_text or ""))
        if _ow != "overwritten":
            raise HTTPException(status_code=409, detail={"code": 409,
                "message": "覆盖冲突：任务非 completed/failed 终态，或 result_text 与 expected_result_text 不匹配"})
        # PR !2663 QA C3（架构守护）：CAS 冲正覆盖终态 result_text 是系统态写操作，
        # 必须落审计链路可追溯（何时、哪个任务、旧值是什么）；detail 只放 task_id/
        # 旧值摘要（≤200 字符），不带新结果全文。审计失败仅告警，不阻断冲正本体。
        try:
            from src.domains.mgmt.public import log_audit
            log_audit("task_result_overwritten",
                      detail={"task_id": str(task_id),
                              "old_result_text_summary": str(_gate_task.get("result_text") or "")[:200]})
        except Exception as _au:  # noqa: BLE001 - 审计失败不阻断冲正写
            log.warning(f"task {task_id} overwrite audit log failed: {_au}")
        return {"ok": True, "task_id": task_id, "status": _status, "overwritten": True,
                "artifacts_warnings": _gate_warnings}

    # 交接闸门（A14 兼容口径）：既有字段 `ok`/`self_reported` 语义一律不翻转。
    # - 版本门内的客户端（≥ finish 闸门门槛）：第一次缺交接**不接受自报**
    #   （不写 self_reported、任务保持 running），用新增字段 `handoff_required=true`
    #   表达，让 agent 在同一会话里补动作；
    # - 老客户端：维持原行为（自报照常落库，handoff 块仅作提示），由流结束那一关兜底；
    # - 第二次命中（再自报一次或流结束）：给 Issue 归属人发固定告警，然后放行收尾。
    # 告警标记在**通知成功之后**才落库（通知失败 → 下一次仍可告警）。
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
                except Exception as e:  # noqa: BLE001 - 指标失败不影响自报
                    log.debug(f"handoff alert metric skipped task={task_id}: {e}")
        except Exception as _he:  # noqa: BLE001 - 闸门失败绝不把一次自报变成 500
            log.warning(f"handoff gate failed task={task_id}: {_he}")
        if _gate_on and not _miss.get("should_alert") and not _miss.get("alerted"):
            _handoff = dict(_handoff, handoff_required=True,
                            attempt=_miss.get("attempt") or 0)
            return {"ok": True, "task_id": task_id, "status": _status,
                    "self_reported": False, "pending_finalize": True,
                    "handoff_required": True,
                    "attempt": _miss.get("attempt") or 0,
                    "artifacts_warnings": _gate_warnings, "handoff": _handoff}
        # 已升级（或老客户端放行）：继续走正常完成路径，响应带 handoff 块与 escalated 标记
        if _miss.get("alerted") or _miss.get("notified"):
            _handoff = dict(_handoff or {},
                            escalated=True, notified=bool(_miss.get("notified")))
        _handoff_kv = {"handoff": _handoff}

    # 单信号（C，stream-end-finalize-single-signal-design.md）：
    # 自报 = 记录权威结构化结论（产物而非闸门）；终态由引擎流结束(finalize_by_stream_end)定案。
    # 若流结束已先定案（completed/failed）→ 宽限窗内幂等补挂/受控提升。
    _first = _svc.set_task_signal(task_id, "self_reported", result_text)
    _enriched = _svc.enrich_task_on_late_report(task_id, result_text)
    # Issue #5248：自报成功即按 next_hop 轻量交棒（只建 a2a_event，不重跑本节点）；
    # 仅在首次自报/迟报补挂成功时派发，重复自报由 a2a 幂等键兜底不重复落产物。
    _hop_kv = {}
    if str(body.next_hop or "").strip() and (_first or _enriched in ("attached", "promoted")):
        _hop_kv = {"next_hop": _dispatch_next_hop(
            _gate_task, body.next_hop, source="tasks_complete")}
    if _enriched in ("attached", "promoted"):
        return {"ok": True, "task_id": task_id, "status": "completed", "enriched": _enriched,
                "artifacts_warnings": _gate_warnings, **_handoff_kv, **_hop_kv}
    _cur = _svc.get_task(task_id) or {}
    _cur_status = _cur.get("status") or "queued"
    # Issue #4412（QA 第二轮）：自报终态清单收敛到 TASK_TERMINAL_STATUSES 单源
    # （含 blocked）——不再各留一份字面量副本导致迟报漏认。
    if _cur_status in _svc.TASK_TERMINAL_STATUSES:
        return {"ok": True, "task_id": task_id, "status": _cur_status, "already": True,
                "self_reported": True, "artifacts_warnings": _gate_warnings, **_handoff_kv}
    # Issue #3604：未定案前的重复自报 → already 幂等，旧 result_text 不被静默改动
    if not _first:
        return {"ok": True, "task_id": task_id, "status": _cur_status, "already": True,
                "self_reported": True, "pending_finalize": _cur.get("stream_ended") != 1,
                "artifacts_warnings": _gate_warnings, **_handoff_kv}
    return {"ok": True, "task_id": task_id, "status": _cur_status, "self_reported": True,
            "pending_finalize": _cur.get("stream_ended") != 1,
            "artifacts_warnings": _gate_warnings, **_handoff_kv, **_hop_kv}


@router.post("/{task_id}/token/renew", operation_id="tasks_token_renew", summary="Renew task session token (Agent runtime)", description="Rotates the task-level tk_ session token and writes the new value back to agent_tasks.env_extra snapshot. Accepts a valid session token, or an expired-but-unrotated session token (possession proves the session) so an execution that outlived its TTL can self-heal; user/API-key callers need repo ownership. Does not change task state or rerun the node.")
@audited
def renew_task_token(task_id: str, request: Request):
    """执行期会话 token 续签（Issue #5248 T1）。

    - tk_：校验 session_key == task_id 且 repo 作用域匹配；已过期但未被轮换的
      token 仍可用（握有原凭据即证明会话归属），轮换后旧值立即作废（unknown），
      不再允许续签。
    - JWT/API Key：必须托管任务所属仓库（复用 _require_repo_access 语义）。
    - 只轮换 token + 回写 env_extra，不改任务状态、不重跑节点。
    """
    task_id = (task_id or "").strip()
    if not task_id:
        raise HTTPException(status_code=400, detail={"code": 400, "message": "缺少 task_id"})
    from src.kernel.db_registry import cursor_for
    with cursor_for("runtime") as c:
        row = c.execute(
            "SELECT repo_key, agent_type FROM agent_tasks WHERE id=?", (task_id,)).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "任务不存在"})
    task_repo = row[0] or ""

    from src.api.deps import _extract_api_token
    raw_token = (_extract_api_token(request) or "").strip()
    if not raw_token:
        raise HTTPException(status_code=401, detail={"code": 401,
                                                     "error_code": "NOT_LOGGED_IN",
                                                     "message": "缺少凭据"})
    from src.kernel.auth_sdk.auth_token import (
        SESSION_TOKEN_PREFIX, inspect_session_token, verify_session_token,
    )
    if raw_token.startswith(SESSION_TOKEN_PREFIX):
        info = verify_session_token(raw_token)
        if not info:
            state = inspect_session_token(raw_token) or {}
            if state.get("status") != "expired":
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
            # MR !3138 A9：自建归属校验改走统一守卫（casefold 归一 + 托管前缀候选集，
            # 与 check_repo_access / runs 路由同一口径，消除鉴权旁路）。
            from src.domains.runtime.routes.repo_access import require_repo_access
            require_repo_access(user, task_repo)

    from src.domains.runtime.engine.service import renew_task_session_token
    result = renew_task_session_token(task_id, force=True)
    if not result.get("ok"):
        raise HTTPException(status_code=503, detail={
            "code": 503, "message": "会话 token 续签失败，请稍后重试",
            "reason": result.get("reason") or ""})
    log.info(f"tasks token renew: task={task_id} exp={result.get('expires_at')}")
    # MR !3138 R7 C3：token 轮换是凭据生命周期写操作，成功后 best-effort 落审计
    # （detail 只放 task_id/agent_type/expires_at，不落 token 值；审计失败不阻断轮换本体）。
    try:
        from src.domains.mgmt.public import log_audit
        log_audit("task_token_renewed",
                  detail={"task_id": str(task_id),
                          "agent_type": str(row[1] or ""),
                          "expires_at": result.get("expires_at") or 0})
    except Exception as _au:  # noqa: BLE001 - 审计失败不阻断 token 轮换
        log.warning(f"task {task_id} token renew audit log failed: {_au}")
    return {"ok": True, "task_id": task_id, "token": result.get("token") or "",
            "expires_at": result.get("expires_at") or 0}


@router.get("/current", operation_id="tasks_current", summary="Get current task detail (Agent runtime)", description="Agent runtime introspection: returns the current execution instance (task + issue + events) for this session token. Session-only (tk_); API key/JWT -> 403.")
def get_current_task(user: dict = Depends(get_current_user_or_api_key)):
    """Agent 执行期自省接口：通过本次会话 token（tk_）获取当前执行实例详情。

    - **仅会话通道**：`auth_type` 必须为 `session_token`（执行期注入 GRAPE_SESSION_TOKEN）；
      `grape_` API Key / JWT → 403（本接口属 Agent 执行期内网自省，不由用户侧调用）。
    - 定位：`session_key`（= agent_tasks.id）自动派生，客户端零入参。
    - 返回：task（执行实例）+ issue（关联需求）+ events 计数/最新事件；**不含 prompt**。
    """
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

    # Issue #6158：提交绑定权威自省（workspace_id + task_sha 三元组 + 可区分状态）。
    # 绑定行缺失时按任务上下文反推已存在的工作区，并输出 unverified 根因/恢复路径，
    # 不静默返回 null。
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
            # Issue #4341：桶键 = `<provider>:<ident>`，取值走单一助手
            # （此前传裸字符串 repo_key，`repo_keys + params` 直接 TypeError 被吞，
            # events_count/latest_event 恒空）；Issue #4162（QA P2-2）语义由助手统一承接
            # （读失败→events_read_error 标识，不把 DB 抖动说成「没有事件」）。
            # 2026-12-01 db_lock 长持锁事故：此前只传 repo_keys → 在锁内扫全仓事件
            # （grape 实测 14384 行 / 3686 个 issue，单次持锁 873ms）。这里只要本 issue
            # 的事件，按 Issue #542 的 numbers 入参收窄（实测 1ms），归组键与取值口径不变。
            group = _group_events_by_issue([_repo], [_num])
            if _group_read_failed(group):
                task["events_read_error"] = True
            evs = _issue_group_events(group, [_repo], _num) or []
            task["events_count"] = len(evs)
            task["latest_event"] = evs[-1] if evs else None
            from src.api.session_store import get_issue_stage
            st = get_issue_stage(_repo, f"#{_num}")
            # 平台 host/路径段按卡方言派生（issue_web_url 单源），不再 host 二分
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


# 仓库作用域校验实现已抽到 runtime.routes.repo_access（runs 反查端点共用，
# 避免跨模块私有导入）；此处保留旧符号名，兼容既有调用与测试 monkeypatch。
from src.domains.runtime.routes.repo_access import (  # noqa: E402
    require_repo_access as _require_repo_access,
)

