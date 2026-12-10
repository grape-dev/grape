# Task: Issue #6293 — worktree gitdir 只读处理增量

- [x] T1 探测面命名 + 聚合：`probe_git_write` / `probe_common_write`
- [x] T2 迁移失败 reason_code 结构化：`_relocate_fail` + `_relocate_gitdir_to_session`
- [x] T3 就地重建：`_rebuild_worktree_gitdir_in_place`（对象可达/指针回滚/head_source）
- [x] T4 结构化状态缓存 + key=value 日志：`gitdir_status_for` / `_log_gitdir_status`
- [x] T5 `ensure_worktree_git_writable` 接入 base/branch/base_branch + rebuild 兜底
- [x] T6 `ensure_issue_worktree` 复用/新建路径下传 base/branch/base_branch
- [x] T7 `ensure_repo_base` 只读基线跳过 fetch --prune
- [x] T8 `inject_git_write_context` 注入 GIT_DIR_MODE / REASON_CODE
- [x] T9 新增 `tests/runtime/test_issue_6293_gitdir_readonly.py` 覆盖判定/聚合/重建/reason_code
- [x] T10 回归：2245 / 5198 / 5284 / 6014 / 4972 / 3482 / repogit 全绿；make lint + check-arch PASS