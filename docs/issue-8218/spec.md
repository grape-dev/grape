# Issue #8218 — 需求规格：移除运行时页“自动归档”状态提示

## 目标
移除 Agent 运行时页顶部“自动归档”状态提示（该能力默认关闭且无操作入口），页面不再出现“自动归档”“未开启（建议阈值…）”文案，其它行为保持不变。

## 范围
- 删除 `src/api/frontend/app/src/views/RuntimesView.vue` 中的状态条模板、`archivePolicy` / `archivedTotal` 状态变量、两处赋值及 `archivePolicyText` 文案函数。
- 删除 `src/api/frontend/shell/locales/zh/runtimes.json` 与 `src/api/frontend/shell/locales/en/runtimes.json` 中的 `archive_policy` 文案键。
- 同步更新依赖该提示的测试与语言包缓存版本棘轮。
- 保留后端 `archive_policy` / `archived_total` 接口字段与自动归档机制（默认关闭）。

## 验收
- 运行时页不再渲染“自动归档”状态条及相关文案，列表、筛选、统计行为不变。
- 前端构建通过，静态产物发布后无 console 报错。
- 后端接口契约保持不变，相关前端与 i18n 检查通过。
