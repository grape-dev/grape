# Spec: Issue #6726 — reasoning 持续流式时 no-progress 看门狗不得判死

> 基线：weekly-mys @ 9415378c6e7550798ad336ec349f37a49220f603 | 优先级：P1 | 类型：bug

## Objective

长 reasoning 流（atomcode 等 ndjson 引擎）在无工具产出时不得被判死。reasoning 仍在
流式输出即视为执行流存活：不重派、不耗尽、不写 `NO_PROGRESS_FAILED`；收口交给任务
总时长预算（`TASK_TIMEOUT`）。

## 现状与证据

- 现场 seq=223417 / task=t_ceb8f9b64d49：`NO_PROGRESS_REASONING_IDLE`（diagnostic）
  → `NO_PROGRESS_REQUEUE(no_activity, progress_age=271.55s, heartbeat_age=10.65s)`
  → `NO_PROGRESS_EXHAUSTED(requeues=1, stall_kind=reasoning_idle_exhausted)`
  → `NO_PROGRESS_FAILED`。
- 该档阈值 90s、豁免上限 270s；有效进展 271.55s 仅略超豁免，reasoning 仍在流式且
  心跳存活，属模型长推理而非真挂起。
- `#6049` 修复 commit `ab34ba1183`（`fix: #5222 gate no-progress on last effective progress`）
  已在 `origin/weekly-mys`、`origin/dev-zj`、`origin/main`、`origin/daily` 历史中；
  但该 gate 在「reasoning 超豁免上限」子路径仍会重派——即使构建包含 gate 也会复现。

## Scope

### In Scope
- `src/domains/runtime/engine/scheduler.py`：`reasoning_active=true` 时豁免重派/耗尽/判死。
- 诊断口径：豁免窗内 `NO_PROGRESS_REASONING_IDLE`；超上限 `NO_PROGRESS_REASONING_HELD`。
- 真挂起判死：无心跳 + 无工具活动 + 无 reasoning 三条件齐备才走重派/耗尽。

### Out of Scope
- 引擎侧 atomcode 长推理行为优化。
- `#6614`（opencode/云沙箱）分支。
- 事件侧 `pending_self_report` 回收口径（任务侧为权威判据）。

## Acceptance Criteria

- [x] reasoning 持续流式（`reasoning_active=true`）时不产生 `NO_PROGRESS_REQUEUE`，更不进入
      `NO_PROGRESS_EXHAUSTED`/`NO_PROGRESS_FAILED`。
- [x] 豁免上限耗尽后转入 `NO_PROGRESS_REASONING_HELD` 延长观察，`requeues` 不增加。
- [x] 真挂起（无心跳、无工具活动、无 reasoning）仍按阈值回队一次、耗尽后判死。
- [x] 回放 seq=223417 形态，终态不为 `NO_PROGRESS_FAILED`。
- [x] 现有测试全绿，新增用例入 CI。

## 发布覆盖结论

- 合入版本：`ab34ba1183` 已在 `origin/weekly-mys`（`9415378c6e`）历史中，且在 `origin/dev-zj`、
  `origin/main`、`origin/daily` 均可达。
- 线上运行版本：样本诊断 `reasoning_exemption_max_sec=270` 与重派时 `progress_age=271.55s`
  符合「旧豁免值/旧判据」形态，说明线上部署构建早于该 gate，属发布未覆盖而非合入缺失。
- 本单需在同一发布通道（weekly-mys → dev-zj → 线上）随构建发布，方可对齐「合入版本 ↔
  线上运行版本」。