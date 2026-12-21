# Plan: Issue #6726

## 实现路径

1. `src/domains/runtime/engine/scheduler.py`（`_sweep_no_progress_tasks`）
   - 在 `classify_progress` 之后新增 `reasoning_active=true` 守卫：不重派、不耗尽、不判死；
     豁免窗内写 `NO_PROGRESS_REASONING_IDLE`，超上限写 `NO_PROGRESS_REASONING_HELD`（各一次）。
   - 该守卫位于 `stalled` 重派/耗尽分支与 `_heartbeat_escalation` 心跳存活升级分支之前，
     使 reasoning 流式不会借任一分支收口。
   - 真挂起路径不变：`no_activity ∧ ¬heartbeat_alive` 仍按 `no_progress_retries` 回队/耗尽。
2. `tests/runtime/test_issue_6726_reasoning_hold.py`
   - 回放样本：阈值 90s / 豁免 270s / 有效进展 271s / reasoning 流式 / 心跳存活 → 多轮仍 running，
     无 REQUEUE/EXHAUSTED/FAILED。
   - 真挂起对照：无心跳 + 无工具活动 + 无 reasoning，耗尽上限 → `NO_PROGRESS_FAILED`。
3. 同步 `tests/runtime/test_issue_5222_progress_signal.py` 的「超豁免」断言与
   `docs/issue-5222/ops-threshold.md` 口径表。

## 关键决策

| 决策 | 选择 | 理由 |
|---|---|---|
| reasoning 流式处置 | 延长观察，不重派 | 无 reasoning 是判死三条件之一，reasoning 未断即非真挂起 |
| 收口边界 | 任务总时长预算 | 避免无界 running；`TASK_TIMEOUT` 提供独立、可归因的终止 |
| 诊断码 | 窗内 IDLE / 超上限 HELD | 运维可区分「豁免窗内」与「已超上限但仍在推理」 |

## 发布覆盖

`#6049` gate（`ab34ba1183`）已合入 weekly-mys 及下游通道；线上样本诊断显示旧豁免值，
属部署版本未覆盖。本单修复随同一通道发布后给出「合入版本 ↔ 线上运行版本」对照。