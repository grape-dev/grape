# Task: Issue #6427

- [x] 确认消息数据源已含 `created_at`（`session_manager._row_to_msg`）。
- [x] 新增 `msgDayOf` / `msgClockOf` 本地时间格式化辅助。
- [x] 模板加跨天日期分隔线与气泡时间标签。
- [x] 本地即时上屏气泡补 `created_at`，撤回替换保留原时间。
- [x] 新增 JS 回归测试并跑通 `tests/js`。
- [x] 自审查（5 轴 + 敏感信息增量扫描）。