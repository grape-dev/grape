# Task Breakdown: Issue #6447

- [ ] M1 lease 续租：回归固化长任务活跃期间租约连续续期、工作区不被回收。
- [ ] M2 dirty 守卫：
  - [ ] `worktree_guard.workspace_reclaim_guard`（dirty/untracked/lease/scan_failed → skip + 告警）
  - [ ] `guard_issue_workdir_removal(skip_if_dirty=True)` + 僵尸兜底两条调用接入
  - [ ] `patrol_workspaces` 删除前接入
- [ ] M3 独立回收：回归覆盖多 issue 逐个判定。
- [ ] M4 回归测试 + 既有测试全通过。