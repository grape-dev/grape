# Task: Issue #7466 — 开发者指令只认显式 token

- [x] 指令词表收紧为 `/done`、`/cancel`、`/resume`，移除中文自然语言词
- [x] 指令解析改为逐行整行 token 匹配，支持 `@<bot>` 显式触发
- [x] 汇报/纪要类评论豁免（标题 `[晨会]`/`[纪要]`、正文首行 `纪要：`），`@<bot>` 可覆盖
- [x] 指令处理抽成 helper，命中留痕与副作用顺序统一
- [x] `/cancel` `/resume` 回评按实际结果生成
- [x] `event_skipped` 记录带 `issue_id`，Issue 详情 `skipped_events` 对外可见
- [x] 补回归用例（含标题/首行豁免独立生效、正常建事件/派发/回评、`@bot`、noop 回评、详情可见）
- [x] 更新受新契约影响的既有用例并运行相关测试
