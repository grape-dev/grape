from __future__ import annotations

import re

from src.kernel.agent_roles import ROLES, role_to_legacy

DEFAULT_CONFIRM_MINUTES = 10

NO_CODE_CHANGE_RE = re.compile(
    r"(未[^。\n；;]{0,16}?代码[^。\n；;]{0,6}(?:改动|变更|修改|change)"
    r"|未[^。\n；;]{0,6}(?:改动|修改|变更)[^。\n；;]{0,8}?代码"
    r"|不[^。\n；;]{0,6}(?:改|修改|改动)[^。\n；;]{0,6}代码"
    r"|无[^。\n；;]{0,6}代码[^。\n；;]{0,6}(?:改动|变更|修改)"
    r"|no[ _-]?code[ _-]?changes?"
    r"|without[ _-]?(?:any[ _-]?)?code[ _-]?changes?"
    r"|docs?[ _-]?only)",
    re.IGNORECASE,
)

TERMINAL_ISSUE_STAGES = ("done", "pending_review", "cancelled")
FAILED_ISSUE_STATUS = "failed"
TERMINAL_TASK_STATUSES = ("completed", "cancelled", "pending_review", FAILED_ISSUE_STATUS)
PAUSED_ISSUE_STATUSES = ("awaiting_input",)
RESUMABLE_ISSUE_STATUSES = (
    ("active", "processing") + PAUSED_ISSUE_STATUSES + ("pending_review",)
    + (FAILED_ISSUE_STATUS,)
)
MARKABLE_PAUSE_STATUSES = ("active", "processing", "pending_review")
MANUAL_ISSUE_STAGE = PAUSED_ISSUE_STATUSES[0]

DISPATCHABLE_AGENTS = tuple(role_to_legacy(r) for r in ROLES)

REPLAY_BLOCKING_EVENT_STATUSES = ("completed", "cancelled")
TERMINAL_EVENT_REPLAY_REASON = "terminal_event_replay"
REISSUE_EVENT_PAYLOAD_KEY = "_reissue"

PIPELINE_SEGMENT_EVENT_TYPES = ("a2a_event",)
# 明确不参与「是否有新段」判定的审计/元数据事件（防 admin 操作永久抑制停滞）。
NON_PIPELINE_EVENT_TYPES = ("admin_action", "assignee_changed", "review_point")

TARGET_SOURCE_TEXT = "text"
TARGET_SOURCE_LEGACY_TEXT = "legacy_text"
TARGET_SOURCE_PIPELINE = "pipeline"
TARGET_SOURCE_TERMINAL = "terminal"
TARGET_SOURCE_NOT_HANDOFF = "not_handoff"
TARGET_SOURCE_UNKNOWN = ""

HANDOFF_RESULT_OK = "ok"
HANDOFF_RESULT_FAILED = "failed"
HANDOFF_RESULT_REJECTED = "rejected"
HANDOFF_RESULT_PENDING_REVIEW = "pending_review"
HANDOFF_FALLBACK_FIELD = "fallback"

DEDUP_TERMINAL_ISSUE_STATUSES = ("completed", "cancelled", FAILED_ISSUE_STATUS)
DEDUP_TERMINAL_TASK_STATUSES = ("failed", "timeout_failed")
QA_VERDICT_INFRA_ERROR = "infra_error"
QA_INFRA_ERROR_RETRY_REASON = "qa_infra_error_retry"
QA_VERDICT_POLICY_BLOCKED = "policy_blocked"
QA_POLICY_BLOCKED_REASON = "policy.policy_blocked"
QA_VERDICT_PASS_WITH_MUSTFIX = "pass_with_mustfix"

TASK_NEXT_STEP_VALUES = (
    "a2a_coding",
    "cross_scene_handoff",
    "reply_comment",
    "a2a_need_clarify",
    "done",
)
TASK_NEXT_STEP_EXTRA_VALUES = ("wait_for_dispatch",)
TASK_NEXT_STEP_AGENT_VALUES = tuple(
    f"a2a_{agent}" for agent in DISPATCHABLE_AGENTS
)
TASK_NEXT_STEP_ALLOWED_VALUES = tuple(dict.fromkeys(
    TASK_NEXT_STEP_VALUES + TASK_NEXT_STEP_EXTRA_VALUES + TASK_NEXT_STEP_AGENT_VALUES
))

TASK_VERDICT_PASS = "pass"
TASK_VERDICT_FAIL = "fail"
TASK_VERDICT_BLOCKED = "blocked"
TASK_VERDICT_SKIPPED = "skipped"
TASK_VERDICT_VALUES = (
    TASK_VERDICT_PASS,
    QA_VERDICT_PASS_WITH_MUSTFIX,
    TASK_VERDICT_BLOCKED,
    TASK_VERDICT_FAIL,
    TASK_VERDICT_SKIPPED,
    QA_VERDICT_INFRA_ERROR,
    QA_VERDICT_POLICY_BLOCKED,
)
TASK_VERDICT_PASSING_VALUES = (
    TASK_VERDICT_PASS,
    QA_VERDICT_PASS_WITH_MUSTFIX,
)
TASK_VERDICT_BLOCKING_VALUES = (
    TASK_VERDICT_BLOCKED,
    TASK_VERDICT_FAIL,
    QA_VERDICT_INFRA_ERROR,
    QA_VERDICT_POLICY_BLOCKED,
)
