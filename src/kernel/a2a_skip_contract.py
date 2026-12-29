from __future__ import annotations

A2A_SKIP_REASONS = frozenset({
    "queued",
    "issue_closed",
    "issue_closed_prematurely",
    "issue_status_drift",
    "task_cancelled",
    "task_failed",
    "folded_terminal",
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
    "downstream_running",
    "active_dispatch",
    "duplicate_key",
    "duplicate_fingerprint",
    "duplicate_a2a",
    "duplicate_handoff",
    "issue_sync_already_handed_off",
    "cross_channel_active",
    "duplicate_same_source",
    "duplicate_root_cause",
    "dedup_by_reviewed_head",
    "already_dispatched",
    "already_taken_over",
    "terminal_event_replay",
    "window_passed",
    "qa_verdict_duplicate",
    "qa_verdict_head_aligned",
    "qa_verdict_infra_error_retry",
    "qa_verdict_inconclusive",
    "qa_verdict_mustfix_duplicate",
    "qa_verdict_baseline_evidence_duplicate",
    "qa_review_same_head_duplicate",
    "qa_review_downstream_coding_active",
    "target_repo_capability_mismatch",
    "target_repo_fallback_issue",
    "target_repo_requirements_unverified",
    "watchdog_redispatch_terminal",
    "watchdog_redispatch_delivered",
    "watchdog_redispatch_limit",
    "redispatch_context_empty",
    "qa_infra_error_retry",
    "dispatch_failed",
    "processing_failed",
    "event_store_failed",
    "terminal_sre_skipped",
    "terminal_sre_skip_finalize_failed",
    "needs_human_terminal",
    "needs_human_terminal_intersect",
    "trigger_pipeline_false",
    "unregistered_skip_reason",
})

A2A_UNREGISTERED_SKIP_REASON = "unregistered_skip_reason"


def is_registered_skip_reason(reason: str) -> bool:
    return normalize_skip_reason(reason, marker_on_unregistered=False) != ""


def normalize_skip_reason(reason: str, *, marker_on_unregistered: bool = True) -> str:
    raw = str(reason or "").strip()
    if raw in A2A_SKIP_REASONS:
        return raw
    return A2A_UNREGISTERED_SKIP_REASON if marker_on_unregistered else ""
