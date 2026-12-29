# Spec: Issue #8137 — 定时任务列表缺少技能时提供可核验的任务类型

> 来源：Issue #8137（后台反馈 #52768）已发布 Spec 评论 214102589。本文件为实现侧落档，范围与已发布 Spec 一致。

## Objective

- 引擎任务元数据接口 `GET /api/runtime/runtimes/{runtime_id}/tasks`（`list_runtime_tasks`）在任务未绑定技能时，除 `skill=""` 外返回可核验的技能绑定状态与任务类型标识。
- 接口契约中说明 `skill` 空串语义，使调用方能区分「不挂技能的自动化任务」与「任务元数据类型缺失」。
- 保留原始历史：不修改 `agent_tasks` 存量数据与任务历史记录。

## Scope

### In Scope

- `list_runtime_tasks` 每行新增 `skill_bound`（bool）与 `event_type`（任务类型/领域标识）。
- 同一任务元数据视图 `GET /api/runtime/credentials/{cid}/tasks`（`list_credential_tasks`）返回同形字段——两处产出同一 `agent_tasks` 视图，语义必须一致。
- 契约副本与文档同步：路由 description（`runtime.py` / `runtime_view.py`）、`src/api/frontend/shell/openapi.json`、`help/api/openapi-baseline.json`、`contracts/openapi_baseline.json`、`help/api/14-runtime.md`、`docs/openapi/14-runtime.md`、`src/api/frontend/shell/help.html`。
- 单测覆盖三类返回结构：绑定技能任务、无技能自动化任务、元数据缺失。

### Out of Scope

- 不新增端点、不改前端页面展示、不改任务派发与技能选择规则。
- 不做数据回填、不改 `agent_tasks` 写入侧（`enqueue_task`）。

## 语义

| 行状态 | `skill` | `skill_bound` | `event_type` | 调用方结论 |
|--------|---------|---------------|--------------|------------|
| 绑定技能 | `qa-cli` | `true` | `a2a_event` | 技能名可直接核验 |
| 无技能自动化 | `""` | `false` | `autopilot_event` | 不挂技能的自动化任务 |
| 元数据缺失 | `""` | `false` | `""` | 任务记录缺类型标识，不等于「无技能」 |

## Acceptance Criteria

- [ ] 未绑定技能的引擎任务返回 `skill_bound=false` 与真实 `event_type`，不再仅以 `skill=""` 表达。
- [ ] 绑定技能任务返回真实技能名且 `skill_bound=true`。
- [ ] 契约描述与文档说明 `skill` 空串语义，可区分无技能自动化与元数据缺失。
- [ ] 新增单测覆盖三类结构，现有相关用例通过。
- [ ] 存量数据与历史记录零改动。
