# Task Breakdown: Issue #4931

- [x] 抽 `ensureCurrentRepo()` 唯一实现（有值短路、传入列表复用、缺省拉 `/repos/managed`）。
- [x] 抽 `_defaultRepoState()` / `_applyDefaultRepo()`，组织归属统一落快照。
- [x] `renderReposFromData()` 改为复用 `_applyDefaultRepo()`。
- [x] `_restoreNavAfterLogin()` 非仓库视图入口先 `ensureCurrentRepo()` 再 `nav()`。
- [x] 导出 `ensureCurrentRepo` 供前端单测调用。
- [x] 新增 `tests/js/test_issue_4931_default_repo_entry.js`（7 项断言）。
- [x] 更新 `tests/js/test_issue_187_workspace_repo_restore.js` 源码断言以匹配统一实现。
- [x] 回归：`test_issue_4931_default_repo_entry.js`、`test_issue_187_workspace_repo_restore.js`、`test_app_load_smoke.js`、`test_issue_3395_shell_route_guard.js` 通过。