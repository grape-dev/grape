# Task: Issue #4707

- [ ] 后端 `_scene_nodes_for` + `_batch_fetch_agent_statuses(keys, scene_ids, stages)` 场景节点派生
- [ ] 后端 `_query_tasks` 场景解析上移（Issue 级 scene_id → 仓库默认场景）并传入 `scene_ids`/`stages`
- [ ] 前端纯函数模块 `lib/agentStatusCard.js`（状态码映射 / 场景节点派生 / 兜底过滤）
- [ ] `IssuesView.vue` 卡片改消费 `pipeline.nodes`、`sm` 补 `skipped`、兜底按上一帧过滤、刷新不清空 data
- [ ] zh/en `tasks.json` + `TASK_DEFAULTS` 补 `agent_status.skipped`
- [ ] 新增 `tests/runtime/test_issue_4707_agent_statuses_scene.py`（4/2/5 节点、org id≠tag、回退、留痕、takeover、done skipped、_query_tasks 逐 Issue 场景）
- [ ] 新增 `tests/js/test_issue_4707_agent_status_card.js`（映射/派生/兜底/无帧不渲染/刷新保留/双语文案）
- [ ] 同提交登记 `.github/workflows/lint.yml`
- [ ] 前端指纹抬档（`issues-view.js` 85 + FROZEN/SHIPPED + `index.html?v=` + cache_version_ratchet）
- [ ] `pytest` 目标套件 + `make lint` + `scripts/check-arch.py` 通过；`tests/js` 无本单新增红