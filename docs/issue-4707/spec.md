# Spec: Issue #4707 — 「AGENT 节点状态」卡片按场景节点派生 + 视图/入口稳定

> Baseline: `weekly-13-ch`（场景注入的权威工作分支；正文写的 `arch-weekly-11-ch` 在当前远程分支清单中已不存在）
> 需求源：Issue #4707 评论 id=204527233（issue 阶段 Spec Document）

## Objective
把需求详情「AGENT 节点状态」卡片的数据源从「写死 5 个经典 Agent」改为「本 Issue 实际场景的节点集合」，
并让该卡在任意视图/入口下稳定存在。

## 为什么要改（两处缺陷）
1. **4 节点场景多画 SRE**：后端 `_batch_fetch_agent_statuses(keys)` 循环 `AGENT_ORDER` 生成 5 节点，
   无场景入参；`_query_tasks` 里「Issue 级 scene_id → 仓库默认场景」的解析发生在调用**之后**，
   卡片落字段时拿不到场景，只能退固定 5 节点。本仓 30 个场景中 2/3/4 节点共 21 个（70%）。
2. **卡片随视图/入口间歇消失**：前端 `agentStatusCardHtml` 原样遍历 `tk.agent_statuses`，判空即整卡不渲染；
   该字段只有 `/issues/mine` 返回；`loadDetailExtras` 刷新时把 `pipeline.data` 置 `null`，失败也不保留旧帧，
   卡片与下方「流水线场景」卡一起闪断。

## Scope
### A. 前端 `src/api/frontend/app/src/views/IssuesView.vue`
1. 卡片数据源改为 `pipelineData().nodes`（与下方「流水线场景」卡同一批对象，`GET /issues/{id}/pipeline`）：
   `node_status` 0/1/2/3/4/5 → pending/running/completed/failed/cancelled/skipped；
   label 用 `node.name || node.id || node.tag`；跳转序号取 `node.latest_event.seq`。
2. 状态映射表 `sm` 补 `skipped`（`–` · `var(--t3)`），`TASK_DEFAULTS` 与 `shell/locales/{zh,en}/tasks.json` 补
   `agent_status.skipped`。
3. 兜底：`pipeline.data` 未就绪时用 `tk.agent_statuses` **按上一帧节点集合 id/tag 过滤**后渲染；
   从未成功加载过（无帧）→ 整卡不渲染（绝不回退固定 5 节点，否则 SRE 又被画回来）。
4. `loadDetailExtras` 刷新只置 `pipeline.loading`，不清空 `pipeline.data`；失败保留旧帧。
   旧帧带 task 身份（`pipeline.taskId`），换需求时不会被误用于新需求。
5. 列表详情（模板 307）与全屏详情（模板 704）继续共用同一 computed。

### B①②. 后端 `src/domains/runtime/issues_center.py`（canonical；`src/api/issues_center.py` 是 shim，不改）
1. `_batch_fetch_agent_statuses(keys, scene_ids=None, stages=None)`：每个 key 先取
   `get_pipeline_config(scene_id, repo_key=rk)` 的 `nodes`（复用进程内 60s 缓存），**空/异常才回退** `AGENT_ORDER`；
   节点匹配保留 id 优先 + tag 兜底、`skipped_takeover` 与 `DEDUP_LEFTOVER_STATUSES` 留痕排除、
   `takeover→running` 别名；输出字段不变 `{agent, label, status, status_num, latest_seq, latest_title}`，
   `label` 用 `node.name` 回退 `node.id`；无事件节点在 `stage ∈ DONE_STAGES` 时给 `skipped`（对齐流水线卡）。
2. `_query_tasks` 把「Issue 级 `scene_id` → 仓库默认场景 `get_repo_scene`」解析**上移到调用之前**，
   构造 `scene_ids={(repo_key, "#issue_id"): scene_id}` 与 `stages` 传入。

### Out of Scope
- 不改 `list_repo_issues` 的 `agent_statuses` pop；详情接口不补该字段。
- 不改插件仓 `@grape-dev/grape-dsh`。
- 不合并「AGENT 节点状态」与「流水线场景」两张卡。
- 不改 `AGENT_ORDER`/`AGENT_LABELS` 常量、不修改 `compute_node_statuses` 语义。

## Acceptance Criteria
- 4 节点场景卡片 = 4 节点、无 `sre`，与「流水线场景」卡逐节点一致（id/顺序/状态/颜色）。
- 2/3/5 节点场景分别渲染 2/3/5 个；org 场景 `id≠tag`（`org_vod` vs `vod`）正常。
- 同 Issue 在「我的需求」「仓库全部」两视图卡片内容相同；详情内切视图不闪断。
- 深链 / F5 / 看板点开 / 事件页返回，四种入口首帧一致（允许一次 <300ms 骨架）。
- `takeover` 显示执行中；`cancelled`/`failed`/`skipped` 与流水线卡一致。
- `grape issues mine`（`/issues/mine`）对 4 节点场景只输出 4 节点，5 节点仍 5 个，无场景配置回退 5 个。
- PR 伪卡片仍不显示该卡。
- 现有 pytest 与 tests/js 全绿；`/issues/mine` 其余字段（`scene`/`stage`/`is_running`）不变；新套件已登记 `lint.yml`。
- 前端指纹抬档（`FROZEN` + `SHIPPED` + `index.html?v=` + `test_frontend_cache_version_ratchet` 冻结值）。