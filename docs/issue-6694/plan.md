# Plan: Issue #6694

## 分流设计（`_execute_task` 收口）

| 出口 | 处理 |
|---|---|
| 成功 / skipped / cancelled / busy requeue | 清空失败状态（既有清理通道） |
| 环境性失败（`error_code ∈ _ENV_FAILURE_CODES`） | `_handle_environmental_failure()`（不动） |
| 普通失败重试耗尽 | 新增 `_handle_normal_failure()` 统一记账 |

## 普通失败统一记账（`_handle_normal_failure`）
- 与环境性失败同一套收敛：`consecutive_failures`（同因 +1、异因归 1）、`last_error_code`、`_compute_backoff_next_run` 退避、`_write_failure_state` 落库（`next_run_at=backoff_until`，与 set 原语语义一致）。
- 熔断：`consecutive ≥ _CIRCUIT_THRESHOLD(=3)` 即置 `circuit_paused`（普通失败无「离线时长」门槛）；告警在熔断跃迁那一刻恰好一次（`_alert_task_failure`）。
- `offline_since` 恒空串（普通失败无离线语义）；告警文案「离线时长」对非环境码显示「不适用」。
- 恢复：与环境性共用 `_try_resume_task`（绑定健康 → 自愈清零续跑；持续失败时按退避节流、每 3 次连续失败再告警一次）。

## 空错误码兜底
- 新常量 `EXEC_FAILED_UNCLASSIFIED = "EXEC_FAILED_UNCLASSIFIED"`（放 Issue #6146 超时错误码旁）。
- 重试耗尽的 ERROR 日志行与 `_handle_normal_failure` 的 `last_error_code` 统一用 `exec_error_code or EXEC_FAILED_UNCLASSIFIED`。

## 改动点（文件 → 位置）
1. `scheduler.py` 常量区：新增 `EXEC_FAILED_UNCLASSIFIED`。
2. `_offline_duration_pair()`：非环境码返回 `("unknown", "不适用（非环境性失败）")`。
3. `_alert_task_failure()`：guidance 尾部分支改为非环境码的通用指引（环境码三分支不动）。
4. `_handle_environmental_failure` 之后新增 `_handle_normal_failure()`。
5. `_execute_task()`：循环前新增 `_normal_failure = None`；重试耗尽分支记录 `_normal_failure = (exec_id, 兜底码, exec_error)` 且 ERROR 行用兜底码；收口三路分流（env / normal / 清理）；清理通道注释同步（普通失败不再走清理）。

## 测试（tests/runtime/test_issue_6694_normal_failure_accounting.py）
- 普通失败连续 3 tick：计数 1/2/3、`last_error_code=EXEC_FAILED_UNCLASSIFIED`、`backoff_until` 生效（退避窗口内不建新 exec）、第 3 次 `circuit_paused=1` 且告警恰好 1 次。
- 成功清空：熔断后退避窗口过半后成功执行 → 计数/错误码清零。
- skipped 清空：退避中 skipped（接管守门）→ 状态清空。
- 环境性不回归：复用 `test_issue_3800_autopilot_offline_backoff.py` 全量跑。
