# Issue #5129 Spec — a2a handoff 支持 PR 锚点

## 目标
- `POST /api/a2a` 的 payload 锚点由 `issue_number` 硬性必填放宽为 `issue_number` / `pr_number` 至少其一。
- PR 无关联 Issue 时，QA 可通过 `a2a handoff` 交办下游，事件按 PR 维度落库并注入 PR 上下文。
- 两类锚点均缺失时返回含降级指引的可读 4xx。

## 范围
- 入口锚点校验、PR 维度事件创建、PR 上下文注入、PR 锚点路径复用防回声/一致性断言。
- 不包含 `git-repo pulls files` shape（#4875）与 qa-cli 技能文档适配。

## 验收标准
- [x] 仅带有效 `pr_number` 的 handoff 返回成功，事件 `issue_id=#pr_<n>`、`entity_type=pull_request`，`payload.issue_number` 为空。
- [x] 无任何锚点返回 400，消息同时给出 `issue_number` / `pr_number` 与降级指引。
- [x] PR 锚点复用活跃事件去重，同锚点+agent+context 不重复建事件。
- [x] 带 `issue_number` 的既有路径行为不变。
