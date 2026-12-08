# Issue #6139 Spec — tasks/notify 瘦身与 IM 通知统一（一期）

## 目标

1. **通知统一入口**：task / awaiting / pending_review 三族通知收敛到单一实现，
   会话模板写入统一为 `notify._write_conv_note`，降级计数口径一处维护（纯增量）。
2. **失败终态自动通知**：`fail_task` 判定终态失败（重试阶梯走完 / dead-letter）后，
   向 issue 归属人发 `error` 卡片一次；同任务同失败纪元不重发；无归属人兜底仓库群。
3. **消除遗漏**：`_KIND_META` 已注册的 `error` kind 从「零触发」变为「终态触发」。

## 范围

### In Scope（本 PR）

- `im/notify.py`：新增 `_write_conv_note`、`notify_issue_event_async`；
  `notify_issue_event` 兼容扩展 `issue_title` / `pr_titles`。
- `issues_center.py`：`_run_notify` / `_run_awaiting_notify` / `_run_pending_review_notify`
  收敛到单一 `_run_notify_event`（三族共享写模板 + 扇出 + 计数）。
- `engine/service.py`：`fail_task` 终态接 `error` 通知（`FAILURE_ALERTED{epoch}` 防抖）。
- 测试：三族统一入口、模板逐字对齐、终态通知幂等与兜底。

### Out of Scope（二期独立 PR）

- `POST /api/tasks/notify` 删除建卡 / 换 assignee / 建会话 / 上下文重刷。
- 响应字段收窄（去 `issue_id/task_id/conversation_id`，加 `notified/reason`）。
- 原「分配后调 notify」内部调用方迁移到 `ensure_issue_task`；`_agent_type` 删除。

## 验收

- 三族通知各只扇出一次，计数值口径一致；会话模板与旧版逐字一致。
- `fail_task` 终态发一次 `error`；同纪元二次不重发；无归属人只兜底仓库群。
- `blocked` 终态不重复发 `error`（已有 blocked 多级通知）。
- handoff 48 基线 + 既有 im notify 用例全绿。

## 风险

| 风险 | 缓解 |
|---|---|
| 通知协程合并行为漂移 | 模板逐字对齐 + 三族共用一套计数断言 |
| 失败通知风暴 | `FAILURE_ALERTED{epoch}` 标记 + 仅终态触发 |
| 依赖 notify 建卡的存量行为 | 一期不删，二期迁移到 `ensure_issue_task` |