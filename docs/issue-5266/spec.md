# Spec: Issue #5266 — worktree reset 恢复链路的 dirty.patch 自动对账

> 目标分支：weekly-mys

## Objective
worktree 任务终态 reset 后，恢复链路在回放红线提交之外，自动对账 archive 的
dirty.patch——自动 `git apply` 或注入结构化「待 apply」行动项，并产出可回溯回执。
成功（clean）/ 冲突（conflict）均有回执；冲突保留现场并显式告警、不静默丢弃。

## In Scope
- reset 恢复链路（`ensure_issue_worktree` 红线 commit 回放之后）增加 dirty.patch 对账。
- 自动 `git apply`；冲突 `git apply --reject` 保留 `.rej` 现场。
- 回执写回重置记录 + 归档 manifest；下一轮 `inject_reset_context` 注入结构化行动项。
- 幂等：已 applied / 空补丁 / 无归档安全跳过。
- 干净命中 / 冲突两类自动化测试。

## Out of Scope
- 不改 dirty.patch 归档格式与 archive 生成逻辑。
- 不改红线提交回放策略与终态判定语义。
- 不改 Agent 侧提示词/技能文档。

## Acceptance Criteria
- [ ] reset 后 dirty.patch 可被自动 apply 或产出明确待 apply 行动项，Agent 无需解析环境变量。
- [ ] 成功/冲突均产生可回溯回执（patch 路径、文件数、结果）。
- [ ] 冲突保留现场并显式告警，不静默丢弃。
- [ ] 已 applied / 空补丁 / 无归档安全跳过，不重复 apply。
- [ ] 覆盖干净命中 / 冲突两类自动化测试；现有测试通过。