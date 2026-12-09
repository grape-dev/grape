# Task: Issue #5266

- [x] 新增 `worktree_guard.reconcile_archived_dirty_patch` + 回执持久化（记录 + manifest）
- [x] `repogit.ensure_issue_worktree` 回放红线 commit 后接入对账（作者类 agent）
- [x] `inject_reset_context` 注入结构化回执 / 待 apply 行动项 + 冲突告警
- [x] 干净命中 / 冲突 / 幂等跳过 / 端到端恢复 测试
- [x] 回归：tests/runtime 相关用例 + check-arch + make lint