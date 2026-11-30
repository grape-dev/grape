# Issue #5165 方案：活跃度双轨 + 分档超时 + 可续跑快照

Target branch: `weekly-mys`

## 目标
根治长任务被「静默窗口 / 无进展 sweep」误杀：活跃度判据从「仅 stdout」升级为
「进程存活 + 结构化心跳 + stdout」三轨，仅三者皆无才判无进展。

## 单一来源：`src/domains/runtime/engine/timeout_policy.py`
- 基准：静默窗口 600s / 任务超时 1800s。
- 心跳周期默认 30s，下限 10s / 上限 120s，且 ≤ silent_window/10。
- 无进展 stale 阈值 = 3× 心跳周期（默认 90s）。
- 分档：standard 1× / long 2× / xlong 3× / max 4×；优先级 skill > 场景 > 全局，
  任务级显式 env 最高且不重复乘档位。
- 派发路径（`agent.py` / `cloud_worker.py`）解析后 `setdefault` 注入
  `RUNTIME_TIMEOUT_TIER` / `RUNTIME_HEARTBEAT_INTERVAL` / `RUNTIME_STALE_WINDOW`，
  worker（executor）与 scheduler 同源读取。

## 改动点
1. `executor.py`
   - 无 stdout 期间按心跳周期 `yield ("heartbeat", {...})`，落 task_messages；
     心跳重置静默计时，避免长命令/长思考被 -9 误杀。
   - 静默强杀收尾 `done` 增加 `progress_snapshot`（worktree diff / todo / 最后步骤）
     与超时归因（tier / silent_window / heartbeat）。
2. `scheduler.py`
   - `_sweep_no_progress_tasks` 双轨 AND 判据：仅「无 stdout 进展」且「无新心跳」
     才回炉；新 worker 用 stale 阈值（默认 90s），旧 worker 无心跳字段回退 stdout 口径。
3. `task_activity.py`
   - 新增 `last_heartbeat_epoch`（读 `type='heartbeat'`），供 sweep 判活。
4. `checkpoint.py`
   - 快照支持 `progress_snapshot` provider，超时收尾 result 可携带、重试可续跑。
5. `agent.py`
   - 超时 fail 文案追加归因（档位 / 静默窗口 / 任务类型）与 progress_snapshot。
   - 旧 worker 兼容：`HEARTBEAT_ENFORCE_AFTER` 默认关闭，缺失心跳字段不误杀。

## 兼容与回滚
- exit_code 枚举不变（-1 有尾输出 / -9 无输出）。
- 旧 worker 混跑窗口期内无心跳事件，scheduler 回退既有 stdout 口径。
- 所有新配置坏值静默回落默认，不拖垮主链路。
## QA 二轮复审修复（comment id=205529736）
1. **AC2 生产 -9 可达**：心跳不再重置 `_last_output`（真实进展），只作为「进程存活」
   信号并**计入 `_silent_extend_cap` 有界续期**；额度耗尽后由 `timeout_policy.silence_verdict`
   判 `silence_extend_cap_exhausted` 并走原 -9 收尾。新增真实 executor 级 -9 用例：
   无输出无心跳（窗口 0.1s / 额度 0）与心跳启用但额度耗尽（虚拟时钟）两种。
2. **AC4 开关接线**：`HEARTBEAT_ENFORCE_AFTER` 在 `_sweep_no_progress_tasks` 读取。
   默认关闭 = 旧 worker 缺心跳字段按未知回退 stdout 口径；打开（兼容窗口结束）后恢复
   #4902 `stall_verdict` 的 heartbeat_missing 回炉语义。
3. **AC3 归因测试**：新增 `timeout_policy.build_timeout_failure_message` 单一来源，
   `agent.py` 超时 fail 文案复用它；测试断言 `tier` / `silent_window` / `task_type`
   及 attempts/retries、progress_snapshot 均出现在文案中（覆盖 4 档 + 兜底 + 快照）。
4. **单一来源 / 双轨独立**：executor 终止判据改用 `timeout_policy.silence_verdict`；
   `task_activity.last_progress_epoch` 排除 `type='heartbeat'`，scheduler 的
   `no_activity`（真实进展）与 `_heartbeat_alive`（进程心跳）真正独立。
5. **#4902 语义变化说明**：原 `not _stall.get("stalled")` 短路在兼容窗口内会把「缺心跳
   字段」误当 stalled、与 AC4 冲突；现改为 AND 双轨 + 开关控制的 legacy 分支，
   **属有意收敛**（Spec Out of Scope 不再重复改 #4902 终态语义）。
