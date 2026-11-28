# Task Breakdown: Issue #4931

- [x] 抽 `ensureCurrentRepo()` 唯一实现（有值短路、传入列表复用、缺省拉 `/repos/managed`）。
- [x] 抽 `_defaultRepoState()` / `_applyDefaultRepo()`，组织归属统一落快照。
- [x] `renderReposFromData()` 改为复用 `_applyDefaultRepo(_pickDefaultRepo(managedRepos))`。
- [x] `_restoreNavAfterLogin()` 症状入口先 `ensureCurrentRepo()` 再 `nav()`，失败兜底仍 nav。
- [x] 导出 `ensureCurrentRepo` / `_restoreNavAfterLogin` 供前端单测调用。
- [x] 新增 `tests/js/test_issue_4931_default_repo_entry.js`（13 项断言，含端到端）。
- [x] 更新 `tests/js/test_issue_187_workspace_repo_restore.js` 源码断言以匹配统一实现。
- [x] QA 复审修复：统一 full_name 排序（Spec-1）、ensure 失败兜底（Spec-2）、症状入口收敛（Spec-3）、复用 `_applyRepoState`（Standards-1）、失败 `console.warn`（Standards-2）、端到端下拉选中测试（Standards-3）。
- [x] 回归：`test_issue_4931_default_repo_entry.js`、`test_issue_187_workspace_repo_restore.js`、`test_app_load_smoke.js`、`test_issue_3395_shell_route_guard.js` 通过；`make lint` 通过。