# Issue #5165 任务拆解

- [x] 新增 `timeout_policy.py`：档位/静默窗口/心跳周期/stale 阈值单一来源。
- [x] `executor.py`：结构化心跳事件 + 心跳重置静默计时 + 超时进度快照与归因。
- [x] `scheduler.py`：`_sweep_no_progress_tasks` 双轨 AND 判据 + stale 阈值。
- [x] `task_activity.py`：`last_heartbeat_epoch` 读取任务心跳。
- [x] `checkpoint.py`：快照携带 `progress_snapshot`，超时收尾可续跑。
- [x] 派发 env 注入：`agent.py` / `cloud_worker.py` 同源下发策略值。
- [x] 测试：`tests/runtime/test_issue_5165_timeout_policy.py` 覆盖 5 条 Acceptance Criteria。
- [x] 回归：`test_issue_2793_no_progress.py` 双轨 AND 口径更新；既有 4902/3741/3772/超时配置全通过。