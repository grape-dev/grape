# Task: Issue #6832 — 需求中心筛选条件按仓库持久化

- [x] T1 新增 `task_filter_<owner/repo>` 键与 `loadFilters()` / `saveFilters()`
- [x] T2 恢复时校验状态值（`STATUS_VIEW_MAP` 键集）与创建人（`creators` 快照）
- [x] T3 筛选项变更（toggle/clear/一键清除）立即落盘
- [x] T4 `onMounted` 首次 `loadTasks()` 前恢复筛选
- [x] T5 `switchViewMode` 去掉清空逻辑，切换保留筛选口径
- [x] T6 筛选生效展示可读摘要 + 一键清除
- [x] T7 新增 `filter_summary` / `filter_clear` zh/en 语言包键并 bump i18n 缓存版本
- [x] T8 新增 `tests/js/test_issue_6832_filter_persist.js`
- [x] T9 运行相关前端测试与自审查
- [x] T10 首屏数据到齐后对账，丢弃结果中不存在的已恢复创建人（失效创建人自动丢弃、不出现空看板）