# Issue #6148 Tasks

- [x] 定位只读来源：新建 coding worktree 保持 native admin gitdir，会话启动仅探测不迁移。
- [x] 在 `inject_git_write_context` 增加写型会话按位置迁移（探测可写时 `prefer_session=True`）。
- [x] inspector（qa）会话不触发提前迁移。
- [x] 新增回归 `tests/runtime/test_issue_6148_coding_gitdir_session.py`（迁移/add/commit/config/checkout/push/qa/回滚）。
- [x] 兼容 `test_issue_6014_preset_gitdir.py` 的 inject mock。
- [x] 更新 `docs/issue-4972/degradation-path.md` 迁移时机。
- [x] 现有 runtime 回归通过。