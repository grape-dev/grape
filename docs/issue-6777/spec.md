# Spec: Issue #6777 — 归档回放导致工作区永久 stale_baseline_dirty

> Developability: ready（bug / P1）| 目标分支基线：weekly-mys

## Objective
修复「终态归档回放 → 工作区变脏 → 基线守卫直接拒跑 → 再次重派又回放」的确定性死循环。
在无本地待保护提交（`ahead==0`）时，同一 Issue 同一节点任务可自动幂等归档并 reset 恢复重跑，
`workspace/reset` 对这类卡死真正有效。

## Scope
- `_decide_baseline_action`：`dirty>0 && ahead==0` 不再直接 `raise`，改为先归档再 reset。
- 归档回放（`restore_worktree_from_bundle` / `_restore_worktree_from_bundle_impl`）与守卫协同：
  自愈时复用标准归档守卫保全现场。
- `workspace/reset`：清理该 Issue 该角色的历史归档快照，避免旧 bundle 再次回放。

## Out of Scope
- 不改 `ahead>0` 的 rebase 保留本地提交流程。
- 不改设备/引擎运行时与凭据注入链路（另单 #6778）。
- 不做 UI/文案改动。

## Acceptance Criteria
- [ ] `ahead==0` 脏树自动归档 + reset，不再抛 `stale_baseline_dirty`。
- [ ] 重跑同一节点成功，无需人工进入 worker 挪目录。
- [ ] `workspace/reset` 后旧归档被清理，不再复现同源错误。
- [ ] `ahead>0` 仍 fail-closed / rebase，不误重置用户提交。
- [ ] 现有测试通过，新增用例覆盖上述边界。