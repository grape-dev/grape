# Task: Issue #6534 — 任务派发注入的 GRAPE_ISSUE_ID 必须是内部卡片主键

- [x] 解析主键并返回来源（`resolve_issue_card_id_traced`）
- [x] 主键回读编号与映射一致性校验
- [x] 统一解析入口 `resolve_dispatch_issue_id`
- [x] env 写入与失败/漂移标记（`emit_issue_id_env` / `fill_issue_id_env`）
- [x] 派发、重派、对话入队、direct 接线
- [x] 新增回归测试并通过