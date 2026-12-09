# Tasks: Issue #5286

- [x] 新增 `_refresh_baseline_ref`（刷新 origin/<base> 与本地 <base>，不动 HEAD/不做 ff）。
- [x] `_validate_issue_baseline` inspector 分支改为仅刷新 ref 后跳过分支闸门。
- [x] `ensure_issue_worktree` 在 inspector 检出 PR head 后显式刷新基线 ref。
- [x] qa-cli runbook Step A1/A2 增加基线 ref 新鲜度自检，基线 diff 改用 `origin/$WORK_BRANCH`。
- [x] 新增回归测试 `tests/runtime/test_issue_5286_inspector_baseline_refresh.py`。
- [ ] 运行回归测试 + `make lint` + `scripts/check-arch.py`。
- [ ] 创建 PR（base=weekly-mys）并通知 QA。