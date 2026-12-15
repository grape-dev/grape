# Spec: Issue #6477 — 托管列表星标点击错位修复

> 基线：weekly-mys | 优先级：P1 | 类型：bug

## Objective

修复用户工作台「托管列表」星标点击错位：点击哪一行星标就只切换该条目状态，不再出现从列表首条起依次打星。

## 现象与根因

- 现象：点击目标条目星标后，列表里星标沿顺序累积，需多次点击才落到目标条目。
- 根因：星标写入成功后立即修改该行的 `is_favorite`/`favorite_at`，而列表排序把 `is_favorite` 作为第一排序键。该行立刻跳到关注组首位，DOM 随之重排，点击位置上的卡片换成别的仓库；用户继续点击时命中的已是下一行，表现为从首条起依次打星。每次请求携带的 `repo_key` 本身正确，后端按精确键写入。
- 关联：同名仓跨平台隔离已由 #4241 系列以带平台前缀的 `repo_key` 修复，本次不得回归。

## Scope

### In Scope

- 前端 `src/api/frontend/app/src/views/ReposView.vue`：列表展示顺序在数据载入时固化关爱优先次序；点击星标只切换该行状态，不即时重排。
- 排序逻辑抽为纯函数模块，行为级回归覆盖点击命中与同名仓跨平台场景。
- 后端 `/repos/favorite` 精确键写入的跨平台独立性回归测试（当前实现已正确，仅加护栏）。

### Out of Scope

- 关注优先的排序规则本身（`favorite_at` 倒序、未关注保持原序）不变。
- 后端收藏表结构与幂等语义不变。
- 刷新/重新载入后仍按服务端返回的关注优先次序展示。

## Technical Approach

1. `src/api/frontend/app/src/lib/repo-order.js`：`captureFavoriteOrder` 在列表载入时记录每个 `repo_key` 的关注状态/时间；`compareReposForDisplay` 以该快照排序，行上的实时 `is_favorite` 只影响星标图标，不影响次序。
2. `ReposView.vue` 以 `watch(repos)` 在数据替换时刷新快照，`allRepos` 使用共享比较函数；`toggleFavorite` 保持按 `repoIdentity(r)`（平台前缀键）写入。
3. 回归测试：
   - `tests/js/test_issue_6477_favorite_click_order.js`：快照下点击后次序不变；重新载入时关注项置顶；同名仓不同平台各自独立。
   - `tests/mgmt/test_issue_6477_favorite_exact_key.py`：同名仓跨平台关注只命中指定 `repo_key`。

## Acceptance Criteria

- [x] 点击列表任意一行星标，仅该行状态变化，其余行状态与位置不变；
- [x] 连续点击不同行，各行独立，无「从第一条起依次标记」现象；
- [x] 筛选/排序/滚动后点击星标，命中条目与所点击行完全一致；
- [x] 刷新页面后星标状态与服务端保存数据一致；
- [x] 所有现有测试通过；新增回归测试覆盖点击命中与同名仓跨平台场景。