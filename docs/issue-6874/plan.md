# Plan: Issue #6874

## 设计

### 解析优先级（`resolve_target_base_sha`）

1. 显式 PR `base.sha`（调用方给了 `pr_number` 或其 base 已解析）；
2. 同 Issue 的 open PR（`resolve_issue_open_pr_base`，取 `base.sha`，缺失时取 `base.ref`）；
3. 目标分支 tip（`resolve_branch_tip_sha`）；
4. 既有卡片快照（`existing_base_sha`）；
5. 全部失败：显式错误码；`target_base_ref` 为空时用仓库默认分支作为候选提示，
   但 `target_base_sha` 保持空、`unresolved=true`，不静默回落实时 tip。

新增解析器均为可注入参数，默认解析器在派发/只读入口显式传入，纯逻辑测试不触网。

### 派发装配（`build_sha_authority_payload`）

- `pr_number=0`：调用解析链时传 `issue_number` 与 open PR 解析器。
- 有 PR 但 `base.sha` 缺失：统一走解析链（目标分支或 PR base.ref 或 open PR 或既有快照），
  不再要求调用方注入 `branch_resolver`。这是「已解析 base 分支/sha 后仍残留 unresolved」
  的直接根因。
- 失败态写 `target_base_ref` 候选 + 错误码。

### 回写清标

既有快照参与解析链（优先级最后），因此本轮 PR base.sha 缺失时会直接复用快照，不再
落 unresolved；只有快照也无法解析时才保持显式 unresolved 告警（保留 #5514 语义）。

### 只读入口可达性

worker 进程用 `include_selected(webhook.router, paths=("/api/a2a/base-sha",))` 挂载单条
只读路由，避免复制 handler，也不把 webhook/A2A 写入口暴露到 worker。

### 契约

`contracts/a2a_handoff.schema.json` 增加条件约束：`payload.target_base_sha_unresolved=true`
时 `payload.target_base_ref` 与 `payload.target_base_sha_error` 必填。

## 测试

- 解析优先级：open PR base → branch tip → existing snapshot。
- 失败态携带候选 `target_base_ref` 与错误码。
- PR base.sha 缺失时回退目标分支 tip（不再 unresolved）。
- 既有快照在 PR base.sha 缺失时兜底解析，卡片不残留 unresolved。
- 只读入口在 worker 进程真实路由表中存在。
- 契约失败态校验。