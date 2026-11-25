# 方案: Issue #4236 — 流水线表格空态（方案 A）

## 决策

在 `Pipeline.vue` 表格 `tbody` 内新增一个条件行：`pagePipes.length === 0` 时渲染空态。文案由单一计算属性 `emptyState` 依据数据状态决定，保证与顶部提示条同源。

## 条件与文案

| 条件 | 空态 | 词条 |
|------|------|------|
| `pagePipes` 空 且 `has_tasks_without_events`/`tasks_without_events` 非空 | 数量 N 与提示条同源 | `pipeline.empty_no_events_title` + `pipeline.empty_no_events_hint`（`count`） |
| `pagePipes` 空 且无无事件任务 且 `appliedQuery` 非空 | 无匹配 | `pipeline.empty_no_match_title` + `pipeline.empty_no_match_hint` |
| `pagePipes` 空 且无无事件任务 且未搜索 | 通用空态 | `pipeline.empty_no_records_title` |

- N 直接取 `props.data.tasks_without_events.length`，与提示条 `tweShown`/`tweMore` 同一数据源。
- `has_tasks_without_events` 为兜底：数组为空时仍以服务端布尔标记判断。

## 实现

1. `Pipeline.vue`
   - 模板 `tbody` 在 `v-for` 行后追加 `v-if="pagePipes.length === 0"` 的空态行（`colspan=8`）。
   - 新增 `tweTotal` / `hasTasksWithoutEvents` / `hasAppliedQuery` / `emptyState` 计算属性。
   - 空态行样式：居中文案，禁用行 hover/pointer 交互。
2. 词条：`shell/locales/{zh,en}/pipeline.json` 各新增 5 个键。
3. 缓存守卫（改 UI 源与语言包必须同步）：
   - `shell/index.html`：抬 `pipeline.js?v=`、`all-views.css?v=`、`__I18N_CACHE_VER__`。
   - `tests/api/test_frontend_cache_version_ratchet.py`：FROZEN、ALL_VIEWS。
   - `tests/api/test_frontend_bundle_source_ratchet.py`：pipeline.js 的 FROZEN/SHIPPED。
   - `tests/api/test_i18n_locale_cache_ratchet.py`：CACHE_VER、LOCALE_FINGERPRINT。

## 测试

- 新增 `tests/js/test_issue_4236_pipeline_empty_state.js`（源码级断言）：空态行接线、三种状态判定、N 同源、zh/en 词条齐备、有记录时既有表格行为不变、Vue 内无新增硬编码中文。
- 回归运行 `make test-js` 与相关前端守卫 pytest。