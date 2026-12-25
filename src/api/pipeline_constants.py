"""流水线/A2A 共享常量（Issue #2050）。

原先 confirm_minutes 默认值、issue 终态集合、handoff 目标来源与返回值在
``patrol.py`` / ``pipeline_status.py`` / ``routes/webhook.py`` 各写一份并已漂移
（例如 pipeline_status 的终态集合含 cancelled，patrol 侧口径不一致）。此处单源
定义，三个模块统一引用，避免后续再次分叉。
"""
from __future__ import annotations

import re

from src.kernel.agent_roles import ROLES, role_to_legacy

# 断链确认窗默认值（meta patrol:confirm_minutes 的代码默认；单位：分钟）
DEFAULT_CONFIRM_MINUTES = 10

# Issue #6540：「未改代码」语义单源判据。QA 同 head 整改豁免
# （a2a_dispatch_idempotency）与工序类派发放行（qa_verdict_dispatch_guard）
# 共用同一正则，同义文本判据一致。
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

# issue 生命周期终态（issue.stage / issue.status 口径）
TERMINAL_ISSUE_STAGES = ("done", "pending_review", "cancelled")
# Issue #4238：需求层失败态（展示「失败待处置」）。与组织聚合目标态
# ``_ORG_AGG_TERMINAL_TARGETS`` 的 failed 语义无关，此处只描述 issue.status。
FAILED_ISSUE_STATUS = "failed"
# issue/task 状态终态（agent_tasks.status / issue.status 口径）
# Issue #4238：failed 为需求层终态（失败待处置），巡检/自动补偿不得再派发。
TERMINAL_TASK_STATUSES = ("completed", "cancelled", "pending_review", FAILED_ISSUE_STATUS)
# 「等用户」暂停态：既非终态，也不代表流水线停滞/断链（人工等待中，禁止自动重派发）
PAUSED_ISSUE_STATUSES = ("awaiting_input",)
# 人工处置可恢复/可收敛的 issue.status 集合（new_carrier/reassign/close 共用单源）
# Issue #4238：failed 纳入可恢复集合——重派/人工处置可回 processing。
RESUMABLE_ISSUE_STATUSES = (
    ("active", "processing") + PAUSED_ISSUE_STATUSES + ("pending_review",)
    + (FAILED_ISSUE_STATUS,)
)
# 允许被置为人工态（暂停）的起始状态：避免把已完成/已取消单据拉回。
# Issue #2816 复审：pending_review 亦是终态载体可命中的在途状态，命中后同样要落
# 「stage 置人工态」，故纳入可标记集合（completed/cancelled 仍排除）。
MARKABLE_PAUSE_STATUSES = ("active", "processing", "pending_review")
# 人工态 stage 口径（与暂停 status 同名，供 patrol/UI 直接识别「等用户」）
MANUAL_ISSUE_STAGE = PAUSED_ISSUE_STATUSES[0]

# A2A/人工处置可派发的 agent 白名单（单源：入口校验、改派校验共用）
DISPATCHABLE_AGENTS = tuple(role_to_legacy(r) for r in ROLES)

# Issue #2508：终态重放拦截词表（事件口径）——仅 completed/cancelled 不可重放，
# failed/timeout 保持既有失败重试语义。任务口径以 service.TASK_TERMINAL_STATUSES
# 为单源、调用处显式排除 failed/timeout_failed（见 event_store/auth_token）。
REPLAY_BLOCKING_EVENT_STATUSES = ("completed", "cancelled")
TERMINAL_EVENT_REPLAY_REASON = "terminal_event_replay"
REISSUE_EVENT_PAYLOAD_KEY = "_reissue"

# 流水线「段」事件：一次 agent 执行对应一条 a2a_event；跨场景移交另有
# cross_scene_handoff 标记，但段本身仍以 a2a_event 计量。
PIPELINE_SEGMENT_EVENT_TYPES = ("a2a_event",)
# 明确不参与「是否有新段」判定的审计/元数据事件（防 admin 操作永久抑制停滞）。
NON_PIPELINE_EVENT_TYPES = ("admin_action", "assignee_changed")

# resolve_handoff_target 的来源标签（替代散落的魔法字符串）
TARGET_SOURCE_TEXT = "text"
TARGET_SOURCE_LEGACY_TEXT = "legacy_text"
TARGET_SOURCE_PIPELINE = "pipeline"
TARGET_SOURCE_TERMINAL = "terminal"
TARGET_SOURCE_NOT_HANDOFF = "not_handoff"
TARGET_SOURCE_UNKNOWN = ""

# 结构化 handoff 返回值（POST /api/a2a 的 handoff_result）
HANDOFF_RESULT_OK = "ok"
HANDOFF_RESULT_FAILED = "failed"
HANDOFF_RESULT_REJECTED = "rejected"
# Issue #6386：closed Issue 派发回落留证（显式区分「交办成功」与「已回落留证」）
HANDOFF_RESULT_PENDING_REVIEW = "pending_review"
# 回落留证响应里标识「已回落」的字段名；取值复用 HANDOFF_RESULT_PENDING_REVIEW。
HANDOFF_FALLBACK_FIELD = "fallback"

# Issue #5290：建单同标题查重「终态放行」词表单源。
# issue.status 已终态（completed/cancelled/failed）命中后，同标题复跑不应再 409；
# pending_review 仍属在途（与 RESUMABLE_ISSUE_STATUSES 口径一致），不得纳入。
DEDUP_TERMINAL_ISSUE_STATUSES = ("completed", "cancelled", FAILED_ISSUE_STATUS)
# 驱动任务终态失败（agent_tasks.status 口径）：pipeline failed 不会关闭 VCS issue，
# issue.status 可能仍是 processing，需叠加任务终态才能放行回归复跑。
DEDUP_TERMINAL_TASK_STATUSES = ("failed", "timeout_failed")
# Issue #6133：QA 会话被基础设施中断（SIGHUP/sandbox_evict/exit_code=-1）时，
# 结论归一为可重试的 ``infra_error``；下游统一按该原因码阻断 coding 整改重派。
# 单源定义，qa_gate / watchdog / A2A 派发门禁 / webhook 共用，避免字面量漂移。
QA_VERDICT_INFRA_ERROR = "infra_error"
QA_INFRA_ERROR_RETRY_REASON = "qa_infra_error_retry"
# Platform policy gate rejection (prompt injection / command guard) is a
# deterministic terminal, not a QA review finding: no QA-fail annotation and no
# coding remediation dispatch.  Single source shared by qa_gate / guard / webhook.
QA_VERDICT_POLICY_BLOCKED = "policy_blocked"
QA_POLICY_BLOCKED_REASON = "policy.policy_blocked"
# Issue #6939：含未闭环 Critical/must-fix 的 pass。统计/展示侧按 pass 计，
# 派发去重门禁按「必修未闭环」计（不再仅凭 pass 阻断 coding 修复）。
QA_VERDICT_PASS_WITH_MUSTFIX = "pass_with_mustfix"
