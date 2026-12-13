# Plan: Issue #6705

## 实现路径

1. `src/domains/runtime/engine/timeout_policy.py`
   - 新增终态根因枚举 `ROOT_CAUSES`（timeout / no_progress_heartbeat_alive /
     engine_death / worker_death）与选择函数；
   - `apply_policy_env` 注入 `RUNTIME_TASK_TOTAL_BUDGET`，让 worker 环内检查与
     服务端巡检使用同一预算口径。
2. `src/domains/runtime/engine/scheduler.py`
   - 新增 `_sweep_task_timeout()`：扫描 running 任务，按
     `resolve_policy(task)["total_budget"]` 计算 elapsed，超限调用
     `_finalize_task_timeout()` 收口 `timeout_failed`，诊断写
     `root_cause=timeout`；
   - `_sweep_no_progress_tasks`：新增心跳存活 + 有效进展 age ≥ exemption_max
     的有界升级分支——先写诊断，达到 `no_progress_retries` 上限后
     `_finalize_no_progress` 收口；既有判据与重派路径不变；
   - 既有收口诊断统一补 `root_cause`；
   - 调度循环在 no-progress 巡检前调用超时巡检。
3. `src/domains/runtime/agents/hwcloud_acp.py`
   - 环内全局超时优先读 `RUNTIME_TASK_TOTAL_BUDGET`，与外部巡检同源；
     保留为快速路径，不作为唯一执法者。
4. `src/domains/runtime/agents/failure_info.py`
   - 补偿/退出归因透传 `root_cause`，读侧保留；`classify_root_cause`
     优先返回显式根因，并把 timeout 语义从 `completion_reason/finish_reason/phase`
     归入 `timeout`。
5. `tests/runtime/test_issue_6705_task_timeout_enforcement.py`。

## 关键决策

| 决策 | 选择 | 理由 |
|---|---|---|
| 执法者位置 | 服务端巡检为主 | 引擎可能挂起或死亡，环内检查在挂起时不可达 |
| 超时终态 | `timeout_failed` | 既有专用终态，事件映射 failed 且 `completion_reason=timeout` |
| 硬上限口径 | `total_budget` | 与 #5471 预算口径一致，含档位倍率 |
| 心跳存活无进展 | 有界升级 | 保住 #5165 合法长任务不被误杀 |
| 竞态 | 共用 `status='running' AND started_at=?` | 与 no-progress 巡检/重派互不踩踏 |
| 巡检默认模式 | `enforce`；`shadow`/`off` 显式 opt-in | Spec AC 要求巡检开箱即独立收口，默认 shadow 会让终态永不到达 |

## 根因覆盖范围

`root_cause` 覆盖服务端可判定的四类执行期终态：超时巡检写 `timeout`，no-progress
巡检写 `no_progress_heartbeat_alive`/`engine_death`/`worker_death`，离线判死写
`worker_death`/`engine_death`，事件 `failure_info` 原样透传这些结构化证据。派发/排队
阶段的收口（引擎池不可达、未认领超时、绑定缺失等）不属这四类，`_fail_task_with_reason`
不写 `root_cause`：这些路径没有超时或死亡证据，强行写入会把派发失败误标为执行期根因。

## 风险

- 服务端巡检误杀合法长任务 → 硬上限取 `total_budget`；需要先观测可显式设置
  `RUNTIME_TASK_TIMEOUT_SWEEP_MODE=shadow`，只写诊断不落终态。
- 双巡检竞态 → 乐观 started_at 条件，后到者返回 False。