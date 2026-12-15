# Issue #6511 方案设计

## 方案概述

原始错误与最后已知事件统一落在既有 `events.failure_info` JSON 载体，不新增库表列：

- 新增结构化键：`last_known_event{status,seq}`、`original_task_id`、`original_event_seq`、
  `original_report_missing`、`stack_summary`（可选）。
- `failure_info.py` 提供 `attach_failure_context` 统一附加上述关联；
  `failure_info_for_compensation` 负责「优先原始证据、缺失显式标注」的补偿归因。
- `parse_failure_info` / `finalize_failure_info` 白名单保留新键，确保详情读取与
  `update_event_complete` 收尾重建不洗掉补偿上下文。

## 实现路径

1. **失败终态路径**：`fail_task` 在写事件 failed 前回读事件当前状态，附加
   `last_known_event` 与 `original_task_id`/`original_event_seq`，再交给
   `update_event_complete`。
2. **补偿路径**：`_cascade_event_terminal_impl` 通过 `_fetch_original_task_failure`
   按 `task_id`（缺省按 `event_seq` 取最新终态任务）回读 `agent_tasks.errors/result_text/exit_code`；
   原始证据存在 → `failure_info_for_exit` 保留异常类型/摘要/exit_code；缺失 →
   级联兜底归因并置 `original_report_missing=true`、文案标注「原始回报丢失」。
3. **sweeper**：`_recover_stuck_events` 把原任务 id 传入级联，保证原始证据精确回读。

## 关键设计决策

| 决策 | 选项 | 选择 | 理由 |
|------|------|------|------|
| 原始关联存放位置 | 新增列迁移 / 复用 failure_info | 复用 failure_info | 免跨域迁移，读取路径已解析该字段 |
| 补偿归因来源 | 补偿文案 / 原始任务证据 | 原始任务证据优先 | 避免笼统文案覆盖真实根因 |
| 原始证据缺失 | 静默 / 显式标注 | 显式标注并保留关联 | 满足可诊断性与可追溯 |

## 测试

`tests/runtime/test_issue_6511_original_failure_passthrough.py` 覆盖失败终态、sweeper 补偿、
converge 补偿、原始证据缺失与解析往返。

## 风险

| 风险 | 缓解 |
|------|------|
| 原始证据回读失败阻断收敛 | 回读失败返回空 dict，降级标注缺失，仍完成补偿 |
| 收尾重建丢字段 | `parse/finalize` 白名单保留新键，附单测 |