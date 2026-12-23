# Spec: Issue #7191 — 派发卡片从关联 PR 解析目标基线 sha

> 承接 Issue Agent 已发布的 Spec（评论 211031815）。本文件是 Coding 的实现口径，
> 不改变原 Spec 的目标与验收标准。

## Objective

- `a2a_event` 派发卡片构建时从关联 PR 解析目标基线 sha 写入 `target_base_sha`，
  同时携带 `target_base_ref` 与来源 PR 号。
- 解析失败写具体原因码 `no_associated_pr` / `pr_base_missing` / `vcs_error`，
  不再落到笼统的 `target_base_sha_unresolved` 占位。
- 结果按派发当刻固化，重派沿用；与目标分支实时 tip 不一致时记录
  `base_sha_mismatch` 并触发重派。

## 现状与缺口

- 解析链已存在：`resolve_target_base_sha()`（PR base.sha → 同 Issue open PR →
  分支 tip → 既有快照）与 `apply_a2a_sha_authority()` 快照/失配/重派。
- 缺口一：失败原因码沿用底层实现值（`target_branch_unresolved` /
  `target_branch_not_found` 等），下游无法区分「无关联 PR」「PR 缺 base」「VCS 异常」。
- 缺口二：卡片只带解析机制（`pulls.get:base.sha`），不带来源 PR 号，下游仍需
  反查关联 PR。

## Scope

### In Scope

- `src/kernel/sha_snapshot.py`：新增三个原因码常量与失败分类纯函数；新增
  `target_base_sha_pr` 字段常量。
- `src/domains/runtime/engine/a2a_sha_authority.py`：解析成功时回填来源 PR 号；
  失败时按关联 PR 状态归并到三个原因码。
- `src/domains/runtime/routes/webhook.py`：只读解析出口同样返回新原因码与来源 PR。
- `contracts/a2a_handoff.schema.json`：补充字段与原因码说明。
- 覆盖上述分支的单测。

### Out of Scope

- `not_applicable` 判定（#7177）、归档快照强校验（#7165）、派发幂等闸（#7179）、
  场景基线注入（#7132）。
- 不改 non_ff / conflict 判定算法；不改快照/失配/重派既有语义。

## Technical Approach

1. **来源 PR 号**：解析命中时写 `target_base_sha_pr`（显式 PR 归一值；无显式 PR
   但预检到同 Issue open PR 时用其 PR 号）。`target_base_sha_source` 保持既有机制
   标识不变，避免破坏存量消费方。
2. **失败原因码**：`classify_base_sha_error(low_error, has_associated_pr)`：
   - 低层错误为 VCS 不可达/仓库不存在/查询异常 → `vcs_error`；
   - 关联 PR 存在但取不到 base → `pr_base_missing`；
   - 其余（无关联 PR）→ `no_associated_pr`。
3. **快照语义**：沿用 `apply_a2a_sha_authority` 既有实现——既有快照与本次解析
   比较，不一致写 `base_sha_mismatch`（旧快照/实时 tip/时点）并重派；一致清空
   失配标记；解析失败保留既有快照。

## Acceptance Criteria

- [ ] 有关联 PR 的卡片 `target_base_sha` 等于 PR base sha，且带 `target_base_ref`、
      `target_base_sha_pr`。
- [ ] 无关联 PR → `no_associated_pr`；PR 存在但缺 base → `pr_base_missing`；
      VCS 异常 → `vcs_error`。
- [ ] 快照稳定，失配时记录 `base_sha_mismatch` 并重派。
- [ ] 现有测试通过，新增测试覆盖上述分支。