# Issue #5471 外层看门狗总预算配置说明（批次 1：T1 + T2）

外层看门狗在基础 `task_timeout` 到期后不再无条件判死：有持续进度（progress_snapshot /
心跳）时续跑，直到总预算硬上限；仅静默窗口无输出或总预算耗尽才判超时。这里说明总预算
的配置入口与上限口径。

## 配置优先级（高 → 低）

1. 任务级 env（`env_extra`）：`RUNTIME_TASK_TOTAL_BUDGET`（规范名）或
   `RUNTIME_TOTAL_BUDGET`（兼容短名），任一命中即为任务级最高优先。
2. 进程级 env：同上两种键名（部署级覆盖）。
3. 配置文件 `configs/task-timeout.json` 顶层 `total_budget`（示例见
   `configs/task-timeout.example.json`）。
4. 派生默认：`2 × 基础 task_timeout`，且硬顶 `4 × 全局基准 = 7200s`。

总预算不得低于基础 `task_timeout`：显式值过小时回退为 `task_timeout`（`clamped`）。
显式 env / 配置文件属运维手动覆盖，不受派生硬顶约束。

## 上限口径（对齐 Spec §四）

- 派生总预算硬顶 `4 × DEFAULT_TASK_TIMEOUT_SECONDS = 4 × 1800 = 7200s`：
  max 档基础 `task_timeout` 已是 7200s（4×基准），因此 max 档不再有续跑额度；
  long 档 3600s 可续跑到 7200s；standard 档 1800s 可续跑到 3600s。
- 总预算跨 attempt 共享扣减：重试的退避与上一轮耗时计入同一 wall-clock 截止点，
  最坏总耗时不超过总预算（不再出现每轮重试重置满额预算、max 档 2×7200s = 8×基准）。
- 预算已耗尽（剩余 0）或下一次重试退避会跨过截止点时，不再发起新 attempt；
  0 预算按「立即终态」处理，不会回落到满额 `task_timeout`。
- 跨 attempt「跳过已成功步骤」与完整 T3 断点复用不在批次 1 范围。

## 云沙箱路径

云沙箱任务（`cloud_worker` 注入 `_execute_fn` 的路径）同样接入外层进度感知看门狗：

- 外层按 `total_budget` 施加同一硬上限，并在超时终态透出 `phase`（最近流式事件类型）
  与 `timeout_reason`；
- 内层 `dispatch_execution_async(max_exec_seconds=total_budget)` 不再以基础
  `task_timeout` 提前截断长 QA；
- 云沙箱不做多 attempt 整体重跑（执行函数自带沙箱生命周期与清理），只做单次执行 +
  进度感知续跑 + 总预算终态；本地 `_execute_task` 路径仍保留超时自动重试。

## 超时原因（timeout_reason）

- `silent_timeout`：无进度且静默已达 `silent_window`（内置档位常命中）。
- `timeout_budget_exhausted`：总预算（含续跑 / 跨 attempt）耗尽（对齐规划 §四命名）。
- `no_progress_after_budget`：仅在显式把静默窗口调到大于 `task_timeout` 时可达。

## phase 口径

- `phase` 取任务最近一次流式事件类型（`step_start` / `tool_use` / `text` / `reasoning` /
  `step_finish`），无事件登记时回退 `execution`，用于定位超时卡在哪个执行阶段；
- `timeout` 语义仍由保留的 `task timed out after {N}s` 签名与服务端 `classify_phase` 承载，
  不因 `phase` 改为真实阶段而改变失败分类。

## 示例

```json
{
  "total_budget": 7200,
  "per_skill": {
    "coding-cli-1": 10800
  }
}
```

```bash
# 任务级 / 进程级覆盖（两键等价，任务级优先）
RUNTIME_TASK_TOTAL_BUDGET=7200
RUNTIME_TOTAL_BUDGET=7200
```
