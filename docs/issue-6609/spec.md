# Spec: Issue #6609 派发卡 target_base_sha unresolved 的 Agent 侧解析/重派入口

## 目标

`pr_number=0` 的建 PR 类派发卡片出现 `target_base_sha_unresolved=true` /
`target_base_sha_error=no_base_sha` 时，提供可闭环的确定性出口：按上下文重新解析
目标 base sha 并回写快照，或派发时按 unresolved 状态刷新快照后重派。两条路径都必须
给出确定 sha 或显式错误码，**不得静默回落仓库默认分支**。

## 行为

1. **解析优先级**：PR `base.sha` → 目标分支远端 tip（`git ls-remote refs/heads/<branch>`）
   → 已有快照。分支来源只取显式字段或场景 `work_branch`，未知时显式错误。
2. **显式错误码**：`target_branch_unresolved` / `target_branch_not_found` /
   `vcs_unreachable` / `repo_not_found` / `no_base_sha`。
3. **回写**：命中后写入 `target_base_sha` / `target_base_ref` /
   `target_base_sha_source` / `target_base_sha_at`，清除
   `target_base_sha_unresolved` 与 `target_base_sha_error`。
4. **自动重派**：派发时若历史卡片 unresolved 且本次解析命中，当前派发即用新快照，
   标记 `base_sha_redispatched=true`；同一任务不新建活跃派发。
5. **对外暴露**：`POST /api/a2a/base-sha/resolve`（operationId
   `a2a_base_sha_resolve`，CLI `grape a2a base-sha resolve`）；`a2a_handoff` 契约
   补齐 base sha 字段。
6. **可观测**：事件详情 `a2a_sha_authority` 回显 `target_base_sha*` 与
   `target_base_sha_unresolved`。
7. **作用对象**：仅 `pr_number=0` 的建 PR 卡（coding 派发）进入 base 解析；非建 PR 卡
   （如 QA 审查）即便带 issue 锚点也不写 `target_base_sha`/`target_base_sha_unresolved`，
   避免与建 PR 缺口无关的告警。PR 定位按 `#pr_<n>` 与 `#pr_<n>_<scene>` 同源伪 id 匹配。

## 验收

- [ ] `pr_number=0` 建 PR 卡触发 `no_base_sha` 时，Agent 可通过 CLI/API 或重派后的
  新卡片拿到确定 `target_base_sha`。
- [ ] 解析失败返回显式错误码，不静默回落仓库默认分支。
- [ ] unresolved 告警可闭环；`build_event_sha_echo()` 可见 sha/source/at/error。
- [ ] 复用 #5514 的快照/失配重派机制，标记 `base_sha_redispatched=true`，不重复活跃派发。

## 范围外

- 不改变分支保护/人工审批；不重写 rebase 算法；不修改 VCS 平台侧字段计算。