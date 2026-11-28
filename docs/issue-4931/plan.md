# Plan: Issue #4931

## 改动文件

| 文件 | 改动 |
|------|------|
| `src/api/frontend/shell/js/app.js` | 新增 `_defaultRepoState` / `_pickDefaultRepo` / `_applyDefaultRepo` / `ensureCurrentRepo`；`renderReposFromData` 复用；`_restoreNavAfterLogin` 症状入口先 ensure 再 nav；导出 `ensureCurrentRepo` / `_restoreNavAfterLogin` 供测试 |
| `tests/js/test_issue_4931_default_repo_entry.js` | 新增行为级 + 源码级 + 端到端回归（13 项） |
| `tests/js/test_issue_187_workspace_repo_restore.js` | 随重构更新源码断言（守卫内改为调用 `_applyDefaultRepo(_pickDefaultRepo(managedRepos))`，写 `currentRepo` 收敛到唯一实现） |

## 数据流

`_restoreNavAfterLogin()`（`AUTO_DEFAULT_REPO_VIEWS` + 无 currentRepo）
→ `ensureCurrentRepo()`（失败兜底 `.catch` 仍 nav，不卡 loading）
→ `API.get('/repos/managed')`（当前组织作用域）
→ `_pickDefaultRepo(list)`（按 full_name 升序，与后端 `ORDER BY m.full_name` 对齐）
→ `_applyDefaultRepo(first)` → `_applyRepoState(state, {keepOrgContext:true})`
   写 `sessionStorage.currentRepo` / 下拉选中 / `_syncAppPath` / `current_org_id` 回落 / 组织徽标
→ `nav(view, param)`

`renderReposFromData()`（无 hash 等入口）
→ 无 currentRepo 时 `_applyDefaultRepo(_pickDefaultRepo(managedRepos))`（同一排序/选择器与上下文入口）。

## QA 复审修复（2026-11-28）

- **Spec-1**：两条入口统一按 `full_name` 升序取首个（`_pickDefaultRepo`），消除 `/repos/managed`（full_name）与 `/repos/member`（repo_key）排序差异导致的默认仓库不一致。
- **Spec-2**：`ensureCurrentRepo().then(nav)` 补 `.catch(function () { nav(view, param); })`，失败仍进入目标视图，不卡 loading 占位。
- **Spec-3**：自动选中收敛到 `AUTO_DEFAULT_REPO_VIEWS`（`autopilot` / `scene-market` / `scene-detail` / `scene-detail-local`），不再对 `#repos` 大厅 / `settings` / `tasks` 等 `NO_REPO_VIEWS` 全集触发 `/repos/managed` 往返或改写初始状态。
- **Standards-1**：`_applyDefaultRepo` 复用唯一上下文入口 `_applyRepoState`，补齐 `_syncAppPath` / `current_org_id` 回落 / `_updateRepoOrgBadge`，消除分叉写入。
- **Standards-2**：`ensureCurrentRepo` 的 `/repos/managed` 失败改为 `console.warn`，保留现场线索。
- **Standards-3**：新增端到端用例覆盖 `_restoreNavAfterLogin` 的 `ensure → nav` 与 `repoSelect` 实际选中，并覆盖 `#repos` 跳过自动选中。

## 风险与处理

- 列表拉取失败或为空：返回 `null`，不写默认仓库，不阻断非仓库视图渲染。
- 多标签页各自 sessionStorage：本次不改存储模型。
- 当前组织无托管仓库：保持空态/引导，不跨组织误选（使用 `/repos/managed` 作用域）。
- 已有用户选择：`ensureCurrentRepo` 首行短路返回，保持 Issue #82 语义。
- 组织上下文：默认选中用 `keepOrgContext:true`，仅在 `current_org_id` 缺失时回填，避免个人空间被仓库归属反向改写。