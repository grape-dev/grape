# Task: Issue #7616

> **敏感信息声明**：本文不含真实 IP/域名/密码/账号/令牌（一律 `<xxx>` 占位；仓库名用 `<owner>/<repo>`）。

- [x] pipeline 段状态统一以 events.status 为权威并补 status_source/as_of
- [x] 回归覆盖终态刷新与快照残留（seq=289965 / `<owner>/<repo> #198`）
- [x] 文档更新（help/api/11-issues.md）
- [ ] 自审查 + 敏感增量扫描 + 七项电池
- [ ] 建 PR + Issue 评论 + A2A QA