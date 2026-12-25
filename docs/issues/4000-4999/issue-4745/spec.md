# Spec: Issue #4745 — worktree 归档 bundle 膨胀

## Objective
归档目录 `.grape/archive` 不再随 reset 次数与 issue 数膨胀：单份 `worktree.bundle`
只承载远端不可达的提交，archive 总量受单仓水位约束。

## Scope
- 写侧：`bundle_create` 只打包远端引用不可达的提交；无可打包提交时不产空 bundle。
- 读侧：归档完成后按 archive 根目录总量水位淘汰最老快照（保留每个 issue 最新一份）。
- 可观测：归档日志带 `size_mb=`，保留策略注释改为实测口径。

## Acceptance Criteria
- 干净基线工作区（无未推送提交）归档不产生 bundle，archive 增量与提交历史无关。
- 有未推送提交归档时，bundle `list-heads` 含该 HEAD，恢复仍可 `fetch` + `reset`。
- 单仓 archive 超过 `min(SWEEPER_BUNDLE_MAX_BYTES(默认 1024MB), 可用空间 5%)` 时
  淘汰最老快照，每个 issue 最新一份不被删。
- 归档日志含 `size_mb=`；现有测试通过。
