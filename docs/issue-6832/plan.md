# Plan: Issue #6832 — 需求中心筛选条件按仓库持久化

## 现状定位

- `IssuesView.vue` 的 `filterStatuses` / `filterAssignees` 是内存 `ref([])`，没有 load/save。
- 视图模式 `tasks_view_mode`（#1740）与排序 `task_sort_<owner/repo>`（#42）已持久化。
- 入口 `views/entries/issues-view.js` 切菜单时 unmount + createApp，内存筛选归零。
- `switchViewMode()` 主动清空两个筛选数组。

## 设计决策

| 决策 | 选择 | 理由 |
|------|------|------|
| 持久化粒度 | 按仓库（`task_filter_<owner/repo>`） | 与排序先例一致，避免跨仓库互相污染 |
| 恢复时机 | `onMounted` 内、首次 `loadTasks()` 前 | 创建人选项依赖仓库，setup 阶段 currentRepo 未必就绪 |
| 创建人校验数据源 | 随筛选落盘的 `creators` 快照 | 首屏请求前拿不到创建人选项；快照只增不减，避免误删 |
| 视图切换 | 保留筛选 | 符合「记忆偏好」预期，同步去掉清空逻辑 |
| 失效值处理 | 恢复时校验丢弃 | 避免「空看板且找不到原因」 |

## 改动

### 1. 持久化读写（`IssuesView.vue`）

- 新增 `FILTER_PREF_PREFIX = 'task_filter_'`、`filterPrefKey()`（回落 `all`）。
- `loadFilters()`：读取并校验；状态值限 `STATUS_VIEW_MAP` 键集；创建人限 `creators` 快照。
- `saveFilters()`：写入 `{statuses, assignees, creators}`；`creators` 与当前选项取并集后落盘。
- `reconcileRestoredFilters()`：首屏数据到齐后对账——丢弃结果中不存在的已恢复创建人并重拉一次。
  快照只增不减，恢复校验只能证明创建人「历史上出现过」，仓库里已消失的创建人仍会通过校验，
  `creators=` 返回空即空看板；对账用于兜住此路径。

### 2. 写入点

- `toggleFilterStatus` / `toggleFilterAssignee` / `clearAssigneeFilter` /
  `clearStatusFilter` / `clearAllFilters` 修改筛选后立即 `saveFilters()`。

### 3. 首屏恢复

- `onMounted` 在首次 `loadTasks()` 前调用 `loadFilters()`，服务端查询参数自动带上筛选。
- 数据到齐（列表 `loadTasks` 与看板 `commitBoardRound`）后调用 `reconcileRestoredFilters()`，
  丢弃结果中不存在的已恢复创建人。

### 4. 视图切换口径

- `switchViewMode` 删除清空逻辑，仅保存视图模式并重新加载。

### 5. 摘要 UI

- `filterSummary` computed 拼接状态名与创建人（状态名走 `STATUS_LABELS`）。
- 工具栏筛选按钮旁新增胶囊：摘要文本 + ✕（`clearAllFilters`）。

### 6. 文案与缓存

- `locales/{zh,en}/tasks.json` 新增 `filter_summary` / `filter_clear`。
- `index.html` 的 `__I18N_CACHE_VER__` 199 → 200，失效旧语言包缓存。

### 7. 测试

- 新增 `tests/js/test_issue_6832_filter_persist.js`：源码级断言持久化键、恢复校验、
  写入点、视图切换不清空、摘要与清除、语言包键、缓存版本。
- `test_frontend_chinese_literal_ratchet.py` 按目标基线现状重刷（本批未新增中文字面量）。