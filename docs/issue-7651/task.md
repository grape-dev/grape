# Issue #7651 — 任务拆解

- [x] 盘点锁块并产出处置表（见 PR 评论）
- [x] claim：stale 回收锁外化 + 批量活跃度 + fail-closed + 锁外 kill
- [x] claim：候选枚举锁外化，移除锁内重查询循环
- [x] repogit：基线 ref 网络 fetch 锁外预刷新，锁内只读
- [x] 静态门禁 `scripts/check_lock_heavy_ops.py` + baseline + Makefile lint
- [x] 回归测试 `tests/runtime/test_issue_7651_lock_heavy_ops.py`
- [x] 目标单测 / 门禁 / lint 通过
- [ ] 后续独立 issue：`align_diverged_worktree` / `_self_heal_diverged_branch` rebase 拆锁
