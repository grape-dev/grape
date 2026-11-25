# Issue #4412 任务拆解（Task）

- [x] 新增 `stall_observe.py`：阻塞分类 / 三分进展 / stalled 判定 / 通知 / 时间线 / 重试预览。
- [x] `fail_task` 接入阻塞分类：401/403/缺配置置 `blocked` 终态 + 结构化原因。
- [x] `blocked` 纳入任务终态（`task_states`），事件侧级联映射 failed/-1（`cascade`）。
- [x] 调度器追加 `sweep_stall_observability`：有效进展判定 + 幂等留痕 + 通知（不重派）。
- [x] 流水线视图/Issue 详情叠加 `observability`：阻塞原因、阶段链、最后有效进展、心跳。
- [x] 重派回执追加 `retry_preview` 与幂等键（不重复建 PR/发评论/推进下游）。
- [x] 测试：`tests/runtime/test_issue_4412_stall_observe.py`（28 用例）。
- [x] 回归：`test_issue_2793_no_progress` / `test_fail_task_idempotent` / `test_task_checkpoint` 通过。
- [x] 门禁：`scripts/check-arch.py` PASS；undefined/duplicate/F811/async-blocking 未新增。