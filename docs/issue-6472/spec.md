# Spec: Issue #6472 — workspace 目录生命周期与任务存活状态对齐

> Target Branch: weekly-mys | 2026-12-09 | M1–M3

## Objective
平台 workspace 目录的生命周期与任务存活状态对齐：任务（含其派生的后台子进程）未到终态
前，不回收其工作树与 `.git-session`；误删后提供可重入的重建入口，使 QA 可重跑失败用例。

## Scope
### In Scope
- 回收前置终态校验：非终态任务（含 pending_self_report）一律保留工作区。
- 后台子进程存活引用：任务派生的进程组未退出 → 工作区不回收。
- 任务内 workspace 重建入口（重建目录 + 恢复凭据 gitdir + 恢复平台物化资产）。

### Out of Scope
- 全局 workspace 配额/磁盘治理策略重构。
- QA skill 自身的重试逻辑改造。

## Acceptance Criteria
- [x] 任务 processing 且有未退出后台子进程时，workspace 与 `.git-session` 不被删除。
- [x] 目录回收仅在任务进入终态后发生，终态前任何清理路径不触碰该任务工作树。
- [x] 误删场景下经任务内入口重建 workspace 与凭据，并成功重跑失败用例。
- [x] 所有现有测试通过（新增回归测试覆盖三条路径；基线既有环境性失败与改动前一致）。