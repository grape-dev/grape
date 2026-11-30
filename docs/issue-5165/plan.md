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