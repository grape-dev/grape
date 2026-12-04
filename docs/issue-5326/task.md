# Task: Issue #5326 任务拆解

- [x] T1 `agent_runtimes` 增列 + 存量迁移 + 迁移登记（202611280008）
- [x] T2 读侧列序与缺列兜底（`_RUNTIME_COLS` / `_rows_to_runtimes`）
- [x] T3 设置端点 + 权限依赖 + 视图路由注册 + 审计
- [x] T4 列表回显 `broadcast_enabled`
- [x] T5 `claim` / `claim_by_tag` 池分支过滤（fail-open）
- [x] T6 前端卡片开关 + i18n + cache 版本
- [x] T7 openapi 契约同步
- [x] T8 单测：默认值、池/定向、claim_by_tag、重开恢复、端点 400/401
- [x] T9 自审查 + 敏感增量扫描 + 提交 + PR（base=weekly-13）