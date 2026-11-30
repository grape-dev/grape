# Spec: Issue #4931 — 非仓库视图入口默认当前仓库

## 目标

以非仓库视图（`#autopilot`、`#scene-market` 等）为入口、且当前标签页 `sessionStorage.currentRepo` 为空时，进入页面前自动确定一个默认当前仓库（首个托管仓库），使用户点击「项目场景 / 流水线」等仓库维度菜单时不再被 `nav()` 守卫误报 `pick_first`。

## 现状与根因

- `src/api/frontend/shell/js/app.js` 的 `NO_REPO_VIEWS` 含 `autopilot` / `scene-market`。
- `_restoreNavAfterLogin()` 命中非仓库视图时直接 `nav(view)`，不经过 `loadRepos()`。
- 「无 `currentRepo` 时选中首个托管仓库」原先只存在于 `renderReposFromData()`，因此非仓库入口与无 hash / `#repos` 入口行为不对称。
- `showApp()` 的 `initSidebarRepos()` 只填充下拉选项、不写 `currentRepo`，仓库下拉停在占位态；随后首次点击仓库维度菜单被 `nav()` 的 `_repoDependentViews` 守卫拦下，`loadRepos()` 才顺带选中仓库，形成「第一次点击无效、再点一次正常」的往返。

## 方案

1. 抽出唯一实现 `ensureCurrentRepo(repos?)`：
   - 已有 `currentRepo` → 原样返回，不覆写；
   - 传入托管仓库列表 → 选首个；
   - 缺省 → 拉当前组织的 `/repos/managed`，有数据才设默认值；失败/空列表返回 `null`，保留原引导。
2. `_defaultRepoState()` / `_applyDefaultRepo()` 统一把仓库组织归属写入快照，`renderReposFromData()` 复用。
3. `_restoreNavAfterLogin()` 非仓库视图分支：`currentRepo` 为空时先 `ensureCurrentRepo()`，再 `nav(view, param)`。

## 验收

- [ ] 有绑定且 ≥1 托管仓库时，新标签页打开 `/#autopilot` 后仓库下拉已选中一个仓库，点击「项目场景 / 流水线」直接进入，无 `pick_first` 提示。
- [ ] 无 hash、`#repos`、切换组织三种入口行为一致，不再出现「第一次点击无效」。
- [ ] 无托管仓库或托管列表拉取失败时，不伪造默认仓库，仍走「去绑定 / 去托管」引导。
- [ ] 已有用户选择的 `currentRepo` 不被覆写（Issue #82 语义）。