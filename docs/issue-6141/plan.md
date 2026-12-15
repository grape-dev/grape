# Issue #6141 Plan — sre 推进条件放宽

## 判定口径
「阶段未到 sre 且 Issue 未被标记为已发布」：
- 阶段 `sre` / `done` → 已进入/完成发布，跳过（幂等）。
- 存在已完成 sre 事件（部署/验收落盘）或发布子单 `release_result` 非空 → 已发布，跳过（幂等）。
- `cancelled` / `failed` 终态 → 不放宽。
- 其余（含自动关单收口成的 `pending_review`、`completed/issue_closed`）→ 待发布。

## 实现
1. `issues_center.issue_pending_release(repo_key, issue_number)`：统一「待发布」判定（阶段 + 状态 + 已完成 sre 事件 + release_result）。
2. `event_pipeline._merged_release_pending(repo_key, issue_id, stage_info)`：merged 专用封装；普通 `pending_review`（人工审核点、非自动关单 `owner_agent!=issue_closed`）维持原逻辑。
3. 路由：`pull_request_merged` 在阶段矩阵无路由且为「自动关单 `pending_review` + 待发布」时补路由到 sre。
4. 推进块（原 `stage == "qa"`）：改用 `_merged_release_pending`，覆盖自动关单形态并幂等跳过已发布。
5. A2A 门禁：`_block_code == issue_closed` 且目标 `sre`，且 `pr_issue_auto_close.was_autoclosed_on_merge` 为真并待发布 → 定向放行。

## 风险控制
- 普通 pending_review（未关单）不改变路由，保证「未关闭 Issue 走原逻辑」。
- 已完成 sre 事件 / release_result 落盘后不再放宽，避免重复部署。
- 门禁放宽限定 `agent=sre` + 合入自动关单（reason=merged）；人工关闭/误提前关闭不放宽。
- 探针异常一律 fail-closed（保守不放宽）。