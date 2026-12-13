# Issue #6573 实施计划 — agent_tasks.event_seq 跨引擎错位

> 目标分支：weekly-mys ｜ 关联：Issue #6573（Spec v2，见 Issue 评论）

## 根因

`agent_tasks.event_seq` 未校验归属即可落库：某任务把另一逻辑任务（另一引擎/仓库）的
`events.seq` 借来当自己的 `event_seq`。读侧按 `event_seq` 反查 `agent_tasks` 归因，
于是把 A 引擎的 timeout 记到 B 引擎，且该任务落入「无 seq 映射」盲区（`obs logs --task_id` 空）。

## 改动

1. **写侧归属校验**（`engine/service.py`）
   - 新增 `event_seq_owned_by_other_task(cursor, event_seq, repo_key, issue_id, agent_type)`：
     以 `(repo_key, issue_id, agent_type)` 为逻辑任务归属键，同键的历史任务（重派/占位复用）
     共享 seq 合法；任一项非空且不等即判为他任务占用。
   - `enqueue_task` 在写 `agent_tasks` 前同事务校验；占用时清空 `event_seq`、置
     `event_seq_unmapped=1`、写结构化 `EVENT_SEQ_UNMAPPED` 诊断 + WARNING
     （task_id / event_seq / 占用 task_id），任务仍按原路由 claim/执行。
   - `update_task_status` 终态级联与 `scheduler` 超时 sweeper 复用同一校验：历史错位行
     不再把本任务终态写进别人的事件。
2. **读侧归因一致性**（`routes/events.py` detail）
   - `task` / `engine_instance` 反查只认同仓库/同角色的任务，借号行不再被回填成本事件归因。
3. **timeout 独立终态**（`engine/service.py` + `scheduler.py`）
   - 超时终态级联在 `failure_info` 写 `completion_reason=timeout`（`finish_reason=timeout`）；
     detail 以顶层 `completion_reason` 暴露；`parse_failure_info` 保留该字段。
   - 超时落任务终态时事件终态收敛在同一事务（既有 `_cascade_event_terminal`）完成，仅对
     本任务自己的 seq 生效。

## 数据模型

`agent_tasks.event_seq_unmapped INTEGER NOT NULL DEFAULT 0`（迁移 `202612100002`，
新装库由 `schema_ddl` 直接带列）。

## 测试

- `tests/runtime/test_issue_6573_event_seq_unmapped.py`：借号拦截 / 同键重派保留 / 跨角色不复用。
- `tests/runtime/test_issue_6573_event_detail_attribution.py`：detail 忽略借号任务、暴露 timeout 结论。

## 依赖

`events list/detail` 的 `engine_type` / `runtime_id` 回填由 Issue #6537（PR #3526，base=weekly-mys）
交付；本单不重复实现，只补写侧校验、timeout 独立终态与 detail 反查一致性。