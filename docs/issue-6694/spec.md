# Spec: Issue #6694 — 普通失败重试耗尽后不计入 consecutive_failures

> 来源：Issue 评论中的 Issue Agent Spec（评级 ready）；本文件为开发侧存档，验收以 Issue 评论 Spec 为准。

## 目标
Autopilot 调度器对普通（非环境性）执行失败：重试耗尽后同样推进 `consecutive_failures`、写入可归因 `error_code`、按统一退避/熔断收敛。

## 现状（根因）
`_execute_task()` 的重试循环结束后只有「环境性失败」分流（`_env_failure` → `_handle_environmental_failure`）；普通失败仅记录一条 ERROR 后落入清理通道，`_clear_failure_state()` 把 `consecutive_failures` 清回 0，退避/熔断/告警永不生效；执行器未回写错误码时日志与状态里 `error_code` 为空串。

## 成功标准
- 普通失败连续 3 tick：计数依次 1/2/3、`backoff_until` 生效、第 3 次触发熔断告警。
- 空 `error_code` 时日志与 `last_error_code` 均为 `EXEC_FAILED_UNCLASSIFIED`。
- 仅成功/明确跳过清空失败状态；环境性失败既有行为不回归；现有测试通过。

## 范围
- In：`src/domains/runtime/engine/scheduler.py` 失败分流与清理；空错误码兜底；回归测试。
- Out：不改环境性失败记账/恢复；不新增告警通道；不修执行器自身归因。

## 熔断后的续跑语义（本单明确）
普通失败的熔断与环境性失败共用同一状态机：`_try_resume_task()` 的绑定健康探测恢复后自愈续跑（绑定健康即清零重来）。与「永久停用」相比，自愈路径不引入「无人工恢复通道的任务死亡」风险；持续失败时退避持续节流、告警按每 3 次连续失败重复一次（有节奏可观测，不刷屏每 tick）。
