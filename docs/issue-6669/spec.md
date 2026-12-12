# Issue #6669 需求文档（实现基线）

> 权威 Spec：Issue #6669 评论 id=209345052（目标分支 `weekly-mys`）。本文为同源实现摘要，不替代 Issue Spec。

## 目标

消除「系统补偿，原始回报丢失」补偿终态：任务终态与事件终态在同一事务内收敛并覆盖成功/失败/超时/取消全部路径；回报落库失败短退避重试，用尽写 `failure_phase`；sweeper 只做最后兜底且透传原始错误；发布校验命中无源补偿即告警。

## 现状与根因

- #5166 已让 `update_task_status` 同事务收敛任务/事件终态；#6511 已让 `failure_info` 保留原始错误。
- 但 sweeper 路径（pending 超时、无进展、孤儿事件）在 `agent_tasks.result_text` 为空时直接合成补偿文案，`events.result` 仍只写「原始回报丢失」，原始 `errors` 与执行流最后文本没有进入 result。
- sweeper 对「任务已终态、事件仍活跃」的事件补偿，缺少「同事件无活跃主控」闸门。

## 范围

In：`src/domains/runtime/engine/cascade.py`（统一终态 helper / 文案透传）、
`service.py`（主路径调用 helper、执行流文本回填、sweeper 闸门、发布校验）、
`cleanup.py`（sweeper 触发归因 + 发布校验周期调用）、
`src/kernel/cascade_converge_metrics.py`（无源补偿计数）。

Out：不改 worker 回报协议、不重构 sweeper 调度、不清理历史 failed 记录、不改失败统计算法。

## 验收标准

- 任务先写终态、事件仍 running → 同事务收敛，事件 result 无补偿文案。
- 成功/失败/超时/取消四类终态均有覆盖用例。
- 回报写 DB 失败 1 次 → 退避重试成功，不产生补偿终态。
- 补偿时 result 保留原始错误与最后已知事件状态。
- 多主控并发收口只收敛一次（幂等）；有活跃执行行时 sweeper 让位。
- 发布校验命中无原始错误的补偿终态即告警。