# Issue #5198 — 任务拆解

- [x] `probe_git_write` 覆盖 index/refs/FETCH_HEAD 实写路径，errno 归类只读原因。
- [x] `create_task_private_clone` 任务私有可写 clone 兜底（本地基线优先、远端回落、凭据注入）。
- [x] `inject_git_write_context` 只读分支注入兜底 clone 信号与 prompt。
- [x] 新增 #5198 回归用例（错配态 / 只读兜底 / clone 复用）。
- [x] `test_repogit.py`、`test_issue_3482_workspace_order.py`、
      `test_issue_2245_git_writable.py`、`test_issue_5198_*` 全绿。
- [x] `make lint`、`python3 scripts/check-arch.py` 通过。