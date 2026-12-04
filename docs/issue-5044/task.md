# Task: Issue #5044

- [x] M1 回收闸门：`patrol_workspaces` + `_zombie_issue_dirs` 接入租约 / 活跃任务判定
- [x] M2 执行态租约：direct / worker 写租约，终态释放，排除脏判定
- [x] M3 快照与恢复：平台物化目录（含 `.skills`）文件系统级快照 + 恢复；不完整拒删
- [x] M4 回归测试：`tests/runtime/test_issue_5044_workspace_lifecycle.py`（14 用例）
- [x] 既有测试回归（基线已存在的 8 例环境性失败在改动前后一致）
- [ ] 创建 PR 并通知 QA