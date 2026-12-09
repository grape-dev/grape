# Task: Issue #6224

- [x] 新增仓库体积统计与规模透出（`repo_base_scale` / `_dir_size_bytes`）。
- [x] 新增超时「大仓慢 vs 网络慢」归因（`classify_fetch_timeout`，阈值 env 可覆盖）。
- [x] `ensure_repo_base` start/done/fail 事件日志补 `repo_bytes` 等字段。
- [x] 新增 `tests/runtime/test_issue_6224_repo_size_timeout_attribution.py`。
- [x] 回归 #5006/#6100 既有用例。
- [x] lint / check-arch。
- [ ] 建 PR 并 A2A QA。