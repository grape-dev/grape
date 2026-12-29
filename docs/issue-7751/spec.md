# Issue #7751 Spec — GRAPE_WORK_BRANCH 告警仍复现（遗留派发入口与契约分级）

> 目标分支：weekly-mys。来源：Issue #7751 已发布 Spec v2。

## 目标
消除 `runtime env contract missing: missing=GRAPE_WORK_BRANCH` 在 #6299 修复后的
持续告警：需要的任务稳定拿到 `GRAPE_WORK_BRANCH`，结构上不适用的派发场景分级豁免
（独立计数、不打 WARNING）。

## 现状
- 复现任务：`event_type=a2a_event`、`issue_id=#pr_<N>`（PR 伪卡片）、`agent_type=qa`，
  payload 仅带 `delivery_ref`/`target_base_ref`，无 Issue 绑定场景。
- `scene_recommend` 初始派发：场景未选定，场景基线解析为空后被运行侧按缺失告警。
- 忽略日志：PR 订阅、redo 重派等入口需同源审计。

## 范围（In）
- 派发侧（`src/domains/runtime/pipeline/event_pipeline.py`）：
  - `_inject_work_branch_env` 统一注入/标记：PR 伪卡片从 payload `target_base_ref`
    （其次 `delivery_ref`）回退并写 `GRAPE_WORK_BRANCH_SOURCE`；无回退标
    `GRAPE_WORK_BRANCH_NOT_APPLICABLE`，不写空值、不冒充缺失；
  - `scene_recommend` 未选定场景不写空值，带 `scene_recommend_pending` 标记；
  - `build_task_env` 支持事件上下文（redo/重派/直连快照同源回退）。
- 运行侧（`src/domains/runtime/agents/executor.py`）：
  - 扩展 `_runtime_contract_scope`/`_grade_contract_vars` 适用性：PR 伪卡片、无场景
    基线的推荐任务且无可回退基线时，`GRAPE_WORK_BRANCH` 降为 not-applicable
    （独立计数、不打 WARNING）；有场景声明仍按声明补齐并告警不一致；
  - 保留 #6299 显式 `agent_type` 分级与告警可回溯字段。
- 回归测试：`tests/runtime/test_issue_7751_work_branch_grading.py`。

## 范围（Out）
- 不改 `GRAPE_ISSUE_ID`/`GRAPE_WORK_BRANCH` 语义，不新增第二套指标/告警；
- 不做发布覆盖排查（修复代码已在 dev/main）。

## 验收
- 复现窗口口径告警降为 0，24h 降至真实异常量级；
- PR 伪卡片、PR 订阅、scene_recommend、redo 重派按规则注入或分级豁免；
- 正常 issue/vod/coding/qa/sre 任务仍稳定拿到或显式告警，告警保留
  task_id/issue_id/backend/agent_type/event_type 字段；
- `python3 -m pytest -q tests/runtime/test_issue_7751_work_branch_grading.py` 通过；
  既有 #6299/#3905/#4363 测试通过。