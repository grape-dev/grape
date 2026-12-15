# Issue #6614 需求文档：最后有效进展门控覆盖 opencode 引擎与云沙箱分支

> 来源：Issue #6614（Spec 见 Issue 评论 id=209000499，基线更正见 id=209000703）｜目标分支 `dev-zj`

## 1. 现象与证据

- 事件 `seq=211435`（任务 `t_e6dc8a09ecb3`，`engine_instance=opencode:…:88-sandbox`，
  `ProcessExitError / phase=stalled`，`exit_code=-1`）。
- `task_errors`：`NO_PROGRESS_REQUEUE, reason=no_activity, silent_sec=1011, threshold=600,
  attempt=1/limit=1`；重派额度耗尽后收口 `failed`。
- 收口后 `result_text` 只剩 worker 的心跳文案（`[heartbeat] engine=opencode executing`）——
  判据、豁免、重派轮次全部不可归因。
- 同期 codearts/atomcode 分支（#5222 已覆盖）无同类事件 → 引擎分支差异，不是平台不可用。

## 2. 目标

1. opencode 引擎与云沙箱（cubesandbox）分支接入「最后有效进展」门控：心跳存活、引擎仍在
   执行的长任务不再因 600s 无新进展被误判重派。
2. 真中断（心跳存活但工具流 600s 无活动）回队一次并 supersede 旧 run，避免双结论。
3. 重试耗尽时 `result` 携带可归因信号（判据 / 停顿类型 / 各年龄 / 重派轮次），不再只有心跳。
4. 上述分支有回归用例，现有测试全通过。

## 3. 范围

In：`engine/liveness.py`（判据四态与在飞上限）、`engine/task_activity.py`（在飞事实采集）、
`engine/scheduler.py`（判据消费与收口文案）、`engine/cloud_worker.py`（沙箱轮上报节奏）、
`engine/stall_observe.py`（读侧卡片口径同步）、`tests/runtime/test_issue_6614_*.py`、
`.github/workflows/lint.yml`（用例登记）。

Out：任务编排与派发策略（不改「派给谁 / 派发优先级」）、feedback 补 `event_seq`、
`events list` 的 `since/until` 与 provider 过滤（域外附属项，另行跟进）。

## 4. 验收标准（对应实现）

| # | 验收 | 落点 |
|---|------|------|
| ① | opencode / 云沙箱长任务（工具在飞）不被 600s 静默误判重派 | `liveness.classify_progress` 的 `tool_running` 态 + `task_activity.open_tool_epoch`；`test_issue_6614_branch_progress_gate.py::TestToolRunningVerdict` / `::TestSweepBranchGate::test_long_command_in_flight_is_not_requeued` |
| ② | 真中断回队一次并 supersede 旧 run，无双结论 | `scheduler._requeue_no_progress`（既有 supersede 语义）+ 判据 `tool_open_since=None` 分支；`::TestSweepBranchGate::test_real_interruption_requeues_once_and_supersedes` / `::test_requeued_execution_is_not_requeued_twice` |
| ③ | 重试耗尽时 result 可归因 | `scheduler._no_progress_result_text`（收口写 `result_text`）；`::TestFinalizeAttribution` |
| ④ | 判据真源不被产出侧合并窗口饿死 | `cloud_worker._LOG_MERGE_WINDOW_SECONDS` + `_merged_buffer_due`；`::TestCloudWorkerReportCadence` |
| ⑤ | 读侧卡片与判据同口径 | `stall_observe.EFFECTIVE_PROGRESS_TYPES` 单源 + 卡片在飞字段 + `evaluate_stall` 同界；`::TestReadSideSharesJudge` |
| ⑥ | 现有测试全通过 | 见 PR 描述的测试命令清单 |