# Issue #6614 方案设计：判据四态（+ 工具在飞）+ 产出侧上报节奏

## 1. 根因（seq=211435 的判据链）

### 1.1 判据只有一个真源

`liveness.classify_progress` 的三类输入全部来自 `task_messages`
（`task_activity.progress_timestamps` 按 `type` 取）：

| 时间戳 | 事件类型 | 语义 |
|--------|---------|------|
| `last_activity_at` | 任意已知类型 | 执行流是否还在写 |
| `last_tool_call_at` | tool_use / tool_result / tool_finish | 工具心跳 |
| `last_reasoning_at` | reasoning | 推理是否还在输出 |
| `last_effective_progress_at` | tool_use / tool_result / tool_finish / text | **判死依据** |

判据因此只能看到「被写进 `task_messages` 的事实」。opencode / 云沙箱分支与 #5222 当时
覆盖的 codearts / atomcode 分支在两处行为不同：

1. **工具在飞期间没有任何事件。** 一次长命令（沙箱内 npm install / pytest / terraform
   apply，或 opencode 的一次长工具调用）从 `tool_use` 到回执之间不产生任何消息。这段
   「有效进展静默」是正常的，但判据把它与「模型流中断」归成同一个 `stalled`。
   codearts 分支当时靠两种东西兜住：reasoning 的持续输出，以及 executor 的进程心跳
   （`executor._stream_agent_impl` 的 silent watchdog 产 `heartbeat` 事件）。云沙箱分支
   两样都没有——沙箱轮走 `_run_cloud_sandbox`，不产 `heartbeat` 事件；它的「心跳」
   是 cloud_worker 自己的 `report_progress`，只写 `result_text`，判据看不到。
2. **流式文本的合并窗口无界。** cloud_worker 把 `text`/`reasoning` 分片压进 `_text_buf`，
   只在「类型切换 / step_finish / 其它事件 / done」时才上报。一段纯推理或纯输出的长任务
   在这段时间里 `task_messages` 零写入，判据同样只看到静默。
3. **收口不写 result。** `_finalize_no_progress` 只写 `errors` + 终态，`result_text` 停在
   worker 最后一条进度文案——云沙箱轮就是 `[heartbeat] engine=opencode executing`。

## 2. 判据（`liveness.classify_progress` 四态）

```
有效进展年龄 = now - (last_effective_progress_at or started_at)
1) < 阈值                                  → progress        （不动作）
2) 工具在飞 且 在飞年龄 < 在飞上限          → tool_running    （只诊断）
3) reasoning 在窗内 且 年龄 < 豁免上限      → reasoning_idle  （只诊断）
4) reasoning 在窗内 但 年龄 ≥ 豁免上限      → stalled / reasoning_idle_exhausted
5) 无任何进展数据（连起点都没有）           → stalled / no_progress_data
6) 执行流也超窗                             → stalled / stream_silent
7) 执行流在窗内、只有非进展心跳             → stalled / engine_heartbeat_without_progress
```

「工具在飞」的定义只有一条：**最后一条工具行是 `tool_use`**（该工具尚无
`tool_result`/`tool_finish`）。判据读 `tool_open_since`，落地实现是
`task_activity._latest_tool_row`（一条 `type IN (工具类) ORDER BY id DESC` 的索引查询，
脏时间行跳过继续看）——它与 `last_tool_call_at` **共用同一次扫描**：无进展 sweeper 在进程级
`db_lock` 内逐任务执行，查询数以 4 条为上限，不为在飞事实再加一条。这样 opcencode 这类**只发 `tool_use`**（`_ndjson_common.convert_event`
不产回执）与 ACP 这类**发 `tool_use` + 回执**的引擎，都不需要判据侧分支特判。

### 2.1 在飞上限（B2 数值登记）

**Numerical Recommendation: `_TOOL_IN_FLIGHT_MAX_FACTOR`**

- Proposed value：`4 × 阈值`（600s 阈值 → 2400s）
- Kind of value：Calculated from other sourced values（策略上界）
- Technical source：与 `stall_observe.LONG_RUNNING_THRESHOLD_FACTOR = 4.0` 同值——同一族
  「长耗时工具」判据，读侧早已用 4× 放大阈值避免静默长计算误判，判据侧不应另立第三个数。
- Calculation：`4 × 600s = 2400s`，覆盖沙箱内 npm install / pytest / terraform apply 的
  常见墙钟（分钟到十几分钟量级），同时把卡死工具的最长豁免压在一个重派周期内。
- Risk if set lower（2×=1200s）：十几分钟的长命令仍被判死重派，本单修的形态只被部分覆盖。
- Risk if set higher（10×=6000s）：工具卡死时空转一个半小时才回炉，引擎占用成本翻倍。
- Confidence：**provisional**——缺沙箱内工具调用墙钟的生产分布；env
  `NO_PROGRESS_TOOL_IN_FLIGHT_MAX_SECONDS` 提供整体调整出口。

## 3. 消费方

- `scheduler._sweep_no_progress_tasks`：`progress` → 跳过；`reasoning_idle` /
  `tool_running` → 各写一次诊断（`NO_PROGRESS_REASONING_IDLE` /
  `NO_PROGRESS_TOOL_RUNNING`），不重派、不 supersede；`stalled` → 原重派/收口路径。
  两种非致命形态的「写哪条诊断、怎么写」当前是**两段并列分支**（reasoning 一段、
  tool_running 一段），尚未抽成共享表——复审订正：原稿声称的 `_NON_LETHAL_VERDICTS`
  在代码中不存在，抽公共表属后续重构（见 docs/issue-6614/plan.md 复审节）。
- `scheduler._finalize_no_progress`：收口时写 `result_text = _no_progress_result_text(diagnostic)`，
  与写进 `errors` 的那条诊断同源（reason / stall_kind / 各年龄 / 重派轮次）。
- `cloud_worker`：`text`/`reasoning` 的合并窗口封顶 `_LOG_MERGE_WINDOW_SECONDS = 20s`
  （判据能收紧到的最小窗口是 3× 心跳周期 = 90s，20s 留 4 倍余量），到点即落盘。
- `stall_observe`：读侧**保留自有** `EFFECTIVE_PROGRESS_TYPES`（与 `liveness` 的集合定义
  不同：读侧含 step_finish/done/error），在 `compute_progress_snapshot` 计算有效进展时
  **显式剔除 reasoning**——「有效进展」仍是两处定义，属复审登记的技术债；快照新增 `tool_in_flight` / `tool_in_flight_sec`；
  `evaluate_stall` 用同一个在飞界（`liveness.tool_in_flight_max`；传入阈值已在
  `effective_threshold()` 按 long_running 放大时不再二次乘）豁免在飞工具——否则卡片会把
  判据豁免的形态显示成停摆。

## 4. 为什么不改任务编排

主改成因在「何时认定无进展」的观测口径，硬派发动作（`NO_PROGRESS_REQUEUE` 的「回队一次
+ supersede 旧 run」）语义保持不变：真中断仍按阈值判死重派，重派仍先终止旧实例、
复位 `started_at`/`runtime_id`/`result_text` 再排队（`_requeue_no_progress`，既有实现）。
因此本单不触碰派发优先级与任务成败判定。

## 5. 回归（`tests/runtime/test_issue_6614_branch_progress_gate.py`）

| 族 | 用例 | 防守的缺陷 |
|----|------|-----------|
| 判据 | `TestToolRunningVerdict` | 在飞工具被判死；在飞无上限（卡死工具永不回收）；回执后仍豁免 |
| 采集 | `TestOpenToolEpoch` | 在飞事实取错侧（只发 tool_use / 已收尾 / 连续两条命令 / 时间脏行） |
| 任务侧 | `TestSweepBranchGate` | 长命令被重派；真中断不重派或重派两次；旧 run 未被 supersede；诊断刷屏；卡死工具不回收 |
| 收口 | `TestFinalizeAttribution` | 失败 result 只剩心跳文案 |
| 上报节奏 | `TestCloudWorkerReportCadence` | 合并窗口把判据真源饿死（窗口上调到判据最小窗之上） |
| 读侧 | `TestReadSideSharesJudge` | 卡片与判据口径分叉（reasoning 算进展 / 在飞工具显示停摆） |