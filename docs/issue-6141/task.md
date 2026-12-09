# Issue #6141 Task

- [x] 新增 `issues_center.issue_pending_release` 待发布判定（阶段/状态/已完成 sre 事件/release_result）。
- [x] `event_pipeline`：新增 `_merged_release_pending`，路由补齐 merged + 自动关单 `pending_review` → sre。
- [x] `event_pipeline`：推进块条件由 `stage == "qa"` 放宽为「阶段未到 sre 且未发布」，幂等跳过已发布。
- [x] `pr_issue_auto_close.was_autoclosed_on_merge`：识别合入自动关单（reason=merged）。
- [x] `webhook` A2A 门禁：对合入自动关单且待发布的 sre 交办定向放行。
- [x] 新增测试覆盖：自动关单后 sre 推进、幂等跳过已发布、普通 pending_review 回归、A2A 门禁。