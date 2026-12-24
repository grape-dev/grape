"""A2A handoff ``skipped`` 取值白名单（Issue #6871）。

调用方按 ``skipped`` 归类「无需派发」，因此该字段必须是封闭枚举：新增取值先
在此登记，未登记取值由响应构造器按失败信封收口（``handoff_result=failed`` +
非 2xx），不得作为 skipped 静默透传——否则一次拼写错误会被下游当成「已跳过、
不用重试」而永久丢单。

集合同时覆盖两条 surfaced 路径：``POST /api/a2a`` 的 skip 信封
（``_a2a_skip_response``）与派发结果直传（``run_a2a_dispatch`` /
``_augment_a2a_dispatch_response`` / 折叠短路）。``queued`` 落在同一字段但不是
拒绝语义，是排队标记（``handoff_result=ok``）。
"""
from __future__ import annotations

# 全部可出现在 a2a handoff 响应 ``skipped`` 字段的取值。
A2A_SKIP_REASONS = frozenset({
    # ── 派发成功但排队（queued 标记，非拒绝）──
    "queued",
    # ── 状态门 / 生命周期拒发 ──
    "issue_closed",
    "issue_closed_prematurely",
    "issue_status_drift",
    "task_cancelled",
    "task_failed",
    "folded_terminal",
    # ── 场景 / 目标校验 ──
    "not_in_scene",
    "node_disabled",
    "skill_unresolvable",
    "skill_binding_mismatch",
    "target_scene_not_found",
    "target_scene_not_in_repo",
    "target_scene_missing_node",
    "agent_disabled",
    "repo_mismatch",
    "pr_subscription_a2a_disabled",
    "sre_subscribed",
    "forward_skip_rejected",
    # ── 去重 / 在途 / 接管门禁 ──
    "downstream_running",
    "active_dispatch",
    "duplicate_key",
    "duplicate_fingerprint",
    "duplicate_a2a",
    "duplicate_handoff",
    "issue_sync_already_handed_off",
    "cross_channel_active",
    "duplicate_same_source",
    # 历史兼容：Issue #5220 的在途根因复核移除后，本取值已无生产者；保留它只为
    # 兼容历史 event_skipped / 响应回放记录，勿再新增写入方。
    "duplicate_root_cause",
    "dedup_by_reviewed_head",
    "already_dispatched",
    "already_taken_over",
    "terminal_event_replay",
    "window_passed",
    # ── QA verdict / 复审门禁 ──
    "qa_verdict_duplicate",
    "qa_verdict_head_aligned",
    "qa_verdict_infra_error_retry",
    "qa_verdict_inconclusive",
    "qa_verdict_mustfix_duplicate",
    "qa_review_same_head_duplicate",
    "qa_review_downstream_coding_active",
    # ── 目标实现仓能力 ──
    "target_repo_capability_mismatch",
    "target_repo_fallback_issue",
    "target_repo_requirements_unverified",
    # ── watchdog 自动重派守卫短路（点击中即无新派发）──
    # PIPELINE_TERMINAL_REASON / DELIVERY_TERMINAL_REASON /
    # REDISPATCH_LIMIT_REASON / CONTEXT_EMPTY_REASON（watchdog_redispatch_guard）
    # 与 QA_INFRA_ERROR_RETRY_REASON（pipeline_constants）由终态短路直接写入
    # 响应的 skipped，不经 _a2a_skip_response；此处登记使直传路径同样落在枚举内。
    "watchdog_redispatch_terminal",
    "watchdog_redispatch_delivered",
    "watchdog_redispatch_limit",
    "redispatch_context_empty",
    "qa_infra_error_retry",
    # ── 派发链路失败（同构造器输出，非 skipped 成功语义）──
    "dispatch_failed",
    "processing_failed",
    "event_store_failed",
    "terminal_sre_skipped",
    "terminal_sre_skip_finalize_failed",
    # ── 终态载体折叠 ──
    "needs_human_terminal",
    "needs_human_terminal_intersect",
    "trigger_pipeline_false",
    # ── 白名单自身的失败收口标记（非业务跳过）──
    "unregistered_skip_reason",
})

# 未登记取值收口成的稳定原因码（调用方据此识别「服务端契约缺陷」而非业务跳过）。
A2A_UNREGISTERED_SKIP_REASON = "unregistered_skip_reason"


def is_registered_skip_reason(reason: str) -> bool:
    """``skipped`` 取值（去空白后）是否已登记在白名单内。"""
    return normalize_skip_reason(reason, marker_on_unregistered=False) != ""


def normalize_skip_reason(reason: str, *, marker_on_unregistered: bool = True) -> str:
    """把 ``skipped`` 取值归一到封闭枚举。

    去空白后登记取值原样返回；未登记或空值在 ``marker_on_unregistered`` 时返回
    ``A2A_UNREGISTERED_SKIP_REASON``（响应输出口径），否则返回空串（仅判定口径）。
    输出与校验共用同一归一化，避免「带空白的登记码通过校验却违反 enum」。
    """
    raw = str(reason or "").strip()
    if raw in A2A_SKIP_REASONS:
        return raw
    return A2A_UNREGISTERED_SKIP_REASON if marker_on_unregistered else ""
