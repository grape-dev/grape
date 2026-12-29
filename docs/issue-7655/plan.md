# Issue #7655 方案

## 状态迁移
`src/domains/runtime/issues_center.py`
- `_TASK_STATUS_FLOWS["cancelled"]` 增加 `processing`，使矩阵反向派生的
  `issue_transition_sources("processing")` 纳入 cancelled，`issues reactivate`
  自然承接。
- `reactivate_issue` 对 cancelled 单列：交付终态（`is_issue_delivery_terminal`）
  返回 `terminal_delivery_suppressed`；VCS Issue 已关闭但无 merged PR（非交付终态）
  按 `issue_closed` 抑制，与派发门禁同口径；否则 `_reactivate_cancelled` 走
  `_resume_issue_rows(("cancelled",), fallback_pending_review_stage=True)` 单源迁移
  清 `completed_reason/completed_at`，并由 pending_review/awaiting_input 取消的
  Issue 回落 stage、同步 `set_issue_stage`。只翻状态、不隐式重派，重跑由 A2A 幂等重放承担。

## A2A 同键重跑
`src/domains/runtime/a2a_dispatch.py`
- 取消门禁（生命周期门禁与 `_a2a_issue_cancelled` 门禁）在 cancelled 时探测请求
  幂等键是否命中**同 Issue、同 Agent** 的可重派终态事件；命中则放行
  （`_cancelled_idem_replay`），否则维持原拒绝。
- 鉴权后的幂等重放分支：命中 failed/cancelled/superseded 旧事件派生新轮次键后，
  若 Issue 仍处于 cancelled 统一调用 `reactivate_issue` 拉回 processing，再正常重派。

## 409 指引
`src/domains/runtime/routes/issues.py`
- `_terminal_resume_hint`：completed → user-only `grape issues reopen`；
  cancelled → 会话可调用的 `grape issues reactivate`，`allowed_transitions` 含 processing。

## 契约
route 描述变更同步 `src/api/frontend/shell/openapi.json`（仅相关 operation 描述）。

## 测试
- `tests/runtime/test_issues_awaiting.py`：cancelled 409 指引改指 reactivate；
  reactivate cancelled → processing；交付终态抑制。
- `tests/runtime/test_issue_7655_cancelled_replay.py`：同键重跑解除 cancelled；
  无幂等键的取消信号仍拒绝。