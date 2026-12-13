# Spec: Issue #6705 — hwcloud 引擎任务超时执法缺口

> 基线：weekly-mys @ 322ff1c7900d8657ec374bfe711d192e863c8401 | 优先级：P1 | 类型：bug

## Objective

让 hwcloud 引擎任务的「超时」与「假死」都有独立于事件消费循环的执法者：任务运行
时长超过生效超时即由服务端巡检收口；心跳存活但长时间无有效进展的任务有有界升级
路径；收口终态可归因。

## 问题

1. 全局超时检查写在 `hwcloud_acp` 事件生成器 `while True` 循环体内，生成器在
   `yield` 处挂起或消费端阻塞时永不执行（实测 3628s 任务未收口）。
2. `_sweep_no_progress_tasks` 判死条件是「无活动 ∧ 无心跳」，心跳存活的停滞任务
   直接 `continue`，无上限无升级（实测静默 40min+ 仍 running）。
3. 终态缺少可区分超时 / 引擎死亡 / worker 死亡的根因字段。

## Scope

- 服务端新增按 `started_at + resolve_policy(total_budget)` 的 running 任务超时巡检。
- no-progress 巡检补「心跳存活 ∧ 无有效进展 ≥ exemption_max」有界升级分支。
- 收口诊断统一写入 `root_cause` 枚举，事件 `failure_info` 可读。

## Out of Scope

- 不改 #5165 双轨语义（心跳存活的合法长任务不得被误杀）。
- 不改 hwcloud 单工具静默阈值取值策略，不重构引擎事件循环。
- 派发/排队阶段的失败（引擎池不可达、未认领超时、绑定缺失等）不写 `root_cause`：
  这些路径没有超时或死亡证据，写入会把派发失败误标为执行期根因。

## 根因覆盖范围

`root_cause` 覆盖服务端可判定的四类执行期终态：超时巡检写 `timeout`，no-progress
巡检写 `no_progress_heartbeat_alive`/`engine_death`/`worker_death`，离线判死写
`worker_death`/`engine_death`，事件 `failure_info` 原样透传这些结构化证据。其余通用
收口路径（`_fail_task_with_reason` 未传 `failure_info`）不在本 AC 的四类之内，保持不写。

## Acceptance Criteria

- 运行时长超过生效超时的任务由服务端巡检独立收口，终态标注超时且 `root_cause=timeout`；
- 巡检默认 `enforce`，`shadow`/`off` 需显式配置；
- 事件读取阻塞时超时仍能触发，有单测覆盖；
- 心跳存活但无有效进展超 `exemption_max` 的任务有界升级后收口，有单测覆盖；
- 心跳存活且仍有有效进展的长任务不被误杀；
- 终态带 `root_cause`，可区分 `timeout` / `engine_death` / `worker_death` / `no_progress_heartbeat_alive`；
- 既有测试全部通过。