# Issue #6721 — 任务拆解

- [x] timeout_policy：qa 节点动作分档（review / readback / comment）。
- [x] timeout_policy：按有效进展的续期模型与档位最大值封顶。
- [x] task_activity：读取最后有效进展时间。
- [x] scheduler：超时巡检按续期截止收口，判死前落 `last_effective_progress_at` /
      `completed_nodes` 快照。
- [x] failure_info：续期快照随终态与补偿归因透传。
- [x] metric_rollup：超时失败口径覆盖 `timeout_failed`（服务端巡检终态）。
- [x] 回归测试：`tests/runtime/test_issue_6721_timeout_renewal.py`。