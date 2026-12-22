# Spec: Issue #4522 — 本机引擎执行路径先写任务终态后写事件终态，本地完成被误记为「回报丢失补偿」

> 上游 Spec：Issue #4522 评论（comment id 204365246，issue agent 生成，评级 ready）。

## Objective
- 修复本机引擎（`local_claimer` 认领任务）完成路径的终态写入顺序：先 `update_event_complete`、后 `update_task_status`，恢复「事件终态先行」不变量。
- 业务价值：正常本地完成不再被级联误置 `report_missing=1`，真实 `agent_logs`/结构化 `actions` 不再被「skip overwrite」丢弃；`report_missing` 告警口径恢复可信。
- 成功标准：本机路径完成后 `events.report_missing=0`、`cascade_reason=''`、`agent_logs` 落库；10 分钟告警计数 ≤3。

## Scope
### In Scope
- A（最小修复，必做）：`src/domains/runtime/engine/direct_executor.py` 收尾段将 `update_event_complete` 提到 `update_task_status` 之前。
- B（加固，建议）：`_cascade_event_terminal` 增加「同一 task 正在详写终态」短路（按 task_id 终态提交标记判断），防止其它调用点重蹈。
- C（口径，可选）：`report_missing` 仅表示「原始回报确实丢失」；同一执行内事件终态已被正常路径写入时应回滚该补偿标记。
### Out of Scope
- sweeper/timeout_failed 路径的 `report_missing` 触发面（46/161 条，独立口径，不在本单处理）。
- 事件存储层「已终态 → skip overwrite」语义本身（属正确防重设计）。

## Technical Approach
### 方案概述
调换 direct_executor 收尾两次写入的顺序，使级联收敛只在事件仍活跃时生效；辅以级联短路，从根因与口径两端消除误置。
### 实现路径
1. direct_executor 收尾段：先 `update_event_complete`（携带真实 payload），后 `update_task_status`；级联在事件已终态时自然跳过。
2. `_cascade_event_terminal` 增加同任务详写终态短路；新增/调整单测覆盖「先事件终态、后任务终态」回归。
3. 事件终态已由正常路径写入时，详写失败才撤回短路标记，让任务终态级联兜底收敛。

### 关键设计决策
| 决策 | 选项 | 选择 | 理由 |
|------|------|------|------|
| 修复层级 | 仅调顺序 / 调顺序+级联短路 | A 必做、B 建议 | A 治根因，B 防其它调用点重蹈 |
| skip overwrite 语义 | 移除 / 保留 | 保留 | 防重设计正确，误置源于调用顺序而非该保护 |

## Affected Modules
| 模块 | 改动类型 | 说明 |
|------|---------|------|
| src/domains/runtime/engine/direct_executor.py | 修改 | 收尾段写入顺序调换 + 标记持有 |
| src/domains/runtime/engine/cascade.py | 修改 | 详写终态提交中标记登记表 |
| src/domains/runtime/engine/service.py | 修改 | `_cascade_event_terminal` 短路与原子收敛门豁免（B 档） |
| tests/runtime/test_issue_4522_event_terminal_first.py | 新增 | report_missing=0 / agent_logs 落库 / 不变量回归 |

## Acceptance Criteria
- [ ] 单测：本机执行路径完成后断言 `events.report_missing=0`、`cascade_reason=''`，且 `agent_logs` 已落库
- [ ] 单测回归覆盖「先事件终态、后任务终态」不变量，防其它完成路径回退
- [ ] 现网抽一条本机引擎任务：日志不再出现 `cascaded event ...(trigger=update_task_status)` 紧跟 `already completed, skip completed overwrite` 组合
- [ ] 告警回落：`report_missing=1` 近 10 分钟计数 ≤3（仅真实丢报才越线）
- [ ] 所有现有测试通过；新增测试覆盖新逻辑

## Risks & Mitigations
| Risk | Impact | Mitigation |
|------|--------|------------|
| 顺序调换影响本机路径异常分支（如 update_event_complete 抛错后任务状态未收敛） | Med | 单测覆盖异常分支；失败时撤标记后按原路径写任务终态，级联兜底 |
| B 档短路误伤真实丢报补偿 | Med | 短路仅认「同一 task 终态提交中」标记，真实丢报无此标记不短路 |

## Open Questions
- C 档（回滚补偿标记）不随本迭代实施：A+B 后新事件不再被误置标记，存量属 sweeper 口径独立单。