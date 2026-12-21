# Task: Issue #7056

- [x] 子项 1：`pulls comments create` 405 默认回退关联 Issue（`degraded` / `comment_target`），显式 `allow_merged_fallback=false` 才 fail-closed（`pr_comment_channel_closed`）
- [x] 子项 2：`issues pending-review` 403 统一 `error_code` + `next_step`（scope / repo / takeover / owner / agent）
- [x] 子项 3：`pr_subscription_a2a_disabled` 回执追加 `degraded_actions`
- [x] 子项 4：分支守卫输出区分 `guard=fail-open (skipped)` 与 `guard=passed`
- [x] 文档：`openspec-review-runbook.md` Step 4 + CLI 契约登记 405 / 已合入 MR 评论通道关闭
- [x] 测试：405 开关与默认、pending-review 403、A2A degraded_actions、分支守卫标记