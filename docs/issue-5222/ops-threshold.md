# 运维口径：无进展（NO_PROGRESS_*）判据与阈值

> 适用：`runtime` 域 sweeper（任务侧 `_sweep_no_progress_tasks`、事件侧
> `sweep_stuck_events_once`）与 worker 侧 `[progress]` 诊断日志。
> 代码唯一来源：`src/domains/runtime/engine/liveness.py`。

## 1. 判据：看「最后有效进展」，不看「最后活动」

| 指标 | 事件类型 | 用途 |
|------|---------|------|
| `last_activity_at` | 任意（含 `reasoning`、`step_start`、`step_finish`） | 仅诊断：说明「引擎还在动」 |
| `last_tool_call_at` | `tool_use` / `tool_result` / `tool_finish` | 工具心跳是否还在 |
| `last_effective_progress_at` | 工具心跳 + `text`（消息产出） | **判死依据** |
| `last_reasoning_at` | `reasoning` | 推理是否还在输出（豁免判定） |

`reasoning`、`step_start`、`step_finish` **不计入**有效进展——否则「一直思考/一直转圈」
会被当成进展，判据失效。

## 2. 三态结论（`progress_verdict`）

| verdict | 条件 | sweeper 行为 |
|---------|------|-------------|
| `progress` | 有效进展年龄 < 阈值 | 不动作（并发指纹判据照常）；例外：命中重复步（`repeated≠None`）且 `reasoning_active=true` 时不重派，只写 `NO_PROGRESS_REASONING_IDLE` 诊断 |
| `reasoning_idle` | 有效进展超阈值，但 reasoning 仍在窗内输出且在豁免上限内 | 只写一次 `NO_PROGRESS_REASONING_IDLE` 诊断，**不重派、不收口** |
| `stalled` | 其余 | 走重派/收口：未达上限 → `NO_PROGRESS_REQUEUE`；达上限 → `NO_PROGRESS_EXHAUSTED` + `NO_PROGRESS_FAILED`。**例外（#6726）**：`reasoning_active=true` 时不论是否超豁免上限都不重派、不耗尽、不判死，只写 `NO_PROGRESS_REASONING_IDLE`（窗内）/`NO_PROGRESS_REASONING_HELD`（超上限）诊断，收口交给任务总时长预算 |

`stalled` 的细分原因写在 `stall_kind`：

| `stall_kind` | 含义 | 典型排查方向 |
|--------------|------|-------------|
| `stream_silent` | 连执行流都没有（reasoning 也超窗） | 模型流中断、ACP 子进程挂起、worker 上报停滞 |
| `reasoning_idle_exhausted` | reasoning 一直输出但无任何工具调用/产出，超豁免上限 | 模型空转（提示词/上下文问题、重复推理）。#6726 起只留 `NO_PROGRESS_REASONING_HELD` 诊断，不重派/不判死 |
| `engine_heartbeat_without_progress` | 有 step_start/step_finish 心跳但无进展 | 引擎空转循环、工具调用被权限拦截 |
| `no_progress_data` | 完全没有可解析执行流 | 数据缺失/落库异常（保守判死） |

## 3. 与 #4902 心跳判据的组合关系（单一判据源，禁止两套并行口径）

本单 rebase 到 dev-zj 时，基线已在同一文件 `liveness.py` 落地 Issue #4902 的
`stall_verdict`（心跳 `heartbeat_missing` + 无进展 `no_progress`，无进展窗随任务侧基础阈值），并被
`scheduler._task_stall_verdict` 与 `_sweep_no_progress_tasks` 消费。收敛结果如下——
**没有两套无主从关系的无进展判据**：

| 判据 | 入口 | 阈值来源 | 说明 |
|------|------|---------|------|
| 心跳缺失 `heartbeat_missing` | `liveness.stall_verdict` | `heartbeat_stall_window_seconds()`（env `LIVENESS_HEARTBEAT_STALL_SECONDS`，默认 600s） | 仅远端任务采信 `agent_runtimes.last_seen_at`；direct/降级按 unknown |
| 无进展 `no_progress` | `liveness.classify_progress`（**唯一实现**） | 任务侧：该任务生效的 `no_progress_timeout_sec`（被 `timeout_policy.stale_window` 只收紧不放宽）；事件侧：`progress_stall_window_seconds()`（env `LIVENESS_PROGRESS_STALL_SECONDS`，默认取 `no_progress_policy.DEFAULT_NO_PROGRESS_TIMEOUT_SEC`） | 工具调用 + 消息产出；reasoning 仍流式即视为存活——任务侧不重派/不判死（收口交给任务总时长预算），事件侧仍有界豁免 |

组合方式（`stall_verdict` 内部转调 `classify_progress`，不再自己比较时间戳）：

- `stall_verdict` 内部二者**并列（OR）**：心跳缺失与无进展各自独立成立——这只决定诊断口径
  （`stall_reason` / `heartbeat_age` / `#5165` legacy 兼容窗口），不是任务侧收口的判定入口；
- 任务侧（`scheduler._sweep_no_progress_tasks`）以 `reasoning_active` 为**唯一豁免**：`stall_disposition`
  返回 `hold` 时在 `_legacy_heartbeat_stall` / `_heartbeat_escalation` 之前直接 `continue`：reasoning 仍流式时，
  即使 `stall_verdict` 报心跳缺失/无进展，也不重派、不耗尽、不判死，心跳判据不参与任务侧收口，
  收口交给任务总时长预算；
- 任务侧（`scheduler._sweep_no_progress_tasks`）与事件侧（`cleanup._pending_self_report_live_seqs`）
  调**同一个** `classify_progress`，差异只在阈值来源（任务有 per-task 配置链，事件只有全局窗），
  该差异已在上表显式声明；
- `scheduler._task_stall_verdict` 只产出**诊断/legacy 兼容**结论（`stall_reason`、
  `heartbeat_age`、`#5165` 兼容窗口判定），进展窗固定取全局 `progress_stall_window_seconds()`；
  权威判死结论由 sweeper 按任务生效阈值直接调 `classify_progress`——两处窗口不同不会分叉，
  因为只有后者能触发重派/收口；
- `#5165` 的结构化心跳（`task_messages.type='heartbeat'`）是**进程存活**信号，不是进展；
  最近心跳在 `stale_window` 内时不回炉（双轨 AND），与上面的运行时心跳判据是两回事。

## 4. 阈值与配置

| 配置 | 默认 | 作用 |
|------|------|------|
| `RUNTIME_NO_PROGRESS_TIMEOUT` / 配置链 `no_progress_timeout_sec` | 660s | 有效进展窗口（per-skill / per-repo / 任务 env 可覆盖） |
| `LIVENESS_PROGRESS_STALL_SECONDS` | 派生自基础阈值（660s） | 进展窗缺省值；事件侧（pending_self_report 豁免）也用它——必须与任务侧同值，否则事件先于任务被回收 |
| `LIVENESS_HEARTBEAT_STALL_SECONDS` | 600s | 心跳缺失窗（仅远端任务） |
| `PENDING_STREAM_ACTIVE_WINDOW_SECONDS` | 600s | 仅「执行流活跃窗」（`stream_active`）判定，**不再单独决定判死** |
| `NO_PROGRESS_TOOL_IN_FLIGHT_MAX_SECONDS` | `阈值 × 4`（660s 阈值 → 2640s），不低于阈值本身 | 「工具在飞」豁免上限（Issue #6614）：工具从 `tool_use` 到回执之间没有新进展是正常的（长命令/长终端输出）；超过上限才回到判死/重派路径 |
| `NO_PROGRESS_REASONING_EXEMPTION_MAX_SECONDS` | `阈值 × 3`（660s 阈值 → 1980s） | reasoning 豁免上限；低于阈值时按阈值取。任务侧 `reasoning_active` 豁免不受其关闭，上限只决定 IDLE/HELD 诊断；事件侧据此有界回收 |
| `RUNTIME_NO_PROGRESS_RETRIES` / `no_progress_retries` | 1 | 重派上限；0 = 命中即收口 failed |
| `RUNTIME_NO_PROGRESS_ENABLED` / `no_progress_enabled` | true | 总开关；false = 只诊断不动任务 |

> 660s 对推理型引擎的口径：**reasoning 仍在流式即视为执行流存活**——任务侧不重派、不耗尽、
> 不写 `NO_PROGRESS_FAILED`，收口交给任务总时长预算（`task_timeout`）；豁免上限（默认
> 1980s）只决定诊断口径（窗内 `NO_PROGRESS_REASONING_IDLE`，超上限 `NO_PROGRESS_REASONING_HELD`），
> 事件侧仍按有界豁免回收 reasoning-only 执行。
> 需要为长推理场景放宽时，优先调 `no_progress_timeout_sec`（per-skill 更精确），
> 其次调 `NO_PROGRESS_REASONING_EXEMPTION_MAX_SECONDS`；不要把某一侧单独写死数字——
> 任务侧与事件侧会立刻分叉（#1071 教训）。

## 5. 排障：如何区分「模型流中断」与「上报链路停滞」

1. 看 `task_errors` 里最近一次 `NO_PROGRESS_*` 条目的四类时间戳：
   - `last_tool_call_sec = null` 且 `last_reasoning_sec` ≈ `last_activity_sec` ⇒ 全程无工具调用，
     问题在模型/引擎流侧，不在工具执行；
   - `last_tool_call_sec` 有值但很大 ⇒ 卡在某个工具调用（对应 `engine_heartbeat_without_progress`
     或 `stream_silent`）。
2. 同任务 worker 日志（journalctl）搜 `[progress]`：
   - 有 `verdict=reasoning_idle|stalled` 行、但服务端 `task_messages` 同期空白 ⇒ **上报链路停滞**；
   - worker 侧同样没有任何事件 ⇒ **引擎/模型流中断**（`seq=151404` 属此类）。
3. 事件侧：`pending_self_report` 任务只在 reasoning 持续输出时短暂豁免（上限同 §4），
   超上限事件可正常回收，不会长期滞留。

## 6. 回放参照（seq=151404）

| 观察点 | 值 |
|--------|----|
| `started_at` | 2026-12-01T06:45:26Z |
| 最后 reasoning | 06:49:01Z（起跑后 215s） |
| 判死时刻 | 06:59:17Z（`silent_sec=831`） |
| 复查结论 | `progress_verdict=stalled`、`stall_kind=stream_silent`、`last_tool_call_sec=null`
⇒ 模型流中断；调整后结论仍是重派（真静默不豁免），但诊断可自解释；若同一轨迹的 reasoning
持续到判死时刻，则窗内按 `reasoning_idle`、超上限按 `reasoning_held`，均只诊断、不重派（本单要修的误判形态）。

## 7. Issue #6792：任务类型分档、reasoning 归一与先重派+换引擎

判据与处置收敛到引擎无关公共层 `src/domains/runtime/engine/no_progress_policy.py`，
任务侧 sweeper、事件侧 cleaner 与 worker 进度探针共享同一口径。

| 维度 | 口径 |
|------|------|
| 任务类型分档 | 推理型（coding/qa/issue/vod/chat）基础阈值 660s；长耗时（sre/iac-sre）2400s；未归类回落 660s。显式 `no_progress_timeout_sec`（任务 env / per_skill / per_repo / agent_defaults / 顶层配置 / 进程 env）仍高于分档。 |
| reasoning 命名 | `reasoning` / `thinking` / `thought` 归一为 reasoning 信号（`no_progress_policy.REASONING_ALIASES`），覆盖 opencode/云沙箱、atomcode、codearts-acp 等引擎命名差异。 |
| 长命令放大 | 命中长耗时工具时按任务类型取放大系数；长耗时档的基础阈值已含放大，系数为 1。 |
| 处置顺序 | reasoning 仍在流式 → 只留诊断（hold）；未达重派上限 → 重派并尽量换引擎；达上限 → 终态 failed。 |
| 换引擎 | 仅当任务显式圈定引擎集合（`pool_engine_ids`）时选一台不同于上一轮的引擎；广播/任领模式保持回 0 交回 claim。 |
| 观测 | `grape_runtime_no_progress_redispatch_total{engine_switched}` 记重派次数；`grape_runtime_no_progress_redispatch_success_ratio` 由 `no_progress_policy.refresh_redispatch_success_metric` 周期性刷新「重派后已达 completed 的比例」（统计口径同 `redispatch_success_stats`）。 |

### 7.1 观测面与调度面的窗口口径（知会）

`src/api/pipeline_status.load_pipeline_observability` 的停滞展示使用观测入口
`stall_threshold_sec`（默认同 liveness 进展窗）× 长命令放大系数，**不**取任务类型分档的基础阈值；
`_sweep_no_progress_tasks` 判死/重派取 `no_progress_timeout_sec` 的分档值（sre/iac 为 2400s）。

`sweep_stall_observability`（停滞通知巡检）没有显式观测超时配置（`stall_threshold_sec`
来源为 `default`）时取任务类型分档阈值作观测基值，再按分档放大系数缩放：sre/iac 为
2400s × 1 = 2400s，与调度侧判死窗一致；其余任务为 660s × 4 = 2640s（长命令静默）。
因此同一 sre 任务在看板显示的停滞时刻可能早于调度侧判死时刻——看板沿用观测入口的
默认口径，只用于提示，不触发重派/收口；通知巡检与调度侧判死口径一致，数值差异不构成
判定分叉。
