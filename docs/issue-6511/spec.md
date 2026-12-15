# Issue #6511 需求文档（实现基线）

> 权威 Spec：Issue #6511 评论 id=208597313（目标分支 `weekly-mys`）。本文为同源实现摘要，不替代 Issue Spec。

## 目标

任务异常失败（如 `ProcessExitError`）或由 sweeper 系统补偿兜底时，原始错误与最后已知事件不丢失、可追溯。

## 现状与根因

- 失败终态由 `fail_task` / `update_task_status` 写入，`agent_tasks.errors` 保留原始错误，但事件侧 `failure_info` 未附带最后已知事件与原始 task/event 关联。
- 任务已终态、事件仍 `running` 时，sweeper 走 `_cascade_event_terminal` 只带任务状态与 exit_code；归因由补偿文案反推，原始 `ProcessExitError` 等根因被「系统补偿，原始回报丢失」覆盖。

## 范围

In：`src/domains/runtime/agents/failure_info.py`、`src/domains/runtime/engine/service.py`
（`_cascade_event_terminal_impl` / `_fetch_original_task_failure` / `fail_task`）、
`src/domains/runtime/engine/cleanup.py`（sweeper 传入原任务 id）、`tests/runtime/`。

Out：不改 sweeper 周期/阈值；不改 worker 回报协议；不新增库表列（原始关联字段落在既有
`events.failure_info` JSON 载体，无迁移）。

## 验收标准

- AC1 任务异常失败后，事件 `failure_info` 可查到异常类型、摘要/堆栈、exit_code，以及最后已知事件（状态、seq）与原始 task/event 关联。
- AC2 sweeper 补偿优先透传原任务失败证据，不再把根因覆盖成笼统「原始回报丢失」。
- AC3 原始证据缺失时显式标注 `original_report_missing`，文案含「原始回报丢失」，并保留原始 task/event 关联。
- AC4 详情接口（`parse_failure_info` 读取路径）原样返回上述字段。
- AC5 现有相关测试无新增失败（`test_issue_1938` 既有 4 条基线失败不属于本单改动）。