# Issue #5166 需求文档（实现基线）

> 权威 Spec：Issue #5166 评论 id=205525580（Spec v2，目标分支 `weekly-mys`）。
> 本文是同源实现摘要，不替代 Issue Spec。

## 目标

任务终态写入与事件终态收敛并入同一事务，消除 sweeper 因「原始回报丢失」批量合成补偿终态；写失败短退避重试，耗尽写 `failure_phase`；事件 `result` 与 Agent 结论语义解耦。

## 现状与根因

- `update_task_status` 在同一事务内先写 `agent_tasks` 终态、再级联 `events` 终态，但级联失败（如锁超时）被吞成 warning 后仍 `commit` → 产生「任务已终态、事件仍 running」中间态。
- 后续 sweeper 对该中间态执行级联，因取不到真实结论而写 `系统补偿，原始回报丢失｜...`，本期窗口 21 条（14 条集中在锁风暴时段）。

## 范围

In：`src/domains/runtime/engine/cascade.py`、`src/domains/runtime/engine/service.py::update_task_status / converge_event_to_task / _cascade_event_terminal_impl`、`tests/runtime/`。
Out：不改 sweeper 周期/阈值；不改 worker 回报协议；不新增迁移。

## 验收标准

- AC1 任务先终态、事件仍 running → 同事务收敛，事件 result 无补偿文案。
- AC2 DB 写失败 1 次 → 退避重试成功，不产生回报丢失。
- AC3 重复收敛 → 幂等 noop。
- AC4 重试耗尽 → `failure_phase=cascade_converge` 精确归因。
- AC5 现有测试通过（基线既有失败不属于本单改动）。

## 不变量

- 补偿文案仍保留用于运维可观测，但语义由 `cascade_reason` / `result_kind` 承载，不计入 Agent 结论。
- 重试仅在事务持有者（`update_task_status` / `converge_event_to_task`）内做，不嵌套持锁。