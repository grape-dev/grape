# Task: Issue #6036

- [x] T1 `worktree_guard` 敏感路径判定 + `info/exclude` 登记
- [x] T2 暂存 + 凭据扫描 fail-closed + `snapshot_commit`（按字节分块扫全量 blob）
- [x] T3 `repogit` 会话 gitdir / marker exclude 覆盖 token 与 `.grape/`
- [x] T4 `agent.py` / `event_pipeline.py` linked-repo 自动提交接入安全暂存
- [x] T5 回归用例 `tests/runtime/test_issue_6036_snapshot_commit_guard.py`
  （含 UTF-16 / >5MB 凭据、真实会话 gitdir、两入口 fail-closed 接线）
- [x] T6 文档：只读 gitdir 受支持提交路径 + 污染会话清理指引
- [x] T7 #2245/#3482/#752/#2514/#2152 既有测试回归
