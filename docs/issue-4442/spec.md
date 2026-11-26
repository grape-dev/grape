# Spec: Issue #4442 — 重派 plugin 事件在 AnyIO 线程取 get_event_loop() 抛错被吞

> 来源：Issue #4442 正文 + Issue Agent Spec 评论（已发布，developability=ready）。
> 本文件为 Coding 落地的需求快照，口径与上述两处一致。

## Objective

修复 plugin 模式下任务重派（`dispatched`/`running` → requeue）时 `pipeline/node/requeued`
事件在 AnyIO 线程池线程中 emit 失败、异常被整体吞掉的问题；恢复事件可靠投递，并让失败
可通过日志字段与指标定位。

## 现象与根因

- 生产 `grape-mgmt` WARNING：`[redispatch] plugin event emit failed: There is no current
  event loop in thread 'AnyIO worker thread'.`（Loki 1h=1 / 24h=4 / 7d=6）。
- `redispatch_event` 是同步路由 → FastAPI/Starlette 在 AnyIO 线程池线程执行；Python ≥3.10
  在该线程调用 `asyncio.get_event_loop()` 直接抛 `RuntimeError`（不再是 3.8 的自动创建语义）。
- 该异常被 `except Exception` 整体吞掉：`pipeline/node/requeued` **零 emit**、无补偿、无指标，
  日志缺 `repo_key`/`issue_id`/`task_id`，线上无法定位是哪次重派丢了事件。

## Scope

### In

- `src/domains/runtime/routes/events.py` 重派分支的 loop 获取与 emit 调度。
- 失败路径日志五字段（`seq` / `task_id` / `repo_key` / `issue_id` / `agent_type`）与
  `grape_pipeline_event_emit_fail_total{reason}` 指标。
- 覆盖「有 running loop / 无 running loop / emit 抛异常」三类路径的单测。

### Out

- #4302（`src/api/a2a_dispatch.py:359`）同类 API 误用，另行处理。
- 重派业务语义与成功回执语义变更（仅可观测性增强）。
- 全仓 `get_event_loop()` 系统性清理。

## Acceptance Criteria

- [ ] 无 running loop（`threading.Thread` 模拟 AnyIO 线程池）+ `is_plugin_mode()=True` →
  `pipeline/node/requeued` **恰好 emit 一次**，无 `plugin event emit failed` WARNING。
- [ ] 有 running loop 上下文同样只 emit 一次（不重复、不漏发）。
- [ ] `_bus.emit` 抛异常 → WARNING 含 `seq/task_id/repo_key/issue_id/agent_type`，
  `grape_pipeline_event_emit_fail_total` +1。
- [ ] 全量现有测试通过；改动文件中无残留 `asyncio.get_event_loop()`。
- [ ] 生产回归（sre 观察）：7 天内 `plugin event emit failed` 计数为 0。