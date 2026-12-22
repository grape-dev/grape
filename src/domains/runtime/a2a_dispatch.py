"""A2A 业务派发模块 — 从 routes/webhook.py 迁出，路由层只保留解析+鉴权+委托。"""
from __future__ import annotations

class A2ADispatchDeps:
    """a2a 业务派发依赖的显式容器（替代路由侧的依赖名快照注入）。

    路由层在调用前显式构造并传入；缺字段为 ``None``，访问未声明字段直接报错。
    """
    __slots__ = (
        "A2A_AGENT_NOT_IN_SCENE",
        "A2A_ALREADY_TAKEN_OVER",
        "A2A_ISSUE_CLOSED",
        "A2A_ISSUE_STATUS_DRIFT",
        "A2A_ISSUE_SYNC_ALREADY_HANDED_OFF",
        "A2A_TARGET_LOOKUP_FAILED",
        "A2A_TARGET_NOT_MANAGED",
        "A2A_TASK_CANCELLED",
        "A2A_TASK_FAILED",
        "DISPATCHABLE_AGENTS",
        "HANDOFF_RESULT_FAILED",
        "HANDOFF_RESULT_PENDING_REVIEW",
        "HANDOFF_RESULT_REJECTED",
        "HTTPException",
        "JSONResponse",
        "REASON_NOT_IN_SCENE",
        "_A2A_REPLAYABLE_STATUSES",
        "_A2A_REPO_VERDICT_CODES",
        "_A2A_SKIP_REASON_CODES",
        "_A2A_TERMINAL_STATUSES",
        "_CROSS_PIPELINE_HANDOFF_EXAMPLE",
        "_CROSS_PIPELINE_SKIP_CONTRACT",
        "_DEPLOY_TARGET_AGENTS",
        "_PIPELINE_HANDOFF_PATH",
        "_REJECT_FORWARD_SKIP",
        "_a2a_attach_compensation_notice",
        "_a2a_close_skip_enum",
        "_a2a_closed_issue_pending_review",
        "_a2a_compensation_intent",
        "_a2a_context_key",
        "_a2a_event_store_failed_response",
        "_a2a_guard_skip_response",
        "_a2a_http_error",
        "_a2a_idempotent_hit_response",
        "_a2a_issue_cancelled",
        "_a2a_issue_has_merged_pr",
        "_a2a_issue_vcs_check",
        "_a2a_lifecycle_hint",
        "_a2a_manual_compensation",
        "_a2a_pr_number",
        "_a2a_qa_review_skip_response",
        "_a2a_qa_verdict_skip_response",
        "_a2a_register_repo",
        "_a2a_repo_fallback_check",
        "_a2a_resolve_replay_successor",
        "_a2a_skip_binding_mismatch",
        "_a2a_skip_reason",
        "_a2a_skip_response",
        "_a2a_source_event_seq",
        "_a2a_stamp_degraded",
        "_a2a_supersede_old_event",
        "_a2a_target_failure",
        "_a2a_target_repo_skip_response",
        "_active_a2a_event_seqs",
        "_advance_a2a_issue_stage",
        "_attach_skipped_nodes",
        "_augment_a2a_dispatch_response",
        "_authorize_a2a",
        "_build_handoff_endpoint_hint",
        "_cancel_superseded_queued_a2a",
        "_collect_node_terminal_states",
        "_compute_skipped_nodes",
        "_copy_redispatch_markers",
        "_cross_pipeline_handoff",
        "_duplicate_a2a_skip_response",
        "_enqueue_a2a_queued",
        "_force_round_idempotency_key",
        "_handoff_result_of",
        "_has_active_a2a_event",
        "_is_deploy_class",
        "_is_legal_forward_skip",
        "_is_valid_issue_number",
        "_issue_exists_in_db",
        "_issue_repo_mismatch",
        "_node_id",
        "_notify_skipped_nodes",
        "_qa_verdict_dispatch_markers",
        "_queued_a2a_response",
        "_repo_key_to_repository",
        "_resolve_a2a_current_stage",
        "_resolve_a2a_repo_scope",
        "_resolve_cross_repo_issue_number",
        "_runtime_db",
        "_scene_node_check",
        "is_jwt_or_api_key",
        "json",
        "log",
        "native_issue_number",
        "os",
        "qa_review_gate_markers",
        "resolve_actor_account",
        "run_a2a_dispatch",
    )
    __annotations__ = {
        "A2A_AGENT_NOT_IN_SCENE": "Any",
        "A2A_ALREADY_TAKEN_OVER": "Any",
        "A2A_ISSUE_CLOSED": "Any",
        "A2A_ISSUE_STATUS_DRIFT": "Any",
        "A2A_ISSUE_SYNC_ALREADY_HANDED_OFF": "Any",
        "A2A_TARGET_LOOKUP_FAILED": "Any",
        "A2A_TARGET_NOT_MANAGED": "Any",
        "A2A_TASK_CANCELLED": "Any",
        "A2A_TASK_FAILED": "Any",
        "DISPATCHABLE_AGENTS": "Any",
        "HANDOFF_RESULT_FAILED": "Any",
        "HANDOFF_RESULT_PENDING_REVIEW": "Any",
        "HANDOFF_RESULT_REJECTED": "Any",
        "HTTPException": "Any",
        "JSONResponse": "Any",
        "REASON_NOT_IN_SCENE": "Any",
        "_A2A_REPLAYABLE_STATUSES": "Any",
        "_A2A_REPO_VERDICT_CODES": "Any",
        "_A2A_SKIP_REASON_CODES": "Any",
        "_A2A_TERMINAL_STATUSES": "Any",
        "_CROSS_PIPELINE_HANDOFF_EXAMPLE": "Any",
        "_CROSS_PIPELINE_SKIP_CONTRACT": "Any",
        "_DEPLOY_TARGET_AGENTS": "Any",
        "_PIPELINE_HANDOFF_PATH": "Any",
        "_REJECT_FORWARD_SKIP": "Any",
        "_a2a_attach_compensation_notice": "Any",
        "_a2a_close_skip_enum": "Any",
        "_a2a_closed_issue_pending_review": "Any",
        "_a2a_compensation_intent": "Any",
        "_a2a_context_key": "Any",
        "_a2a_event_store_failed_response": "Any",
        "_a2a_guard_skip_response": "Any",
        "_a2a_http_error": "Any",
        "_a2a_idempotent_hit_response": "Any",
        "_a2a_issue_cancelled": "Any",
        "_a2a_issue_has_merged_pr": "Any",
        "_a2a_issue_vcs_check": "Any",
        "_a2a_lifecycle_hint": "Any",
        "_a2a_manual_compensation": "Any",
        "_a2a_pr_number": "Any",
        "_a2a_qa_review_skip_response": "Any",
        "_a2a_qa_verdict_skip_response": "Any",
        "_a2a_register_repo": "Any",
        "_a2a_repo_fallback_check": "Any",
        "_a2a_resolve_replay_successor": "Any",
        "_a2a_skip_binding_mismatch": "Any",
        "_a2a_skip_reason": "Any",
        "_a2a_skip_response": "Any",
        "_a2a_source_event_seq": "Any",
        "_a2a_stamp_degraded": "Any",
        "_a2a_supersede_old_event": "Any",
        "_a2a_target_failure": "Any",
        "_a2a_target_repo_skip_response": "Any",
        "_active_a2a_event_seqs": "Any",
        "_advance_a2a_issue_stage": "Any",
        "_attach_skipped_nodes": "Any",
        "_augment_a2a_dispatch_response": "Any",
        "_authorize_a2a": "Any",
        "_build_handoff_endpoint_hint": "Any",
        "_cancel_superseded_queued_a2a": "Any",
        "_collect_node_terminal_states": "Any",
        "_compute_skipped_nodes": "Any",
        "_copy_redispatch_markers": "Any",
        "_cross_pipeline_handoff": "Any",
        "_duplicate_a2a_skip_response": "Any",
        "_enqueue_a2a_queued": "Any",
        "_force_round_idempotency_key": "Any",
        "_handoff_result_of": "Any",
        "_has_active_a2a_event": "Any",
        "_is_deploy_class": "Any",
        "_is_legal_forward_skip": "Any",
        "_is_valid_issue_number": "Any",
        "_issue_exists_in_db": "Any",
        "_issue_repo_mismatch": "Any",
        "_node_id": "Any",
        "_notify_skipped_nodes": "Any",
        "_qa_verdict_dispatch_markers": "Any",
        "_queued_a2a_response": "Any",
        "_repo_key_to_repository": "Any",
        "_resolve_a2a_current_stage": "Any",
        "_resolve_a2a_repo_scope": "Any",
        "_resolve_cross_repo_issue_number": "Any",
        "_runtime_db": "Any",
        "_scene_node_check": "Any",
        "is_jwt_or_api_key": "Any",
        "json": "Any",
        "log": "Any",
        "native_issue_number": "Any",
        "os": "Any",
        "qa_review_gate_markers": "Any",
        "resolve_actor_account": "Any",
        "run_a2a_dispatch": "Any",
    }

    def __init__(self, **fields):
        for _name in self.__slots__:
            setattr(self, _name, fields.get(_name))


_default_deps_factory = None


def register_default_deps(factory) -> None:
    """由路由层注册默认依赖工厂；业务端点直调时回落到该工厂。"""
    global _default_deps_factory
    _default_deps_factory = factory



def _a2a_session_route(_runtime_db, repo_key, agent_name, runtime_id, _skill_origin,
                       skill_name, skill_id, skill_path):
    """同步查询 A2A session 路由绑定（持 db_lock 的短查询，避免 async 内直接持锁）。"""
    from src.kernel.session_manager import db_lock
    backend = ""
    with db_lock:
        c = _runtime_db().cursor()
        # payload 未指定 runtime_id 时，从 session 表查绑定的引擎
        if not runtime_id:
            c.execute("SELECT runtime_id, skill, skill_id FROM devops_agent_session WHERE repo_key=? AND agent_type=?", (repo_key, agent_name))
            row = c.fetchone()
        else:
            # payload 指定了 runtime_id：只查 skill/skill_id
            c.execute("SELECT 0, skill, skill_id FROM devops_agent_session WHERE repo_key=? AND agent_type=?", (repo_key, agent_name))
            row = c.fetchone()
        if row:
            # payload 指定了 runtime_id 时不覆盖；否则用 session 表的值
            if not runtime_id:
                runtime_id = row[0] or 0
            if row[0]:
                c.execute("SELECT name FROM agent_runtimes WHERE id=?", (row[0],))
                brow = c.fetchone()
                if brow and brow[0]:
                    backend = brow[0]
            # payload 指定 runtime_id 时查该 runtime 的 backend 名
            if runtime_id and not backend:
                c.execute("SELECT name FROM agent_runtimes WHERE id=?", (runtime_id,))
                brow = c.fetchone()
                if brow and brow[0]:
                    backend = brow[0]
            # Issue #6233：context 点名/显式目标技能优先，节点绑定仅在未点名时兜底。
            if not _skill_origin:
                skill_name = row[1] or ""
                skill_id = row[2] or 0
                if row[2]:
                    from src.domains.mgmt.public import get_skill_by_id  # 跨域走 owner public
                    _sk = get_skill_by_id(row[2])
                    if _sk:
                        skill_name = _sk.get("skill_name") or skill_name
                        skill_path = _sk.get("skill_path") or skill_name
    return runtime_id, backend, skill_name, skill_id, skill_path


def _a2a_sre_subscribed(_runtime_db, repo_key):
    """同步读取 SRE 订阅配置；无行返回 None。"""
    from src.kernel.session_manager import db_lock
    with db_lock:
        c = _runtime_db().cursor()
        c.execute(
            "SELECT subscribe_events FROM devops_agent_session WHERE repo_key=? AND agent_type='sre'",
            (repo_key,))
        row = c.fetchone()
    return (row[0] or "") if row else None


async def a2a_endpoint(request, body, user, deps=None):
    """Agent-to-Agent 业务派发体：搬自路由层，路由层仅保留解析/鉴权/委托。"""
    if deps is None:
        if _default_deps_factory is None:
            raise RuntimeError("A2ADispatchDeps not configured; pass deps explicitly")
        deps = _default_deps_factory()
    A2A_AGENT_NOT_IN_SCENE = deps.A2A_AGENT_NOT_IN_SCENE
    A2A_ALREADY_TAKEN_OVER = deps.A2A_ALREADY_TAKEN_OVER
    A2A_ISSUE_CLOSED = deps.A2A_ISSUE_CLOSED
    A2A_ISSUE_STATUS_DRIFT = deps.A2A_ISSUE_STATUS_DRIFT
    A2A_ISSUE_SYNC_ALREADY_HANDED_OFF = deps.A2A_ISSUE_SYNC_ALREADY_HANDED_OFF
    A2A_TARGET_LOOKUP_FAILED = deps.A2A_TARGET_LOOKUP_FAILED
    A2A_TARGET_NOT_MANAGED = deps.A2A_TARGET_NOT_MANAGED
    A2A_TASK_CANCELLED = deps.A2A_TASK_CANCELLED
    A2A_TASK_FAILED = deps.A2A_TASK_FAILED
    DISPATCHABLE_AGENTS = deps.DISPATCHABLE_AGENTS
    HANDOFF_RESULT_FAILED = deps.HANDOFF_RESULT_FAILED
    HANDOFF_RESULT_PENDING_REVIEW = deps.HANDOFF_RESULT_PENDING_REVIEW
    HANDOFF_RESULT_REJECTED = deps.HANDOFF_RESULT_REJECTED
    HTTPException = deps.HTTPException
    JSONResponse = deps.JSONResponse
    REASON_NOT_IN_SCENE = deps.REASON_NOT_IN_SCENE
    _A2A_REPLAYABLE_STATUSES = deps._A2A_REPLAYABLE_STATUSES
    _A2A_REPO_VERDICT_CODES = deps._A2A_REPO_VERDICT_CODES
    _A2A_SKIP_REASON_CODES = deps._A2A_SKIP_REASON_CODES
    _A2A_TERMINAL_STATUSES = deps._A2A_TERMINAL_STATUSES
    _CROSS_PIPELINE_HANDOFF_EXAMPLE = deps._CROSS_PIPELINE_HANDOFF_EXAMPLE
    _CROSS_PIPELINE_SKIP_CONTRACT = deps._CROSS_PIPELINE_SKIP_CONTRACT
    _DEPLOY_TARGET_AGENTS = deps._DEPLOY_TARGET_AGENTS
    _PIPELINE_HANDOFF_PATH = deps._PIPELINE_HANDOFF_PATH
    _REJECT_FORWARD_SKIP = deps._REJECT_FORWARD_SKIP
    _a2a_attach_compensation_notice = deps._a2a_attach_compensation_notice
    _a2a_close_skip_enum = deps._a2a_close_skip_enum
    _a2a_closed_issue_pending_review = deps._a2a_closed_issue_pending_review
    _a2a_compensation_intent = deps._a2a_compensation_intent
    _a2a_context_key = deps._a2a_context_key
    _a2a_event_store_failed_response = deps._a2a_event_store_failed_response
    _a2a_guard_skip_response = deps._a2a_guard_skip_response
    _a2a_http_error = deps._a2a_http_error
    _a2a_idempotent_hit_response = deps._a2a_idempotent_hit_response
    _a2a_issue_cancelled = deps._a2a_issue_cancelled
    _a2a_issue_has_merged_pr = deps._a2a_issue_has_merged_pr
    _a2a_issue_vcs_check = deps._a2a_issue_vcs_check
    _a2a_lifecycle_hint = deps._a2a_lifecycle_hint
    _a2a_manual_compensation = deps._a2a_manual_compensation
    _a2a_pr_number = deps._a2a_pr_number
    _a2a_qa_review_skip_response = deps._a2a_qa_review_skip_response
    _a2a_qa_verdict_skip_response = deps._a2a_qa_verdict_skip_response
    _a2a_register_repo = deps._a2a_register_repo
    _a2a_repo_fallback_check = deps._a2a_repo_fallback_check
    _a2a_resolve_replay_successor = deps._a2a_resolve_replay_successor
    _a2a_skip_binding_mismatch = deps._a2a_skip_binding_mismatch
    _a2a_skip_reason = deps._a2a_skip_reason
    _a2a_skip_response = deps._a2a_skip_response
    _a2a_source_event_seq = deps._a2a_source_event_seq
    _a2a_stamp_degraded = deps._a2a_stamp_degraded
    _a2a_supersede_old_event = deps._a2a_supersede_old_event
    _a2a_target_failure = deps._a2a_target_failure
    _a2a_target_repo_skip_response = deps._a2a_target_repo_skip_response
    _active_a2a_event_seqs = deps._active_a2a_event_seqs
    _advance_a2a_issue_stage = deps._advance_a2a_issue_stage
    _attach_skipped_nodes = deps._attach_skipped_nodes
    _augment_a2a_dispatch_response = deps._augment_a2a_dispatch_response
    _authorize_a2a = deps._authorize_a2a
    _build_handoff_endpoint_hint = deps._build_handoff_endpoint_hint
    _cancel_superseded_queued_a2a = deps._cancel_superseded_queued_a2a
    _collect_node_terminal_states = deps._collect_node_terminal_states
    _compute_skipped_nodes = deps._compute_skipped_nodes
    _copy_redispatch_markers = deps._copy_redispatch_markers
    _cross_pipeline_handoff = deps._cross_pipeline_handoff
    _duplicate_a2a_skip_response = deps._duplicate_a2a_skip_response
    _enqueue_a2a_queued = deps._enqueue_a2a_queued
    _force_round_idempotency_key = deps._force_round_idempotency_key
    _handoff_result_of = deps._handoff_result_of
    _has_active_a2a_event = deps._has_active_a2a_event
    _is_deploy_class = deps._is_deploy_class
    _is_legal_forward_skip = deps._is_legal_forward_skip
    _is_valid_issue_number = deps._is_valid_issue_number
    _issue_exists_in_db = deps._issue_exists_in_db
    _issue_repo_mismatch = deps._issue_repo_mismatch
    _node_id = deps._node_id
    _notify_skipped_nodes = deps._notify_skipped_nodes
    _qa_verdict_dispatch_markers = deps._qa_verdict_dispatch_markers
    _queued_a2a_response = deps._queued_a2a_response
    _repo_key_to_repository = deps._repo_key_to_repository
    _resolve_a2a_current_stage = deps._resolve_a2a_current_stage
    _resolve_a2a_repo_scope = deps._resolve_a2a_repo_scope
    _resolve_cross_repo_issue_number = deps._resolve_cross_repo_issue_number
    _runtime_db = deps._runtime_db
    _scene_node_check = deps._scene_node_check
    is_jwt_or_api_key = deps.is_jwt_or_api_key
    json = deps.json
    log = deps.log
    native_issue_number = deps.native_issue_number
    os = deps.os
    qa_review_gate_markers = deps.qa_review_gate_markers
    resolve_actor_account = deps.resolve_actor_account
    run_a2a_dispatch = deps.run_a2a_dispatch
    from src.domains.mgmt.public import skill_dispatch_binding_error as _skill_binding_error_type
    _SkillBindingError = _skill_binding_error_type()
    agent_name = body.agent or ""
    payload = body.payload or {}
    # Issue #4429：请求级 workspace_strict（body 顶层优先，payload 兼容；非法值保持默认）。
    from src.domains.runtime.engine.repogit import (
        normalize_workspace_strict as _normalize_ws_strict,
    )
    _ws_strict = _normalize_ws_strict(
        getattr(body, "workspace_strict", "") or payload.get("workspace_strict", ""))
    if _ws_strict is not None:
        payload["workspace_strict"] = _ws_strict
    # Issue #2050：结构化 handoff 的源段 seq（body 顶层优先，payload 兼容）。
    try:
        _source_seq = int(body.source_event_seq or payload.get("source_event_seq")
                          or payload.get("source_seq") or 0)
    except (TypeError, ValueError):
        _source_seq = 0

    # Issue #5168（QA 二轮 Spec#3）：手工补发允许请求缺 issue_number，由源事件继承；
    # 其它派发仍强制必填。这里只做**意图判定**，源事件解析在鉴权之后。
    _, _comp_cb_text = _a2a_compensation_intent(payload, _source_seq)
    _is_manual_comp = bool(_comp_cb_text)

    if not agent_name:
        raise _a2a_http_error(400, reason_code="missing_agent", retryable=True,
                                 message="missing agent field")
    # Issue #6003：agent/repository 的存在性校验收敛到统一 helper，与后续
    # account/context 校验共用字段级错误信封（missing_required_fields）。
    from src.domains.runtime.engine.a2a_entry_validation import (
        field_error_message as _a2a_field_error_message,
        missing_required_fields as _a2a_missing_required_fields,
    )
    _a2a_identity_missing = _a2a_missing_required_fields(
        agent_name, payload, fields=("agent", "repository"))
    if _a2a_identity_missing:
        raise _a2a_http_error(
            400, reason_code="missing_required_fields", retryable=True,
            message=_a2a_field_error_message(_a2a_identity_missing),
            detail={"missing_fields": _a2a_identity_missing})
    # Issue #5129：锚点由 issue_number 硬性必填放宽为 issue_number / pr_number 至少其一。
    # PR 订阅场景（PR 未关联 Issue）以 pr_number 为锚点按 PR 维度建事件；两者都缺失时
    # 返回可读 4xx + 降级指引，不再裸报 missing issue_number。
    # Issue #5168：手工补发同样允许缺 issue_number（由源事件继承），已由下方宽松判定覆盖。
    if not payload.get("issue_number") and not payload.get("pr_number"):
        raise _a2a_http_error(
            400, reason_code="missing_anchor", error_code="A2A_MISSING_ANCHOR",
            retryable=False,
            message=("missing a2a anchor: payload.issue_number or payload.pr_number is required "
                     "(at least one). For a PR that has no linked Issue, pass pr_number and the "
                     "event is recorded by PR dimension without injecting ISSUE_NUMBER. If neither "
                     "anchor is available, post the conclusion as a PR comment and state the "
                     "degradation reason."),
            detail={
                "missing_fields": ["issue_number", "pr_number"],
                "hint": ("PR 无关联 Issue 时传 payload.pr_number；两者都没有则无法交办，"
                         "请在 PR 评论中承载结论并说明降级原因"),
                "example": {"agent": "coding", "payload": {"repository": "owner/repo",
                                                            "pr_number": "123",
                                                            "context": "..."}},
            })

    # ── A2A 入口有效性校验（a2a-input-validation-fix）：内容错误必须同步 400 拒绝，
    # 不做"存在性检查"式的放通——否则 agent 拿到 ok 后直接结束任务，错误在异步派发
    # 内部爆发，任务死机（2026-10-14 实际事故）。
    # Issue #382/#395: repository 必须是字符串——str() 字符串化会让 dict 绕过格式校验，
    # 下游 repository.startswith 对 dict 抛 AttributeError → 500。
    if not isinstance(payload.get("repository"), str):
        raise _a2a_http_error(400, reason_code="invalid_repository", retryable=True,
                                 message="invalid repository: must be a string in 'owner/repo' format")
    repository_early = payload.get("repository") or ""
    issue_number_early = str(payload.get("issue_number") or "")
    # 1. agent 名必须在平台白名单内（agent 写错目标名时立刻暴露）
    if agent_name not in DISPATCHABLE_AGENTS:
        raise _a2a_http_error(400, reason_code="invalid_agent", retryable=True,
                                 message=f"invalid agent '{agent_name}': must be one of {', '.join(DISPATCHABLE_AGENTS)}")
    # 2. issue_number 形态校验（Issue #3055）：判据唯一来源 = kernel.issue_ident；
    #    纯数字（GitCode/GitHub）与平台字符串 ident（gitee IK*）同为合法形态，
    #    "纯数字"文案退役（原 isdigit 把自家 DB 的合法 ident 拦成 400）。
    #    Issue #5129：PR 锚点路径 issue_number 允许缺省，不在此校验。
    if issue_number_early and not _is_valid_issue_number(issue_number_early):
        raise _a2a_http_error(
            400, reason_code="invalid_issue", retryable=True,
            message=(f"invalid issue_number '{issue_number_early[:50]}': expected a plain "
                     f"number (e.g. '1') or a platform issue ident (alnum, no '#', "
                     f"no spaces, <= 32 chars)"))
    if not issue_number_early:
        _pr_anchor_raw = str(payload.get("pr_number") or "").strip().lstrip("#")
        if not _pr_anchor_raw.isdigit() or int(_pr_anchor_raw) <= 0:
            raise _a2a_http_error(
                400, reason_code="invalid_pr", error_code="A2A_INVALID_PR_ANCHOR",
                retryable=True,
                message=(f"invalid pr_number '{_pr_anchor_raw[:50]}': when issue_number is "
                         f"absent, pr_number must be a positive PR number (e.g. '123')"))
        payload["pr_number"] = _pr_anchor_raw
    # 3. repository 必须是 owner/repo 二段格式
    if repository_early.count("/") != 1 or not all(p.strip() for p in repository_early.split("/")):
        raise _a2a_http_error(400, reason_code="invalid_repository", retryable=True,
                                 message=f"invalid repository '{repository_early[:100]}': must be full 'owner/repo' format, bare repo name is not accepted")

    repository = repository_early  # Issue #382/#395: 已校验为 str，直接复用，不再取原始对象
    # Issue #1668：不再用 repository（仓库属主）兜底 account；解析放到 repo_key/单号回填后。
    _a2a_account_declared = "account" in payload  # Issue #6003：校验区分「未声明」与「显式空串」
    account = str(payload.get("account", "") or "").strip()
    context = payload.get("context", "")
    issue_number = payload.get("issue_number", "")
    pr_number = _a2a_pr_number(payload)

    # repo_key 解析：带前缀按前缀；无前缀查 managed_repos 反查实际 provider
    # （Issue #544 审查修正② / #4091：与 GET /api/a2a/status 统一走 _resolve_a2a_repo_scope）
    # Issue #4091：解析单点同时给出 resolution_source / attempted_keys；未注册时
    # repo_key 为空——下方 _repo_unregistered 分支必须拿正向证据才能继续，
    # 在此之前对外的键只作可达性探测（probe_key），禁止用于派发。
    _a2a_resolution = _resolve_a2a_repo_scope(repository)
    _a2a_resolution_source = _a2a_resolution.resolution_source
    repo_key = (_a2a_resolution.repo_key if _a2a_resolution.resolved
                else _a2a_resolution.probe_key)
    log.info(f"A2A: agent={agent_name}, repo={repository}, repo_key={repo_key}, "
             f"resolution_source={_a2a_resolution_source or 'none'}")

    # ── 鉴权前置（Issue #5168 QA 二轮 Standards#2）──
    # 源事件补发解析会按任意 seq 读取事件，必须先完成 JWT/托管仓库校验或
    # `_authorize_a2a` 仓库级鉴权，避免未授权调用方探测其它事件。
    _a2a_session_info = None
    if user and is_jwt_or_api_key(user):
        from src.domains.mgmt.public import get_managed_repos
        managed = {r.get("repo_key") for r in get_managed_repos(user.get("id") or 0)}
        if repo_key not in managed:
            # Issue #3427：a2a 403 与 token 类错误解耦——此处失败与凭据无关，
            # 是 user_repos 未关联（未同步/未加入该仓库），文案指向关联动作。
            raise _a2a_http_error(
                403, reason_code="repo_not_bound", error_code="REPO_NOT_BOUND_TO_USER",
                retryable=False,
                message=("当前用户未关联该仓库（user_repos 无关联记录，与凭据无关）："
                         "请先在仓库列表同步/加入该仓库，或由托管人在仓库成员中添加后再发起 A2A"))
    else:
        # 会话 token（repo 作用域）或 仓库 bot token（兼容存量 worker）
        _a2a_session_info = _authorize_a2a(request, repo_key)

    # Issue #7037 D2：写仓 Agent 派发前校验托管凭据（vod/issue/qa 只读，不拦）。
    # 只拦用户/API Key 发起的派发；执行侧 bot/session 通道由流水线节点守卫兜底，
    # 不在这里二次拦截（避免内部编排链在同一判据上互相死锁）。
    # Issue #7037 BK-2：跨域判据只经 mgmt.public，不直连 mgmt 域内部模块
    # （三库拓扑下 runtime 直读 mgmt 内部实现会吃过期 VIEW 列）。
    from src.domains.mgmt.public import (
        is_write_repo_agent as _is_write_repo_agent,
        require_repo_credentials_complete as _require_repo_creds,
    )
    if user and _is_write_repo_agent(agent_name):
        # 复审 CS5-16：凭据豁免不复用 A2A 的 force（那个开关的语义是越过
        # downstream_running / duplicate_key / active_dispatch 三类派发门禁）。
        # 只认 payload 里显式的 allow_incomplete_credentials；今天没有任何调用方传它，
        # 等于 A2A 链路默认不豁免——想跳过守卫必须自己写明意图。
        _allow_incomplete = bool(payload.get("allow_incomplete_credentials"))
        _require_repo_creds(repo_key, f"向 {agent_name} 派发任务", user,
                           allow_incomplete_credentials=_allow_incomplete)

    # ── Issue #5168：手工补发（compensated_by=manual）上下文继承 ──
    # 仅补发分支解析源事件并回填；常规派发（无 manual 标记/source_event_seq）行为不变。
    _compensation_info = _a2a_manual_compensation(
        payload=payload, issue_number=issue_number, pr_number=pr_number,
        source_seq=_source_seq, repo_key=repo_key, account=account)
    if _compensation_info:
        issue_number = _compensation_info.get("issue_number") or issue_number
        issue_number_early = str(issue_number or "")
        pr_number = _compensation_info.get("pr_number") or pr_number
        _source_seq = int(_compensation_info.get("source_event_seq") or 0)
        log.info(f"A2A #5168: manual compensation source_seq={_source_seq} "
                 f"issue=#{issue_number} pr={pr_number or '<missing>'} "
                 f"marker={_compensation_info.get('compensated_by')}")

    # Issue #5168（QA 二轮 Spec#3）：补发允许缺省 issue_number 并由源事件继承。
    # Issue #5129 并集：PR 锚点路径 issue_number 允许缺省（早置校验已保证
    # issue/pr 至少其一），此处不做缺 issue 的 fail-closed，只做形态校验。
    issue_number_early = str(issue_number or "")
    if issue_number_early and not _is_valid_issue_number(issue_number_early):
        raise _a2a_http_error(
            400, reason_code="invalid_issue", retryable=True,
            message=(f"invalid issue_number '{issue_number_early[:50]}': expected a plain "
                     f"number (e.g. '1') or a platform issue ident (alnum, no '#', "
                     f"no spaces, <= 32 chars)"))

    # ── Issue #755 方案A入口：跨仓单号回填 ──
    # 源仓单号在目标仓 issue 表不存在时，按 carried_context.target_issue_number /
    # DB 反查 source_issue_number 解析真实落地单号并回填 payload.issue_number；
    # 下游 evt / 事件 / 任务注入 ISSUE_NUMBER 全链路使用回填值（resolve_issue_id
    # 从 payload.issue_number 提取，回填后自然生效）。未命中不改写（行为不变）。
    try:
        _cc_755 = payload.get("carried_context") if isinstance(payload.get("carried_context"), dict) else {}
        _mapped_num, _mapped_via = _resolve_cross_repo_issue_number(repo_key, issue_number_early, _cc_755)
        if _mapped_via in ("target_field", "db_mapping") and _mapped_num != issue_number_early:
            payload["issue_number"] = _mapped_num
            issue_number_early = _mapped_num
            issue_number = _mapped_num
            if isinstance(payload.get("carried_context"), dict):
                payload["carried_context"]["target_issue_number"] = native_issue_number(_mapped_num)
            log.info(f"A2A #755: issue_number backfilled to {_mapped_num} (via {_mapped_via}, repo={repo_key})")
    except Exception as _755_e:
        log.warning(f"A2A #755: entry issue_number backfill failed, keep original: {_755_e}")

    # Issue #5129：PR 锚点只在缺 issue_number 时生效；值仅用于事件/anchor 维度，
    # 不写回 payload.issue_number（不伪造 Issue 号）。
    # 必须在 Issue #755 单号回填之后计算：回填会把 issue_number 换成目标仓真实单号，
    # 事件 issue_id / append_guarded_a2a_event 去重键 / 派发锚点须取回填后的值。
    _pr_anchor = f"pr_{pr_number}" if (pr_number and not issue_number) else ""
    _event_anchor = str(issue_number) if issue_number else _pr_anchor
    _event_anchor_ref = f"#{_event_anchor}" if _event_anchor else ""

    # Issue #1668：a2a_event 触发人账号解析（payload.account → 已认证调用方登录名 → Issue creator，空则告警）。
    # 禁止回退仓库属主：解析结果同步写入 payload.account / 事件 actor / 任务 ACCOUNT。
    _caller_login = ""
    if isinstance(user, dict):
        _caller_login = str(
            user.get("username") or user.get("login") or user.get("name") or ""
        ).strip()
    account = resolve_actor_account(
        {"type": "a2a_event", "actor": _caller_login, "payload": payload,
         "issue_id": f"#{issue_number}" if issue_number else "",
         "repository": repository},
        repo_key,
    )
    payload["account"] = account

    # ── Issue #4887：装配能力派发前预检 ──
    # 没有装配层（端口未绑定）或运行进程缺关键模块时，旧实现走到 provider 构造才抛
    # PortNotBound / ModuleNotFoundError，被压成无归因的 500/「Unexpected server error」。
    # 这里在派发边界按同一自检口径拒绝，返回含端口名/模块名/修复提示的结构化失败，
    # 并落事件 failed 终态（failure_info 可直接归因）。
    try:
        from src.kernel.assembly_selfcheck import check_assembly, format_report
        _assembly_report = check_assembly(
            role=(os.environ.get("GRAPE_PROCESS_ROLE") or "event"),
            required_ports=("vcs_cards", "vcs_provider"),
            required_modules=("src.api.pipeline_status",
                              "src.domains.runtime.vcs.platform_card"))
    except Exception as _asm_e:  # noqa: BLE001 - 自检自身异常不阻断正常请求
        log.warning(f"A2A #4887: assembly preflight skipped: {_asm_e}")
        _assembly_report = {"ok": True}
    if not _assembly_report.get("ok"):
        from src.domains.runtime.agents.failure_info import build_failure_info
        _missing_ports = list(_assembly_report.get("missing_ports") or [])
        _missing_modules = list(_assembly_report.get("missing_modules") or [])
        _asm_msg = format_report(_assembly_report) + "；" + (_assembly_report.get("hint") or "")
        _asm_fi = build_failure_info(
            error_type="AssemblyUnavailable", phase="dispatch",
            message=_asm_msg,
            port=_missing_ports[0] if _missing_ports else "",
            module=(_missing_modules[0].get("module") if _missing_modules else ""))
        log.error(f"A2A #4887: assembly unavailable before dispatch: {_asm_msg}")
        try:
            import hashlib as _asm_hashlib
            _asm_fp = _asm_hashlib.sha256(
                f"{repo_key}|{issue_number_early}|{agent_name}".encode()).hexdigest()[:16]
            from src.api.event_store import append_event as _asm_append
            _asm_append(
                repo_key=repo_key, event_type="a2a_event",
                title=f"A2A 交接失败留痕: {agent_name}",
                issue_id=f"#{issue_number}" if issue_number else "#0",
                source="a2a", agent_type=agent_name, actor=account,
                summary=f"A2A assembly unavailable: {_asm_msg[:150]}",
                payload={"a2a_trace": True, "fingerprint": _asm_fp,
                         "repository": repository, "account": account,
                         "issue_number": issue_number, "error_code": "A2A_ASSEMBLY_UNAVAILABLE",
                         "failure_info": _asm_fi},
                status="failed",
                result=f"A2A 请求处理异常（未派发）：{_asm_msg[:200]}")
        except Exception as _asm_te:  # noqa: BLE001 - 留痕失败不改写结构化拒绝
            log.warning(f"A2A #4887: assembly failure trace write failed: {_asm_te}")
        return JSONResponse(status_code=503, content={
            "code": 503,
            "error_code": "A2A_ASSEMBLY_UNAVAILABLE",
            "message": "A2A 未派发：本进程装配能力不可用（端口未绑定或关键模块缺失）",
            "missing_ports": _missing_ports,
            "missing_modules": _missing_modules,
            "failure_info": _asm_fi,
            "hint": (_assembly_report.get("hint") or "")
                    + "；修复后重启对应进程，或改走已装配的进程入口重试",
            "handoff_result": HANDOFF_RESULT_FAILED,
            "source_seq": _source_seq,
        })

    # ── 仓库真实性校验（a2a-input-validation-fix 第4条，防假仓库）：
    # Issue #671 方案 B：注册表优先 + 平台可达性回退。
    # repo_key 在 managed_repos（本平台真实托管）→ 快路径放行；未命中 → 标记
    # _repo_unregistered，待鉴权通过后走 _a2a_repo_fallback_check
    # （可达性校验 + 幂等补录），保证同一 repo_key 与 git-repo 命令两链路判定一致。
    # Issue #4091：查表异常**不再 fail-open**（原 `except` 后保持 False 等价于
    # 「查不到也当已注册」——未注册键就此进入派发，必然上游 404 且被 defer 吞掉）。
    # 现在异常 → 按未注册处理并要求正向证据（探测 ok 才补录），错误码
    # A2A_MANAGED_LOOKUP_FAILED 落进事件终态供运维区分「读口故障」与「真的没注册」。
    # Issue #5193：受理事件证据只用于**读侧** status 认「handoff 已受理过」；写侧
    # handoff 仍必须做实时可达性探测——否则已下线/移除的仓库只要留有历史受理事件
    # 就会被继续受理新交办（blast radius）。证据新鲜度不设窗口，探测即实时判在/不在。
    _repo_unregistered = False
    _repo_registry_error = ""
    try:
        from src.domains.mgmt import public as _mg_pub_mr
        if not _mg_pub_mr.repo_registered_any(repo_key):
            _repo_unregistered = True
            log.info(f"A2A: repo not in managed_repos, require reachability evidence before dispatch: {repo_key}")
    except Exception as _mr_e:
        _repo_unregistered = True
        _repo_registry_error = A2A_TARGET_LOOKUP_FAILED
        log.warning(f"A2A #4091: managed_repos existence check failed (fail-closed, "
                    f"reachability evidence required): {repo_key}: {_mr_e}")

    # ── Issue #544 L2：幂等键（来源 task_id + 目标角色派生）──
    # 同仓同键的重复 A2A 请求直接返回已有事件（不创建新事件、不重复派发），
    # 供客户端在超时/失败后带键安全重试。键格式：1-128 位 [A-Za-z0-9_:.-]。
    # ⚠️ 审查修正①：键格式校验可前置（纯 400 不泄露数据），但幂等命中查询必须在
    # 鉴权（_authorize_a2a / 用户级托管校验）之后执行——否则未认证调用方可凭
    # 已有键探测并获取事件 seq/status/issue_id。命中查询见下方鉴权块之后。
    import re as _re_idem
    _idem_key = str(body.idempotency_key or payload.get("idempotency_key", "") or "").strip()
    if _idem_key and not _re_idem.fullmatch(r"[A-Za-z0-9_:.\-]{1,128}", _idem_key):
        raise _a2a_http_error(
            400, reason_code="invalid_idempotency_key", retryable=False,
            message=("invalid idempotency_key: 1-128 chars of [A-Za-z0-9_:.-] expected"
                     " (derive it from source task_id + target agent, e.g. 'task-42:qa')"))

    # Issue #2248：force/queue 解析前移到幂等键命中判定之前——否则终态旧事件会
    # 永久短路，force=true 无法让修复轮重派。ctx_key 仍按调用方原始键推导，
    # 保持 #1667 活跃/排队去重语义与派生重派键解耦。
    _force = bool(getattr(body, "force", False) or payload.get("force"))
    # Issue #6586：queue 可放 body 顶层或 payload.queue（顶层优先）；显式声明取值为
    # false 时保留 #5418 的即时失败语义，未声明则与 queue=true 同口径转持久排队。
    # 顶层显式性以 pydantic model_fields_set 判定，与 git_repo_api 的 auto_close 一致。
    _queue_top_explicit = "queue" in getattr(body, "model_fields_set", set())
    _queue_payload_explicit = isinstance(payload, dict) and "queue" in payload
    if _queue_top_explicit:
        _queue = bool(getattr(body, "queue", False))
    elif _queue_payload_explicit:
        _queue = bool(payload.get("queue"))
    else:
        _queue = False
    _queue_explicit = _queue_top_explicit or _queue_payload_explicit
    _a2a_ctx_key = _a2a_context_key(_idem_key, context)
    # Issue #2741：命中可重派终态时的重派上下文（0 = 非重派路径）。
    _queue_replay_old_seq = 0
    _replay_supersede_seq = 0

    # E1（宿主实测）：force 是「越过派发门禁」的开关，kit 侧已用提示语禁止，
    # 但宿主仍可直接调 CLI 带 force —— 服务端至少必须留痕，事后能追到谁在什么时候
    # 用 force 越过了哪道门禁（detail 只放标识，不放 payload 正文）。
    if _force:
        try:
            from src.domains.mgmt.public import log_audit as _audit_fn
            _audit_fn(
                "a2a_force_handoff",
                user_id=(user or {}).get("id", 0),
                operator_id=(user or {}).get("id", 0),
                detail={"repo_key": repo_key, "agent": agent_name,
                        "issue_number": issue_number_early, "idempotency_key": _idem_key},
            )
            log.warning(f"A2A force=true: repo={repo_key} agent={agent_name} "
                        f"issue={issue_number_early} idem={_idem_key} (dispatch gate bypassed)")
        except Exception as _fe:
            log.warning(f"A2A force audit failed: {_fe}")

    # ── Issue #544 L3：失败留痕 ──
    # 请求指纹（幂等键缺省时核对接口按它查询）；处理异常且尚未建事件 → 落失败留痕事件
    import hashlib as _hashlib
    _fingerprint = _hashlib.sha256(
        f"{repo_key}|{issue_number_early}|{agent_name}".encode()).hexdigest()[:16]
    # Issue #4909：派发幂等 fingerprint（repository + issue_number + agent +
    # payload 规范化摘要）。与 #4385 的 prrev 去重键完全隔离，不复用其 key。
    from src.api.a2a_dispatch_idempotency import (
        compute_dispatch_fingerprint, find_fingerprint_duplicate,
        A2A_CLOSED_FOLLOWUP_PAYLOAD_KEY)
    _dispatch_fp = compute_dispatch_fingerprint(
        repository, issue_number_early, agent_name, payload)
    # Issue #7007：生命周期交棒幂等锚（与评论载体解耦）。仅当 payload 显式声明
    # issue-sync 交办时生效；跨流水线与场内派发共用同一键。
    from src.api.a2a_handoff_anchor import resolve_issue_sync_anchor
    _issue_sync_anchor = resolve_issue_sync_anchor(
        payload, repo_key, pr_number, issue_number)
    # Issue #3865：A2A 门禁（去重/取消）的降级标记袋。门禁读取失败不再等价于
    # 「无重复 / 未取消」，标记统一并入响应 detail，调用方与运维都能看到。
    _a2a_degraded: dict = {}
    # Issue #5034：coding 派发前「最新 QA verdict 与 PR head 对齐」门禁判定袋。
    _qa_dispatch_gate: dict = {}
    # Issue #5034 R2：仅 verdict_fail_dispatch 时生成幂等键维度（见 helper）。
    _qa_gate_markers: dict = {}
    # Issue #5132：qa 派发前「同 (PR, head_sha) / 下游 coding 运行中」门禁判定袋。
    _qa_review_gate: dict = {}
    try:
        # Issue #329: cross-pipeline handoff — extract carried context fields.
        # When target_scene_id is specified, redirect the A2A to the target scene's
        # target_node (default vod). This enables cross-pipeline continuation without
        # creating a duplicate Issue. The dedup guard (acd07be2) naturally prevents
        # duplicate issue_opened events for the same Issue in the target scene.
        target_scene_id = payload.get("target_scene_id", "")
        target_node = payload.get("target_node", "")
        carried_context = payload.get("carried_context") or {}
        target_assignee = payload.get("target_assignee", "")
        engine_config = payload.get("engine_config")

        # Issue #4922（架构守护 A14 整改，2026-11-28）：跨流水线交办缺
        # target_node 时保持 base 一贯的缺省 vod 语义（对外契约兼容，不用
        # 400 收紧既有调用方）；结构化日志留痕 + 响应 detail 带迁移提示，
        # 提示期至少一个发布周期，是否最终收紧由仓库所有者书面裁决。
        if str(target_scene_id or "").strip() and not str(target_node or "").strip():
            target_node = "vod"
            _a2a_degraded["cross_pipeline_default_node"] = (
                "target_node omitted; defaulting to 'vod' (deprecated since #4922). "
                "Pass an explicit target_node in payload; the default will be "
                "re-evaluated after a release cycle.")
            log.info(
                "A2A: cross-pipeline handoff without target_node, using default "
                f"vod (repo={repo_key} issue=#{issue_number})")

        # 鉴权已在 Issue #5168 补发解析之前完成（见函数开头），此处复用同一结果。

        # Issue #6003：鉴权通过后再复核 account/context 必填字段，避免未认证调用方
        # 借字段校验探测并泄露数据；缺失时同步 400、不创建半成品事件。
        _a2a_missing_fields = _a2a_missing_required_fields(
            agent_name, payload, account=account,
            account_declared=_a2a_account_declared,
            fields=("account", "context"))
        if _a2a_missing_fields:
            raise _a2a_http_error(
                400, reason_code="missing_required_fields", retryable=True,
                message=_a2a_field_error_message(_a2a_missing_fields),
                detail={"missing_fields": _a2a_missing_fields})

        # Issue #3201：接管 active 期间同一 Issue 的 A2A 派发统一拒绝（整 issue 冻结，
        # 不提供 force 旁路）。守门下沉在建 task 出口，这里只负责给出清晰的 409 文案。
        if issue_number:
            from src.domains.runtime.engine.takeover import active_takeover_for
            _tko_sess = active_takeover_for(repo_key, f"#{issue_number}")
            if _tko_sess:
                log.info(f"A2A: rejected — issue=#{issue_number} is under active takeover "
                         f"{_tko_sess.get('id')} (agent={_tko_sess.get('agent_type')})")
                try:
                    from src.api.event_store import append_skipped_event
                    append_skipped_event(
                        repo_key, "a2a_event", "already_taken_over",
                        detail=f"takeover={_tko_sess.get('id') or ''}",
                        issue_id=f"#{issue_number}")
                except Exception as _tko_audit_e:
                    log.warning(f"A2A: takeover skip audit failed: {_tko_audit_e}")
                _tko_message = (f"Issue #{issue_number} 正被 "
                                f"{_tko_sess.get('username') or '用户'} 接管中（"
                                f"takeover={_tko_sess.get('id')}），禁止自动派发；"
                                f"请勿改用其它仓库键重试")
                return _a2a_stamp_degraded(_a2a_skip_response(
                    "already_taken_over", agent=_tko_sess.get("agent_type") or "",
                    source_seq=_source_seq, status="error", status_code=409,
                    reason=_tko_message,
                    # Issue #4091：409 保留原始幂等键与结构化理由（不改写仓库键重派）
                    error_code=A2A_ALREADY_TAKEN_OVER,
                    repo_key=repo_key,
                    resolution_source=_a2a_resolution_source,
                    idempotency_key=_idem_key,
                    reason_code="already_taken_over",
                    retryable=False, queue=False,
                    details={"takeover_id": _tko_sess.get("id") or "",
                             "agent": _tko_sess.get("agent_type") or ""},
                    extra={"error": "already_taken_over",
                           "takeover_id": _tko_sess.get("id") or ""}),
                    _a2a_degraded)

        # Issue #1948 / #1973：解析调用方自身事件 seq，供派发门禁精确排除自身
        # running 事件（下游 qa 打回上游 coding 时不能把自己判成「下游 running」自锁）。
        _a2a_ref_seq = _a2a_source_event_seq(_a2a_session_info)
        # Issue #5379：显式 body/payload source_event_seq 是调用方自报的「自身事件」，
        # 会话反查失败（bot/跨仓 token 通道无身份）时必须回退用它做 self-exclusion，
        # 否则自身 running 事件仍会把 coding→qa 重审判成 qa_review_downstream_*。
        if not _a2a_ref_seq and _source_seq:
            _a2a_ref_seq = int(_source_seq)
        # Issue #5168：补发事件的 ref_seq 指向被补发源事件 seq（一跳追溯），
        # 不沿用调用方会话 seq，保证下游仅凭 payload 即可定位源事件。
        if _compensation_info:
            _a2a_ref_seq = int(_compensation_info.get("source_event_seq") or 0)
            _source_seq = _a2a_ref_seq
        # Issue #2050：结构化 handoff 必带源段 seq。显式 body/payload 优先；
        # 缺省时用会话反查到的调用方 event_seq 兜底，保证所有经 agent 会话发起的
        # A2A 都落结构化 source_seq（供巡检直接判定「已交棒」，文本仅降级）。
        if not _source_seq and _a2a_ref_seq:
            _source_seq = int(_a2a_ref_seq)

        # Issue #6072：跨段引用 seq 统一为仓库实时事件 seq（live 域）。archive
        # 档案段序号（如 380xx）与 live events 表序号（如 173xxx）分属两个域，
        # 不能混写进同一台账引用。这里在新增写入前把非 live 的引用归一为可解析
        # 的 live 序号；两侧都解析不到时保留原值但标注 scope 为空并告警，绝不
        # 静默丢弃审计线索。
        _ref_seq_scope = ""
        _source_seq_scope = ""
        try:
            from src.domains.runtime.event_store import is_live_event_seq as _is_live_seq
            _ref_live = bool(_a2a_ref_seq) and _is_live_seq(repo_key, int(_a2a_ref_seq))
            _src_live = bool(_source_seq) and _is_live_seq(repo_key, int(_source_seq))
            if not _ref_live and _src_live:
                # 归一不是静默覆盖：留日志保留原 ref 值，审计可回溯（Issue #6072 复审）。
                log.info(
                    f"A2A: normalize non-live ref_seq={_a2a_ref_seq} to live "
                    f"source_seq={_source_seq} (repo={repo_key})")
                _a2a_ref_seq = int(_source_seq)
                _ref_live = True
            if not _src_live and _ref_live:
                log.info(
                    f"A2A: normalize non-live source_seq={_source_seq} to live "
                    f"ref_seq={_a2a_ref_seq} (repo={repo_key})")
                _source_seq = int(_a2a_ref_seq)
                _src_live = True
            _ref_seq_scope = "live" if _ref_live else ""
            _source_seq_scope = "live" if _src_live else ""
            if (_a2a_ref_seq or _source_seq) and not (_ref_live or _src_live):
                log.warning(
                    f"A2A: cross-segment seq not in live events domain "
                    f"(ref={_a2a_ref_seq}, source={_source_seq}, repo={repo_key}) — "
                    f"kept for audit but marked unresolved")
        except Exception as _seq_scope_e:
            log.warning(f"A2A: seq domain resolve failed: {_seq_scope_e}")

        # Issue #4909 / #5357：Issue 生命周期派发门禁——把「任务被终止/失败」与
        # 「Issue 已关闭」拆成 task_cancelled / task_failed / issue_closed，分别回填
        # task_status / issue_state 与可执行恢复指引；禁止静默建任务（含跨流水线）。
        # Issue #5990：组合判定平台 status/stage 与 VCS state。真实关闭 = 两者均关闭；
        # 平台终态 + VCS open 属同步漂移（drift/recoverable），force=true 可重发恢复。
        _lifecycle_drift_force_recoverable = False
        _allow_cancelled_handoff = False
        # Issue #5260：closed Issue 显式后续语义放行标记（空=未放行）。
        _closed_followup = ""
        _allow_closed_followup = False
        # Issue #6521：closed Issue + 关联 PR 可复核时放行复核类交办。
        _allow_pr_review = False
        _pr_review_state = ""
        if issue_number:
            from src.api.a2a_dispatch_idempotency import (
                check_issue_lifecycle, record_dispatch_block_skip,
                should_allow_closed_dispatch, closed_issue_alternatives,
                A2A_CLOSED_FOLLOWUP_PAYLOAD_KEY, A2A_ISSUE_CLOSED_REASON,
                record_pending_review_fallback,
                check_associated_pr_reviewable, A2A_REVIEW_AGENTS)
            import asyncio as _aio_closed
            _lifecycle = await _aio_closed.to_thread(
                check_issue_lifecycle, repo_key, issue_number)
            _block_code = str((_lifecycle or {}).get("code") or "")
            _task_status = str((_lifecycle or {}).get("task_status") or "")
            _issue_state = str((_lifecycle or {}).get("issue_state") or "")
            _state_source = str((_lifecycle or {}).get("state_source") or "")
            _state_source_detail = str(
                (_lifecycle or {}).get("state_source_detail") or "")
            if _block_code and _force and bool(_lifecycle.get("drift")) and bool(
                    _lifecycle.get("recoverable")):
                # Issue #5990：漂移场景的唯一 agent 可达恢复路径——handoff 调用方通常
                # 是会话 token，无法调用 user-only 的 issues resume/reopen。force=true
                # 只越过漂移，不越过真实关闭（下面仍按 _block_code 拦截）。
                _lifecycle_drift_force_recoverable = True
                log.info(
                    f"A2A #5990: force=true recover state drift "
                    f"issue=#{issue_number} platform_status="
                    f"{_lifecycle.get('platform_status')} vcs_state="
                    f"{_lifecycle.get('vcs_state')} code={_block_code}")
            if _block_code:
                # Issue #4933：Issue 虽被级联取消，但上游真实交付已落盘时允许下游
                # a2a 继续（自动恢复），与既有取消门禁同口径，避免被本前置门禁误杀。
                _cancelled_recoverable = False
                if _block_code == "task_cancelled":
                    try:
                        from src.domains.runtime.engine import cascade_resume as _cr
                        _cancelled_recoverable = _cr.issue_cancelled_recoverable(
                            repo_key, issue_number)
                    except Exception as _cre:  # noqa: BLE001 - 探测失败按不可恢复处理
                        log.warning(
                            f"A2A #5357: cascade resume probe failed "
                            f"issue=#{issue_number}: {_cre}")
                    if _cancelled_recoverable:
                        log.info(
                            f"A2A #5357: cancelled issue #{issue_number} has delivered "
                            f"upstream conclusion → auto-recover handoff to {agent_name} "
                            f"(Issue #4933)")
                        _allow_cancelled_handoff = True
                    elif _force and _issue_state == "open":
                        # Issue #6047：force=true 仅对「平台任务 cancelled 且 VCS 仍 open」
                        # 组合允许重发；VCS closed（check_issue_lifecycle 会升级为
                        # issue_closed）或 VCS 状态不可确认（unknown）一律不回退。
                        _allow_cancelled_handoff = True
                        log.info(
                            f"A2A #6047: force=true re-dispatch cancelled task "
                            f"issue=#{issue_number} repository={repository} "
                            f"agent={agent_name} issue_state={_issue_state} "
                            f"source={_state_source_detail or _state_source}")
                # Issue #5260：Issue 已关闭但携带显式后续语义（context 标记或
                # force=true）时按口径 A 放行；否则保留拒绝并附结构化替代。
                if _block_code in ("issue_closed", "issue_closed_prematurely"):
                    if _task_status in ("cancelled", "canceled"):
                        # Issue #6181/#6047：平台 cancelled + VCS closed 已被
                        # check_issue_lifecycle 升级为 issue_closed（真实关闭，
                        # consistent=True / recoverable=False），不得被 #5260 的
                        # force 显式后续语义越过——保留下方结构化 issue_closed 拒单；
                        # force 放行仅限 completed/done 等交付终态与 drift 场景。
                        log.info(
                            f"A2A #6181: cancelled issue really closed on VCS "
                            f"issue=#{issue_number} repository={repository} "
                            f"agent={agent_name} gitcode_state={_issue_state} "
                            f"source={_state_source_detail or _state_source} "
                            f"— force follow-up not allowed")
                    else:
                        _allow_closed_followup, _closed_followup = (
                            should_allow_closed_dispatch(True, context, force=_force))
                        # Issue #6521：复核类交办的对象是 PR 而非 Issue。Issue 已关闭
                        # 但关联 PR 仍处于 open 时，放行复核角色派发，无需调用方另加
                        # 后续语义标记；PR 已合并/关闭或无法确认时保持原有拒绝。
                        if (not _allow_closed_followup and pr_number
                                and agent_name in A2A_REVIEW_AGENTS):
                            _pr_guard = await _aio_closed.to_thread(
                                check_associated_pr_reviewable, repo_key, pr_number)
                            _pr_review_state = str(_pr_guard.get("state") or "")
                            if _pr_guard.get("reviewable"):
                                _allow_pr_review = True
                                _closed_followup = f"pr_open:PR#{pr_number}"
                    if _allow_closed_followup or _allow_pr_review:
                        log.info(
                            f"A2A #5260/#6521: closed issue allowed "
                            f"(followup={_allow_closed_followup}, "
                            f"pr_review={_allow_pr_review}) "
                            f"issue=#{issue_number} repository={repository} "
                            f"agent={agent_name} state={_issue_state} "
                            f"pr_state={_pr_review_state or '-'} "
                            f"source={_state_source_detail or _state_source} "
                            f"followup={_closed_followup}")
                        _a2a_degraded["closed_followup_exempt"] = _closed_followup
                        if isinstance(payload, dict):
                            payload[A2A_CLOSED_FOLLOWUP_PAYLOAD_KEY] = _closed_followup
                        # 仅显式后续语义路径把 Issue 拉回 processing；PR 可复核路径
                        # 的 Issue 已如常收口，只派发关联 PR 的复核，不再翻动 Issue。
                        if _allow_closed_followup:
                            try:
                                from src.domains.runtime.issues_center import (
                                    resume_issue_for_closed_followup)
                                await _aio_closed.to_thread(
                                    resume_issue_for_closed_followup,
                                    repo_key, issue_number, _closed_followup)
                            except Exception as _cfe:
                                log.warning(
                                    f"A2A #5260: closed-followup reflow exempt failed "
                                    f"issue=#{issue_number}: {_cfe}")
            _sre_release_handoff = False
            if _block_code == "issue_closed" and agent_name == "sre":
                # Issue #6141：PR 合入触发「合入后自动关闭」后，sre 发布任务的交办
                # 不应被结单侧提前关单拦死。仅当「合入自动关单（reason=merged）且
                # 发布尚未落盘（阶段未到 sre 且未发布）」时定向放行；人工关闭、
                # 创建阶段误提前关闭、已完成发布均不放宽（保持原有拦截语义）。
                try:
                    from src.domains.runtime.pr_issue_auto_close import (
                        was_autoclosed_on_merge)
                    from src.domains.runtime.issues_center import (
                        issue_pending_release)
                    if (was_autoclosed_on_merge(repo_key, issue_number)
                            and issue_pending_release(repo_key, issue_number)):
                        _sre_release_handoff = True
                        log.info(
                            f"A2A #6141: allow sre release handoff for "
                            f"merge-autoclosed issue #{issue_number} "
                            f"(release pending, repo={repo_key})")
                except Exception as _sre_gate_e:  # noqa: BLE001 - 探测失败不放宽
                    log.warning(
                        f"A2A #6141: sre release gate probe failed for "
                        f"issue #{issue_number}: {_sre_gate_e}")
            # sre 的输入是「合入」本身，Issue 关闭不该拦发布棒：合入证据在、
            # 该单还没跑过 sre、非人工终态时定向放行。判据集中在
            # sre_merge_exempt；放行时把平台卡复位为 processing+sre，远端不动。
            _sre_exempt_handoff = False
            if (_block_code in ("issue_closed", "issue_closed_prematurely")
                    and agent_name == "sre" and not _sre_release_handoff):
                try:
                    from src.domains.runtime.sre_merge_exempt import (
                        allow_sre_after_close, resume_card_for_sre)
                    _exempt_ok, _exempt_why = await _aio_closed.to_thread(
                        allow_sre_after_close, repo_key, issue_number)
                    if _exempt_ok:
                        _sre_exempt_handoff = True
                        await _aio_closed.to_thread(
                            resume_card_for_sre, repo_key, issue_number)
                        log.info(
                            f"A2A sre exempt-after-close: allowed handoff "
                            f"issue=#{issue_number} repository={repository}")
                    else:
                        log.info(
                            f"A2A sre exempt-after-close not applied: "
                            f"issue=#{issue_number} repository={repository} "
                            f"reason={_exempt_why}")
                except Exception as _sre_ex:
                    log.warning(
                        f"A2A sre exempt-after-close check failed "
                        f"issue=#{issue_number}: {_sre_ex}")
            if (_block_code and not _cancelled_recoverable
                    and not _lifecycle_drift_force_recoverable
                    and not _allow_cancelled_handoff
                    and not _allow_closed_followup
                    and not _allow_pr_review
                    and not _sre_release_handoff
                    and not _sre_exempt_handoff):
                _platform_status = str(
                    _lifecycle.get("platform_status") or _task_status or "unknown")
                _vcs_state = str(
                    _lifecycle.get("vcs_state") or _issue_state or "unknown")
                _state_source = str(_lifecycle.get("state_source") or "")
                _stage = str(_lifecycle.get("stage") or "")
                _drift = bool(_lifecycle.get("drift"))
                _recoverable = bool(_lifecycle.get("recoverable"))
                # Issue #6181：终态结构化字段——平台终态类型 / GitCode 侧 state /
                # 一致性 / 恢复动作 / 忽略错误码，调用方仅凭错误体即可判定。
                _terminal_type = str(_lifecycle.get("terminal_type") or "")
                _gitcode_state = str(
                    _lifecycle.get("gitcode_state") or _vcs_state or "unknown")
                _consistent = bool(_lifecycle.get("consistent"))
                _recovery_action = str(
                    _lifecycle.get("recovery_action") or "none")
                _ignorable = bool(_lifecycle.get("ignorable"))
                _ignore_code = str(_lifecycle.get("ignore_code") or "")
                _block_detail = record_dispatch_block_skip(
                    repo_key, issue_number, agent_name, _block_code,
                    task_status=_task_status, issue_state=_issue_state,
                    source=_state_source, source_detail=_state_source_detail,
                    terminal_type=_terminal_type,
                    gitcode_state=_gitcode_state,
                    consistent=_consistent,
                    recoverable=_recoverable,
                    ignorable=_ignorable)
                _block_error_code = {
                    "task_cancelled": A2A_TASK_CANCELLED,
                    "task_failed": A2A_TASK_FAILED,
                    "issue_closed": A2A_ISSUE_CLOSED,
                    "issue_status_drift": A2A_ISSUE_STATUS_DRIFT,
                    # Issue #6102：误提前关闭同属 A2A_ISSUE_CLOSED，但 reason_code 可区分
                    "issue_closed_prematurely": A2A_ISSUE_CLOSED,
                }.get(_block_code, A2A_ISSUE_CLOSED)
                _state_note = (f"platform_status={_platform_status},"
                               f"vcs_state={_vcs_state},"
                               f"terminal_type={_terminal_type or 'unknown'},"
                               f"gitcode_state={_gitcode_state},"
                               f"consistent={_consistent},"
                               f"recoverable={_recoverable}")
                if _block_code == "issue_status_drift":
                    _block_reason = _a2a_skip_reason(
                        _block_code, issue_number=issue_number,
                        platform_status=_platform_status, vcs_state=_vcs_state)
                else:
                    _block_reason = _a2a_skip_reason(
                        _block_code, issue_number=issue_number)
                # Issue #6181：可读 reason 同步渲染终态结构化字段，CLI 直接展示即可判定。
                _block_reason = f"{_block_reason}（{_state_note}）"
                # Issue #5260：closed Issue 拒绝附带结构化可执行替代。
                _closed_alternatives = []
                if _block_code in ("issue_closed", "issue_closed_prematurely"):
                    _closed_alternatives = closed_issue_alternatives(
                        repository, issue_number, agent_name, pr_number)
                    _block_hint = (
                        "Issue 已因合并 PR 自动关闭，直接重试无效：请在 "
                        "payload.context 写明后续语义（如「复审」/followup）"
                        "或 force=true 放行，或先 reopen Issue，或改用 PR 级"
                        "交办入口（见 detail.alternatives 的具体命令）。")
                    # Issue #6521：复核角色自动放行的前提是关联 PR 仍可复核；PR
                    # 已合并/关闭或无法确认时给出 PR 维度归因，调用方不必再猜。
                    if _pr_review_state:
                        _block_hint = (
                            f"{_block_hint}（关联 PR 当前 state={_pr_review_state}，"
                            "仅 PR 处于 open 时复核交办会自动放行）")
                else:
                    _block_hint = _a2a_lifecycle_hint(_block_code)
                # Issue #6386：仅对「已合入 PR」的 issue_closed 回落 pending-review；
                # issue_closed_prematurely（PR 未合入即误关）保留原拒绝语义，不掩盖
                # 提前关闭，也不吞掉 reopen 指引。
                if (_block_code == A2A_ISSUE_CLOSED_REASON
                        and pr_number
                        and _a2a_issue_has_merged_pr(repo_key, issue_number)):
                    _pending_detail = record_pending_review_fallback(
                        repo_key, issue_number, agent_name, pr_number,
                        repository, _block_code)
                    log.info(
                        f"A2A #6386: closed issue fallback → "
                        f"{HANDOFF_RESULT_PENDING_REVIEW} "
                        f"issue=#{issue_number} repository={repository} "
                        f"agent={agent_name} pr={pr_number} code={_block_code} "
                        f"detail={_pending_detail}")
                    return _a2a_stamp_degraded(_a2a_closed_issue_pending_review(
                        _block_code, issue_number, agent_name, pr_number,
                        repository, _task_status, _issue_state,
                        _state_source, _source_seq), _a2a_degraded)
                if _ignorable and _ignore_code:
                    _block_hint = (
                        "该 Issue 已进入不可恢复终态，自动化调用方可读取 "
                        f"ignore_code={_ignore_code} 判定为「忽略」并跳过，无需重试；"
                        "如需继续请人工重新打开 Issue（reopen）后交办。")
                log.info(
                    f"A2A #5357: rejected — {_block_code} "
                    f"issue=#{issue_number} repository={repository} "
                    f"agent={agent_name} task_status={_task_status} "
                    f"issue_state={_issue_state} platform_status={_platform_status} "
                    f"vcs_state={_vcs_state} drift={_drift} "
                    f"recoverable={_recoverable} source={_state_source}")
                return _a2a_stamp_degraded(_a2a_skip_response(
                    _block_code, agent=agent_name, source_seq=_source_seq,
                    reason=_block_reason,
                    status="skipped", status_code=200, retryable=False,
                    queue=False, error_code=_block_error_code,
                    hint=_block_hint,
                    example=(
                        {"agent": agent_name or "qa", "force": True,
                         "payload": {
                             "repository": repository,
                             "issue_number": str(native_issue_number(issue_number)),
                             "pr_number": str(pr_number or ""),
                             "context": "后续复审：合并后仍需 QA 复审"}}
                        if _closed_alternatives else None),
                    task_status=_task_status, issue_state=_issue_state,
                    state_source=_state_source,
                    extra={"platform_status": _platform_status,
                           "vcs_state": _vcs_state,
                           "gitcode_state": _gitcode_state,
                           "terminal_type": _terminal_type,
                           "consistent": _consistent,
                           "recovery_action": _recovery_action,
                           "ignorable": _ignorable,
                           "ignore_code": _ignore_code,
                           "platform_stage": _stage,
                           "drift": _drift,
                           "recoverable": _recoverable},
                    detail={
                        "issue_number": native_issue_number(issue_number),
                        "repository": repository,
                        "task_status": _task_status,
                        "issue_state": _issue_state,
                        "platform_status": _platform_status,
                        "vcs_state": _vcs_state,
                        "gitcode_state": _gitcode_state,
                        "terminal_type": _terminal_type,
                        "consistent": _consistent,
                        "recovery_action": _recovery_action,
                        "ignorable": _ignorable,
                        "ignore_code": _ignore_code,
                        "platform_stage": _stage,
                        "drift": _drift,
                        "recoverable": _recoverable,
                        "issue_user_state": _issue_state,
                        "status": _task_status,
                        "state_source": _state_source,
                        "state_source_detail": _state_source_detail,
                        "audit": _block_detail,
                        **({"associated_pr_number": str(pr_number),
                            "associated_pr_state": _pr_review_state}
                           if _pr_review_state else {}),
                        **({"reopen_hint": (
                                "grape git-repo issues update --owner "
                                f"{str(repository).split('/', 1)[0] if '/' in str(repository) else '<owner>'} "
                                f"--repo {str(repository).split('/', 1)[1] if '/' in str(repository) else '<repo>'} "
                                f"--number {native_issue_number(issue_number)} "
                                "--json '{\"state\":\"open\"}'"),
                            "pr_level_handoff_hint": (
                                "改由 PR 级事件（PR 评论触发订阅链路）发起复审，"
                                "不受 Issue 关闭门禁约束"),
                            "alternatives": _closed_alternatives}
                           if _closed_alternatives else {}),
                    }), _a2a_degraded)

        if target_scene_id and issue_number:
            # Issue #2816 复审（判断项）：跨流水线派发的终态 guard 在 async 端点内
            # 用 executor 预判，避免 run_a2a_dispatch 在事件循环里同步读 VCS。
            import asyncio as _aio_cross
            _cross_guard = None
            if not _force:
                from src.api.a2a_terminal_guard import guard_terminal_dispatch
                _cross_guard = await _aio_cross.to_thread(
                    guard_terminal_dispatch, repo_key, issue_number,
                    target_node or "vod",
                    (payload if isinstance(payload, dict) else {}))
            # Issue #3758 R2：_cross_pipeline_handoff 内的 work_branch 校验会同步
            # fetch --prune / 远端 HTTP，必须放到线程池执行，避免阻塞事件循环。
            _redirect = await _aio_cross.to_thread(
                _cross_pipeline_handoff,
                repo_key, issue_number, target_scene_id, target_node or "vod",
                carried_context, target_assignee, engine_config, context, repository, account,
                source_seq=_source_seq, guard_state=_cross_guard,
                degraded=_a2a_degraded,
                workspace_strict=_ws_strict or "",
                queue_requested=bool(_queue),
                queue_explicit=_queue_explicit,
                issue_sync_anchor=_issue_sync_anchor,
                force=bool(_force),
            )
            if _redirect.get("ok"):
                # Issue #2327 评审 O7：ok=True 只表示「redirect 分支已处理」，不代表派发成功——
                # 成功与否看 response.status / handoff_result（失败时仍是 ok=True + 真实 seq 回显）。
                log.info(f"A2A #329: cross-pipeline handoff redirected to scene={target_scene_id} node={target_node or 'vod'}")
                return _a2a_stamp_degraded(_redirect["response"], _a2a_degraded)
            if _redirect.get("error"):
                _skip_code = _redirect["error"]
                log.info(
                    f"A2A #329: cross-pipeline handoff skipped: code={_skip_code} "
                    f"issue=#{issue_number} repository={repository} "
                    f"target_node={target_node or 'vod'} "
                    f"reason={_a2a_skip_reason(_skip_code)}")
                # Issue #729：拦截响应透传 original_event（含 task_ref/result_ref）
                # Issue #2555：统一补 ok=false + reason + detail（目标码只回传 target_node，
                # 不回传 scene id / 节点清单）。
                _skip_detail = {}
                _skip_error_code, _skip_missing = _CROSS_PIPELINE_SKIP_CONTRACT.get(
                    _skip_code, ("", []))
                if _skip_code in ("target_scene_not_found", "target_scene_missing_node"):
                    _skip_detail = {"target_node": target_node or "vod"}
                # A2A scene gate：仓外场景交办 → 409，并把本仓库可用场景清单回传，
                # 调用方据此直接改对（不再去历史事件抄 target_scene_id）。
                _avail_scenes: list = []
                if _skip_code == "target_scene_not_in_repo":
                    _avail_scenes = _redirect.get("available_scenes") or []
                    _skip_detail = {
                        "requested_scene_id": (_redirect.get("requested_scene_id")
                                               or target_scene_id),
                        "available_scenes": _avail_scenes,
                        "target_node": target_node or "vod",
                    }
                if _skip_code == "issue_sync_already_handed_off":
                    _skip_detail = {
                        "existing_seq": int(_redirect.get("existing_seq") or 0),
                        "issue_sync_key": _redirect.get("issue_sync_key", ""),
                        "pr_number": (_issue_sync_anchor or {}).get("pr_number", ""),
                        "issue_number": (_issue_sync_anchor or {}).get(
                            "issue_number", ""),
                        "target_node": target_node or "vod",
                    }
                # Full repo-scoped list, no text-side truncation: a shortened
                # message would read as "these are all the scenes you have".
                _avail_txt = "、".join(
                    f"{_s.get('name') or _s.get('id')}({_s.get('id')})"
                    for _s in _avail_scenes) or "本仓库当前无可用场景"
                _err_msg = _a2a_skip_reason(_skip_code, agent=target_node or "vod")
                _hint = ("请核对 payload.target_scene_id / payload.target_node 后重试；"
                         "可同时提供两个字段一次性完成跨流水线交办")
                if _skip_code == "target_scene_not_in_repo":
                    _err_msg = (f"目标场景 {target_scene_id!r} 未在仓库 {repository} 应用"
                                f"（交办只允许本仓库已应用的场景）；当前可用场景：{_avail_txt}。")
                    _hint = ("请先在场景中心把该场景应用到本仓库后重试，"
                             "或改用 available_scenes 中的场景；"
                             "禁止提交其它仓库/官方模板里的场景 ID")
                if _skip_code == "issue_sync_already_handed_off":
                    _hint = ("同一 PR→Issue 的生命周期交棒已完成，默认不重派；"
                             "确需重派请带 force=true，绑定时会刷新为最新事件")
                return _a2a_stamp_degraded(_a2a_skip_response(
                    _skip_code, agent=target_node or "vod", source_seq=_source_seq,
                    status="error" if _skip_code == "target_scene_not_in_repo" else "ok",
                    detail=_skip_detail,
                    # A14: only target_scene_not_in_repo is 409 (weekly-13
                    # baseline semantics); the not_found / missing_node
                    # cross-pipeline skips keep HTTP 200.
                    status_code=409 if _skip_code == "target_scene_not_in_repo" else 200,
                    original_event=_redirect.get("original_event"),
                    # Issue #4922：跨流水线跳过同样透出结构化错误码/缺失字段/样例，
                    # 调用方可直接修正 target_scene_id / target_node 后重试。
                    error_code=_skip_error_code,
                    error_message=_err_msg,
                    missing_fields=_skip_missing,
                    hint=_hint,
                    example=_CROSS_PIPELINE_HANDOFF_EXAMPLE,
                    repo_key=repo_key,
                    resolution_source=_a2a_resolution_source,
                    idempotency_key=_idem_key,
                    # Issue #6986：跨流水线条带与 mgmt 代理失败同一份端点提示
                    # （reason 已由顶层 skip 原因占用，这里只补端点与改道样例）。
                    extra={k: v for k, v in _build_handoff_endpoint_hint(
                        available_endpoint=_PIPELINE_HANDOFF_PATH).items()
                        if k != "reason"},
                ), _a2a_degraded)

        # Issue #2555：仓库归属校验（正向证据判定，置于取消判定之前）。
        _issue_vcs_verdict_cache = ""
        # 仅当「本仓无该单号 + 他仓存在该单号」同时成立才返回 repo_mismatch；
        # 命中即不再执行取消判定，避免目标仓同号取消单误报 task_cancelled。
        # QA 第 2 轮：归属还须本仓 VCS 复核——多仓同号是常态，新建单可能尚未同步进
        # grape DB（DB 无、VCS 有）；只有 VCS 也确认本仓 404 才可定性为仓库不匹配，
        # 否则沿用 #755 的 exists/unknown 放行口径，不误拒合法交办。
        if issue_number and repo_key:
            try:
                if not _issue_exists_in_db(repo_key, issue_number):
                    _other_repo_key = _issue_repo_mismatch(repo_key, issue_number)
                    _mismatch_verdict = (
                        _a2a_issue_vcs_check(repo_key, issue_number) if _other_repo_key else "")
                    if _mismatch_verdict:
                        # 供下方 #755 方案B 复用，避免同一请求重复外呼 VCS
                        _issue_vcs_verdict_cache = _mismatch_verdict
                    if _other_repo_key and _mismatch_verdict == "not_found":
                        _expected_repository = _repo_key_to_repository(_other_repo_key)
                        _rm_reason = _a2a_skip_reason(
                            "repo_mismatch", issue_number=issue_number,
                            expected_repository=_expected_repository,
                            actual_repository=repository)
                        log.info(
                            f"A2A #2555: repo mismatch — code=repo_mismatch "
                            f"issue=#{issue_number} "
                            f"expected={_expected_repository} actual={repository} "
                            f"agent={agent_name} reason={_rm_reason}")
                        return _a2a_stamp_degraded(_a2a_skip_response(
                            "repo_mismatch", agent=agent_name, source_seq=_source_seq,
                            reason=_rm_reason,
                            detail={
                                "issue_number": native_issue_number(issue_number),
                                "expected_repository": _expected_repository,
                                "actual_repository": repository,
                            }), _a2a_degraded)
            except Exception as _rm_e:
                log.warning(f"A2A #2555: repo mismatch check failed: {_rm_e}")

        # Issue #51: cancelled 任务的 A2A 信号一律拒绝（防止取消后流水线继续流转）
        # Issue #3865：issue 属 runtime 域，检查下沉到 _a2a_issue_cancelled（域读 +
        # 失败打 cancel_check_unavailable，不再静默 fail-open）。
        if issue_number and repo_key:
            if (_a2a_issue_cancelled(repo_key, issue_number, degraded=_a2a_degraded)
                    and not _lifecycle_drift_force_recoverable):
                # Issue #4933：Issue 虽被级联取消，但上游真实交付已落盘（report_missing
                # 已回填 / 结构化完成事件）时，允许下游 a2a 继续（自动恢复），不再一刀切
                # 返回 task_cancelled；用户主动取消且无交付证据则维持原拒绝语义。
                _recoverable = False
                try:
                    from src.domains.runtime.engine import cascade_resume as _cr
                    _recoverable = _cr.issue_cancelled_recoverable(repo_key, issue_number)
                    # Issue #5248：Issue 被级联取消，但**源节点工作已完成**
                    # （结构化产出 / 回填真实结论）→ 允许轻量交棒下游；
                    # 仅看 Issue 级上游交付会漏掉「本节点已完成、Issue 随后被补偿取消」。
                    if not _recoverable and _source_seq:
                        _recoverable = _cr.node_work_completed(_source_seq)
                except Exception as _cre:  # noqa: BLE001 - 探测失败按不可恢复处理
                    log.warning(f"A2A: cascade resume probe failed issue=#{issue_number}: {_cre}")
                if _recoverable:
                    log.info(
                        f"A2A: cancelled issue #{issue_number} has delivered upstream "
                        f"conclusion → auto-recover handoff to {agent_name} (Issue #4933)")
                elif _allow_cancelled_handoff:
                    # Issue #6047：force=true 已在生命周期门禁确认「VCS 仍 open」，
                    # 此处的历史 cancelled 门禁同样放行，避免二次拦截。
                    log.info(
                        f"A2A #6047: force=true bypass cancelled gate "
                        f"issue=#{issue_number} repository={repository} "
                        f"agent={agent_name} (VCS open)")
                else:
                    _cancel_reason = _a2a_skip_reason(
                        "task_cancelled", issue_number=issue_number)
                    log.info(
                        f"A2A: rejected — task cancelled, code=task_cancelled "
                        f"issue=#{issue_number} repository={repository} "
                        f"agent={agent_name} status=cancelled "
                        f"reason={_cancel_reason}")
                    return _a2a_stamp_degraded(_a2a_skip_response(
                        "task_cancelled", agent=agent_name, source_seq=_source_seq,
                        reason=_cancel_reason, retryable=False, queue=False,
                        error_code=A2A_TASK_CANCELLED,
                        hint=_a2a_lifecycle_hint("task_cancelled"),
                        task_status="cancelled", issue_state="",
                        state_source="platform_task",
                        detail={
                            "issue_number": native_issue_number(issue_number),
                            "repository": repository,
                            "task_status": "cancelled",
                            "issue_state": "",
                            "status": "cancelled",
                            "recoverable": False,
                            "state_source": "platform_task",
                        }), _a2a_degraded)
        seq = 0

        # 鉴权：用户级身份（JWT/API Key，校验托管仓库）或内部 bot/会话 token（_authorize_a2a）

        import asyncio as _aio  # Issue #3349：本端点内同步 VCS 调用统一经它卸载到线程

        # Issue #671：注册表未命中 → 平台可达性回退（鉴权之后执行，
        # 未认证调用方不触发外呼）。
        # Issue #4091：本分支是「未注册仓库」的唯一出路，且必须拿到**正向证据**
        # （探测 ok）才继续；任何否定结论（404 / 403 / 无 token / 网络异常 / 平台不支持）
        # 都落事件终态 failed + 结构化 400——原实现只回一句 message、事件表不留终态，
        # 调用方拿不到 404 与错误码，交办就此静默丢失。
        if _repo_unregistered:
            _fb_hint = None
            if user and is_jwt_or_api_key(user):
                _fb_hint = user
            elif _a2a_session_info:
                _fb_hint = {"user_id": _a2a_session_info.get("user_id") or 0,
                            "username": _a2a_session_info.get("username") or ""}
            _verdict = ""
            if _fb_hint is not None:
                # Issue #3349：可达性回退是同步 VCS 调用（get_repo_info），卸载到线程，
                # 避免 async 端点在上游变慢时独占事件循环。
                _verdict = await _aio.to_thread(_a2a_repo_fallback_check, repo_key, _fb_hint)
            if _verdict == "ok":
                # 放行 + 幂等补录（自愈注册缺口，重复调用不产生重复行）
                _a2a_register_repo(repo_key)
                # 补录成功 = 已注册，后续出站硬校验按注册表证据处理
                _repo_unregistered = False
            else:
                # 无凭据（_verdict 为空）→ 不外呼，直接判不可达（A2A_TARGET_NOT_MANAGED）；
                # 有凭据的探测结论按 _A2A_REPO_VERDICT_CODES 映射。读口故障优先回显自己的码。
                _err_code = (_repo_registry_error
                             or _A2A_REPO_VERDICT_CODES.get(_verdict)
                             or A2A_TARGET_NOT_MANAGED)
                raise _a2a_target_failure(
                    repo_key=repo_key, repository=repository,
                    issue_number=issue_number, agent_name=agent_name, account=account,
                    error_code=_err_code,
                    resolution_source=_a2a_resolution_source,
                    attempted_keys=_a2a_resolution.attempted_keys,
                    context=context if isinstance(context, str) else "",
                    idempotency_key=_idem_key, fingerprint=_fingerprint)

        # ── Issue #4091：出站前 owner/repo 硬校验（单点，派发链路之前）──
        # 校验项：非空可拆两段 / 无空白 / owner 不含 @ / owner 不是 bot 或账号名形态。
        # 命中即终止并落事件终态：账号名不是仓库属主维度，一旦出站就是
        # grape_dev_bot/grape-skills 那条 404 事故路径（Spec「出站前 owner/repo 硬校验」）。
        from src.domains.runtime.a2a_repo_scope import outbound_target_error as _outbound_err
        # 审查 R2：provider 白名单在此**显式跳过**（原先的 ``not _repo_unregistered``
        # 恒为 True，是一条判据失效的死分支，注释还与行为不符）。本端点到达此处时，
        # 仓库必已由注册表背书：上方 ``_repo_unregistered`` 分支要么落终态拒绝，要么拿到
        # 可达性 ok 并 ``_a2a_register_repo()`` 补录。注册表/探测证据强于运行时平台卡
        # 枚举（缺 ``configs/platforms`` 的老 worker 枚举出空集，会误拒已注册的
        # gitee/github 仓）。「平台不支持该 provider」由探测结论
        # ``unsupported`` → ``A2A_TARGET_INVALID_PROVIDER``（_A2A_REPO_VERDICT_CODES）给出。
        # Issue #5466：账号名启发式同样跳过——已注册/补录完成即注册表证据，允许
        # ``managed_repos.bot_username == owner`` 的自反部署形态正常派发；该启发式
        # 仅保留给未注册/derived 键（未注册分支已在上面落终态或补录）。
        _target_err = _outbound_err(repo_key, skip_provider_check=True,
                                    skip_account_check=True)
        if _target_err:
            raise _a2a_target_failure(
                repo_key=repo_key, repository=repository,
                issue_number=issue_number, agent_name=agent_name, account=account,
                error_code=_target_err,
                resolution_source=_a2a_resolution_source,
                attempted_keys=_a2a_resolution.attempted_keys,
                context=context if isinstance(context, str) else "",
                idempotency_key=_idem_key, fingerprint=_fingerprint)

        # ── Issue #755 方案B：issue_number 目标仓存在性校验（鉴权后，未认证不外呼）──
        # 跨仓 A2A 沿用源仓单号（目标仓 VCS 404）会污染异步链路：入口同步 400 拒绝
        # 并提示转交建单状态（与 a2a-input-validation-fix 同口径，错误不流入异步派发）。
        # DB 快查命中（平台已知 Issue）→ 放行不外呼；VCS 明确 404 → 400；
        # 网络/无 token（unknown）→ 放行，不误杀正常链路。
        if issue_number and not _issue_exists_in_db(repo_key, issue_number):
            # Issue #3349：存在性校验同样是同步 VCS 调用（get_issue），卸载到线程。
            _issue_verdict = _issue_vcs_verdict_cache or await _aio.to_thread(
                _a2a_issue_vcs_check, repo_key, issue_number)
            if _issue_verdict == "not_found":
                log.info(f"A2A #755: rejected — issue #{issue_number} not found in target repo {repo_key}")
                raise _a2a_http_error(
                    400, reason_code="issue_not_found", retryable=False,
                    detail={"issue_number": str(issue_number), "repo_key": repo_key},
                    message=(f"issue_number '{issue_number}' not found in repository "
                             f"'{repository}' (repo_key={repo_key}): "
                             f"跨仓转交请先在目标仓完成建单，再用真实落地单号发起 A2A"))

        # Issue #4909：同 payload fingerprint 幂等预检（鉴权后，避免未认证探测）。
        # 与 #1770 时间窗/活跃门禁互补：时间窗只看 issue+scene+agent，本检把
        # payload 纳入键，同一 payload 重复事件直接幂等返回已有事件，不建第二个 task。
        _fp_dup = None
        if issue_number and not _force and not _idem_key:
            # 仅对「已完成」命中提前幂等返回；活跃态仍交给 #1667/#1770 既有
            # duplicate_a2a / active_dispatch / 排队三态处理（保持对外 reason 契约）。
            # Issue #7007：锚交办命中时由长期锚台账先裁决 issue_sync_already_handed_off；
            # 锚台账降级则回到 payload 指纹门禁兜底。force 时跳过指纹判重。
            # Issue #2741：显式 idempotency_key 优先——走下方幂等命中分支返回
            # `idempotent:true` 原事件，不被 payload 指纹去重抢先判成 duplicate_key。
            _fp_dup = find_fingerprint_duplicate(
                repo_key, issue_number, agent_name, _dispatch_fp,
                exclude_seq=_a2a_ref_seq, statuses=("completed",))
            if _fp_dup and not _queue and not _issue_sync_anchor:
                return _a2a_stamp_degraded(_a2a_guard_skip_response(
                    repo_key, issue_number, agent_name, "",
                    "duplicate_key", _fp_dup), _a2a_degraded)

        # Issue #5034：QA verdict/PR head 对齐门禁（鉴权与目标仓校验之后、
        # 幂等命中之前）。qa 派发落被审 head sha 供后续比对；coding 派发读取最新
        # 一轮 verdict + 实时 PR head，命中「pass 且 head 一致」阻断，fail 同轮幂等。
        # Issue #5379：QA 复审被下游 coding 占用且显式 queue=true 时，延后到
        # 场景/技能解析完成后统一入队（阻塞前序=全部活跃 coding seq）。
        # Issue #6749：coding 即使 pr 缺失/"0"/"" 也进入守卫，由守卫统一归一并
        # 以 skipped=no_pr 留痕；issue 级派发因此不再触碰 PR 对齐门禁。
        _qa_review_delay_blockers = []
        if agent_name == "coding" or (pr_number and agent_name == "qa"):
            from src.domains.runtime.engine.qa_verdict_dispatch_guard import (
                evaluate_coding_dispatch, persist_review_head,
            )
            if agent_name == "qa":
                # Issue #5132：同 (PR, head_sha) 已完成复审 / 下游 coding 仍在
                # running/queued → 幂等跳过或延迟；force=true 显式复审可放行。
                from src.domains.runtime.engine.qa_review_dispatch_guard import (
                    evaluate_qa_review_dispatch,
                )
                _qa_review_gate = await _aio.to_thread(
                    evaluate_qa_review_dispatch, repo_key, pr_number,
                    issue_number, _a2a_ref_seq, _force, _idem_key, payload)
                _qa_review_action = str(_qa_review_gate.get("action") or "")
                if _qa_review_action == "dedupe" or (
                        _qa_review_action == "delay" and not _queue):
                    return _a2a_stamp_degraded(_a2a_qa_review_skip_response(
                        repo_key, issue_number, agent_name,
                        _qa_review_gate, pr_number,
                        repository=repository), _a2a_degraded)
                if _qa_review_action == "delay":
                    # queue=true：落 queued 事件，等全部阻塞 coding 终态后补派。
                    _qa_review_delay_blockers = sorted({
                        int(s) for s in (
                            _qa_review_gate.get("blocking_seqs")
                            or [_qa_review_gate.get("downstream_seq") or 0])
                        if int(s or 0) > 0})
                # 门禁已解析到实时 head，直接回填，避免 persist_review_head 再外呼一次。
                _gate_head = str(_qa_review_gate.get("head_sha") or "").strip()
                if _gate_head and isinstance(payload, dict) and not any(
                        str(payload.get(_k) or "").strip()
                        for _k in ("_review_head_sha", "review_head_sha")):
                    payload["_review_head_sha"] = _gate_head
                payload = await _aio.to_thread(
                    persist_review_head, repo_key, pr_number, payload)
            else:
                _qa_dispatch_gate = await _aio.to_thread(
                    evaluate_coding_dispatch, repo_key, pr_number, payload)
                # Issue #5270：force=true 越过 coding 派发去重门禁时，除通用
                # a2a_force_handoff 外再落一条本门禁专属审计（verdict/head 证据），
                # 让「是谁用 force 越过了 qa_verdict 去重」可追溯。审计失败不改派发。
                if _force and _qa_dispatch_gate.get("action") in ("block", "dedupe"):
                    try:
                        from src.domains.mgmt.public import log_audit as _qv_audit_fn
                        _qv_audit_fn(
                            "a2a_qa_verdict_force_bypass",
                            user_id=(user or {}).get("id", 0),
                            operator_id=(user or {}).get("id", 0),
                            detail={"repo_key": repo_key,
                                    "agent": agent_name,
                                    "issue_number": issue_number_early,
                                    "pr_number": str(pr_number or ""),
                                    "action": _qa_dispatch_gate.get("action") or "",
                                    "reason": _qa_dispatch_gate.get("reason") or "",
                                    "verdict": _qa_dispatch_gate.get("verdict") or "",
                                    "verdict_seq": int(
                                        _qa_dispatch_gate.get("verdict_seq") or 0),
                                    "verdict_head_sha": _qa_dispatch_gate.get(
                                        "verdict_head_sha") or "",
                                    "live_head_sha": _qa_dispatch_gate.get(
                                        "live_head_sha") or ""},
                        )
                        log.warning(
                            f"A2A #5270: force=true bypassed qa_verdict gate "
                            f"repo={repo_key} pr=#{pr_number} "
                            f"reason={_qa_dispatch_gate.get('reason') or '-'}")
                    except Exception as _qv_audit_e:  # noqa: BLE001 - 审计失败不阻断派发
                        log.warning(f"A2A #5270: qa verdict force audit failed: {_qv_audit_e}")
                _qa_gate_markers = _qa_verdict_dispatch_markers(_qa_dispatch_gate)
                _fresh_ctx = str(_qa_dispatch_gate.get("fresh_context") or "").strip()
                if _fresh_ctx and _fresh_ctx != str(context or "").strip():
                    context = _fresh_ctx
                    if isinstance(payload, dict):
                        payload["context"] = context
                    _a2a_ctx_key = _a2a_context_key(_idem_key, context)

        # Issue #544 审查修正①：幂等命中查询在鉴权之后——未认证调用方不得
        # 凭已有幂等键探测/获取事件信息（seq/status/issue_id）。
        if _idem_key:
            from src.api.event_store import find_event_by_idempotency_key
            _existing = find_event_by_idempotency_key(repo_key, _idem_key)
            if _existing:
                # Issue #2741：沿重派链取最新一次尝试（旧事件已 superseded 时）。
                _existing = _a2a_resolve_replay_successor(repo_key, _existing)
                _existing_status = str(_existing.get("status") or "")
                _existing_seq = int(_existing.get("seq") or 0)
                if _existing_status in _A2A_REPLAYABLE_STATUSES:
                    # Issue #2741：failed/cancelled/superseded 不再永久占用幂等键。
                    # 派生新键（唯一索引不变）并重派；queue=true 走排队重派。
                    _req_idem_key = _idem_key
                    _idem_key = _force_round_idempotency_key(
                        repo_key, _req_idem_key, _existing_seq)
                    if _force:
                        _replay_supersede_seq = _existing_seq
                        log.info(f"A2A #2741: force=true replay terminal hit "
                                 f"key={_req_idem_key} seq={_existing_seq} "
                                 f"status={_existing_status} → replay key={_idem_key}")
                    elif _queue:
                        _queue_replay_old_seq = _existing_seq
                        log.info(f"A2A #2741: queue=true replay terminal hit "
                                 f"key={_req_idem_key} seq={_existing_seq} "
                                 f"status={_existing_status} → queued replay key={_idem_key}")
                    else:
                        _replay_supersede_seq = _existing_seq
                        log.info(f"A2A #2741: default replay terminal hit "
                                 f"key={_req_idem_key} seq={_existing_seq} "
                                 f"status={_existing_status} → replay key={_idem_key}")
                elif _force and _existing_status in _A2A_TERMINAL_STATUSES:
                    # Issue #2248：force=true 且命中 completed/timeout 终态旧事件 → 允许重派。
                    # 新事件用轮次派生键落库，保持 (repo_key, idempotency_key) 唯一性。
                    _req_idem_key = _idem_key
                    _idem_key = _force_round_idempotency_key(
                        repo_key, _req_idem_key, _existing_seq)
                    log.info(f"A2A #2248: force=true bypass idempotency terminal hit "
                             f"key={_req_idem_key} seq={_existing_seq} "
                             f"status={_existing_status} → round key={_idem_key}")
                else:
                    from src.api.event_store import next_replay_idempotency_key
                    _suggested = ""
                    if _existing_status in _A2A_REPLAYABLE_STATUSES or _existing_status in _A2A_TERMINAL_STATUSES:
                        _suggested = next_replay_idempotency_key(
                            repo_key, _idem_key, _existing_seq)
                    log.info(f"A2A: idempotent hit key={_idem_key} seq={_existing_seq} "
                             f"status={_existing_status}, return existing event")
                    return _a2a_stamp_degraded(_a2a_idempotent_hit_response(
                        _existing, agent_name=agent_name, source_seq=_source_seq,
                        suggested_idempotency_key=_suggested),
                        _a2a_degraded)

        # PR 订阅模式拦截：PR 订阅触发的 QA 不允许 A2A（只做审查，不流转流水线）
        # 通过 session token 反查调用方 agent_tasks.issue_id：
        #   PR订阅QA 的 issue_id 以 "#pr_" 开头（伪 ID），流水线 QA 的 issue_id 是真实 Issue 号
        #   session token 通道（agent CLI 调用）可反查；bot token 通道（服务端 resume/redispatch）无身份，放行
        if _a2a_session_info and _a2a_session_info.get("session_key"):
            try:
                from src.kernel.session_manager import db_lock as _prsub_lock
                _caller_task_id = _a2a_session_info["session_key"]
                with _prsub_lock:
                    _prsub_c = _runtime_db().cursor()
                    _prsub_c.execute("SELECT issue_id FROM agent_tasks WHERE id=?", (_caller_task_id,))
                    _prsub_row = _prsub_c.fetchone()
                if _prsub_row and _prsub_row[0] and _prsub_row[0].startswith("#pr_"):
                    log.info(
                        f"A2A: rejected — PR subscription QA (task={_caller_task_id}, "
                        f"issue={_prsub_row[0]}), A2A disabled "
                        f"code=pr_subscription_a2a_disabled issue=#{issue_number} "
                        f"repository={repository} "
                        f"reason={_a2a_skip_reason('pr_subscription_a2a_disabled')}")
                    return _a2a_stamp_degraded(_a2a_skip_response(
                        "pr_subscription_a2a_disabled", agent=agent_name,
                        source_seq=_source_seq,
                        detail={"issue_number": native_issue_number(issue_number)} if issue_number else {}),
                        _a2a_degraded)
            except Exception as _prsub_e:
                log.warning(f"A2A: PR subscription check failed: {_prsub_e}")

        # Agent 启用检查（仓库级 enable，见 agent-enable-toggle-design.md）
        from src.api.session_store import is_agent_enabled
        if not is_agent_enabled(repo_key, agent_name):
            log.warning(f"A2A: agent '{agent_name}' disabled for repo={repo_key}, rejected")
            return _a2a_stamp_degraded(_a2a_skip_response(
                "agent_disabled", agent=agent_name, source_seq=_source_seq,
                status="skipped", status_code=403,
                reason=f"agent {agent_name} disabled",
                reason_code="agent_disabled", retryable=False, queue=False,
                details={"agent": agent_name}),
                _a2a_degraded)

        # 场景节点校验：目标 agent 不在当前场景的 pipeline nodes 里 → 拦截（不创建事件）
        # 防止 agent skill 硬编码 A2A 目标（如 coding→qa）与自定义场景 pipeline 冲突
        # （项目场景 nodes=单一事实源；空 nodes → 任何 agent 都不在场景 → 拦截；见 a2a-scene-node-check-fix-design.md）
        if issue_number:
            _scene_ck = _scene_node_check(repo_key, issue_number, agent_name)
            if not _scene_ck.get("in_scene"):
                # Issue #3582: 409 结构化——conflict_reason（not_in_scene /
                # node_disabled / skill_unresolvable）+ valid_targets（当前
                # 有效目标清单，与 scenes detail 同一解析函数产出），调用方
                # 可据此修正目标后重试；沿用 #2555 单点收口的 skip 响应。
                # QA 复审回归：`skipped` 保持稳定枚举 not_in_scene（旧消费方与
                # help 文档均按此字面判定），粒度归因放 conflict_reason；
                # 409 契约字段（ok/reason/detail/agent/handoff_result/source_seq）齐全。
                _reason = _scene_ck.get("conflict_reason") or REASON_NOT_IN_SCENE
                _valid = list(_scene_ck.get("valid_targets") or [])
                _scene_node_ids = [_node_id(n) for n in (_scene_ck.get("nodes") or [])]
                _nis_reason = _a2a_skip_reason("not_in_scene", agent=agent_name)
                _nis_message = (f"agent '{agent_name}' is not accepted by the current "
                                f"scene pipeline (scene={_scene_ck.get('scene_id')}, "
                                f"nodes={_scene_node_ids}, conflict_reason={_reason}, "
                                f"valid_targets={_valid})")
                log.info(f"A2A: agent '{agent_name}' not in scene '{_scene_ck.get('scene_id')}' for issue=#{issue_number}, skipped code=not_in_scene reason={_nis_reason} conflict_reason={_reason} valid_targets={_valid} (nodes={_scene_node_ids})")
                return _a2a_stamp_degraded(_a2a_skip_response(
                    "not_in_scene", agent=agent_name, source_seq=_source_seq,
                    status="skipped", status_code=409,
                    reason=_nis_reason, message=_nis_message,
                    detail={"agent": agent_name, "conflict_reason": _reason},
                    # Issue #4091：409 带结构化错误码 + 原幂等键 + 解析来源，
                    # 调用方据此判定「场景不匹配」而非「仓库键错了」，不改键重派。
                    error_code=A2A_AGENT_NOT_IN_SCENE,
                    repo_key=repo_key,
                    resolution_source=_a2a_resolution_source,
                    idempotency_key=_idem_key,
                    # Issue #4922：409 必须能直接读懂「缺什么、下一步怎么改」。
                    error_message=_nis_reason,
                    missing_fields=(
                        ["target_scene_id", "target_node"]
                        if _reason == REASON_NOT_IN_SCENE else []),
                    hint=("若目标 Agent 属于其它流水线，请改用 cross-pipeline 交办："
                          "在 payload 同时提供 target_scene_id 与 target_node，或调用 "
                          "POST /api/pipeline/handoff"),
                    example=_CROSS_PIPELINE_HANDOFF_EXAMPLE,
                    # Issue #4811：409 子原因枚举（未挂 scene / 节点禁用 / 技能不可解析）
                    # + 不可直接重试（须先修正目标）+ 不可排队（queue=false）。
                    # 走同一映射表，保证 409 分支与文档/契约一致（不产出裸
                    # not_in_scene，而是稳定的 agent_not_in_scene）。
                    reason_code=_A2A_SKIP_REASON_CODES.get(_reason, _reason),
                    retryable=False,
                    queue=False,
                    details={"conflict_reason": _reason,
                             "valid_targets": _valid,
                             "agent": agent_name},
                    extra={
                        "scene": _scene_ck.get("scene_id"),
                        "conflict_reason": _reason,
                        "valid_targets": _valid,
                    }), _a2a_degraded)

        # Issue #2792（#2747 子单4，Spec 案 2）：前向跳步披露——零语义变更。
        # A2A 层仍「不干预」（agent 有权交办到任意目标含回滚），只把被越过的节点
        # 算成 skipped_nodes 落进事件 payload 并提醒用户。口径见 a2a_skip_nodes：
        # 回滚/相邻顺推/阶段不可解析/场景声明内 skip 全返回空 = 既有语义零变化。
        _skipped_nodes: list = []
        _legal_skip: bool = False
        _skip_current_stage: str = ""
        if issue_number:
            _skip_current_stage = _resolve_a2a_current_stage(repo_key, issue_number)
            # Issue #6455：按节点本轮终态复核——已完成/存在 running 产物的节点
            # 不列入 skipped，避免把刚完成（如 12 秒内完成）的节点误报为「本轮未执行」。
            _skip_terminal_nodes = _collect_node_terminal_states(
                repo_key, issue_number) or set()
            _skipped_nodes = _compute_skipped_nodes(
                _scene_ck.get("nodes") or [],
                _skip_current_stage,
                agent_name,
                terminal_nodes=_skip_terminal_nodes)
        # Issue #5183：合法跳步白名单——部署/发布类前向跳步（典型 issue→sre
        # 且 Issue 命中 deploy 标签/标题）仍照常落 `skipped_nodes` 事件链，但不再
        # 发用户可见提醒评论。deploy 证据是必要条件，单独 issue→sre 组合不豁免。
        if _skipped_nodes:
            _skip_labels: list = []
            _skip_target_is_deploy = (
                str(agent_name or "").strip() in _DEPLOY_TARGET_AGENTS)
            if _skip_target_is_deploy:
                # 仅目标为部署落点时才读标签（复用巡检路径的同一实现）。
                try:
                    from src.api.watchdog_redispatch_guard import load_issue_labels
                    _skip_labels = load_issue_labels(repo_key, issue_number) or []
                except Exception as e:
                    log.warning(f"A2A #5183: read issue labels failed "
                                f"issue=#{issue_number}: {e}")
                    _skip_labels = []
            _skip_title = ""
            if _skip_target_is_deploy and not _is_deploy_class(_skip_labels):
                # 标签未命中时才读标题兜底（零 API、读本地事件，按需触发）。
                try:
                    from src.api.issues_center import _get_issue_title
                    _skip_title = _get_issue_title(
                        repo_key, native_issue_number(issue_number)) or ""
                except Exception:
                    _skip_title = ""
            _legal_skip = _is_legal_forward_skip(
                _scene_ck.get("nodes") or [], _skip_current_stage, agent_name,
                labels=_skip_labels, issue_title=_skip_title)
            if _legal_skip:
                log.info(f"A2A #5183: legal forward skip (issue=#{issue_number} "
                         f"agent={agent_name} skipped={_skipped_nodes}) — "
                         f"annotated in payload, user notice suppressed")
        # 案 1 开关位（默认关闭）：打开后前向越站直接 422 拒绝、不建事件、不发提醒。
        # 本单不改案 1 门（Spec 明言案 1 不实现），合法跳步白名单只作用于提醒路径。
        # 回滚方向 `_skipped_nodes` 恒为空，故不受本开关影响（Spec：回滚不受限）。
        if _skipped_nodes and _REJECT_FORWARD_SKIP:
            log.info(f"A2A #2792: forward skip rejected (issue=#{issue_number} "
                     f"agent={agent_name} skipped={_skipped_nodes})")
            return _a2a_stamp_degraded(_a2a_skip_response(
                "forward_skip_rejected", agent=agent_name, source_seq=_source_seq,
                status="skipped", status_code=422,
                reason=(f"forward skip rejected (skipped_nodes={_skipped_nodes}): "
                        "A2A 前向越站被拒绝（案 1 已启用），请按场景节点顺序交办；"
                        "回滚/重派方向不受限制"),
                reason_code="forward_skip_rejected", retryable=False, queue=False,
                details={"skipped_nodes": _skipped_nodes},
                extra={"skipped_nodes": _skipped_nodes}), _a2a_degraded)

        # 启动后台执行目标 Agent（由 _execute_agent 判定产出后存储事件）
    except HTTPException:
        raise
    except _SkillBindingError as _sbe:
        # Issue #6820 A：错档在入队前拒绝，返回可重试结构化信封，不写普通 failed。
        log.warning(f"A2A: skill dispatch binding mismatch rejected: {_sbe}")
        return _a2a_stamp_degraded(_a2a_skip_binding_mismatch(
            _sbe, agent=agent_name, source_seq=_source_seq), _a2a_degraded)
    except Exception as _a2a_e:
        # Issue #544 L3：应用层处理失败 → 事件表留可查的失败记录（含请求指纹），
        # 供核对接口/技能超时后自动核对使用；响应 500 带指纹。
        # Issue #4887：未捕获异常统一包装为可归因 failure_info（模块名/端口名/堆栈首帧），
        # 不再只留一句「a2a processing failed」。
        from src.domains.runtime.agents.failure_info import failure_info_from_exception
        _a2a_fi = failure_info_from_exception(_a2a_e, phase="dispatch")
        log.error(f"A2A: processing failed before event creation: {_a2a_e} "
                  f"module={_a2a_fi.get('module', '-')} port={_a2a_fi.get('port', '-')} "
                  f"at={_a2a_fi.get('first_frame', '-')}")
        try:
            from src.api.event_store import append_event as _append_trace
            _append_trace(
                repo_key=repo_key, event_type="a2a_event",
                title=f"A2A 交接失败留痕: {agent_name}",
                issue_id=f"#{issue_number}" if issue_number else "#0",
                source="a2a", agent_type=agent_name, actor=account,
                summary=f"A2A failed before event creation: {str(_a2a_e)[:150]}",
                payload={"a2a_trace": True, "fingerprint": _fingerprint,
                         "idempotency_key": _idem_key, "repository": repository,
                         "account": account, "issue_number": issue_number,
                         "pr_number": pr_number, "context": context[:500],
                         "error": str(_a2a_e)[:300], "failure_info": _a2a_fi},
                status="failed",
                result=f"A2A 请求处理异常（未派发）：{str(_a2a_e)[:200]}")
        except Exception as _te:
            log.warning(f"A2A: trace write failed: {_te}")
        return _a2a_stamp_degraded(_a2a_skip_response(
            "processing_failed", agent=agent_name, source_seq=_source_seq,
            status="failed", status_code=500,
            reason=f"a2a processing failed: {str(_a2a_e)[:150]}",
            # Issue #4811：500 也走统一失败信封，不再只给请求体摘要；保留
            # fingerprint 供按事件表留痕回查（不是请求体替换）。
            reason_code="processing_failed", retryable=True, queue=False,
            details={"fingerprint": _fingerprint},
            handoff_result=HANDOFF_RESULT_FAILED,
            # Issue #4887：保留 failure_info 供事件表回查定位模块/端口/首帧。
            extra={"fingerprint": _fingerprint,
                   "failure_info": _a2a_fi},
            hint="retry with the same idempotency_key, or verify via "
                 "GET /api/a2a/status"), _a2a_degraded)
    _startup_error = None
    try:
        from src.domains.runtime.engine.direct_executor import _execute_agent
        from src.kernel.session_manager import db, db_lock
        backend = ""
        # payload.runtime_id 优先（接管场景：指定路由到本机 worker）
        runtime_id = int(payload.get("runtime_id", 0) or 0)
        skill_name = ""
        skill_id = 0
        skill_path = ""
        _skill_source = ""
        _skill_origin = ""
        repo_name = repository.split("/", 1)[-1] if "/" in repository else repository
        # Issue #6233：A2A context 显式点名目标技能 / 随单显式 skill 优先于场景节点绑定。
        try:
            from src.domains.runtime.engine.a2a_skill_selection import apply_target_skill
            (skill_name, skill_id, skill_path,
             _skill_origin) = apply_target_skill(
                payload, context, repo_key, skill_name, skill_id, skill_path,
                _skill_origin)
            if _skill_origin:
                log.info(f"A2A: target skill selected ({_skill_origin}) "
                         f"{agent_name}={skill_name} sid={skill_id}")
        except Exception as _ts_e:
            # Issue #6820 A：显式/点名技能 name/id 错档必须冒泡到端点拒绝，不能
            # 被这里吞掉后再走节点绑定/错包入队。
            if isinstance(_ts_e, _SkillBindingError):
                raise
            log.warning(f"A2A: target skill selection failed: {_ts_e}")
        try:
            runtime_id, backend, skill_name, skill_id, skill_path = _a2a_session_route(
                _runtime_db, repo_key, agent_name, runtime_id,
                _skill_origin, skill_name, skill_id, skill_path)
        except Exception:
            pass

        # Issue 级场景优先：scene 非 default 时，用 issue scene 的 skill 覆盖 session 的 skill
        # 防止场景中心切换场景后污染已选定场景的 issue
        _a2a_issue_scene = ""
        if issue_number:
            try:
                from src.api.session_store import get_issue_scene
                from src.domains.runtime.pipeline.event_pipeline import is_plugin_mode, resolve_skill_from_pipeline
                _a2a_issue_scene, _a2a_issue_uid = get_issue_scene(repo_key, f"#{issue_number}")
                _a2a_issue_scene = _a2a_issue_scene or "default"
                if is_plugin_mode() and _a2a_issue_scene and not _skill_origin:
                    # 2026-10-10：去掉 != "default" —— 与 event_pipeline 主路径口径一致，
                    # default 场景 skill 改动在 a2a 路径同样生效
                    # Issue #6233：仅在未点名目标技能时按场景节点绑定兜底。
                    _pipe_skill = resolve_skill_from_pipeline(repo_key, agent_name, scene_id=_a2a_issue_scene, user_id=_a2a_issue_uid)
                    if _pipe_skill:
                        skill_name = _pipe_skill
                        _skill_origin = "bound"
                        # Issue #657/#1758: 统一 scope 判官，显式 skill_id 同样校验；
                        # 不匹配 → skill_resolve_failed 事件 + 400 结构化字段。
                        from src.domains.runtime.pipeline.event_pipeline import (
                            _fail_skill_resolve_event, resolve_scene_node_skill_id)
                        from src.api.scene_skill_scope import evaluate as _eval_scope
                        _node_sid = 0
                        try:
                            _node_sid = resolve_scene_node_skill_id(
                                repo_key, agent_name, scene_id=_a2a_issue_scene,
                                user_id=_a2a_issue_uid)
                        except Exception:
                            _node_sid = 0
                        _ev = _eval_scope(
                            {"skill": _pipe_skill, "skill_id": _node_sid,
                             "tag": agent_name, "id": agent_name},
                            repo_key, "repo",
                            scene_id=_a2a_issue_scene,
                            operator_id=_a2a_issue_uid or "")
                        if not _ev["ok"]:
                            from src.api.scene_skill_scope import (
                                should_degrade_skill_scope_mismatch)
                            if should_degrade_skill_scope_mismatch(_ev):
                                # Issue #6499：scope 不匹配按配置降级为一次性告警后放行。
                                from src.domains.runtime.pipeline.event_pipeline import (
                                    _alert_skill_scope_mismatch_once)
                                _alert_skill_scope_mismatch_once(
                                    repo_key, _pipe_skill, _a2a_issue_scene,
                                    agent_name, _ev)
                            else:
                                _reason = _ev["reason"]
                                _fr = _fail_skill_resolve_event(
                                    repo_key, _pipe_skill, _a2a_issue_scene, agent_name,
                                    _reason,
                                    issue_id=f"#{issue_number}" if issue_number else "",
                                    scope_info=_ev)
                                # Issue #6249：400 回执透出根因 + 至少一条可执行修复路径。
                                _fr_paths = list(_fr.get("repair_paths") or [])
                                _fr_msg = _reason
                                if _fr_paths:
                                    _fr_msg = f"{_reason}；修复路径：{_fr_paths[0]}"
                                return _a2a_stamp_degraded(JSONResponse(
                                    status_code=400,
                                    content={"code": 400, "status": "failed",
                                             "seq": _fr.get("seq", 0),
                                             "agent": agent_name,
                                             "skill": _pipe_skill,
                                             "skill_resolve_failed": True,
                                             "root_cause": _fr.get("root_cause") or "",
                                             "repair_paths": _fr_paths,
                                             "skill_scope": _ev.get("actual_scope") or "",
                                             "scene_scope": _ev.get("expected_scope") or "repo",
                                             "rebind_candidates": list(_ev.get("rebind_candidates") or []),
                                             "handoff_result": HANDOFF_RESULT_FAILED,
                                             "source_seq": _source_seq,
                                             "message": _fr_msg}), _a2a_degraded)
                        from src.domains.mgmt.public import resolve_skill_dispatch
                        # Issue #6499：owner 授权（随单 user id）且平台已降级放行时，
                        # 名字解析可命中 user 档技能；默认仍只认 repo→official。
                        from src.api.scene_skill_scope import scope_mismatch_policy
                        _allow_user = bool(_a2a_issue_uid) and (
                            scope_mismatch_policy() in ("warn", "allow"))
                        _res = resolve_skill_dispatch(
                            _pipe_skill, _node_sid, repo_key=repo_key,
                            user_id=_a2a_issue_uid, scene_id=_a2a_issue_scene,
                            node_tag=agent_name, agent_type=agent_name,
                            allow_user=_allow_user)
                        skill_id = _res["skill_id"]
                        skill_name = _res.get("skill_name") or _pipe_skill
                        skill_path = _res.get("skill_path") or _pipe_skill
                        # Issue #3789：降级来源可观测（skill_id 权威 / name_degraded）
                        _skill_source = _res.get("skill_source") or ""
                        log.info(f"A2A: issue scene skill override: {agent_name}={skill_name} sid={skill_id} (scene={_a2a_issue_scene})")
            except Exception as _oe:
                from src.domains.mgmt.public import skill_dispatch_binding_error as _sde_type
                _SDE = _sde_type()
                if isinstance(_oe, _SDE):
                    # Issue #6820：name/skill_id 错档必须阻断派发，不能降级到错包继续入队。
                    raise
                log.warning(f"A2A: issue scene skill override failed: {_oe}")

        # Issue #5999：场景节点 Soul 解析——soul-only 节点必须清空 session/默认技能，
        # 且不再走 legacy 默认技能回退（否则会按 agent_type 静默装上官方技能）。
        _a2a_soul = ""
        _a2a_soul_name = ""
        if issue_number and _a2a_issue_scene:
            try:
                from src.domains.runtime.pipeline.event_pipeline import (
                    resolve_skill_from_pipeline as _rsp_soul,
                    resolve_soul_from_pipeline_pair as _rsoul_pair)
                _node_skill = (_rsp_soul(repo_key, agent_name, scene_id=_a2a_issue_scene,
                                         user_id=_a2a_issue_uid) or "").strip()
                _a2a_soul, _pair_name = _rsoul_pair(repo_key, agent_name,
                                                    scene_id=_a2a_issue_scene,
                                                    user_id=_a2a_issue_uid)
                if _a2a_soul and not _node_skill:
                    _a2a_soul_name = _pair_name
                    skill_name = ""
                    skill_id = 0
                    skill_path = ""
                    log.info(f"A2A: soul-only node override agent={agent_name} "
                             f"(scene={_a2a_issue_scene}, soul_len={len(_a2a_soul)})")
            except Exception as _soul_e:
                log.warning(f"A2A: scene soul override failed: {_soul_e}")

        # 回退：DB 未配置 skill 时从 pipelines.json (plugin) 或 agent-skill-mapping.json (legacy) 获取默认 skill
        if not skill_name and not _a2a_soul:
            # Plugin mode: try pipelines.json first
            try:
                from src.domains.runtime.pipeline.event_pipeline import is_plugin_mode, resolve_skill_from_pipeline
                if is_plugin_mode():
                    _pipe_skill = resolve_skill_from_pipeline(repo_key, agent_name)
                    if _pipe_skill:
                        skill_name = _pipe_skill
                        _skill_origin = "bound"
                        log.info(f"A2A (plugin): skill for {agent_name}={_pipe_skill}")
            except Exception as e:
                log.warning(f"A2A: plugin skill lookup failed: {e}")
            if not skill_name:
                # Legacy fallback: agent-skill-mapping.json
                try:
                    # 保持解析到不存在的 src/configs：legacy 默认技能回退须维持未命中，
                    # 纯搬移不复活该回退（否则同一请求会静默换装技能）。
                    _defaults_path = os.path.join(os.path.dirname(__file__), "..", "..", "configs", "agent-skill-mapping.json")
                    if os.path.exists(_defaults_path):
                        with open(_defaults_path, "r", encoding="utf-8") as _f:
                            _defaults = json.load(_f)
                        _scene = _defaults.get("scenes", {}).get("default", {})
                        try:
                            from src.domains.mgmt.public import get_repo_scene  # 跨域走 owner public
                            _scene_id = get_repo_scene(repo_key) or "default"
                            _scene = _defaults.get("scenes", {}).get(_scene_id, _defaults.get("scenes", {}).get("default", {}))
                        except Exception:
                            pass
                        _mapping = _scene.get("mapping", {}) if isinstance(_scene, dict) else {}
                        _default_skill = _mapping.get(agent_name, "")
                        if _default_skill:
                            skill_name = _default_skill
                            _skill_origin = "bound"
                            log.info(f"A2A: fallback skill for {agent_name}={_default_skill}")
                except Exception as e:
                    log.warning(f"A2A: fallback skill lookup failed: {e}")

        _payload = _copy_redispatch_markers({
            "repository": repository,
            "account": account,
            "issue_number": issue_number,
            "pr_number": pr_number,
            "context": context,
            "source_seq": _source_seq,
            # Issue #329: pass through cross-pipeline fields for downstream agents
            "carried_context": carried_context if (target_scene_id or carried_context) else {},
            "engine_config": engine_config if (target_scene_id or engine_config) else None,
            # Issue #6675：派发 fingerprint 随事件下传，队列入队以它兜底 idempotency_key。
            "dispatch_fingerprint": _dispatch_fp,
            # Issue #627: production release binding context pass-through
        }, payload)
        # Issue #3789：仅在确有降级/权威来源结论时写入，避免无条件空串（与 event_pipeline 同写法）
        if _skill_source:
            _payload["skill_source"] = _skill_source
        # Issue #6233：目标技能随 a2a_event 落库（执行体可据此取正确 SKILL.md）。
        if skill_name:
            _payload["skill_name"] = skill_name
        if skill_id:
            _payload["skill_id"] = int(skill_id)
        if _skill_origin:
            _payload["skill_origin"] = _skill_origin

        evt = {
            "type": "a2a_event",
            "repository": repository,
            "source": "a2a",
            "actor": "",
            "account": account,
            # Issue #5129：PR 锚点事件按 PR 维度落库/派发（#pr_<n>），不伪造 issue_number。
            "issue_id": _event_anchor_ref,
            "_a2a_context": context,
            "_skill_path": skill_path,
            "payload": _payload,
        }
        # Issue #5999：Soul 正文随事件下传；soul-only 节点 skill 已清空，供派发侧跳过技能回退。
        if _a2a_soul:
            evt["_soul"] = _a2a_soul
            evt["_soul_name"] = _a2a_soul_name
        if _skill_origin:
            evt["_skill_origin"] = _skill_origin
            _evt_ext = evt.get("_env_extra")
            if not isinstance(_evt_ext, dict):
                _evt_ext = {}
            _evt_ext["GRAPE_SKILL_ORIGIN"] = _skill_origin
            evt["_env_extra"] = _evt_ext
        # Issue #4429：请求级 STRICT 覆盖随事件 env 下传（direct / worker 同源消费）。
        if _ws_strict is not None:
            _evt_ext = evt.get("_env_extra")
            if not isinstance(_evt_ext, dict):
                _evt_ext = {}
            _evt_ext["GRAPE_WORKSPACE_STRICT"] = _ws_strict
            evt["_env_extra"] = _evt_ext

        # Issue #6101：coding 派发前「目标实现仓能力」门禁（建事件之前）。
        # 场景声明了与宿主仓分离的目标实现仓时，校验目标仓是否具备 Spec 声明的
        # 语言栈 / Affected Modules；不匹配 fail-closed 阻断（或回退 issue 补配置）。
        # 无目标仓声明时零改动（不读 Spec、不探测）。
        if agent_name == "coding" and issue_number:
            try:
                import asyncio as _aio_tg
                from src.domains.runtime.engine.target_repo_dispatch import (
                    augment_and_inject_target, evaluate_coding_target_dispatch,
                    fetch_latest_spec_text, resolve_dispatch_context,
                )
                # 单点解析 scene + advanced_options（避免 resolve_scene_id /
                # resolve_target_repo / evaluate 各自重复读库）。
                _tg_ctx = await _aio_tg.to_thread(
                    resolve_dispatch_context, repo_key, issue_number)
                _tg_target = (_tg_ctx or {}).get("target") or {}
                _tg_repo = str(_tg_target.get("repo_key") or "")
                if _tg_repo and _tg_repo != repo_key:
                    _tg_spec = await _aio_tg.to_thread(
                        fetch_latest_spec_text, repo_key, issue_number)
                    _target_gate = await _aio_tg.to_thread(
                        evaluate_coding_target_dispatch, repo_key, issue_number,
                        (_tg_ctx or {}).get("scene_id") or "", _tg_spec,
                        None, _tg_ctx)
                    if _target_gate.get("action") in ("block", "fallback_issue"):
                        return _a2a_stamp_degraded(
                            _a2a_target_repo_skip_response(
                                repo_key, issue_number, agent_name, _target_gate,
                                source_seq=_source_seq), _a2a_degraded)
                    _tg_env = evt.get("_env_extra")
                    if not isinstance(_tg_env, dict):
                        _tg_env = {}
                    _tg_res = await _aio_tg.to_thread(
                        augment_and_inject_target, repo_key, issue_number,
                        agent_name, _tg_env, None, "", _tg_ctx)
                    if _tg_env:
                        evt["_env_extra"] = _tg_env
                    # 标记本事件已过门禁：下游 _enqueue_pipeline_task 重派兜底不再重复探测。
                    evt["_target_repo_gated"] = True
                    if (_tg_res or {}).get("degraded"):
                        _a2a_degraded.update(_tg_res["degraded"])
            except Exception as _tg_e:  # noqa: BLE001 - 门禁自身异常不阻断正常派发
                # QA 复审：fail-open 必须打降级标记，不能仅静默告警。
                _a2a_degraded["target_repo_gate"] = f"skipped_fail_open: {_tg_e}"
                log.warning(f"A2A #6101: target-repo gate skipped (degraded) "
                            f"repo={repo_key} issue=#{issue_number}: {_tg_e}")

        # _force / _queue / _a2a_ctx_key 已在 Issue #2248 幂等命中判定前解析并复用：
        # _a2a_ctx_key 基于调用方原始键（重派派生键不改变活跃/排队去重维度）。
        # Issue #1770（审查 P6）：普通 a2a 落库也持久化 Issue 场景维度，避免 scene_id 空值
        # 被当作通配导致场景切换后旧场景事件误拦。
        _event_scene = ""
        # Issue #1962：手动补发的源事件自排除（0 = 不过滤），预检与原子复查共用。
        _exclude_seq = 0
        _issue_sync_claimed = False

        # Issue #2075：折叠承载 PR 已合入的 Issue 统一短路，优先于其它门禁且不受
        # force 放宽——终结单不应再被任何路径唤醒（重放/补发/人工强制同口径）。
        if issue_number:
            try:
                from src.domains.runtime.pr_issue_auto_close import (
                    check_fold_terminal, fold_terminal_skip_result)
                _fold = check_fold_terminal(repo_key, issue_number, agent_name,
                                            detail_prefix="webhook_a2a")
                if _fold:
                    _fold_pr = str(_fold.get("carrier_pr") or "")
                    try:
                        from src.api.a2a_dispatch_guard import detect_dispatch_storm
                        detect_dispatch_storm(repo_key, issue_number, agent_name, upcoming=0)
                    except Exception as _fse:  # noqa: BLE001 - 观测失败不阻断短路
                        log.warning(f"A2A #2075: storm detection failed: {_fse}")
                    log.info(f"A2A #2075: folded-terminal skip issue=#{issue_number} "
                             f"agent={agent_name} carrier_pr={_fold_pr}")
                    _fold_body = fold_terminal_skip_result(
                        _fold, agent_name, status="ok", extra={
                            "handoff_result": HANDOFF_RESULT_REJECTED,
                            "message": "issue is folded-terminal (carrier PR merged); "
                                       "A2A dispatch is suppressed",
                        })
                    # Issue #6871：折叠短路同样是直接构造的 a2a 出口，收敛 skipped
                    # 枚举并按契约回显 source_seq。
                    _fold_failed = _a2a_close_skip_enum(_fold_body, path="fold_terminal")
                    return _a2a_stamp_degraded(
                        JSONResponse(status_code=500 if _fold_failed else 200, content={
                            **_fold_body,
                            "handoff_result": (HANDOFF_RESULT_FAILED if _fold_failed
                                               else HANDOFF_RESULT_REJECTED),
                            "source_seq": int(_source_seq or 0),
                        }), _a2a_degraded)
            except Exception as _fold_e:  # noqa: BLE001 - 守卫失败按未命中放行
                _a2a_degraded["fold_terminal_guard"] = f"skipped_fail_open: {_fold_e}"
                log.warning(f"A2A #2075: folded-terminal guard failed "
                            f"repo={repo_key} issue=#{issue_number}: {_fold_e}")


        # Issue #1770：A2A 派发门禁——下游 running 时不再派发上游 + 时间窗去重
        # + 短窗活跃重复拦截 + 短窗告警。
        # 必须早于 issue_state 阶段推进：被跳过的派发不应改写 Issue 阶段归属。
        # force=true 保持原有语义：人工强制派发可越过门禁。
        # Issue #7007：锚交办的判重唯一由长期锚台账给出（issue_sync_already_handed_off），
        # 不先被短窗 duplicate_key/active_dispatch 抢先判成「窗口内重复」。
        # 仍保留终态守卫与场景解析（_terminal/_guard_scene 供后续派发复用）。
        if issue_number and not _force:
            from src.api.a2a_dispatch_guard import (
                find_running_downstream, find_window_duplicate,
                find_active_duplicate, resolve_scene)
            _guard_scene, _guard_nodes = resolve_scene(repo_key, issue_number)
            _event_scene = _guard_scene
            # Issue #2816：折叠进已终态载体 PR 的单不再重派 coding。命中
            # needs-human 标签或载体 PR 的 needs-human-terminal 标记行即短路，
            # 并把 Issue 置人工态（awaiting_input），巡检据此不再补偿派发。
            import asyncio as _aio
            from src.api.a2a_terminal_guard import guard_terminal_dispatch
            _terminal = await _aio.to_thread(
                guard_terminal_dispatch, repo_key, issue_number, agent_name,
                (payload if isinstance(payload, dict) else {}))
            # Issue #4334：重派守卫可能把原事件 context 回填进 payload，同步到
            # 已组装的 evt payload，避免空 context 覆盖既有产物。
            if isinstance(payload, dict):
                _backfilled_ctx = str(payload.get("context") or "").strip()
                if _backfilled_ctx and _backfilled_ctx != context:
                    context = _backfilled_ctx
                    _payload["context"] = _backfilled_ctx
                    evt["_a2a_context"] = _backfilled_ctx
            if _terminal:
                from src.api.terminal_disposition import available_actions
                _terminal_reason = _terminal.get("reason") or "needs_human_terminal"
                _terminal_content = {
                    "status": "ok", "seq": 0, "agent": agent_name,
                    "skipped": _terminal_reason, "queued": False,
                    "scene": _guard_scene,
                    "reason": f"{_terminal_reason}:{_terminal.get('detail') or ''}",
                    "triggers": _terminal.get("triggers") or [],
                    "carrier_pr": _terminal.get("carrier_pr") or 0,
                    "folded": bool(_terminal.get("folded")),
                    "conflict_scope": _terminal.get("conflict_scope") or "",
                    "manual_status": _terminal.get("manual_status") or "",
                    "manual_applied": bool(_terminal.get("manual_applied")),
                    "manual_actions": available_actions(_terminal),
                    "message": ("issue is folded into a terminal carrier PR "
                                "(needs-human/needs-human-terminal); coding dispatch skipped "
                                "and the issue moved to a manual state. Use the terminal "
                                "disposition entry (new_carrier/reassign/close) or force=true "
                                "to override manually."),
                }
                log.info(f"A2A terminal guard: skip coding dispatch issue=#{issue_number} "
                         f"triggers={_terminal.get('triggers')}")
                # Issue #6871：终态短路的 skipped 直接来自 guard 的 reason（含 watchdog
                # 重派码），必须收口进封闭枚举；未登记取值改以 HTTP 500 失败信封返回。
                _terminal_resp = {**_terminal_content,
                                  "handoff_result": HANDOFF_RESULT_REJECTED,
                                  "source_seq": int(_source_seq or 0)}
                _terminal_failed = _a2a_close_skip_enum(
                    _terminal_resp, path="terminal_guard")
                from src.api.a2a_dispatch_guard import detect_dispatch_storm
                try:
                    detect_dispatch_storm(repo_key, issue_number, agent_name, upcoming=0)
                except Exception as _tse:
                    log.warning(f"A2A #2816: storm detection failed: {_tse}")
                return _a2a_stamp_degraded(_a2a_attach_compensation_notice(JSONResponse(
                    status_code=500 if _terminal_failed else 200,
                    content={**_terminal_resp,
                             "handoff_result": (HANDOFF_RESULT_FAILED if _terminal_failed
                                                else HANDOFF_RESULT_REJECTED),
                             "source_seq": int(_source_seq or 0)}), _compensation_info),
                    _a2a_degraded)
            # Issue #5034：最新 QA verdict 已通过且 head 未变 / 同轮 verdict 已派发
            # → 阻断本次 coding 派发，event_skipped 留痕（禁止静默丢弃）。
            if agent_name == "coding" and _qa_dispatch_gate.get("action") in ("block", "dedupe"):
                return _a2a_stamp_degraded(_a2a_qa_verdict_skip_response(
                    repo_key, issue_number, agent_name,
                    _qa_dispatch_gate, pr_number, source_seq=_source_seq), _a2a_degraded)
            if _qa_review_delay_blockers:
                # Issue #5379：显式 queue=true 的 QA 复审不硬拒，落 queued 事件，
                # 阻塞前序为全部活跃 coding seq；coding 终态后由 drain 自动补派。
                _qr_markers = qa_review_gate_markers(_qa_review_gate)
                _qr_existing = min(_qa_review_delay_blockers)
                # 响应里的 downstream_event 必须与 downstream_status 指向同一条
                # primary 事件：existing_seq 取最早阻塞用于等待，而状态取自门禁
                # 判定的 primary（最新）事件，不能用 existing_seq 配 primary 状态。
                _qr_primary_seq = int(_qa_review_gate.get("downstream_seq") or 0)
                if _qr_primary_seq <= 0:
                    _qr_primary_seq = _qr_existing
                _qr_qseq = _enqueue_a2a_queued(
                    repo_key, issue_number, agent_name,
                    repository=repository, account=account,
                    pr_number=pr_number, context=context,
                    carried_context=carried_context,
                    target_scene_id=target_scene_id,
                    engine_config=engine_config,
                    ref_seq=_a2a_ref_seq, idem_key=_idem_key,
                    fingerprint=_fingerprint, context_key=_a2a_ctx_key,
                    existing_seq=_qr_existing,
                    reason="qa_review_downstream_coding_active",
                    runtime_id=runtime_id, backend=backend,
                    skill_name=skill_name, skill_id=skill_id,
                    skill_path=skill_path, evt=evt,
                    summary=(f"A2A: → {agent_name} "
                             "(queued: qa_review_downstream_coding_active)"),
                    blocking_seqs=_qa_review_delay_blockers,
                    qa_verdict_markers=_qr_markers)
                if _qr_qseq == 0:
                    log.error(f"A2A #5379: qa review queue store failed "
                              f"agent={agent_name} issue=#{issue_number}")
                    return _a2a_stamp_degraded(_a2a_event_store_failed_response(
                        _source_seq, agent=agent_name,
                        detail=({"issue_number": native_issue_number(issue_number)}
                                if issue_number else {})), _a2a_degraded)
                _qr_idem = _qr_qseq < 0
                if _qr_idem:
                    _qr_qseq = -_qr_qseq
                _advance_a2a_issue_stage(repo_key, issue_number, agent_name,
                                         context=(context or ""))
                try:
                    from src.domains.runtime.pipeline.event_pipeline import (
                        reconcile_queued_a2a,
                    )
                    reconcile_queued_a2a(repo_key)
                except Exception as _qrr:
                    log.warning(f"A2A #5379: qa review queue reconcile failed: {_qrr}")
                log.info(f"A2A #5379: qa review queued behind active coding "
                         f"(issue=#{issue_number} agent={agent_name} "
                         f"queue_seq={_qr_qseq} blocking={_qa_review_delay_blockers})")
                return _a2a_stamp_degraded(_queued_a2a_response(
                    agent_name, issue_number,
                    reason="qa_review_downstream_coding_active",
                    scene_id=_guard_scene, existing_seq=_qr_existing,
                    blocking_seqs=_qa_review_delay_blockers,
                    queue_seq=_qr_qseq,
                    downstream_event={"seq": _qr_primary_seq,
                                      "status": _qa_review_gate.get("downstream_status")
                                      or "", "agent": "coding"},
                    idempotent=_qr_idem, source_seq=_source_seq,
                    message=("downstream coding is still running/queued; this QA "
                             "re-review is queued and will be dispatched automatically "
                             "after all blocking coding events are terminal")),
                    _a2a_degraded)
            # Issue #7007：生命周期锚去重（场内派发，与跨流水线共用同一键）。锚已
            # 绑定 running/completed 事件 → issue_sync_already_handed_off，不建新事件。
            # 必须早于 find_window_duplicate 判重与 _advance_a2a_issue_stage，确保重复交棒零状态写入。
            # 台账异常按 degraded 放行，此时不持有锚占位，由 find_window_duplicate 等既有判重门禁兜底。
            if _issue_sync_anchor:
                from src.api.a2a_handoff_anchor import (
                    claim_issue_sync_anchor as _claim_anchor,
                    record_issue_sync_anchor_skip as _record_anchor_skip)
                _anchor_kind, _anchor_info = _claim_anchor(
                    repo_key, issue_number, agent_name, _issue_sync_anchor)
                if _anchor_kind == "duplicate":
                    from src.domains.runtime.routes.webhook import (
                        _duplicate_a2a_original_refs)
                    _aseq = int((_anchor_info or {}).get("seq") or 0)
                    _record_anchor_skip(repo_key, issue_number, agent_name,
                                        _issue_sync_anchor, _anchor_info)
                    log.info(f"A2A #7007: issue-sync anchor duplicate "
                             f"key={_issue_sync_anchor.get('key')} existing_seq={_aseq} "
                             f"issue=#{issue_number} target={agent_name}")
                    return _a2a_stamp_degraded(_a2a_attach_compensation_notice(
                        _a2a_skip_response(
                            "issue_sync_already_handed_off", agent=agent_name,
                            source_seq=_source_seq,
                            reason=(f"issue-sync anchor already handed off for "
                                    f"PR #{_issue_sync_anchor.get('pr_number')} → "
                                    f"Issue #{_issue_sync_anchor.get('issue_number')} "
                                    f"(existing_seq={_aseq}); duplicate handoff dropped"),
                            detail={"existing_seq": _aseq,
                                    "issue_sync_key": _issue_sync_anchor.get("key", ""),
                                    "pr_number": _issue_sync_anchor.get("pr_number", ""),
                                    "issue_number": _issue_sync_anchor.get("issue_number", "")},
                            original_event=(_duplicate_a2a_original_refs(repo_key, _aseq)
                                            if _aseq else None),
                            extra={"dedup_reason": "issue_sync_anchor",
                                   "issue_sync_key": _issue_sync_anchor.get("key", "")},
                            status_code=200, reason_code="issue_sync_already_handed_off",
                            error_code=A2A_ISSUE_SYNC_ALREADY_HANDED_OFF,
                            retryable=False, queue=False,
                            repo_key=repo_key, idempotency_key=_idem_key),
                        _compensation_info), _a2a_degraded)
                _issue_sync_claimed = _anchor_kind == "claimed"
                if _anchor_kind == "degraded" and _fp_dup and not _queue:
                    return _a2a_stamp_degraded(_a2a_guard_skip_response(
                        repo_key, issue_number, agent_name, "",
                        "duplicate_key", _fp_dup), _a2a_degraded)
            # Issue #7007：锚抢占成功才跳过短窗下游/活跃判重，由长期锚台账统一裁决；
            # 锚降级时保留既有判重门禁兜底。
            _down = (None if _issue_sync_claimed else find_running_downstream(
                repo_key, issue_number, agent_name, _guard_scene, _guard_nodes,
                exclude_seq=_a2a_ref_seq))
            if _down:
                # Issue #1948 / #1973（方案 C）：声明排队的派发不再「跳过即丢弃」，
                # 落一条 status=queued 事件行，关联真正阻塞的下游事件；下游完成后
                # 由 drain 钩子自动补派。
                if _queue:
                    # 阻塞集合 = 全部下游活跃事件（含已排队下游）+ 目标 agent 自身
                    # 活跃事件。目标 agent 正在 running/queued 时若只等下游，下游终态
                    # 后会补派出第二份同 agent 任务（#1973 复审 b/残留 2）。
                    _dq_blocking = list(_down.get("blocking_seqs") or [_down["seq"]])
                    # 不按 context_key 收窄：同 Issue 下目标 agent 已有任意活跃任务时，
                    # 补派第二份会造成同 agent 并发双跑。按场景收窄避免异场景过度阻塞，
                    # 并取全部活跃 seq 避免多活跃漏判（#1973 复审残留 2）。
                    _target_active_scene = target_scene_id or _guard_scene
                    for _target_active_seq in _active_a2a_event_seqs(
                            repo_key, f"#{issue_number}", agent_name,
                            scene_id=_target_active_scene, degraded=_a2a_degraded):
                        if _target_active_seq not in _dq_blocking:
                            _dq_blocking.append(_target_active_seq)
                    _dq_blocking.sort()
                    _dq_qseq = _enqueue_a2a_queued(
                        repo_key, issue_number, agent_name,
                        repository=repository, account=account,
                        pr_number=pr_number, context=context,
                        carried_context=carried_context,
                        target_scene_id=target_scene_id,
                        engine_config=engine_config,
                        ref_seq=_a2a_ref_seq, idem_key=_idem_key,
                        fingerprint=_fingerprint, context_key=_a2a_ctx_key,
                        existing_seq=_down["seq"], reason="downstream_running",
                        runtime_id=runtime_id, backend=backend,
                        skill_name=skill_name, skill_id=skill_id,
                        skill_path=skill_path, evt=evt,
                        summary=f"A2A: → {agent_name} (queued: downstream_running)",
                        blocking_seqs=_dq_blocking,
                        qa_verdict_markers=_qa_gate_markers,
                        compensation_info=_compensation_info)
                    if _dq_qseq < 0:
                        _reused_seq = -_dq_qseq
                        # 幂等复用行不得把自身计入阻塞（目标活跃事件查询会看到它）。
                        _reuse_blocking = [s for s in _dq_blocking if s != _reused_seq]
                        # 排队成功即把 Issue 归属推进到目标 agent（补派后不残留阻塞下游）。
                        _advance_a2a_issue_stage(repo_key, issue_number, agent_name,
                                                 context=(context or "") if 'context' in dir() else "")
                        return _a2a_stamp_degraded(_a2a_attach_compensation_notice(
                            _queued_a2a_response(
                                agent_name, issue_number,
                                reason="downstream_running", scene_id=_guard_scene,
                                existing_seq=_down["seq"], blocking_seqs=_reuse_blocking,
                                queue_seq=_reused_seq, downstream_event=_down,
                                idempotent=True, source_seq=_source_seq,
                                message="same context already queued; existing queued event returned"),
                            _compensation_info), _a2a_degraded)
                    if not _dq_qseq:
                        log.error(f"A2A: downstream queue event store failed agent={agent_name} issue=#{issue_number}")
                        return _a2a_stamp_degraded(_a2a_event_store_failed_response(
                            _source_seq, agent=agent_name,
                            detail=({"issue_number": native_issue_number(issue_number)}
                                    if issue_number else {})), _a2a_degraded)
                    _advance_a2a_issue_stage(repo_key, issue_number, agent_name,
                                                 context=(context or "") if 'context' in dir() else "")
                    try:
                        from src.domains.runtime.pipeline.event_pipeline import reconcile_queued_a2a
                        reconcile_queued_a2a(repo_key)
                    except Exception as _dqr:
                        log.warning(f"A2A: downstream queue reconcile failed: {_dqr}")
                    log.info(f"A2A: queued behind downstream_running "
                             f"(issue=#{issue_number} agent={agent_name} "
                             f"queue_seq={_dq_qseq} downstream_seq={_down['seq']} "
                             f"blocking={_dq_blocking})")
                    return _a2a_stamp_degraded(_a2a_attach_compensation_notice(
                        _queued_a2a_response(
                            agent_name, issue_number,
                            reason="downstream_running", scene_id=_guard_scene,
                            existing_seq=_down["seq"], blocking_seqs=_dq_blocking,
                            queue_seq=_dq_qseq, downstream_event=_down,
                            source_seq=_source_seq,
                            message="a downstream event is still running; this handoff is "
                                    "queued and will be dispatched automatically after that "
                                    "event reaches a terminal state"),
                        _compensation_info), _a2a_degraded)
                return _a2a_stamp_degraded(_a2a_attach_compensation_notice(
                    _a2a_guard_skip_response(
                        repo_key, issue_number, agent_name, _guard_scene,
                        "downstream_running", _down), _compensation_info),
                    _a2a_degraded)
            # Issue #1962：手动补发（a2a-redo）显式排除源事件自身，避免同 Issue
            # 同 agent 的 completed 源事件在 120s 窗内把补发再次拦成 duplicate_key。
            # 仅作用于时间窗/活跃去重，find_running_downstream 下游保护不受影响。
            try:
                _exclude_seq = int(payload.get("exclude_event_seq") or 0)
            except (TypeError, ValueError):
                _exclude_seq = 0
            _dup = (None if _issue_sync_claimed else find_window_duplicate(
                repo_key, issue_number, agent_name, _guard_scene,
                exclude_seq=_exclude_seq, idempotency_key=_idem_key))
            if _dup:
                return _a2a_stamp_degraded(_a2a_attach_compensation_notice(
                    _a2a_guard_skip_response(
                        repo_key, issue_number, agent_name, _guard_scene,
                        "duplicate_key", _dup), _compensation_info), _a2a_degraded)
            # Issue #1770（审查 P3）：同 issue+scene+agent 短窗活跃事件即使 context
            # 不同也拦截，避免 coding 已 running 时再次派发空跑（force 仍可越过；
            # queue=true 走 #1667 排队语义，不在此拦截）。
            if not _queue and not _issue_sync_claimed:
                _active = find_active_duplicate(
                    repo_key, issue_number, agent_name, _guard_scene,
                    _a2a_ctx_key, exclude_seq=_exclude_seq)
                if _active:
                    return _a2a_stamp_degraded(_a2a_attach_compensation_notice(
                        _a2a_guard_skip_response(
                            repo_key, issue_number, agent_name, _guard_scene,
                            "active_dispatch", _active), _compensation_info),
                        _a2a_degraded)

        if issue_number and not _event_scene:
            _event_scene = _a2a_issue_scene or ""

        def _bind_sync_claim(event_seq, status: str = "running") -> None:
            if _issue_sync_anchor and int(event_seq or 0) > 0:
                from src.api.a2a_handoff_anchor import (
                    bind_issue_sync_anchor as _bind_anchor)
                _bind_anchor(repo_key, _issue_sync_anchor, int(event_seq),
                             status=status)

        def _release_sync_claim() -> None:
            if _issue_sync_claimed:
                from src.api.a2a_handoff_anchor import (
                    release_issue_sync_anchor as _release_anchor)
                _release_anchor(repo_key, _issue_sync_anchor)

        # Issue 生命周期阶段推进（D9/D10，见 vod-skill-upgrade-plan.md §3.0.2）
        # A2A 交办 → issue_state 归属转移到目标 agent（允许回退，如 qa 回 coding）
        # 不做跳步修正、不做回退取消：stage-owner 机制保证最新归属的 agent 负责处理
        #（issue-comment-stage-owner-routing-design.md）；旧的 A2A 发起方早已完成其交办。
        if issue_number:
            _advance_a2a_issue_stage(repo_key, issue_number, agent_name,
                                                 context=(context or "") if 'context' in dir() else "")

        # 订阅感知 A2A 去重（event-routing-subscription-design.md §2.6）：
        # SRE 已配置订阅 → PR 合并事件触发的 A2A 交办视为重复，只推进 stage、不创建任务。
        # 但无 pr_number 的直接部署请求（Issue A2A 交办、非 PR 场景）不跳过，需正常创建任务。
        if agent_name == "sre" and issue_number and pr_number:
            try:
                _sub_raw = _a2a_sre_subscribed(_runtime_db, repo_key)
                if _sub_raw is not None:
                    _raw = _sub_raw.strip()
                    if _raw and _raw != "[]" and _raw != "null":
                        log.info(
                            f"A2A: sre subscribed + pr_number={pr_number}, skip task "
                            f"creation (stage=sre, code=sre_subscribed "
                            f"issue=#{issue_number} repository={repository} "
                            f"reason={_a2a_skip_reason('sre_subscribed')})")
                        _release_sync_claim()
                        return _a2a_stamp_degraded(_a2a_skip_response(
                            "sre_subscribed", agent=agent_name,
                            source_seq=_source_seq,
                            detail={"issue_number": native_issue_number(issue_number)}),
                            _a2a_degraded)
            except Exception:
                pass

        # Issue #5129：PR 锚点路径复用同一活跃事件防回声（去重键 = #pr_<n> + agent + context）。
        if _pr_anchor and not _force:
            _pr_existing_seq = _has_active_a2a_event(
                repo_key, _event_anchor_ref, agent_name,
                context_key=_a2a_ctx_key, degraded=_a2a_degraded)
            if _pr_existing_seq:
                log.info(f"A2A: duplicate skip — PR anchor {_event_anchor_ref} "
                         f"agent={agent_name} already has running event "
                         f"seq={_pr_existing_seq}")
                _release_sync_claim()
                return _a2a_stamp_degraded(_duplicate_a2a_skip_response(
                    agent_name, repo_key, _pr_existing_seq,
                    source_seq=_source_seq), _a2a_degraded)

        # 同 issue + 同 agent_type 的未完成 A2A 去重：
        # PR 合并后 QA 和 Issue Agent 可能同时触发 A2A → sre，导致重复创建部署任务。
        # 检查是否已有 running/dispatched 状态的同 agent A2A 事件，有则跳过。
        # Issue #587：去重判定键 = 事件活跃(running/dispatched)；已终态事件不阻断新交接
        # Issue #1667：去重键增加 context/idempotency_key 维度；命中活跃事件时支持
        #   queue=true（排队，前序终态后自动派发）/ force=true（立即新建事件）。
        # _force / _queue / _a2a_ctx_key 已在 #1770 派发门禁前解析。
        if issue_number:
            # Issue #2741：queue=true 命中 failed/cancelled/superseded 幂等键 → 入队重派。
            # 以旧终态事件为阻塞前序，旧事件置 superseded 后由终态钩子自动补派。
            if _queue_replay_old_seq:
                _rqseq = _enqueue_a2a_queued(
                    repo_key, issue_number, agent_name,
                    repository=repository, account=account,
                    pr_number=pr_number, context=context,
                    carried_context=carried_context,
                    target_scene_id=target_scene_id,
                    engine_config=engine_config,
                    ref_seq=_a2a_ref_seq, idem_key=_idem_key,
                    fingerprint=_fingerprint, context_key=_a2a_ctx_key,
                    existing_seq=_queue_replay_old_seq, reason="terminal_replay",
                    runtime_id=runtime_id, backend=backend,
                    skill_name=skill_name, skill_id=skill_id,
                    skill_path=skill_path, evt=evt,
                    summary=f"A2A: → {agent_name} (queued: terminal_replay)",
                    blocking_seqs=[_queue_replay_old_seq],
                    qa_verdict_markers=_qa_gate_markers,
                    compensation_info=_compensation_info)
                if _rqseq < 0:
                    _reused_seq = -_rqseq
                    log.info(f"A2A #2741: terminal replay queue idempotent hit "
                             f"queue_seq={_reused_seq} old_seq={_queue_replay_old_seq}")
                    _a2a_supersede_old_event(
                        repo_key, _queue_replay_old_seq, _reused_seq,
                        "terminal idempotency replay (queued)")
                    _bind_sync_claim(_reused_seq, status="queued")
                    return _a2a_stamp_degraded(_a2a_attach_compensation_notice(
                        _queued_a2a_response(
                            agent_name, issue_number, reason="terminal_replay",
                            existing_seq=_queue_replay_old_seq, queue_seq=_reused_seq,
                            idempotent=True, source_seq=_source_seq,
                            message="terminal idempotency key replay already queued; "
                                    "existing queued event returned"),
                        _compensation_info), _a2a_degraded)
                if not _rqseq:
                    log.error(f"A2A #2741: terminal replay queue store failed "
                              f"agent={agent_name} issue=#{issue_number}")
                    _release_sync_claim()
                    return _a2a_stamp_degraded(_a2a_event_store_failed_response(
                        _source_seq, agent=agent_name,
                        detail=({"issue_number": native_issue_number(issue_number)}
                                if issue_number else {})), _a2a_degraded)
                _advance_a2a_issue_stage(repo_key, issue_number, agent_name)
                _a2a_supersede_old_event(
                    repo_key, _queue_replay_old_seq, _rqseq,
                    "terminal idempotency replay (queued)")
                try:
                    from src.domains.runtime.pipeline.event_pipeline import reconcile_queued_a2a
                    reconcile_queued_a2a(repo_key)
                except Exception as _rqr:
                    log.warning(f"A2A #2741: terminal replay queue reconcile failed: {_rqr}")
                log.info(f"A2A #2741: queued terminal replay (issue=#{issue_number} "
                         f"agent={agent_name} queue_seq={_rqseq} "
                         f"old_seq={_queue_replay_old_seq})")
                _bind_sync_claim(_rqseq, status="queued")
                return _a2a_stamp_degraded(_a2a_attach_compensation_notice(
                    _queued_a2a_response(
                        agent_name, issue_number, reason="terminal_replay",
                        existing_seq=_queue_replay_old_seq, queue_seq=_rqseq,
                        source_seq=_source_seq,
                        message="terminal idempotency key hit; replay is queued and will be "
                                "dispatched automatically after the old event is superseded"),
                    _compensation_info), _a2a_degraded)
            _existing_seq = _has_active_a2a_event(
                repo_key, f"#{issue_number}", agent_name, context_key=_a2a_ctx_key,
                degraded=_a2a_degraded)
            if _existing_seq and _force:
                log.info(f"A2A: force=true — bypass active-event dedup (issue=#{issue_number} "
                         f"agent={agent_name} existing_seq={_existing_seq})")
                _cancel_superseded_queued_a2a(
                    repo_key, f"#{issue_number}", agent_name, _a2a_ctx_key, "force=true",
                    degraded=_a2a_degraded)
            elif _existing_seq and _queue:
                # 审查修复②：排队落库改为「查重 + 插入」同一 db_lock/事务内原子完成，
                # 无 idempotency_key 的并发同上下文请求不会再产生多条排队行。
                # Issue #1948 / #1973：复用门禁前已解析的 _a2a_ref_seq，不再二次解析。
                _qseq = _enqueue_a2a_queued(
                    repo_key, issue_number, agent_name,
                    repository=repository, account=account,
                    pr_number=pr_number, context=context,
                    carried_context=carried_context,
                    target_scene_id=target_scene_id,
                    engine_config=engine_config,
                    ref_seq=_a2a_ref_seq, idem_key=_idem_key,
                    fingerprint=_fingerprint, context_key=_a2a_ctx_key,
                    existing_seq=_existing_seq, reason="active_a2a_event",
                    runtime_id=runtime_id, backend=backend,
                    skill_name=skill_name, skill_id=skill_id,
                    skill_path=skill_path, evt=evt,
                    summary=f"A2A: → {agent_name} (queued)",
                    blocking_seqs=[_existing_seq],
                    qa_verdict_markers=_qa_gate_markers,
                    compensation_info=_compensation_info)
                if _qseq < 0:
                    _reused_seq = -_qseq
                    log.info(f"A2A: queue idempotent hit — reuse queued seq={_reused_seq}")
                    _bind_sync_claim(_reused_seq, status="queued")
                    return _a2a_stamp_degraded(_a2a_attach_compensation_notice(
                        _queued_a2a_response(
                            agent_name, issue_number, reason="active_a2a_event",
                            existing_seq=_existing_seq, queue_seq=_reused_seq,
                            idempotent=True, source_seq=_source_seq,
                            message="same context already queued; existing queued event returned"),
                        _compensation_info), _a2a_degraded)
                if not _qseq:
                    log.error(f"A2A: queue event store failed for agent={agent_name}, issue=#{issue_number}")
                    _release_sync_claim()
                    return _a2a_stamp_degraded(_a2a_event_store_failed_response(
                        _source_seq, agent=agent_name,
                        detail=({"issue_number": native_issue_number(issue_number)}
                                if issue_number else {})), _a2a_degraded)
                # 审查修复①：覆盖「活跃判定 → 排队落库」竞态窗口——若前序在间隙内已终态，
                # 终态钩子已在本次写入前执行完，排队行将无人派发；此处立即对账兜底。
                try:
                    from src.domains.runtime.pipeline.event_pipeline import reconcile_queued_a2a
                    reconcile_queued_a2a(repo_key)
                except Exception as _re:
                    log.warning(f"A2A: queue reconcile after enqueue failed: {_re}")
                log.info(f"A2A: queued (issue=#{issue_number} agent={agent_name} "
                         f"queue_seq={_qseq} existing_seq={_existing_seq})")
                _bind_sync_claim(_qseq, status="queued")
                return _a2a_stamp_degraded(_a2a_attach_compensation_notice(
                    _queued_a2a_response(
                        agent_name, issue_number, reason="active_a2a_event",
                        existing_seq=_existing_seq, queue_seq=_qseq,
                        source_seq=_source_seq,
                        message="same issue+agent already has an active a2a event (existing_seq); "
                                "this handoff is queued and will be dispatched automatically "
                                "after that event reaches a terminal state"),
                    _compensation_info), _a2a_degraded)
            elif _existing_seq:
                log.info(f"A2A: duplicate skip — issue=#{issue_number} agent={agent_name} already has running event seq={_existing_seq}")
                # Issue #729：拦截响应携带原任务产物引用（task_ref/result_ref），
                # 下游凭引用可续接原任务产物，无需重新定位
                _release_sync_claim()
                return _a2a_stamp_degraded(_a2a_attach_compensation_notice(
                    _duplicate_a2a_skip_response(
                        agent_name, repo_key, _existing_seq, source_seq=_source_seq),
                    _compensation_info), _a2a_degraded)

        # 多任务模式：VOD A2A 交办时携带 is_subtask_mode → 持久化
        _is_subtask_mode = payload.get("is_subtask_mode", False)
        if _is_subtask_mode and issue_number:
            try:
                from src.api.session_store import set_subtask_mode
                set_subtask_mode(repo_key, f"#{issue_number}", True)
                log.info(f"A2A: subtask_mode enabled for issue=#{issue_number}")
            except Exception as _stm:
                log.warning(f"A2A: set_subtask_mode failed: {_stm}")

        # 子任务快速通道：A2A 携带 parent_issue → 持久化
        _parent_issue = payload.get("parent_issue", "")
        if _parent_issue and issue_number:
            try:
                from src.api.session_store import set_parent_issue
                set_parent_issue(repo_key, f"#{issue_number}", _parent_issue)
                log.info(f"A2A: parent_issue={_parent_issue} set for issue=#{issue_number}")
            except Exception as _pi:
                log.warning(f"A2A: set_parent_issue failed: {_pi}")

        # 立即创建 event（status=running），Agent 执行完再更新
        from src.api.event_store import append_event
        # 从 tasks 表获取 Issue 真实标题（A2A 标题不能用 "A2A: agent" — Pipeline 列表需要显示 Issue 标题）
        _a2a_title = ""
        if issue_number:
            try:
                from src.api.issues_center import _get_issue_title
                _a2a_title = _get_issue_title(repo_key, native_issue_number(issue_number)) or ""
            except Exception:
                pass
        if not _a2a_title:
            _a2a_title = (f"A2A: {agent_name} (PR #{pr_number})"
                          if _pr_anchor else f"A2A: {agent_name}")
        # Issue #476：源事件 seq（触发本次交办的调用方事件；无 session 时为 0）。
# Issue #1948 / #1973：已在派发门禁前解析，复用同一值，保证门禁排除与落库引用一致。
        _a2a_payload = _attach_skipped_nodes(_copy_redispatch_markers({"repository": repository, "account": account, "issue_number": issue_number, "pr_number": pr_number, "context": context[:500], "source_seq": _source_seq, "is_subtask_mode": _is_subtask_mode, "parent_issue": _parent_issue, "carried_context": carried_context if (target_scene_id or carried_context) else {}, "engine_config": engine_config if (target_scene_id or engine_config) else None, "ref_seq": _a2a_ref_seq, "ref_seq_scope": _ref_seq_scope, "source_seq_scope": _source_seq_scope, "idempotency_key": _idem_key, "fingerprint": _fingerprint, "dispatch_fingerprint": _dispatch_fp}, payload), _skipped_nodes)
        # Issue #6104 复审：qa 复审分流信号（platform_skill / diff 文件清单）此前被
        # 白名单丢弃 → A2A 触发路径恒判 unknown。仅透传显式字段，不落任意 payload 键。
        _sig_ps = payload.get("platform_skill")
        if _sig_ps is not None:
            _a2a_payload["platform_skill"] = _sig_ps
        _sig_files = payload.get("_pr_diff_files")
        if isinstance(_sig_files, list) and _sig_files:
            _a2a_payload["_pr_diff_files"] = [str(_f) for _f in _sig_files if _f]
        # Issue #5168：补发事件的结构化标记/缺 PR 标识必须随事件落库
        # （context 文本仅保留，下游不再依赖其解析）。
        if _compensation_info:
            _a2a_payload["compensated_by"] = _compensation_info.get("compensated_by")
            _a2a_payload["source_event_seq"] = int(_compensation_info.get("source_event_seq") or 0)
            if _compensation_info.get("source_pr_number_missing"):
                _a2a_payload["source_pr_number_missing"] = True
        # Issue #5260：显式后续语义放行标记落库——排队 drain / 派发入口据此
        # 跳过终态守卫，保证 closed Issue 的合法后续交办不被二次短路。
        if _closed_followup:
            _a2a_payload[A2A_CLOSED_FOLLOWUP_PAYLOAD_KEY] = _closed_followup
        # Issue #4429：请求级 STRICT 覆盖落库（重派/接管读快照时仍可还原）。
        if _ws_strict is not None:
            _a2a_payload["workspace_strict"] = _ws_strict
        # Issue #5034：qa 派发落被审 head sha（门禁侧据此与 PR 当前 head 对齐；
        # 只写显式字段，`_copy_redispatch_markers` 不会透传任意 payload 键）。
        if agent_name == "qa":
            _rhead = str(payload.get("_review_head_sha") or "").strip()
            if _rhead:
                _a2a_payload["_review_head_sha"] = _rhead
            # Issue #5132：qa 事件落门禁判定标记（allow 也可查，便于追溯
            # 「本轮为何未被幂等跳过」）。
            if _qa_review_gate:
                _a2a_payload.update(qa_review_gate_markers(_qa_review_gate))
        # Issue #5034 R2：coding 派发落本轮 verdict 维度，供幂等键
        # (repo, pr, head_sha, verdict) 在后续重复触发时精确命中。仅在
        # verdict_fail_dispatch（本轮派发依据）时写；head_mismatch 等 fail-open
        # 分支的 verdict 不是本次派发依据，不得污染幂等键。
        if agent_name == "coding" and _qa_gate_markers:
            _a2a_payload.update(_qa_gate_markers)
        if _event_anchor and not _force:
            # Issue #1770（审查 P4）：门禁复查 + 事件落库在同一 db_lock 内原子完成，
            # 消除并发同键「查询都未命中 → 双落库」的 TOCTOU。
            # Issue #5129：PR 锚点同样走该原子门禁（去重键落地为 #pr_<n>）。
            from src.api.a2a_dispatch_guard import (
                append_guarded_a2a_event, ISSUE_NODE_INFLIGHT_REASON,
                CODING_NODE_INFLIGHT_REASON)
            _guard_kind, _guard_result = append_guarded_a2a_event(
                repo_key, _event_anchor, agent_name, _event_scene,
                title=_a2a_title, summary=f"A2A: → {agent_name}",
                payload=_a2a_payload, actor=account, status="running",
                context_key=_a2a_ctx_key, idempotency_key=_idem_key,
                exclude_seq=_exclude_seq, fingerprint=_dispatch_fp,
                entity_type=("pull_request" if _pr_anchor else ""),
                skill=skill_name)
            # Issue #6892：Issue 级在途互斥命中时，queue=true 不得入队——入队会再落
            # 一个 queued issue 节点，同单在途数变 2（原双节点缺陷在排队下重现）。
            # 直接走下方拒绝分支，待旧节点终态后由调用方重派。
            # Issue #7120：编码在途互斥同为硬互斥（入队会再落一条在途编码事件）。
            # Issue #6892 回归：append_guarded_a2a_event 的返回契约是 (kind, value)
            # —— kind=ok 时 value 是事件 seq（int），只有拒绝类 kind 才是 dict。
            # 此处一律按 dict 取 mutex_reason 会在正常落库路径抛 AttributeError，
            # 使每个走门禁落库的 /api/a2a 请求必崩，且事件停在 running 僵尸。
            # 先回收 seq：后续排队/派发段若再抛异常，兜底也能把事件置 failed。
            if isinstance(_guard_result, int):
                seq = _guard_result
            _guard_dict = _guard_result if isinstance(_guard_result, dict) else {}
            _guard_mutex_reason = (
                str(_guard_dict.get("mutex_reason") or "")
                if isinstance(_guard_dict, dict) else "")
            if (_guard_kind == "cross_channel_active" and _queue
                    and _guard_mutex_reason not in (ISSUE_NODE_INFLIGHT_REASON,
                                                    CODING_NODE_INFLIGHT_REASON)):
                # Issue #5119 P2：显式 queue=true 时不硬拒跨通道冲突，落 queued 行，
                # 等持守卫的前序终态后由 drain 补派（避免合法 handoff 断链）。
                _holder_seq = int(_guard_dict.get("seq") or 0)
                if _holder_seq > 0:
                    # Issue #6540：qa 复审排队时须随队列 payload 透传复审门禁标记，
                    # 否则 drain 补派后丢失 rectification_source 审计留痕。
                    _qa_queue_markers = dict(_qa_gate_markers)
                    if agent_name == "qa" and _qa_review_gate:
                        _qa_queue_markers.update(
                            qa_review_gate_markers(_qa_review_gate))
                    _qseq = _enqueue_a2a_queued(
                        repo_key, issue_number, agent_name,
                        repository=repository, account=account,
                        pr_number=pr_number, context=context,
                        carried_context=carried_context,
                        target_scene_id=target_scene_id,
                        engine_config=engine_config,
                        ref_seq=_a2a_ref_seq, idem_key=_idem_key,
                        fingerprint=_fingerprint, context_key=_a2a_ctx_key,
                        existing_seq=_holder_seq, reason="cross_channel_active",
                        runtime_id=runtime_id, backend=backend,
                        skill_name=skill_name, skill_id=skill_id,
                        skill_path=skill_path, evt=evt,
                        summary=f"A2A: → {agent_name} (queued: cross_channel_active)",
                        blocking_seqs=[_holder_seq],
                        qa_verdict_markers=_qa_queue_markers,
                        compensation_info=_compensation_info)
                    if _qseq < 0:
                        _bind_sync_claim(-_qseq, status="queued")
                        return _a2a_stamp_degraded(_a2a_attach_compensation_notice(
                            _queued_a2a_response(
                                agent_name, issue_number, reason="cross_channel_active",
                                scene_id=_event_scene, existing_seq=_holder_seq,
                                queue_seq=-_qseq, idempotent=True,
                                source_seq=_source_seq,
                                message="same context already queued; existing queued "
                                        "event returned"),
                            _compensation_info), _a2a_degraded)
                    if not _qseq:
                        _release_sync_claim()
                        return _a2a_stamp_degraded(_a2a_event_store_failed_response(
                            _source_seq, agent=agent_name,
                            detail=({"issue_number": native_issue_number(issue_number)}
                                    if issue_number else {})), _a2a_degraded)
                    _bind_sync_claim(_qseq, status="queued")
                    log.info(f"A2A: queued behind cross_channel_active "
                             f"(issue=#{issue_number} agent={agent_name} "
                             f"queue_seq={_qseq} holder_seq={_holder_seq})")
                    return _a2a_stamp_degraded(_a2a_attach_compensation_notice(
                        _queued_a2a_response(
                            agent_name, issue_number, reason="cross_channel_active",
                            scene_id=_event_scene, existing_seq=_holder_seq,
                            blocking_seqs=[_holder_seq], queue_seq=_qseq,
                            source_seq=_source_seq,
                            message="same issue+agent stage is running from another trigger "
                                    "channel; this handoff is queued and will be dispatched "
                                    "automatically after that event reaches a terminal state"),
                        _compensation_info), _a2a_degraded)
            if _guard_kind in ("duplicate_key", "active_dispatch",
                               "duplicate_fingerprint", "cross_channel_active"):
                # 门禁未派发本次交办 → 释放锚占位，避免空占位挡住后续重派。
                _release_sync_claim()
                return _a2a_stamp_degraded(_a2a_attach_compensation_notice(
                    _a2a_guard_skip_response(
                        repo_key, _event_anchor, agent_name, _event_scene,
                        _guard_kind, _guard_result), _compensation_info),
                    _a2a_degraded)
            seq = _guard_result
        else:
            _force_guard_claimed = False
            if issue_number and _force:
                # Issue #5119 P1：force 允许越过门禁，但不能静默复现双通道重叠。
                # 仍尝试抢占阶段守卫：抢到则落库后回填 seq（后续非 force 派发可见）；
                # 抢不到（已有 issue_updated/a2a 在跑）显式落豁免审计后照常强制派发。
                from src.api.a2a_dispatch_guard import (
                    claim_stage_guard_or_record_override)
                from src.api.event_store import (
                    update_event_guard_seq, release_event_guard)
                _force_guard_claimed, _ = \
                    claim_stage_guard_or_record_override(
                        repo_key, issue_number, agent_name)
            seq = append_event(
                repo_key=repo_key,
                event_type="a2a_event",
                title=_a2a_title,
                issue_id=_event_anchor_ref or "#0",
                source="a2a",
                agent_type=agent_name,
                actor=account,
                summary=f"A2A: → {agent_name}",
                payload=_a2a_payload,
                status="running",
                scene_id=_event_scene,
                entity_type=("pull_request" if _pr_anchor else ""),
                idempotency_key=_idem_key,
                skill=skill_name,
            )
            if _force_guard_claimed:
                if int(seq or 0) > 0:
                    update_event_guard_seq(
                        repo_key, f"#{issue_number}", agent_name, int(seq))
                else:
                    release_event_guard(
                        repo_key, f"#{issue_number}", agent_name, 0)
        if seq < 0:
            # Issue #544 L2：并发窗口内撞唯一索引 → 返回已有事件（与前置查询同语义）
            _bind_sync_claim(-seq)
            _dup = find_event_by_idempotency_key(repo_key, _idem_key) or {
                "seq": -seq,
                "status": "",
                "agent_type": agent_name,
                "issue_id": _event_anchor_ref,
            }
            log.info(f"A2A: idempotent race hit key={_idem_key} seq={-seq}, return existing event")
            return _a2a_stamp_degraded(_a2a_idempotent_hit_response(
                _dup, agent_name=agent_name, source_seq=_source_seq), _a2a_degraded)
        if not seq:
            _release_sync_claim()
            log.error(f"A2A: append_event returned 0, cannot create event for agent={agent_name}, issue=#{issue_number}")
            return _a2a_stamp_degraded(_a2a_event_store_failed_response(
                _source_seq, agent=agent_name,
                detail=({"issue_number": native_issue_number(issue_number)}
                        if issue_number else {})), _a2a_degraded)
        if _issue_sync_anchor and int(seq) > 0:
            _bind_sync_claim(seq)
            log.info(f"A2A #7007: issue-sync anchor bound "
                     f"key={_issue_sync_anchor.get('key')} seq={seq}")
        log.info(f"A2A: event created, seq={seq}")

        # Issue #2741：重派成功 → 旧终态事件标记 superseded 留痕（含 superseded_by_seq）。
        if _replay_supersede_seq and seq > 0:
            _a2a_supersede_old_event(
                repo_key, _replay_supersede_seq, seq,
                "force replay terminal idempotency key" if _force
                else "default replay terminal idempotency key")

        # Issue #2792：跳步事件已落库 → 在 Issue 上向用户显式提醒（失败不阻断交办）。
        # Issue #5183：合法跳步白名单（部署/发布类）只落事件链，不发用户提醒。
        if _skipped_nodes and not _legal_skip:
            await _notify_skipped_nodes(
                repo_key, repository, issue_number, agent_name,
                _skipped_nodes, scene_id=_event_scene, source_seq=seq)

        # Issue #1770：短时间窗内同 Issue/PR 锚点同目标 agent 多次派发 → 告警日志。
        if _event_anchor:
            try:
                from src.api.a2a_dispatch_guard import detect_dispatch_storm
                detect_dispatch_storm(repo_key, _event_anchor, agent_name, upcoming=0)
            except Exception as _storm_e:
                log.warning(f"A2A #1770: storm detection failed: {_storm_e}")

        # 请求级三态：显式 false 必须保留（覆盖 env=1），未传才交给环境变量。
        from src.domains.runtime.engine.takeover_window import request_allow_queue
        _allow_queue_req = request_allow_queue(body.allow_queue, body.payload)
        _dispatch_result = run_a2a_dispatch(
            repo_key, seq, agent_name, evt,
            skill_name=skill_name, skill_id=skill_id, skill_path=skill_path,
            runtime_id=runtime_id or 0, backend=backend,
            # Issue #5129：PR 锚点按 #pr_<n> 维度派发；issue_number 语义保持真实 Issue 号。
            issue_number=issue_number, repository=repository,
            ref_seq=_a2a_ref_seq,
            # Issue #2816 复审：入口已按 _force 做过终态短路；派发入口的同款
            # 复查必须继承 force 语义，否则人工强制派发会在第二道门被拦回。
            # 同时透传入口已算好的 guard 结果，避免在事件循环内二次同步读 VCS。
            force=bool(_force),
            guard_state=(_terminal if (issue_number and not _force) else None),
            allow_queue=_allow_queue_req,
            queue_requested=bool(_queue),
            queue_explicit=_queue_explicit,
        )
        return _a2a_stamp_degraded(_a2a_attach_compensation_notice(
            _augment_a2a_dispatch_response(
                _dispatch_result, agent_name, _event_anchor, source_seq=_source_seq,
                skipped_nodes=_skipped_nodes, qa_gate=_qa_dispatch_gate,
                repo_key=repo_key),
            _compensation_info), _a2a_degraded)
    except _SkillBindingError as _sbe:
        # Issue #6820 A：错档在任务入队前拒绝，返回可重试结构化信封，不落普通 failed。
        log.warning(f"A2A: skill dispatch binding mismatch rejected before enqueue: {_sbe}")
        return _a2a_stamp_degraded(_a2a_skip_binding_mismatch(
            _sbe, agent=agent_name, source_seq=_source_seq), _a2a_degraded)
    except Exception as e:
        log.warning(f"A2A: failed to start agent execution: {e}")
        # 事件已创建（running）但执行启动失败 → 立即置 failed，防卡 running 僵尸
        # Issue #418：try 兜底早退统一走 _fail_event（原裸 update_event_status 无诊断字段）
        if seq:
            try:
                from src.domains.runtime.pipeline.event_pipeline import _fail_event
                from src.domains.runtime.engine.a2a_dispatch_compensate import (
                    manual_redispatch_hint)
                _fail_event(
                    seq, f"A2A 派发启动异常: {str(e)[:150]}",
                    diag={"phase": "dispatch", "code": "a2a_dispatch_exception",
                          # Issue #6003：入口启动异常未经过补偿，只标人工重派，
                          # compensation_attempted=False 避免谎称「自动补偿已用尽」。
                          "manual_redispatch_required": True,
                          "compensation_attempted": False,
                          "compensation_exhausted": False,
                          "suggested_command": manual_redispatch_hint(seq)})
            except Exception:
                pass
        _startup_error = e

    if _startup_error is not None:
        # Issue #7247：启动异常一律按 failed 回报，不再退化到 ok/seq=0。事件已创建
        # （seq>0）时保留 event_seq 并回读 failure_info；事件未创建（seq=0）时标
        # dispatch_outcome=not_dispatched，调用方据此区分「已派发但失败」与「未派发」。
        _failed_seq = int(seq or 0)
        return _a2a_stamp_degraded(_a2a_attach_compensation_notice(
            _augment_a2a_dispatch_response(
                # Issue #7269：失败信封必须自带 `ok=false` 与 `reason`，调用方
                # 只读顶层即可判定失败并定位异常类型，不必回查 failure_info。
                {"status": "failed", "seq": _failed_seq, "agent": agent_name,
                 "source_seq": _source_seq, "handoff_seq": _failed_seq,
                 "ok": False,
                 "reason": f"{type(_startup_error).__name__}: {str(_startup_error)[:200]}",
                 "error": f"A2A 派发启动异常: {str(_startup_error)[:150]}",
                 "error_code": "a2a_dispatch_exception"},
                agent_name, _event_anchor,
                source_seq=_source_seq, repo_key=repo_key), _compensation_info),
            _a2a_degraded)

    return _a2a_stamp_degraded(_a2a_attach_compensation_notice(
        {"status": "ok", "seq": seq, "agent": agent_name,
         "source_seq": _source_seq,
         "handoff_seq": int(seq or 0),
         "handoff_result": _handoff_result_of("ok", seq)}, _compensation_info),
        _a2a_degraded)
