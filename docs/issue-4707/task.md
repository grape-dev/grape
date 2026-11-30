# Task: Issue #4707

- [x] 后端 `_scene_nodes_for` + `_batch_fetch_agent_statuses(keys, scene_ids, stages)` 场景节点派生
- [x] 后端 `_query_tasks` 场景解析上移（Issue 级 scene_id → 仓库默认场景）并传入 `scene_ids`/`stages`
- [x] 前端纯函数模块 `lib/agentStatusCard.js`（状态码映射 / 场景节点派生 / 兜底过滤）
- [x] `IssuesView.vue` 卡片改消费 `pipeline.nodes`、`sm` 补 `skipped`、兜底按上一帧过滤、刷新不清空 data
- [x] zh/en `tasks.json` + `TASK_DEFAULTS` 补 `agent_status.skipped`
- [x] 新增 `tests/runtime/test_issue_4707_agent_statuses_scene.py`（4/2/5 节点、org id≠tag、回退、留痕、takeover、done skipped、_query_tasks 逐 Issue 场景）——14 项通过
- [x] 新增 `tests/js/test_issue_4707_agent_status_card.js`（映射/派生/兜底/无帧不渲染/刷新保留/双语文案）——15 项通过
- [x] 同提交登记 `.github/workflows/lint.yml`
- [x] 前端指纹抬档（`issues-view.js` 85 + FROZEN/SHIPPED + `index.html?v=` + cache_version_ratchet + i18n cacheVer 110 / 指纹）
- [x] `pytest` 目标套件 + `make lint`（exit 0）+ `scripts/check-arch.py`（PASS）通过

## 验证记录

| 检查 | 结果 |
|------|------|
| `tests/runtime/test_issue_4707_agent_statuses_scene.py` | 14 passed |
| `tests/js/test_issue_4707_agent_status_card.js` | 15/15 通过 |
| `tests/runtime/test_issue_3444_comment_content_dedup.py`、`tests/api/test_takeover_error_surface_and_status.py` | 通过（既有口径未回归） |
| `tests/api/test_frontend_bundle_source_ratchet.py`、`test_frontend_cache_version_ratchet.py`、`test_i18n_locale_cache_ratchet.py` | 仅 `test_all_views_css_content_bound_to_version` 红（基线既有：`origin/weekly-13-ch` 同点红，`all-views.css?v=103` 登记指纹 4d4307e526c23436 vs 实际 88beec2d800e939d） |
| `tests/api/test_issue_2072_issue_number_int.py::test_query_tasks_keeps_non_numeric_ident` | 基线既有红（基线同点失败，fake cursor 注入未生效） |
| `tests/arch/test_silent_except_ratchet.py` | 基线既有红（基线同点 2 failed，全仓漂移与本单无关） |
| `make lint` | exit 0 |
| `python3 scripts/check-arch.py` | RESULT: PASS |
| `tests/js` 相关存量用例（deeplink / 3694 / auth_page / 4237 / 4260 / 3355） | 与基线一致，无本单新增红 |