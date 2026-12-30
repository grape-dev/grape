# Issue #8038 方案设计

## 改动范围
- `src/api/frontend/shell/js/app.js`
  - `_enterTeamOrgWorkbench()` 按组织作用域仓库分三级：组织仓库 → 关联仓库（单仓直接进入 / 多仓选择）→ 0 仓空态。
  - 复用 `_scopedRepoList`、`_defaultRepoState`、`_applyRepoState`、`_renderOrgEmptyWorkspace`。
  - 多关联仓渲染独立占位卡，复用 `upgrade_title/upgrade_hint/upgrade_button` 并调用既有 `/orgs/{id}/provision/upgrade`。
  - 刷新路径 `renderReposFromData()` 在多关联仓且无当前仓库时同样停在选择卡，不自动选中首个。
- `src/api/frontend/shell/locales/zh/organizations.json`、`locales/en/organizations.json`
  - 新增 `switch_org.org_repo_missing_title`（含 `{n}`）与 `switch_org.org_repo_missing_hint`。

## 不做
- 不修改后端接口、权限模型、provisioning 状态机与数据库。
- 不改变 full 组织、个人空间、0 仓库组织行为；不改侧边栏作用域逻辑。