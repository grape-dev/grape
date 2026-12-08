# Spec: Issue #5273 — 重派接管单写者、scratch 显式交接、批量判定可续跑

> 目标基线: weekly-mys | 来源: Issue 评论 205953769（Spec v2）

## Objective

1. 任务重派/接管前显式终止旧实例并广播，保证同一 task 任一时刻只有一个写者。
2. 工作区重建提供显式 scratch 交接（新实例按显式路径读取旧实例草稿）与可查询的 takeover 事件。
3. 批量语义判定支持 `--subset` / 断点续跑，并将「探测延迟 vs 整批延迟」纳入档位选择。

## Scope

### In Scope（本仓）
- 调度重派路径写前终止旧实例：`requeue`/`no_progress`/`transient_retry`/`sweep_no_session`。
- 终止动作可查询、可复盘：广播 `takeover` 事件（`action=takeover_requeue_terminate`）。
- scratch 显式交接：checkpoint 快照登记 `handoff` 元数据，新实例按显式路径读取并注入续跑上下文。

### Out of Scope（跨仓依赖）
- `semantic_batch_check.py`（analysis-qa 技能）不在本仓工作树：全仓检索 `semantic_batch_check` / `analysis-qa`
  零命中，`.grape/skills/qa` 下无 analysis-qa 技能。`--subset`、断点续跑、探测延迟选档在其归属仓实现，
  本仓登记跨仓依赖；本次不伪改外部脚本。
- 不改 opengw 网关限流策略，不改写历史 qa-verdict 数据。

## Acceptance Criteria（本仓可交付部分）

- [x] 非人工重派路径写前显式终止旧执行：吊销 `tko_`、吊销旧 worker `tk_`、接管会话 aborted + generation+1。
- [x] 终止动作落可查询 `takeover` 事件（含 reason/session/generation/event_seq）。
- [x] scratch 显式交接：`checkpoint.record_handoff/load_handoff`，续跑注入显式读取快照路径。
- [ ] 网关满档不整批降级 / `--subset` 断点续跑 / 探测延迟选档 → 归属仓实现（跨仓依赖，见 plan.md）。
- [x] 不回归 #5161（requeue 重建工作区）与 #5165（heartbeat/分级超时）。