# Plan: Issue #4707

## 方案总览
一侧派生、两处消费：后端在批量查询里按场景 `nodes` 派生 `agent_statuses`（顺带修好插件/CLI 口径），
前端把卡片改成消费同页已有的 `pipeline.nodes`（顺带修好视图/入口不稳定），两者共用 id/tag 双匹配与同一状态码口径。

## 后端（`src/domains/runtime/issues_center.py`）
1. 新增 `_scene_nodes_for(repo_key, scene_id)`：懒加载 `mgmt.public.get_pipeline_config`（60s 进程缓存，
   key=`(scene_id, repo_key)`），返回 `nodes` 列表；空/异常 → `[]`（由调用方回退 `AGENT_ORDER`）。
2. `_batch_fetch_agent_statuses(keys, scene_ids=None, stages=None)`：
   - 按 key 取场景节点；同批按 `(scene_id, repo_key)` 只解析一次（本地 `_nodes_cache`，与进程缓存同源）。
   - 节点为空 → `[{"id": a, "tag": a}] + AGENT_LABELS` 回退（与 `routes/pipeline.py:313` 同款兜底）。
   - 每节点：id 优先、tag 兜底匹配最新事件（排除 `skipped_takeover` / `DEDUP_LEFTOVER_STATUSES`）；
     `status` 走 `EVENT_STATUS_MAP`（含 `takeover→running`）；`status_num` 取同名映射值。
   - 无事件节点：`stage ∈ DONE_STAGES` → `skipped`(5)，否则 `pending`(0)；done 阶段 `cancelled` → `completed`
     （与 `compute_node_statuses` 逐条对齐）。
   - 输出字段不变，`label = node.name || node.id`。
3. `_query_tasks`：把仓库默认场景解析块上移到 `_batch_fetch_agent_statuses` 调用之前，构造
   `scene_ids`/`stages` 传入；`_scene_name_cache` 复用已解析的 scene map（不新增第二套缓存）。

## 前端
1. 新增纯函数模块 `src/api/frontend/app/src/lib/agentStatusCard.js`：
   - `agentStatusKey(v)`：0/1/2/3/4/5 与字符串状态 → `pending|running|completed|failed|cancelled|skipped`。
   - `rowsFromNodes(nodes)`：场景节点 → 卡片行 `{agent,label,status,latest_seq}`（fresh 帧）。
   - `rowsFromStatuses(nodes, agentStatuses)`：按节点 id/tag 过滤 `agent_statuses`，按节点序输出（兜底帧）。
2. `IssuesView.vue`：
   - `pipeline` reactive 增 `taskId`（data 归属需求）与 `frame`（该需求上一帧节点集合）。
   - `pipelineData()` 对「属于别的需求的旧帧」返回空对象（换需求不误用旧帧）。
   - `agentStatusCardHtml`：`fresh`（data 就绪且属本需求且有 nodes）→ `rowsFromNodes`；
     否则 `frame` 属本需求 → `rowsFromStatuses`；两者皆无 → `''`（整卡不渲染）。`sm` 补 `skipped`。
   - `loadDetailExtras`：只置 `pipeline.loading`，不改 `pipeline.data`；成功覆盖并记录 `taskId`/`frame`，失败保留旧帧。
3. i18n：`shell/locales/{zh,en}/tasks.json` 补 `agent_status.skipped`；`TASK_DEFAULTS` 同步兜底键。

## 测试与门禁
- `tests/runtime/test_issue_4707_agent_statuses_scene.py`：4/2/5 节点场景、org `id≠tag`、未知/空场景回退 5 节点、
  去重留痕排除、`skipped_takeover` 排除、`takeover→running`、done 阶段 skipped、`_query_tasks` 逐 Issue 场景解析。
- `tests/js/test_issue_4707_agent_status_card.js`：状态码映射、场景节点派生、兜底过滤（不复活 SRE）、无帧不渲染、
  刷新不清空 data、双语文案与 `sm` 补 `skipped`。
- 同提交登记 `.github/workflows/lint.yml`。
- 前端指纹：`issues-view.js` 84 → 85，重算 FROZEN/SHIPPED 指纹 + 源清单（新增 lib），
  同步 `index.html?=85` 与 `tests/api/test_frontend_cache_version_ratchet.py`。

## 风险
| 风险 | 缓解 |
|------|------|
| 兜底把 SRE 画回来 | 兜底只用「上一帧节点集合」过滤；无帧整卡不渲染 |
| 换需求时旧帧串味 | `pipeline.taskId` 归属校验，跨需求一律视为空 |
| 批量路径 N+1 | 复用 `get_pipeline_config` 60s 缓存 + 同批 `(scene_id, repo_key)` 只解析一次 |
| 语义漂移 | 复用 `EVENT_STATUS_MAP`/`DEDUP_LEFTOVER_STATUSES`/`DONE_STAGES`，不新造状态表 |