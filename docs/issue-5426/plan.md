# Plan: Issue #5426

## 改动点
1. `finish_reason_terms.py`：登记终态 `completed_with_errors`（读取侧不再当未知值丢弃）。
2. `result_validity.py`：新增收尾写操作错误识别（仅短文本 + 明确 5xx/网关/熔断语义）。
3. `finish_reason.py`：completed + 收尾写错误（结果文本或结构化错误码）推导为
   `completed_with_errors`，`counts_as_success` 自然为 false。
4. `service.complete_task`：命中时从 task_messages 回取最近一条非错误正文替换 result；
   错误写入 agent_tasks.errors，failure_category=completed_with_errors；
   事件 failure_info 落 finish_reason 与 session_circuit 窗口。
5. `event_store.update_event_complete`：completed 终态同样允许落该 failure_info。
6. `health_scorer`：completed_with_errors 与 result 为收尾错误的行不计成功。

## 验证
- `tests/runtime/test_issue_5426_completion_write_error.py`
- 回归：`test_issue_4902_finish_reason.py`（基线既有 2 例失败，本次不新增失败）、
  `test_issue_6405_complete_task.py`、`test_issue_6405_result_validity.py`
