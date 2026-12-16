# Plan: Issue #6792

## 实现路径

1. `src/domains/runtime/engine/no_progress_policy.py`（新增，引擎无关公共层）
   - `task_tier`：按 `agent_type`/`skill` 归类 reasoning / long_running / default。
   - `tier_no_progress_threshold`：任务类型分档阈值；未归类回落既有 600s。
   - `REASONING_ALIASES` + `reasoning_active`：reasoning 活跃度豁免的唯一信号源。
   - `stall_disposition`：hold / redispatch / finalize 三态裁决。
   - `select_switch_engine`：从任务显式引擎集合里选一台不同于上一轮的引擎。
   - `record_redispatch` + `redispatch_success_stats`：重派计数与成功率可观测。
2. `liveness.py`：`REASONING_EVENT_TYPES` 复用 `REASONING_ALIASES`，任务侧/事件侧/
   worker 进度探针共享同一豁免口径。
3. `task_timeout.no_progress_timeout_sec`：显式配置全未命中时走 `tier_no_progress_threshold`。
4. `scheduler._sweep_no_progress_tasks`
   - 扫描附带 `pool_engine_ids`（缺列降级）；重派前 `select_switch_engine` 选替代引擎。
   - 收口/重派由 `stall_disposition` 裁决；重派诊断写 `stall_tier`/`redispatch_count`/
     `engine_switch_from`/`engine_switch_to`，并递增重派计数。
   - `_requeue_no_progress` 收到替代引擎时把 `runtime_id` 指向它（否则回 0）。
5. `stall_observe.effective_threshold`：命中长命令时按任务类型取放大系数，长耗时档
   不再二次 4x；未传 task 保持旧口径。

## 关键决策

| 决策 | 选择 | 理由 |
|---|---|---|
| 豁免落点 | `liveness`/`no_progress_policy` 公共层 | 分支级补丁（#5222/#6726）已证明会复发 |
| reasoning 命名 | 归一到别名集 | 各引擎 reasoning/thinking/thought 命名不一，判定不得依赖字面量 |
| 换引擎边界 | 仅显式引擎集合 | 广播/任领模式由 claim 决定落点，服务端不强行钉死 |
| 长耗时放大 | 按任务类型，不按关键字 | 避免任意任务命中长命令就被推到 2400s |

## 回归

`test_issue_6792_stall_policy.py`（新增）覆盖三件套；定向回归
5222 / 6726 / 2793 / 6049 / 4412 / 6466 / 6705 / 5161 / 3741 / 3772 / 4846 / 5273 /
5970 / 6745 全绿。`test_issue_5161` 的 sre 播种子静默时长上调到 3000s，因为 sre 现在
走长耗时档（默认阈值 2400s），该用例验证的是预检时序而非阈值数值。