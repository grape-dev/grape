# Plan: Issue #4931

## 改动文件

| 文件 | 改动 |
|------|------|
| `src/api/frontend/shell/js/app.js` | 新增 `_defaultRepoState` / `_applyDefaultRepo` / `ensureCurrentRepo`；`renderReposFromData` 复用；`_restoreNavAfterLogin` 非仓库视图入口先 ensure 再 nav；导出 `ensureCurrentRepo` 供测试 |
| `tests/js/test_issue_4931_default_repo_entry.js` | 新增行为级 + 源码级回归 |
| `tests/js/test_issue_187_workspace_repo_restore.js` | 随重构更新源码断言（守卫内改为调用 `_applyDefaultRepo(managedRepos[0])`，写 `currentRepo` 收敛到唯一实现） |

## 数据流

`_restoreNavAfterLogin()`（非仓库视图 + 无 currentRepo）
→ `ensureCurrentRepo()`
→ `API.get('/repos/managed')`（当前组织作用域）
→ `_applyDefaultRepo(first)` 写 `sessionStorage.currentRepo` / 下拉选中 / 顶栏组织
→ `nav(view, param)`

`renderReposFromData()`（无 hash / `#repos` 等入口）
→ 无 currentRepo 时 `_applyDefaultRepo(managedRepos[0])`（同一实现）。

## 风险与处理

- 列表拉取失败或为空：返回 `null`，不写默认仓库，不阻断非仓库视图渲染。
- 多标签页各自 sessionStorage：本次不改存储模型。
- 当前组织无托管仓库：保持空态/引导，不跨组织误选（使用 `/repos/managed` 作用域）。
- 已有用户选择：`ensureCurrentRepo` 首行短路返回，保持 Issue #82 语义。